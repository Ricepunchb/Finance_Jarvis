# core/engine.py
"""자동매매 오케스트레이터. 종목별 처리는 서로 격리되어 하나가 실패해도 나머지는 계속된다.

Phase 1: 국내주식만, 목표비중은 승인된 active_target_weights만 사용.
Phase 2: 뉴스 기반 LLM 감성 시그널 추가 — GEMINI_API_KEY가 없으면 자동으로 비활성화되어
Phase 1 방식(기술적 지표만)으로 그대로 동작한다.
Phase 3: 해외주식(미국 NASD/NYSE/AMEX만 실증됨) 추가. 국내/해외는 서로 다른 시장시간을
가지므로 사이클 게이트는 "둘 중 하나라도 열려있으면 진행"으로 바뀌고, 각 종목은 자신의
시장이 열려있을 때만 실제로 처리된다. 휴장일 캘린더는 아직 없음(국내/미국 모두).
"""
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import aiosqlite

from core import (
    isa_live,
    cash_reserve, db, execution, exit_guard, flow_signals, indicators, intraday, kis_domestic, kr_sell_shadow, market_regime,
    market_stream, meritz_overseas, meta_labeling, order_manager, portfolio_risk, profit_protection, proxy_mapping, reconciliation, signal_engine,
)
from core.config import get_effective_domestic_only, get_effective_proxy_trading, settings
from core.fundamentals import valuation as fundamental_valuation
from core.kis_client import AsyncKISClient
from core.kis_common import KisApiError
from core.llm.base import LLMProvider
from core.lock import InstanceLock
from core.order_safety import cancel_outstanding, guarded_send
from core.meritz_client import AsyncMeritzClient, MeritzApiError
from core.meritz_websocket import MeritzWebSocketClient
from core.news import sentiment as news_sentiment
from core.risk import RiskManager
from core.order_safety import TradingHalted
from core.us_market import allocation
from core.utils.krx_calendar import count_krx_trading_days, is_krx_market_open_now
from core.utils.us_calendar import count_us_trading_days
from core.utils.tick_size import adjust_to_tick_size, is_krx_etf
from core.websocket_client import KISWebSocketClient

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
CYCLE_INTERVAL_SEC = 1800  # 종목당 모니터링/매매 윈도우: 30분
PROFIT_SCAN_INTERVAL_SEC = 300
CHART_LOOKBACK_DAYS = 135

# 미국 거래소(NASD/NYSE/AMEX) 정규장. America/New_York 시간대로 판정하므로 서머타임 전환은
# 자동 반영된다.
_US_EXCHANGES = {"NASD", "NYSE", "AMEX"}


async def _record_signal_pair(context, action, inputs, changed):
    """Record both pre-execution signals. Never submit or mutate the alternative."""
    def serialize(signal):
        if signal is None:
            return None
        return {"side": signal.side, "qty": int(signal.qty), "reason": signal.reason}
    try:
        baseline = await signal_engine.decide(**inputs) if changed else action
        context["signal_pair"] = {"base": serialize(baseline), "live": serialize(action)}
    except Exception:
        logger.warning("Could not capture paired signal", exc_info=True)


def _format_shadow_action_diff(
    baseline_action: Optional[signal_engine.Action],
    shadow_action: Optional[signal_engine.Action],
) -> Optional[tuple[str, str]]:
    """Baseline과 War Room Shadow 결정에 실질적 차이가 있을 때만 (base_desc, shadow_desc)를 반환한다.

    둘 다 행동이 없는 경우(`None` vs `None`)는 차이가 없으므로 `None`을 반환해
    `NO_OP -> NO_OP(차단)` 허위 섀도 로그 오염을 원천 차단한다.
    """
    if baseline_action is None and shadow_action is None:
        return None
    if (
        baseline_action is not None
        and shadow_action is not None
        and baseline_action.side == shadow_action.side
        and int(baseline_action.qty) == int(shadow_action.qty)
        and baseline_action.reason == shadow_action.reason
    ):
        return None
    base_desc = (
        f"{baseline_action.side.upper()} {int(baseline_action.qty)}주 ({baseline_action.reason})"
        if baseline_action is not None
        else "NO_OP"
    )
    sh_desc = (
        f"{shadow_action.side.upper()} {int(shadow_action.qty)}주 ({shadow_action.reason})"
        if shadow_action is not None
        else "NO_OP(차단)"
    )
    return base_desc, sh_desc


def _is_krx_open_now() -> bool:
    """한국거래소(KRX) 정규장 개장 중인지 판별 (주말 및 법정 공휴일/휴장일 자동 제외)."""
    return is_krx_market_open_now()


def _is_us_market_open_now() -> bool:
    # 뉴욕 현지 기준 09:30~16:00 평일 (NYSE/NASDAQ 휴장일 제외).
    from core.utils.us_calendar import is_us_market_open_now
    return is_us_market_open_now()


def _is_market_open(market: str, exchange: Optional[str]) -> bool:
    if market == "overseas":
        return exchange in _US_EXCHANGES and _is_us_market_open_now()
    return _is_krx_open_now()


class TradingEngine:
    def __init__(self):
        self.is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
        if self.is_meritz:
            self.client = AsyncMeritzClient()
        else:
            self.client = AsyncKISClient()
        self.conn: Optional[aiosqlite.Connection] = None
        self.risk: Optional[RiskManager] = None
        self.lock = InstanceLock(settings.ENGINE_LOCK_PATH)
        self.ws_client: Optional[Any] = None
        self.llm_provider: Optional[LLMProvider] = None
        self._stop_event = asyncio.Event()
        self._loop_task: Optional[asyncio.Task] = None
        # 사이클마다 리셋 — 모의투자 1req/sec 제약 때문에 분봉 백필을 종목 몇 개로 제한.
        # 실제로 백필이 필요한 종목만 소비하도록 intraday.BackfillBudget이 알아서 차감한다
        # (예전엔 처리한 종목 수만큼 무조건 차감해서 뒤 순서 종목이 영원히 못 받는 버그가 있었음).
        self._intraday_backfill_budget = intraday.BackfillBudget(0)
        self._orders_submitted_in_cycle = 0
        self._stream_aggregator = market_stream.MinuteFlowAggregator()
        self._regime_cache = market_regime.MarketRegimeCache()
        self._cycle_lock = asyncio.Lock()
        self._current_domestic_regime: Optional[market_regime.MarketRegime] = None
        self._current_domestic_bench_df = None
        self._symbol_names_cache: dict = {}
        self._overseas_tr_cache: dict = {}  # symbol -> (fetched_ts, yf_df)
        self._meta_model: Optional[meta_labeling.MetaModelArtifact] = None
        self._meta_model_checked_at: float = 0.0
        self._cycle_domestic_dfs: dict = {}
        self._cycle_cov_est: Optional[portfolio_risk.CovarianceEstimate] = None
        self._cycle_held_weights: dict = {}
        self._cycle_reserve_plan: Optional[cash_reserve.CashReservePlan] = None
        self._cycle_reserve_budget: Optional[cash_reserve.ReserveBudget] = None
        self._cycle_free_buy_cash: Optional[float] = None
        self._cycle_reserve_candidates: list = []
        self._bg_tasks: set[asyncio.Task] = set()
        self._last_ws_persist_ts: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    async def start(self) -> None:
        settings.assert_trading_allowed()
        self.lock.acquire()  # 실패하면 EngineAlreadyRunningError -> 즉시 상위로 전파

        try:
            await db.init_db()
            self.conn = await db.get_connection()
            self.risk = RiskManager(self.conn)

            logger.info("시작 전 대조(reconciliation) 실행 중 — 완료 전까지 신규주문 없음")
            await reconciliation.run_startup_reconciliation(self.client, self.conn)

            await db.set_state(self.conn, "engine_running", "1")
            await db.set_state(self.conn, "pid", str(os.getpid()))
            await db.set_state(self.conn, "lock_acquired_at", str(time.time()))

            if settings.GEMINI_API_KEY:
                from core.llm.factory import get_llm_provider
                try:
                    self.llm_provider = get_llm_provider()
                except Exception:
                    logger.exception("LLM provider 초기화 실패 - 이번 실행은 기술적 지표만으로 동작")
                    self.llm_provider = None
            else:
                logger.info("GEMINI_API_KEY 미설정 - 뉴스 감성분석 비활성화, 기술적 지표만 사용")

            if settings.ENABLE_WEBSOCKET:
                if self.is_meritz:
                    self.ws_client = MeritzWebSocketClient(
                        client=self.client,
                        on_fill=self._on_fill,
                        on_any_message=self._on_any_ws_message,
                    )
                else:
                    self.ws_client = KISWebSocketClient(
                        hts_id=settings.KIS_HTS_ID,
                        on_fill=self._on_fill,
                        on_any_message=self._on_any_ws_message,
                        include_overseas=False,
                        on_tick=self._on_ws_tick if settings.ENABLE_WS_MARKET_STREAM else None,
                        on_program=self._on_ws_program if settings.ENABLE_WS_MARKET_STREAM else None,
                    )
                await self.ws_client.start()
            else:
                logger.info("ENABLE_WEBSOCKET=False — 실시간 웹소켓 비활성화 (REST 주기 대조 모드로 구동)")
                self.ws_client = None

            self._stop_event.clear()
            self._loop_task = asyncio.create_task(self._run_loop())
        except Exception:
            logger.exception("엔진 시작 중 오류 발생 — 롤백 정리 수행")
            await self.stop()
            raise

    async def stop(self) -> None:
        """정상 정지: 신규 사이클을 멈추지만 이미 체결된 포지션/미체결 주문은 그대로 둔다.

        engine_running=0 기록은 self.conn 존재 여부와 무관하게 항상 실행한다 —
        이 프로세스에서 start()가 한 번도 호출되지 않았어도(예: 이전 프로세스가
        engine_running=1을 남긴 채 재시작 없이 죽고, 이번 프로세스는 아직 시작 전인
        상태) DB에 남은 stale한 "실행 중" 표시를 정지 버튼으로 확실히 지울 수 있어야
        한다. 그렇지 않으면 /engine/status가 죽은 프로세스의 낡은 상태를 영원히
        보여주고, 정지를 눌러도 반영되지 않는 것처럼 보인다.
        """
        self._stop_event.set()
        if self.conn is not None:
            await db.set_state(self.conn, "engine_running", "0")
        if self._loop_task is not None:
            await self._loop_task
        if self.ws_client is not None:
            await self.ws_client.stop()
        if self._bg_tasks:
            pending_tasks = list(self._bg_tasks)
            for t in pending_tasks:
                t.cancel()
            await asyncio.gather(*pending_tasks, return_exceptions=True)
            self._bg_tasks.clear()

        conn = self.conn if self.conn is not None else await db.get_connection()
        try:
            await db.set_state(conn, "engine_running", "0")
        finally:
            await conn.close()
        self.conn = None

        self.lock.release()
        await self.client.close()

    async def kill(self) -> dict:
        """비상정지: kill switch를 트립하고 미체결 주문(국내+해외)을 전량취소한 뒤 정상 정지한다.

        kill switch 트립도 stop()의 engine_running=0과 같은 이유로 self.risk
        존재 여부와 무관하게 항상 실행한다 — 그렇지 않으면 이 프로세스에서 start()가
        호출된 적 없을 때(위 stop() 설명 참고) 긴급정지 버튼이 미체결 주문은
        취소하면서도 kill switch는 실제로 트립하지 않는, 훨씬 위험한 조용한 실패가
        된다.
        """
        conn = self.conn if self.conn is not None else await db.get_connection()
        try:
            await RiskManager(conn).trip_kill_switch("사용자 긴급정지 버튼")
        finally:
            if conn is not self.conn:
                await conn.close()
        self._stop_event.set()
        try:
            return await cancel_outstanding(self.client, self.is_meritz)
        finally:
            await self.stop()

    async def _on_any_ws_message(self) -> None:
        if self.risk is None:
            return
        now = time.monotonic()
        if (now - self._last_ws_persist_ts) < 10.0:
            return
        self._last_ws_persist_ts = now
        if self._cycle_lock.locked():
            conn = await db.get_connection()
            try:
                await RiskManager(conn).mark_ws_message_received()
            finally:
                await conn.close()
        else:
            await self.risk.mark_ws_message_received()

    async def _on_ws_tick(self, row: dict) -> None:
        """KIS 실시간 체결가(H0STCNT0) 수신 -> 1분 집계 및 급등락 Fast-Path 이벤트 판정."""
        symbol = (row.get("MKSC_SHRN_ISCD") or "").strip()
        if not symbol:
            return
        try:
            price = float(row.get("STCK_PRPR") or 0)
            volume = float(row.get("CNTG_VOL") or 0)
            cttr_raw = row.get("CTTR")
            cttr = float(cttr_raw) if cttr_raw not in (None, "") else None
        except ValueError:
            return
        ccld = str(row.get("CCLD_DVSN") or "")
        side = "buy" if ccld == "1" else ("sell" if ccld == "5" else None)
        event = self._stream_aggregator.on_tick(symbol, price, volume, cttr=cttr, side=side)
        if event is not None:
            task = asyncio.create_task(self._handle_stream_event(event))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def _on_ws_program(self, row: dict) -> None:
        """KIS 실시간 프로그램매매(H0UPPGM0) 수신 -> 1분 롤링 델타 반영."""
        symbol = (row.get("MKSC_SHRN_ISCD") or "").strip()
        if not symbol:
            return
        try:
            cum_vol = float(row.get("NTBY_CNQN") or row.get("WHOL_NTBY_QTY") or 0)
            cum_amt = float(row.get("NTBY_TR_PBMN") or 0)
        except ValueError:
            return
        self._stream_aggregator.on_program(symbol, cum_vol, cum_amt)

    async def _handle_stream_event(self, event: market_stream.StreamEvent) -> None:
        """분 단위 급락/급등 이벤트 Fast-Path 핸들러."""
        if self.conn is None or self.risk is None or self._stop_event.is_set():
            return
        if await isa_live.enabled(self.conn):
            return
        if not _is_krx_open_now() or await self.risk.is_kill_switch_active():
            return

        logger.info(f"[WS Fast-Path] {event.symbol} {event.detail}")

        if event.kind == "SURGE" and settings.WS_FASTPATH_SURGE_DRY_RUN:
            logger.info(
                f"[WS Fast-Path DRY-RUN] '{event.symbol}' 급등/고래 유입 관측 로그만 기록 ({event.detail})"
            )
            return

        async with self._cycle_lock:
            if self.conn is None or self.risk is None or self._stop_event.is_set():
                return
            try:
                balance = await kis_domestic.get_balance(self.client, strict=True)
                holdings_by_symbol = {h["pdno"]: h for h in balance["holdings"] if h.get("pdno")}
                total_equity = float(balance["summary"].get("nass_amt") or 0)
                holding = holdings_by_symbol.get(event.symbol)
                qty = float(holding.get("hldg_qty") or 0) if holding else 0.0

                if event.kind == "PLUNGE":
                    if qty <= 0 or total_equity <= 0:
                        return
                    avg_price = float(holding.get("pchs_avg_pric") or 0)
                    pos = await db.get_position(self.conn, event.symbol)
                    peak_price = pos["peak_price_since_entry"] if pos else None
                    partial_tp_taken = bool(pos.get("partial_tp_taken")) if pos else False
                    active_weights = await db.get_active_target_weights(self.conn)
                    target_weight = active_weights.get(event.symbol, 0.0)
                    is_accumulation = (
                        settings.PROFILE_NAME == "isa" or getattr(settings, "ACCUMULATION_MODE", False)
                    )
                    fast_atr_pct = None
                    fast_is_uptrend = False
                    fast_is_downtrend = False
                    try:
                        import pandas as pd
                        now_kst = datetime.now(tz=KST)
                        bar_rows = await db.get_backtest_bars(
                            self.conn,
                            event.symbol,
                            "domestic",
                            (now_kst - timedelta(days=120)).strftime("%Y-%m-%d"),
                            now_kst.strftime("%Y-%m-%d"),
                        )
                        if bar_rows and len(bar_rows) >= 20:
                            df_fast = pd.DataFrame(bar_rows)
                            df_fast["date"] = pd.to_datetime(df_fast["date"])
                            fast_atr_pct = indicators.compute_atr_pct(df_fast, settings.ATR_LENGTH)
                            fast_sig = indicators.compute_technical_signal(df_fast)
                            fast_is_uptrend = bool(fast_sig.get("is_uptrend", False))
                            fast_is_downtrend = bool(fast_sig.get("is_downtrend", False))
                    except Exception:
                        logger.debug(f"[WS Fast-Path] '{event.symbol}' 로컬 일봉 조회 생략", exc_info=True)
                    exit_decision = exit_guard.evaluate_exit(
                        avg_price, peak_price, event.price, atr_pct=fast_atr_pct,
                        is_uptrend=fast_is_uptrend, is_downtrend=fast_is_downtrend,
                        accumulation_mode=is_accumulation,
                        partial_tp_taken=partial_tp_taken,
                        has_target_weight=(target_weight > 0),
                    )
                    exit_decision = await profit_protection.apply(
                        self.conn, event.symbol, pos, exit_decision, avg_price, peak_price, event.price,
                        fast_atr_pct, fast_is_uptrend if fast_atr_pct is not None else None,
                        0.5 if fast_is_uptrend or target_weight > 0 else 1.)
                    if exit_decision is not None:
                        cycle_id = await db.new_cycle(self.conn)
                        current_weight = (qty * event.price) / total_equity
                        sell_qty = (
                            qty
                            if exit_decision.sell_ratio >= 1.0
                            else max(1.0, float(int(qty * exit_decision.sell_ratio)))
                        )
                        await self._submit_exit_order(
                            cycle_id, event.symbol, target_weight, current_weight,
                            sell_qty, event.price, avg_price, exit_decision.reason,
                            {"fast_path_event": event.detail, "price": event.price}, partial_exit=sell_qty < qty,
                        )
                elif event.kind == "SURGE":
                    active_weights = await db.get_active_target_weights(self.conn)
                    target_weight = active_weights.get(event.symbol, 0.0)
                    if target_weight <= 0 or total_equity <= 0:
                        return
                    cycle_id = await db.new_cycle(self.conn)
                    ws_ok = (
                        not settings.ENABLE_WEBSOCKET
                        or (self.ws_client is not None and self.ws_client.is_connected)
                        or await self.risk.is_ws_healthy()
                    )
                    await self._process_symbol(
                        cycle_id, event.symbol, target_weight, holding, total_equity, ws_ok,
                    )
            except Exception:
                logger.exception(f"[WS Fast-Path] '{event.symbol}' 이벤트 처리 중 예외")

    async def _on_fill(self, row: dict) -> None:
        """체결통보 수신 -> 해당 order_intent를 찾아 상태 갱신 + fills 기록."""
        if self.conn is None:
            return
        kis_order_no = str(row.get("ODER_NO") or "").strip()
        cntg_yn = row.get("CNTG_YN")
        rfus_yn = row.get("RFUS_YN")
        if not kis_order_no:
            return
        odno_key = kis_order_no.lstrip("0")
        logger.info(
            "[WS 체결통보] odno=%s sym=%s side=%s cntg_yn=%s rfus_yn=%s qty=%s px=%s",
            kis_order_no, row.get("STCK_SHRN_ISCD"), row.get("SELN_BYOV_CLS"),
            cntg_yn, rfus_yn, row.get("CNTG_QTY"), row.get("CNTG_UNPR"),
        )

        use_dedicated_conn = self._cycle_lock.locked()
        fill_conn = await db.get_connection() if use_dedicated_conn else self.conn
        try:
            cur = await fill_conn.execute(
                "SELECT * FROM order_intents WHERE ltrim(kis_order_no,'0')=? AND market=? "
                "AND status IN ('PENDING','SUBMITTED','PARTIALLY_FILLED','UNKNOWN')",
                (odno_key, "overseas" if self.is_meritz else "domestic"),
            )
            matches = await cur.fetchall()
            if len(matches) != 1:
                return
            intent = matches[0]
            tz = ZoneInfo("America/New_York") if self.is_meritz else KST
            if datetime.fromtimestamp(intent["created_at"], tz).date() != datetime.now(tz).date():
                return  # 전일 통보는 거래일이 포함된 REST 내역으로 확정
            symbol = str(row.get("STCK_SHRN_ISCD") or "").strip()
            if symbol and symbol != intent["symbol"]:
                return
            side = str(row.get("SELN_BYOV_CLS") or "").strip()
            if side and side.lstrip("0") != ("1" if intent["side"] == "sell" else "2"):
                return

            if rfus_yn == "Y":
                if settings.ORDER_LEDGER_ENABLED:
                    if self.client is not None:
                        await reconciliation.reconcile_unresolved_intents(self.client, fill_conn)
                elif intent["status"] != "PARTIALLY_FILLED":
                    await db.update_order_intent(fill_conn, intent["intent_id"], status="REJECTED")
                return

            if cntg_yn == "2":  # 실제 체결
                try:
                    cntg_qty = float(row.get("CNTG_QTY") or 0)
                    cntg_price = float(row.get("CNTG_UNPR") or 0)
                except ValueError:
                    cntg_qty, cntg_price = 0.0, 0.0
                fill_ts = time.time()
                if not (0 < cntg_qty <= intent["qty"] and 0 < cntg_price < float("inf")):
                    return
                if settings.ORDER_LEDGER_ENABLED:
                    from core.ledger.store import ws_fill
                    inserted = await ws_fill(fill_conn, intent, cntg_qty, cntg_price, fill_ts)
                    if not inserted:
                        if self.client is not None and intent["status"] == "PARTIALLY_FILLED":
                            await reconciliation.reconcile_unresolved_intents(self.client, fill_conn)
                        return
                else:
                    # 두 번째 통보부터는 지연·재전송과 별도 체결을 구별할 ID가 없다.
                    # 첫 통보만 즉시 반영하고 나머지는 브로커 누적량으로 확정한다.
                    inserted = await fill_conn.execute(
                        "INSERT INTO fills(intent_id, qty, price, filled_at, source) "
                        "SELECT ?, ?, ?, ?, 'WS' WHERE ?<=? AND NOT EXISTS "
                        "(SELECT 1 FROM fills WHERE intent_id=?)",
                        (intent["intent_id"], cntg_qty, cntg_price, fill_ts, cntg_qty,
                         intent["qty"], intent["intent_id"]),
                    )
                    await fill_conn.commit()
                    if not inserted.rowcount:
                        if self.client is not None and intent["status"] == "PARTIALLY_FILLED":
                            await reconciliation.reconcile_unresolved_intents(self.client, fill_conn)
                        return
                    total = await fill_conn.execute(
                        "SELECT SUM(qty) AS filled FROM fills WHERE intent_id=?", (intent["intent_id"],)
                    )
                    status = "FILLED" if (await total.fetchone())["filled"] >= float(intent["qty"]) else "PARTIALLY_FILLED"
                    await fill_conn.execute(
                        "UPDATE order_intents SET status=?, updated_at=? WHERE intent_id=? "
                        "AND status IN ('PENDING','SUBMITTED','UNKNOWN','PARTIALLY_FILLED')",
                        (status, fill_ts, intent["intent_id"]),
                    )
                    await fill_conn.commit()

                # 실제 매수/매도 체결 텔레그램 알림 발송
                if cntg_qty > 0:
                    try:
                        from core.us_market.notifier import notify_trade_fill
                        await notify_trade_fill(
                            side=str(intent["side"] or ""),
                            symbol=str(intent["symbol"] or row.get("STCK_SHRN_ISCD") or ""),
                            qty=cntg_qty,
                            price=cntg_price,
                            market=str(intent["market"] or "domestic"),
                            reason=str(intent["reason"] or ""),
                            order_no=str(kis_order_no or ""),
                            filled_ts=fill_ts,
                        )
                    except Exception:
                        logger.exception("체결통보 텔레그램 알림 발송 중 예외")

                # [체결 후 실잔고 재조회 및 더블 체크]
                if self.client is not None:
                    try:
                        await reconciliation.reconcile_positions(self.client, fill_conn)
                        logger.info(
                            f"체결통보 수신 후 KIS 실잔고 재조회(더블 체크) 완료 (intent={intent['intent_id']}, cntg_qty={cntg_qty})"
                        )
                    except Exception:
                        logger.exception("체결통보 후 KIS 실잔고 재조회(더블 체크) 실패")
        finally:
            if use_dedicated_conn and fill_conn is not None:
                await fill_conn.close()

    async def _run_loop(self) -> None:
        # A restart between regular cycles must not run an extra round of buys.
        regular = scan = time.monotonic()
        if settings.PROFIT_FAST_SCAN and not self.is_meritz and self.conn:
            last = float(await db.get_state(self.conn, "heartbeat_at") or 0)
            age = time.time() - last
            if 0 <= age < CYCLE_INTERVAL_SEC and _is_krx_open_now():
                regular += CYCLE_INTERVAL_SEC - age
        while not self._stop_event.is_set():
            now = time.monotonic()
            if now >= regular:
                try:
                    await self._run_one_cycle()
                except Exception:
                    logger.exception("사이클 실행 중 처리되지 않은 예외 — 다음 사이클로 계속")
                if self.conn is not None:
                    async with self._cycle_lock:
                        if self.conn is not None:
                            await db.set_state(self.conn, "heartbeat_at", str(time.time()))
                regular = (now if settings.PROFIT_FAST_SCAN else time.monotonic()) + CYCLE_INTERVAL_SEC
                scan = now + PROFIT_SCAN_INTERVAL_SEC
            elif settings.PROFIT_FAST_SCAN and now >= scan:
                try:
                    async with self._cycle_lock:
                        await self._scan_profits()
                except Exception:
                    logger.exception("추가 익절 점검 실패")
                scan = now + PROFIT_SCAN_INTERVAL_SEC
            deadline = min(regular, scan) if settings.PROFIT_FAST_SCAN else regular
            delay = deadline - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), delay)
                except asyncio.TimeoutError:
                    pass

    async def _scan_profits(self):
        """Check holdings only. Never run entry, rebalance or order revision on this timer."""
        us = self.is_meritz
        if not (self.conn and self.risk) or self._stop_event.is_set():
            return
        if not (_is_us_market_open_now() if us else _is_krx_open_now()):
            return
        if await self.risk.is_kill_switch_active() or (us and await get_effective_domestic_only(self.conn)):
            return
        weights = await db.get_active_target_weights(self.conn)
        monthly_isa = await isa_live.enabled(self.conn)
        if us:
            balance = await meritz_overseas.get_present_balance_usd(self.client)
            equity = float(balance["totals"].get("tot_asst_amt") or 0)
        else:
            balance = await kis_domestic.get_balance(self.client, strict=True)
            equity = float(balance["summary"].get("nass_amt") or 0)
        if equity <= 0:
            return
        cycle = await db.new_cycle(self.conn)
        info = await db.get_portfolio_symbol_info(self.conn)
        if not us and self.ws_client and settings.ENABLE_WS_MARKET_STREAM:
            symbols = set(weights) | {h["pdno"] for h in balance["holdings"] if h.get("pdno")}
            try:
                await self.ws_client.sync_market_subscriptions(
                    [s for s in sorted(symbols) if info.get(s, {}).get("market") != "overseas"]
                )
            except Exception:
                logger.warning("익절 점검 중 시세 구독 동기화 실패", exc_info=True)
        checked = errors = 0
        for h in balance["holdings"]:
            if self._stop_event.is_set() or await self.risk.is_kill_switch_active():
                break
            symbol = h.get("pdno")
            if monthly_isa and symbol not in isa_live.LEGACY:
                continue
            if not symbol or float(h.get("cblc_qty13" if us else "hldg_qty") or 0) <= 0:
                continue
            try:
                position = await db.get_position(self.conn, symbol)
                if not position or position["qty"] <= 0:
                    continue
                target = weights.get(symbol, 0.)
                if monthly_isa:
                    target = isa_live.LEGACY[symbol]
                if us:
                    exchange = h.get("ovrs_excg_cd") or info.get(symbol, {}).get("exchange")
                    if not _is_market_open("overseas", exchange):
                        continue
                    await self._process_overseas_symbol(cycle, symbol, exchange, target, h,
                                                        equity, False, profit_only=True)
                elif _is_krx_open_now():
                    await self._process_symbol(cycle, symbol, target, h, equity, False, profit_only=True)
                checked += 1
            except Exception:
                errors += 1
                logger.exception("추가 익절 점검 실패 %s", symbol)
        logger.info("5분 익절 점검 완료 cycle=%s 처리=%s 오류=%s", cycle, checked, errors)

    async def _run_one_cycle(self) -> None:
        async with self._cycle_lock:
            await self._run_one_cycle_locked()

    async def _run_one_cycle_locked(self) -> None:
        assert self.conn is not None and self.risk is not None
        krx_open = (not self.is_meritz) and _is_krx_open_now()
        us_open = self.is_meritz and (not settings.DOMESTIC_ONLY) and _is_us_market_open_now()
        if not (krx_open or us_open):
            return  # 거래 대상 시장이 모두 닫혀있으면 이번 사이클은 아예 건너뛴다 (불필요한 API 호출 방지)
        if await self.risk.is_kill_switch_active():
            return
        # 하루 1회 과거 캐시/시계열 테이블 TTL 정리 (실거래 DB 락 최소화, VACUUM 제외)
        today_kst = datetime.now(tz=KST).strftime("%Y-%m-%d")
        if await db.get_state(self.conn, "last_db_pruned_day") != today_kst:
            try:
                pruned = await db.prune_historical_tables(self.conn)
                await db.set_state(self.conn, "last_db_pruned_day", today_kst)
                if sum(pruned.values()) > 0:
                    logger.info("[DB Retention] 일일 TTL 정리 완료: %s", pruned)
            except Exception:
                logger.warning("[DB Retention] 일일 TTL 정리 실패 — 다음 사이클 재시도", exc_info=True)
        await db.mark_active_rebalance_executable(self.conn)

        active_weights = await db.get_active_target_weights(self.conn)
        symbol_info = await db.get_portfolio_symbol_info(self.conn)
        cycle_id = await db.new_cycle(self.conn)
        ws_ok = (
            not settings.ENABLE_WEBSOCKET
            or (self.ws_client is not None and self.ws_client.is_connected)
            or await self.risk.is_ws_healthy()
        )
        try:
            # 웹소켓이 체결통보를 놓쳐도 intent 상태/체결가가 복구되도록 매 사이클 대조한다.
            await reconciliation.reconcile_unresolved_intents(self.client, self.conn, min_age_sec=60)
        except Exception:
            logger.exception("주기 체결 대조 실패 - 다음 사이클에 재시도")
        if getattr(settings, "EXECUTION_MODE", "off").lower() == "active":
            try:
                om_summary = await order_manager.manage_open_orders(
                    self.client, self.conn, is_meritz=self.is_meritz
                )
                if om_summary.get("revised") or om_summary.get("cancelled"):
                    logger.info(f"[OrderManager] 사이클 미체결 정리: {om_summary}")
            except Exception:
                logger.exception("미체결 주문 수명주기 관리 중 예외 - 다음 사이클에 재시도")
        self._intraday_backfill_budget = intraday.BackfillBudget(settings.INTRADAY_BACKFILL_SYMBOLS_PER_CYCLE)
        self._orders_submitted_in_cycle = 0

        balance_started_at = time.time()
        reserve_d0_cash = 0.0
        reserve_settled_cash = 0.0
        if self.is_meritz:
            balance = {"holdings": [], "summary": {}}
            holdings_by_symbol = {}
            total_equity = 0.0
            overseas_holdings_by_symbol: dict = {}
            overseas_balance_ok = False
            try:
                present = await meritz_overseas.get_present_balance_usd(self.client)
                overseas_holdings_by_symbol = {h["pdno"]: h for h in present["holdings"] if h.get("pdno")}
                totals = present["totals"] or {}
                total_equity = float(totals.get("tot_asst_amt") or 0)
                reserve_settled_cash = float(totals.get("cash_usd") or totals.get("available_usd") or 0)
                reserve_d0_cash = reserve_settled_cash
                await db.sync_positions_from_balance(
                    self.conn,
                    {s: (float(h.get("cblc_qty13") or 0), float(h.get("avg_unpr3") or 0), h.get("crcy_cd") or "USD")
                     for s, h in overseas_holdings_by_symbol.items()},
                    overseas=True,
                )
                overseas_balance_ok = True
            except Exception:
                logger.exception("메리츠 해외 잔고조회 실패 - 이번 사이클은 해외 종목 처리를 건너뜀")
        else:
            balance = await kis_domestic.get_balance(self.client, strict=True)
            holdings_by_symbol = {h["pdno"]: h for h in balance["holdings"] if h.get("pdno")}
            summary = balance["summary"] or {}
            total_equity = float(summary.get("nass_amt") or 0)
            reserve_d0_cash = float(summary.get("dnca_tot_amt") or 0)
            raw_d2 = summary.get("prvs_rcdl_excc_amt")
            reserve_settled_cash = float(raw_d2) if raw_d2 not in (None, "") else reserve_d0_cash
            # 잔고에서 사라진(전량 청산) 종목도 qty=0으로 내려야 진입가/고점이 초기화된다.
            await db.sync_positions_from_balance(
                self.conn,
                {s: (float(h.get("hldg_qty") or 0), float(h.get("pchs_avg_pric") or 0), "KRW")
                 for s, h in holdings_by_symbol.items()},
                overseas=False,
            )
            overseas_holdings_by_symbol = {}
            overseas_balance_ok = False

        # MTM 일일 순자산 손실 및 고점 대비 낙폭(MDD) 실시간 감시 (한도 0.0이면 관찰·기록만 수행)
        if total_equity > 0:
            try:
                mtm_res = await self.risk.evaluate_mtm_and_drawdown(total_equity)
                if mtm_res.get("daily_mtm_breached"):
                    reason = f"MTM 일일 손실 한도 초과 ({float(mtm_res['daily_mtm_return'] or 0.0):.2%})"
                    logger.critical("[Risk] %s — 긴급정지 트립", reason)
                    await self.risk.trip_kill_switch(reason)
                    return
                if mtm_res.get("drawdown_breached"):
                    reason = f"고점 대비 낙폭(MDD) 한도 초과 ({float(mtm_res['drawdown'] or 0.0):.2%})"
                    logger.critical("[Risk] %s — 긴급정지 트립", reason)
                    await self.risk.trip_kill_switch(reason)
                    return
            except Exception:
                logger.exception("MTM/MDD 리스크 감시 중 예외 — 기존 사이클 계속")

        # 선언적 현금 확보(Cash Reserve) 사이클 컨텍스트 초기화
        active_market = "overseas" if self.is_meritz else "domestic"
        self._cycle_reserve_plan = None
        self._cycle_reserve_budget = None
        self._cycle_free_buy_cash = None
        self._cycle_reserve_candidates = []
        try:
            plan_row = await db.get_active_cash_reserve_plan(self.conn, market=active_market)
            if plan_row is not None:
                plan = cash_reserve.CashReservePlan.from_row(plan_row)
                pending_sell = await db.get_pending_sell_notional(self.conn, market=active_market)
                budget = cash_reserve.compute_reserve_budget(
                    total_equity=total_equity,
                    settled_cash=reserve_settled_cash,
                    d0_cash=reserve_d0_cash,
                    pending_sell_notional=pending_sell,
                    plan=plan,
                )
                if plan.status == "ACTIVE" and budget.is_fulfilled:
                    await db.mark_cash_reserve_fulfilled(self.conn, plan.id)
                    plan = cash_reserve.CashReservePlan.from_row({**plan_row, "status": "FULFILLED", "fulfilled_at": time.time()})
                    logger.info(
                        "[CashReserve] #%s 목표 현금 확보 완료 (%s %s) — 재매수 잠금 유지",
                        plan.id, plan.currency, f"{plan.target_cash_amount:,.2f}",
                    )
                self._cycle_reserve_plan = plan
                self._cycle_reserve_budget = budget
                self._cycle_free_buy_cash = budget.free_buy_cash
        except Exception:
            logger.exception("현금 확보(CashReserve) 상태 로드 실패 - 이번 사이클은 유보 계산 생략")

        domestic_only = await get_effective_domestic_only(self.conn)

        halted_count = 0
        domestic_symbol_count = 0

        # [실계좌 보호 & 비편입 보유종목 감시]
        # active_weights에 없더라도 실제 계좌에 보유 잔고(qty > 0)가 존재하는 종목(미편입 종목)을 순회에 포함한다.
        # target_weight=0.0으로 처리되어 손절/익절 감시 및 점진적 청산(excluded_liquidation) 파이프라인이 정상 작동한다.
        held_domestic_symbols = {
            s for s, h in holdings_by_symbol.items()
            if float(h.get("hldg_qty") or 0) > 0
        }
        held_overseas_symbols = {
            s for s, h in overseas_holdings_by_symbol.items()
            if float(h.get("cblc_qty13") or 0) > 0
        }
        all_symbols = list(active_weights.keys())
        for s in sorted(held_domestic_symbols | held_overseas_symbols):
            if s not in active_weights:
                all_symbols.append(s)

        monthly_isa = await isa_live.enabled(self.conn)
        if monthly_isa:
            # No excluded-liquidation, swing orders or tactical exits on monthly ETF holdings.
            await isa_live.run_month(self, cycle_id, balance, holdings_by_symbol, ws_ok)
            all_symbols = sorted(held_domestic_symbols.intersection(isa_live.LEGACY))

        # 국내 웹소켓 시장 스트림 구독 동기화 + 시장 레짐(RISK_OFF) 1회 평가
        if not monthly_isa and not self.is_meritz and _is_krx_open_now():
            domestic_subs = [
                s for s in all_symbols
                if (symbol_info.get(s) or {}).get("market", "domestic") != "overseas"
            ]
            if (
                self.ws_client is not None
                and hasattr(self.ws_client, "sync_market_subscriptions")
                and settings.ENABLE_WS_MARKET_STREAM
            ):
                try:
                    await self.ws_client.sync_market_subscriptions(domestic_subs)
                except Exception:
                    logger.debug("WS 실시간 시장 스트림 구독 동기화 실패", exc_info=True)

            if settings.MARKET_REGIME_ENABLED:
                try:
                    today_dt = datetime.now(tz=KST)
                    self._current_domestic_bench_df = await self._load_daily_df(
                        settings.MARKET_REGIME_DOMESTIC_BENCHMARK, today_dt
                    )
                    self._current_domestic_regime = await market_regime.fetch_domestic_market_regime(
                        self.client, self._current_domestic_bench_df, cache=self._regime_cache
                    )
                except Exception:
                    logger.debug("국내 시장 레짐 평가 실패 - 중립 폴백", exc_info=True)
                    self._current_domestic_regime = None

            try:
                rows = await self.conn.execute("SELECT symbol, name FROM stock_master")
                self._symbol_names_cache = {r["symbol"]: r["name"] for r in await rows.fetchall()}
            except Exception:
                pass

            self._cycle_domestic_dfs = {}
            self._cycle_cov_est = None
            self._cycle_held_weights = {
                s: (float(h.get("evlu_amt") or (float(h.get("hldg_qty") or 0) * float(h.get("prpr") or h.get("pchs_avg_pric") or 0))) / total_equity)
                for s, h in holdings_by_symbol.items()
                if total_equity > 0 and float(h.get("hldg_qty") or 0) > 0
            }
            if getattr(settings, "RISK_SIZING_MODE", "off").lower() in ("shadow", "active"):
                await self._build_cycle_covariance(domestic_subs, datetime.now(tz=KST))
            if getattr(settings, "META_LABELING_MODE", "off").lower() in ("shadow", "active"):
                await self._ensure_meta_model(domestic_subs, datetime.now(tz=KST))

            if getattr(settings, "CROSS_SECTIONAL_RANKING_ENABLED", False) and len(all_symbols) > 1:
                all_symbols = await self._order_domestic_symbols_cross_sectionally(
                    all_symbols, symbol_info, holdings_by_symbol, active_weights
                )

        for symbol in all_symbols:
            if self._stop_event.is_set() or await self.risk.is_kill_switch_active():
                break
            if monthly_isa:
                await self._process_symbol(
                    cycle_id, symbol, isa_live.LEGACY[symbol], holdings_by_symbol[symbol],
                    total_equity, ws_ok, profit_only=True,
                )
                continue
            info = symbol_info.get(symbol) or {}
            if symbol not in symbol_info:
                if symbol in held_overseas_symbols:
                    info = {
                        "market": "overseas",
                        "exchange": (overseas_holdings_by_symbol.get(symbol) or {}).get("ovrs_excg_cd") or "NASD",
                    }
                else:
                    info = {"market": "domestic", "exchange": None}

            market = info.get("market") or "domestic"
            exchange = info.get("exchange")
            target_weight = active_weights.get(symbol, 0.0)

            if domestic_only and market == "overseas":
                continue  # 국내 전용: 해외 종목은 매매·정리 모두 건너뛴다 (DB의 종목/이력은 그대로 둔다)

            if self.is_meritz and market != "overseas":
                continue  # 메리츠 계좌: 해외 전용이므로 국내 종목은 스킵

            if not self.is_meritz and market == "overseas":
                continue  # KIS 계좌: 해외 지원 종료(메리츠로 이관)로 스킵

            if not _is_market_open(market, exchange):
                continue  # 이 종목이 속한 시장이 지금 닫혀있음 - 매 사이클 로그가 쌓이지 않게 조용히 스킵

            # 정리 대기(사용자가 삭제한 종목): None=해당없음, False=매도 신호 대기, True=끝까지 청산.
            winddown_liquidating: Optional[bool] = None
            if info.get("winding_down_at"):
                winddown_liquidating = bool(info.get("winddown_sell_started_at")) or (
                    time.time() - info["winding_down_at"] >= settings.WINDDOWN_MAX_DAYS * 86400
                )

            if target_weight <= 0 or winddown_liquidating is not None:
                held = holdings_by_symbol.get(symbol) if market != "overseas" else overseas_holdings_by_symbol.get(symbol)
                if not held or float(held.get("hldg_qty") or held.get("cblc_qty13") or 0) <= 0:
                    if (winddown_liquidating is not None or (symbol in active_weights and active_weights[symbol] <= 0)) and (market != "overseas" or overseas_balance_ok):
                        # 3-Sleeve 시스템이 일시 0%로 대기시킨 인컴 ETF는 재편입을 위해 유니버스(enabled=1)를 유지한다.
                        if (
                            market == "overseas"
                            and self.is_meritz
                            and settings.US_THREE_SLEEVE_ENABLED
                            and winddown_liquidating is None
                            and await db.is_active_weight_from_proposer(self.conn, symbol, "system_3sleeve")
                        ):
                            logger.debug(f"'{symbol}' 3-Sleeve 일시 0% 대기 유지 (유니버스 보존)")
                            continue
                        # 잔고 조회가 성공했는데 보유가 없다 — 정리/청산 완료, 포트폴리오에서 완전히 제거한다.
                        auto_exit = market == "domestic" and winddown_liquidating is None
                        if await db.finish_symbol_removal(
                            self.conn, symbol, zero_since=balance_started_at if auto_exit else None,
                        ):
                            logger.info(f"'{symbol}' 정리/청산 완료 - 포트폴리오에서 제거")
                    continue  # 제외 종목이고 잔여 보유도 없음 — 청산 완료, 매매 루프에서 빠진다(발굴/후보 쪽에서만 관찰)

            if not active_weights:
                # 빈 목표표를 모든 보유 종목의 청산 지시로 해석하지 않는다.
                await self._log_no_op(cycle_id, symbol, 0.0, "목표 목록 없음 — 잔고·체결 대조만 수행", {})
                continue

            try:
                if market == "overseas":
                    await self._process_overseas_symbol(
                        cycle_id, symbol, exchange, target_weight,
                        overseas_holdings_by_symbol.get(symbol), total_equity, ws_ok,
                        winddown_liquidating=winddown_liquidating,
                    )
                else:
                    domestic_symbol_count += 1
                    halted = await self._process_symbol(
                        cycle_id, symbol, target_weight, holdings_by_symbol.get(symbol),
                        total_equity, ws_ok, winddown_liquidating=winddown_liquidating,
                    )
                    if halted:
                        halted_count += 1
            except Exception:
                logger.exception(f"'{symbol}' 처리 중 예외 — 이 종목만 건너뛰고 계속")

        if domestic_symbol_count > 0:
            # 해외 종목은 VI 개념이 없어 halted 판정에 안 들어가므로, 분모를 국내 종목 수로만 잡는다.
            await self.risk.check_market_wide_halt_breadth(halted_count, domestic_symbol_count)

        # 선언적 현금 확보(Cash Reserve) 전용 매도 패스:
        # 정상 시그널·손절·익절 순회 이후에도 부족액이 남아 있으면 우선순위대로 분할 매도한다.
        if (
            self._cycle_reserve_plan is not None
            and self._cycle_reserve_plan.status == "ACTIVE"
            and self._cycle_reserve_budget is not None
            and self._cycle_reserve_budget.shortfall > 0
            and ws_ok
            and not self._stop_event.is_set()
            and not await self.risk.is_kill_switch_active()
        ):
            try:
                await self._run_cash_reserve_pass(
                    cycle_id=cycle_id,
                    total_equity=total_equity,
                    holdings_by_symbol=overseas_holdings_by_symbol if self.is_meritz else holdings_by_symbol,
                    active_weights=active_weights,
                )
            except Exception:
                logger.exception("[CashReserve] 전용 매도 패스 실패 - 다음 사이클에 재시도")

        if self._orders_submitted_in_cycle > 0:
            logger.info(
                f"이번 사이클에서 {self._orders_submitted_in_cycle}건의 주문 발주됨 — 체결 대기 후 KIS 실잔고 재조회(더블 체크) 수행"
            )
            # 주문 등록 및 체결 처리를 위해 잠시 대기
            await asyncio.sleep(2.0)
            try:
                # 1. 미해결 주문 체결 대조 (REST 폴링)
                await reconciliation.reconcile_unresolved_intents(self.client, self.conn, min_age_sec=0)
            except Exception:
                logger.exception("주문 발주 후 체결 대조 중 예외 발생")
            try:
                # 2. 한투 잔고 API 재조회로 DB positions 최종 동기화 (Double Check)
                await reconciliation.reconcile_positions(self.client, self.conn)
                logger.info("주문 발주 후 KIS 실잔고 재조회(더블 체크) 및 positions 동기화 완료")
            except Exception:
                logger.exception("주문 발주 후 KIS 실잔고 재조회(더블 체크) 실패")

    async def _log_no_op(
        self, cycle_id: int, symbol: str, target_weight: float, reason: str,
        context: Optional[dict] = None,
    ) -> None:
        await db.log_decision(
            self.conn, cycle_id, symbol, None, target_weight, None, "N/A", "N/A", "NO_OP", None,
            reason, context=context,
        )

    async def _build_cycle_covariance(self, domestic_symbols: list[str], today_dt: datetime) -> None:
        """사이클 시작 시 로컬 daily_bars/backtest_bars로 60일 Ledoit-Wolf 축소 공분산을 1회 계산한다."""
        assert self.conn is not None
        if len(domestic_symbols) < 2:
            self._cycle_cov_est = None
            return
        try:
            import pandas as pd
            since_str = (today_dt - timedelta(days=110)).strftime("%Y-%m-%d")
            end_str = today_dt.strftime("%Y-%m-%d")
            rets: dict = {}
            for sym in domestic_symbols:
                rows = await db.get_daily_bars(self.conn, sym, "domestic", since_str)
                if not rows or len(rows) < 10:
                    rows = await db.get_backtest_bars(self.conn, sym, "domestic", since_str, end_str)
                if rows and len(rows) >= 6:
                    df_c = pd.DataFrame(rows)
                    ser = df_c.set_index("date")["close"].astype(float).pct_change().dropna()
                    if len(ser) >= 5:
                        rets[sym] = ser
            self._cycle_cov_est = (
                portfolio_risk.estimate_shrunk_covariance(rets, lookback=60) if len(rets) >= 2 else None
            )
        except Exception:
            logger.debug("[PortfolioRisk] 사이클 공분산 추정 실패 - 중립 폴백", exc_info=True)
            self._cycle_cov_est = None

    async def _ensure_meta_model(self, domestic_symbols: list[str], today_dt: datetime) -> None:
        """일 1회(또는 캐시 만료 시) 로컬 backtest_bars로 Purged Meta-Labeling 모델을 갱신한다."""
        assert self.conn is not None
        now = time.time()
        retrain_sec = max(3600, int(getattr(settings, "META_RETRAIN_INTERVAL_HOURS", 24)) * 3600)
        if self._meta_model is not None and (now - self._meta_model_checked_at) < retrain_sec:
            return

        try:
            cached_raw = await db.get_state(self.conn, "meta_model_artifact_v2")
            cached_ts_raw = await db.get_state(self.conn, "meta_model_trained_at")
            if cached_raw and cached_ts_raw:
                cached_ts = float(cached_ts_raw)
                cached_artifact = meta_labeling.MetaModelArtifact.from_dict(json.loads(cached_raw))
                # 표본 부족(sample_count=0) 무효 캐시는 1시간마다 재시도, 정상/유효 모델은 retrain_sec 유지
                eff_ttl = 3600 if (not cached_artifact.is_valid and cached_artifact.sample_count == 0) else retrain_sec
                if (now - cached_ts) < eff_ttl:
                    self._meta_model = cached_artifact
                    self._meta_model_checked_at = cached_ts if cached_artifact.sample_count > 0 else (now - retrain_sec + eff_ttl)
                    return
        except Exception:
            logger.debug("캐시된 Meta-Labeling 모델 복원 실패 - 재학습 시도", exc_info=True)
        self._meta_model_checked_at = now

        try:
            import pandas as pd
            # 장중 미완성 일봉은 학습·검증에 쓰지 않는다.
            end_str = (today_dt - timedelta(days=1)).strftime("%Y-%m-%d")
            start_str = (today_dt - timedelta(days=540)).strftime("%Y-%m-%d")
            data_by_symbol = {}
            for sym in domestic_symbols:
                rows = await db.get_backtest_bars(self.conn, sym, "domestic", start_str, end_str)
                if rows:
                    df_sym = pd.DataFrame(rows)
                    df_sym["date"] = pd.to_datetime(df_sym["date"])
                    data_by_symbol[sym] = df_sym
            benchmark = self._current_domestic_bench_df
            bench_rows = await db.get_backtest_bars(
                self.conn, settings.MARKET_REGIME_DOMESTIC_BENCHMARK, "domestic", start_str, end_str
            )
            if bench_rows and (benchmark is None or len(bench_rows) > len(benchmark)):
                benchmark = pd.DataFrame(bench_rows)
                benchmark["date"] = pd.to_datetime(benchmark["date"])
            X, y, intervals = await asyncio.to_thread(
                meta_labeling.build_triple_barrier_dataset, data_by_symbol,
                cutoff_date=end_str, include_ready=True,
                benchmark_df=benchmark,
                horizon_days=getattr(settings, "META_HORIZON_DAYS", 15),
                stop_loss_pct=settings.STOP_LOSS_PCT,
                flow_weight=settings.SIGNAL_WEIGHT_FLOW,
            )
            artifact = meta_labeling.fit_meta_model(X, y, cutoff_date=end_str, intervals=intervals)
            self._meta_model = artifact
            if not artifact.sample_count:
                self._meta_model_checked_at = now - retrain_sec + 3600
            await db.set_state(self.conn, "meta_model_artifact_v2", json.dumps(artifact.to_dict()))
            await db.set_state(self.conn, "meta_model_trained_at", str(now))
            logger.info(
                f"[MetaLabeling] 모델 갱신 완료 (valid={artifact.is_valid}, n={artifact.sample_count}, "
                f"auc={artifact.val_auc:.3f}, brier={artifact.val_brier:.3f})"
            )
        except Exception:
            logger.exception("[MetaLabeling] 모델 재학습 중 예외 - 기존 규칙 엔진으로 폴백")

    async def _order_domestic_symbols_cross_sectionally(
        self,
        all_symbols: list[str],
        symbol_info: dict,
        holdings_by_symbol: dict,
        active_weights: dict,
    ) -> list[str]:
        """Pass 1(보유·정리 종목 매도 현금 회수 우선) -> Pass 2(상대강도 순 매수 후보) 정렬."""
        assert self.conn is not None
        pass1_exits: list[str] = []
        pass2_buys: list[str] = []
        others: list[str] = []

        for s in all_symbols:
            info = symbol_info.get(s) or {}
            if (info.get("market") or "domestic") == "overseas":
                others.append(s)
                continue
            held = holdings_by_symbol.get(s)
            held_qty = float(held.get("hldg_qty") or 0) if held else 0.0
            if held_qty > 0 or info.get("winding_down_at") or active_weights.get(s, 0.0) <= 0:
                pass1_exits.append(s)
            else:
                pass2_buys.append(s)

        if len(pass2_buys) <= 1:
            return pass1_exits + pass2_buys + others

        try:
            import pandas as pd
            since_str = (datetime.now(tz=KST) - timedelta(days=45)).strftime("%Y-%m-%d")
            candidates = []
            for sym in pass2_buys:
                rows = await db.get_daily_bars(self.conn, sym, "domestic", since_str)
                rel_20d = 0.0
                if rows and len(rows) >= 21:
                    df_c = pd.DataFrame(rows)
                    rel_20d = meta_labeling.compute_relative_strength_20d(df_c, self._current_domestic_bench_df)
                candidates.append(
                    meta_labeling.BuyCandidate(
                        symbol=sym,
                        combined_strength=0.5,
                        flow_score=0.0,
                        rel_strength_20d=rel_20d,
                        meta_prob=None,
                        payload=sym,
                    )
                )
            ranked = [c.symbol for c, _ in meta_labeling.rank_buy_candidates(candidates)]
            return pass1_exits + ranked + others
        except Exception:
            logger.debug("횡단면 종목 우선순위 정렬 폴백", exc_info=True)
            return pass1_exits + pass2_buys + others

    async def _plan_domestic_execution(
        self,
        *,
        symbol: str,
        side: str,
        reason: str,
        arrival_price: float,
        signal_strength: float,
        ws_snapshot: Optional[dict],
        context: dict,
    ) -> Optional[execution.ExecutionPlan]:
        """실행 알파 모드가 off가 아닐 때만 호가/미시구조 기반 ExecutionPlan을 산출한다."""
        mode = getattr(settings, "EXECUTION_MODE", "off").lower()
        if mode not in ("shadow", "active"):
            return None

        quote = None
        if getattr(settings, "EXECUTION_USE_ORDERBOOK", True) and not execution.is_emergency_reason(reason):
            try:
                raw_ask = await kis_domestic.get_asking_price(self.client, symbol)
                quote = execution.parse_kis_asking_price(raw_ask)
            except Exception:
                logger.debug(f"'{symbol}' KIS 호가 조회 실패 - WS/현재가 폴백", exc_info=True)

        plan = execution.plan_domestic_order(
            symbol=symbol,
            side=side,  # type: ignore[arg-type]
            reason=reason,
            arrival_price=arrival_price,
            signal_strength=signal_strength,
            quote=quote,
            ws_snapshot=ws_snapshot,
            now_dt=datetime.now(tz=KST),
            now_ts=time.time(),
            opening_avoid_min=getattr(settings, "EXECUTION_OPENING_AVOID_MIN_KR", 10),
            max_chase_pct=getattr(settings, "EXECUTION_MAX_CHASE_PCT", 0.005),
        )
        context["execution_mode"] = mode
        context["execution_plan"] = plan.to_audit_dict()
        return plan

    def _plan_overseas_execution(
        self,
        *,
        side: str,
        reason: str,
        arrival_price: float,
        atr_pct: Optional[float] = None,
        context: dict,
        is_exit_order: bool = False,
    ) -> Optional[execution.ExecutionPlan]:
        """해외 주문 실행 알파 계획 산출(순수 계산 + 컨텍스트 감사 기록)."""
        mode = getattr(settings, "EXECUTION_MODE", "off").lower()
        if mode not in ("shadow", "active"):
            return None

        plan = execution.plan_overseas_order(
            side=side,  # type: ignore[arg-type]
            reason=reason,
            arrival_price=arrival_price,
            atr_pct=atr_pct,
            now_dt=datetime.now(tz=NY),
            opening_avoid_min=getattr(settings, "EXECUTION_OPENING_AVOID_MIN_US", 15),
            is_exit_order=is_exit_order,
        )
        context["execution_mode"] = mode
        context["execution_plan"] = plan.to_audit_dict()
        return plan

    async def _confirmed_exit_quantity(self, symbol: str, qty: float, *, overseas: bool) -> int:
        """Retry only the read. A confirmed zero must never trigger submission."""
        for _ in range(2):
            try:
                if overseas:
                    available = await meritz_overseas.sellable_qty(self.client, symbol)
                else:
                    result = await kis_domestic.get_sellable_qty(self.client, symbol)
                    available = int(result["ord_psbl_qty"])
                return max(0, min(int(qty), int(available)))
            except Exception:
                logger.warning("강제매도 가능수량 미확인 %s", symbol, exc_info=True)
        logger.error("매도 가능수량 재조회 실패로 주문 보류 %s", symbol)
        return 0

    async def _submit_exit_order(
        self, cycle_id: int, symbol: str, target_weight: float, current_weight: float,
        qty: float, price: float, avg_price: float, exit_reason: str, context: dict, *, partial_exit: bool = False,
    ) -> bool:
        """국내 청산. 익절은 비용을 보전할 수 있는 호가에서만 실행한다."""
        qty = float(int(qty))
        policy = await db.get_symbol_override_policy(self.conn, symbol)
        if policy and policy.get("disposal_owner") == "MANUAL":
            logger.info("%s 수동 처분 지정으로 자동 청산(%s) 보류", symbol, exit_reason)
            return False
        if settings.PROFIT_FAST_SCAN and exit_reason == profit_protection.TP:
            book = await kis_domestic.get_asking_price(self.client, symbol)
            bid = float(book.get("bidp1") or 0)
            fee = settings.BACKTEST_DEFAULT_FEE_PCT
            tax = 0.0 if is_krx_etf(symbol) else settings.BACKTEST_DEFAULT_TAX_PCT
            estimate = bid * (1 - fee - tax) - avg_price * (1 + fee)
            context["profit_bid"] = bid
            context["estimated_net_per_share"] = estimate
            if estimate <= 0:
                await self._log_no_op(cycle_id, symbol, target_weight,
                                      "익절 보류 - 매수호가 미확인 또는 추정 거래비용 미충족", context)
                return False
        if not settings.IS_MOCK:
            qty = await self._confirmed_exit_quantity(symbol, qty, overseas=False)
        if qty <= 0:
            return False
        try:
            intent_id = await db.create_order_intent(
                self.conn, cycle_id, symbol, "sell", qty, "market", None, exit_reason,
                arrival_price=price, sell_basis=avg_price, partial_exit=partial_exit,
            )
        except (aiosqlite.IntegrityError, db.StaleTargetError):
            logger.warning(f"'{symbol}' 중복 또는 미확정 주문 존재 — 손절/익절 주문 스킵")
            return False

        try:
            result = await guarded_send(
                self.conn, intent_id, kis_domestic.order_cash, self.client, symbol, "sell", int(qty), None,
            )
            kis_order_no = result.get("ODNO") or result.get("odno")
            await db.update_order_intent(self.conn, intent_id, status="SUBMITTED", kis_order_no=kis_order_no)
            if self.conn is not None:
                await db.record_execution_telemetry(
                    self.conn, intent_id, ack_price=float(price), ack_ts=time.time(), exchange_code="KRX"
                )
            self._orders_submitted_in_cycle += 1
        except KisApiError as e:
            await db.update_order_intent(self.conn, intent_id, status="REJECTED")
            await self.risk.record_order_rejection()
            await db.log_decision(
                self.conn, cycle_id, symbol, current_weight, target_weight, current_weight - target_weight,
                "N/A", "N/A", "SELL", qty, f"{exit_reason} 주문 거부: {e.msg1}", intent_id, context=context,
            )
            return False

        await db.log_decision(
            self.conn, cycle_id, symbol, current_weight, target_weight, current_weight - target_weight,
            "N/A", "N/A", "SELL", qty, exit_reason, intent_id, context=context,
        )
        return True

    async def _load_daily_df(self, symbol: str, today: datetime):
        start_date = (today - timedelta(days=CHART_LOOKBACK_DAYS)).strftime("%Y%m%d")
        chart_rows = await kis_domestic.get_daily_chart(self.client, symbol, start_date, today.strftime("%Y%m%d"))
        return indicators.chart_rows_to_dataframe(chart_rows)

    async def _process_symbol(
        self, cycle_id: int, symbol: str, target_weight: float, holding: Optional[dict],
        total_equity: float, ws_ok: bool, winddown_liquidating: Optional[bool] = None, *, profit_only: bool = False,
    ) -> bool:
        """반환값: 이 종목이 VI/거래정지 상태였는지 (시장전체 이상 감지용)."""
        assert self.conn is not None and self.risk is not None

        # 사후 재현/디버깅용 원시 스냅샷 — 계산해가는 값들을 그때그때 채워 어느 지점에서
        # 멈췄든 log_decision에 그대로 넘긴다 (지금 안 남기면 그 사이클의 판단 근거는 영구 소실됨).
        context: dict = {"target_weight": target_weight, "total_equity": total_equity}

        # 웹소켓 비정상은 "신규 재량주문"만 막는다. 보유 종목의 손절/트레일링 평가까지 멈추면 오히려
        # 손실이 커질 수 있으므로 보유분은 아래에서 강제청산 평가를 먼저 하고, 그 뒤에 게이트한다
        # (체결/상태는 사이클 시작의 REST 대조가 복구한다). 미보유 종목은 API 호출 없이 바로 차단.
        held_qty = float(holding.get("hldg_qty") or 0) if holding else 0.0
        if not ws_ok and held_qty <= 0:
            await self._log_no_op(cycle_id, symbol, target_weight, "체결통보 웹소켓 비정상 - 신규주문 차단", context)
            return False

        vi_rows = await kis_domestic.get_vi_status(self.client, symbol)
        if vi_rows:
            context["vi_rows"] = vi_rows
            await self._log_no_op(cycle_id, symbol, target_weight, "VI 발동 중 - 매매 보류", context)
            return True

        price_info = await kis_domestic.get_price(self.client, symbol)
        price = float(price_info.get("stck_prpr") or 0)
        context["price"] = price
        if price <= 0:
            await self._log_no_op(cycle_id, symbol, target_weight, "현재가 조회 실패", context)
            return False

        qty = float(holding.get("hldg_qty") or 0) if holding else 0.0
        position_value = qty * price
        current_weight = (position_value / total_equity) if total_equity > 0 else 0.0
        context.update({"qty_before": qty, "position_value": position_value, "current_weight": current_weight})
        avg_price = float(holding.get("pchs_avg_pric") or 0) if holding else 0.0

        # --- 손절/트레일링익절: 쿨다운/일일손실한도보다 먼저, 그리고 그것들과 무관하게 평가한다.
        # 이 두 게이트는 "새로운 재량매매"를 막기 위한 것이지 손실을 줄이는 강제청산을 막기
        # 위한 게 아니다 — 킬스위치와 같은 급의 예외로 취급한다.
        today = datetime.now(tz=KST)
        df = None
        tech_signal = None
        is_accumulation = (settings.PROFILE_NAME == "isa" or getattr(settings, "ACCUMULATION_MODE", False))
        if qty > 0:
            observed_high = price
            if settings.PROFIT_FAST_SCAN:
                position = await db.get_position(self.conn, symbol)
                if position and position["qty"] > 0:
                    try:
                        observed_high = await profit_protection.domestic_high(
                            self.conn, self.client, symbol, position, price_info, today,
                        )
                    except Exception:
                        logger.warning("%s 장중 고가 확인 실패, 현재가 사용", symbol, exc_info=True)
            await db.update_position_peak(self.conn, symbol, observed_high)
            position_row = await db.get_position(self.conn, symbol)
            peak_price = position_row["peak_price_since_entry"] if position_row else None
            partial_tp_taken = bool(position_row.get("partial_tp_taken")) if position_row else False
            atr_pct = None
            is_uptrend = False
            is_downtrend = False
            try:  # 일봉은 아래 시그널 계산에서도 쓰므로 재사용한다. 실패해도 손절/익절 평가는 폴백값으로 계속.
                df = await self._load_daily_df(symbol, today)
                atr_pct = indicators.compute_atr_pct(df, settings.ATR_LENGTH)
                tech_signal = indicators.compute_technical_signal(df)
                is_uptrend = bool(tech_signal.get("is_uptrend", False))
                is_downtrend = bool(tech_signal.get("is_downtrend", False))
            except Exception:
                logger.exception(f"'{symbol}' 일봉 조회 실패 - ATR 없이 고정값으로 청산 평가")
            from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

            prof_type = "isa_accumulation" if is_accumulation else "kr_swing"
            wr_policy_exit = await load_active_war_room_policy(profile_type=prof_type)
            eff_uptrend_sell_ratio = (
                wr_policy_exit.uptrend_sell_ratio_kr
                if (wr_policy_exit.is_active_mode3 and not wr_policy_exit.is_stale)
                else 0.5
            )
            exit_decision = exit_guard.evaluate_exit(
                avg_price, peak_price, price, atr_pct,
                is_uptrend=is_uptrend, accumulation_mode=is_accumulation,
                is_downtrend=is_downtrend,
                partial_tp_taken=partial_tp_taken,
                has_target_weight=(target_weight > 0),
                uptrend_sell_ratio=eff_uptrend_sell_ratio,
            )
            if (
                exit_decision is not None
                and exit_decision.reason == "TRAILING_TAKE_PROFIT"
                and wr_policy_exit.is_shadow
                and not wr_policy_exit.is_stale
                and abs(wr_policy_exit.uptrend_sell_ratio_kr - exit_decision.sell_ratio) >= 0.05
            ):
                is_boost = wr_policy_exit.uptrend_sell_ratio_kr > exit_decision.sell_ratio
                await log_war_room_shadow_event(
                    profile=settings.PROFILE_NAME,
                    integration_mode="shadow",
                    stage="MODE3_EXIT",
                    rule_name="STRESS_EXIT_RATIO_BOOST" if is_boost else "BULL_EXIT_RATIO_HOLD",
                    symbol=symbol,
                    market="KR",
                    baseline_action=f"분할익절 {exit_decision.sell_ratio:.0%}",
                    war_room_action=f"분할익절 {wr_policy_exit.uptrend_sell_ratio_kr:.0%}",
                    ref_price=price,
                    defcon_level=wr_policy_exit.defcon_level,
                    regime=wr_policy_exit.current_regime,
                    reason=(
                        f"여론/국면({wr_policy_exit.hype_divergence_label}, DEFCON {wr_policy_exit.defcon_level}) 익절 비율 상향"
                        if is_boost
                        else f"평시 강세 국면(DEFCON {wr_policy_exit.defcon_level}) 랠리 완주용 분할익절 완화"
                    ),
                )
            exit_decision = await profit_protection.apply(
                self.conn, symbol, position_row, exit_decision, avg_price, peak_price, price,
                atr_pct, is_uptrend if tech_signal else None,
                eff_uptrend_sell_ratio if is_uptrend or target_weight > 0 else 1.)
            if profit_only:
                context["profit_only"] = True
                if not exit_decision or exit_decision.reason not in profit_protection.PROFITS:
                    return False
            context["exit_check"] = {
                "avg_price": avg_price, "peak_price": peak_price, "atr_pct": atr_pct,
                "is_uptrend": is_uptrend, "is_downtrend": is_downtrend,
                "partial_tp_taken": partial_tp_taken,
                "fired": exit_decision.reason if exit_decision else None,
                "sell_ratio": exit_decision.sell_ratio if exit_decision else None,
            }
            if exit_decision is not None:
                sell_qty = qty if exit_decision.sell_ratio >= 1.0 else max(1.0, float(int(qty * exit_decision.sell_ratio)))
                await self._submit_exit_order(
                    cycle_id, symbol, target_weight, current_weight, sell_qty, price, avg_price,
                    exit_decision.reason, context, partial_exit=sell_qty < qty,
                )
                return False

        if not ws_ok:
            await self._log_no_op(cycle_id, symbol, target_weight, "체결통보 웹소켓 비정상 - 신규주문 차단", context)
            return False

        if await self.risk.is_cooldown_active(symbol):
            await self._log_no_op(cycle_id, symbol, target_weight, "쿨다운 중", context)
            return False
        if await self.risk.is_daily_loss_limit_hit(total_equity):
            await self._log_no_op(cycle_id, symbol, target_weight, "일일 손실 한도 도달", context)
            return False

        if df is None:
            df = await self._load_daily_df(symbol, today)
        if tech_signal is None:
            tech_signal = indicators.compute_technical_signal(df)
        context["tech_signal"] = tech_signal

        intraday_signal = await intraday.get_intraday_signal_domestic(
            self.client, self.conn, symbol, self._intraday_backfill_budget
        )
        context["intraday_signal"] = intraday_signal

        sentiment_signal = None
        if self.llm_provider is not None:
            try:
                sentiment_signal = await news_sentiment.get_symbol_sentiment(
                    self.conn, self.llm_provider, symbol
                )
            except Exception:
                # 뉴스/LLM 파이프라인 장애가 매매 로직 전체를 막으면 안 된다 - 기술적 지표만으로 계속.
                logger.exception(f"'{symbol}' 뉴스 감성분석 파이프라인 오류 - 기술적 지표만 사용")
        context["sentiment_signal"] = sentiment_signal

        valuation_signal = None
        if settings.ENABLE_FUNDAMENTAL_VALUATION:
            try:
                valuation_signal = await fundamental_valuation.get_valuation_signal(self.conn, self.client, symbol)
            except Exception:
                logger.exception(f"'{symbol}' 밸류에이션 시그널 조회 오류 - 밸류에이션 없이 계속")

        sym_name = self._symbol_names_cache.get(symbol, "")
        is_defensive = market_regime.is_defensive_asset(symbol, sym_name)
        ws_snap = self._stream_aggregator.get_snapshot(symbol)
        flow_signal = await flow_signals.get_domestic_flow_signal(
            self.client,
            symbol,
            df,
            benchmark_df=self._current_domestic_bench_df,
            ws_snapshot=ws_snap,
            is_defensive=is_defensive,
        )
        context["flow_signal"] = flow_signal
        regime_label = (
            self._current_domestic_regime.regime
            if self._current_domestic_regime is not None
            else None
        )
        context["market_regime"] = (
            self._current_domestic_regime.to_dict()
            if self._current_domestic_regime is not None
            else None
        )
        context["news_veto"] = signal_engine.is_bad_news_veto(sentiment_signal)

        is_accumulation = (settings.PROFILE_NAME == "isa" or getattr(settings, "ACCUMULATION_MODE", False))

        # [모드 3] 미래전략실 실시간 밸브 (선동 역발상 · 쇼크 Veto · 폭풍 전야 스탠드다운 · 섀도 감사)
        from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

        prof_type = "isa_accumulation" if is_accumulation else "kr_swing"
        wr_policy = await load_active_war_room_policy(profile_type=prof_type)
        live_overlay = wr_policy.live_signal_overlay(
            symbol, sym_name, is_defensive=is_defensive, is_accumulation=is_accumulation
        )
        shadow_overlay = wr_policy.shadow_signal_overlay(
            symbol, sym_name, is_defensive=is_defensive, is_accumulation=is_accumulation
        )
        context["war_room_policy"] = {
            "mode": wr_policy.integration_mode,
            "stale": wr_policy.is_stale,
            "defcon": wr_policy.defcon_level,
            "regime": wr_policy.current_regime,
            "hype_div": wr_policy.hype_divergence_label,
            "buy_veto": shadow_overlay.buy_vetoed,
            "veto_rule": shadow_overlay.veto_rule,
            "live_enabled_features": [k for k, v in wr_policy.modes.items() if v == "live"],
            "live_active_features": list(live_overlay.active_features),
            "live_buy_veto": live_overlay.buy_vetoed,
            "live_veto_rule": live_overlay.veto_rule,
            "live_swing_threshold": live_overlay.swing_buy_threshold,
            "live_buy_size_mult": live_overlay.buy_size_mult,
        }

        exclusion_reason = "candidate_dropout"
        if target_weight <= 0 and qty > 0:
            try:
                rem_info = await kr_sell_shadow.resolve_removal_info(self.conn, symbol)
                if rem_info.get("exit_type") in ("RISK", "THESIS_BREAK"):
                    exclusion_reason = "risk_limit"
                context["exclusion_reason"] = exclusion_reason
                if rem_info:
                    context["removal_exit_type"] = rem_info.get("exit_type", "UNKNOWN")
            except Exception:
                logger.debug("'%s' 제외 사유(exit_type) 조회 실패 - 기본값 사용", symbol, exc_info=True)

        common_decide_kwargs = dict(
            symbol=symbol,
            current_weight=current_weight,
            target_weight=target_weight,
            band=settings.REBALANCE_BAND_PCT,
            tech_signal=tech_signal,
            intraday_signal=intraday_signal,
            sentiment_signal=sentiment_signal,
            valuation_signal=valuation_signal,
            flow_signal=flow_signal,
            market_regime=regime_label,
            is_defensive=is_defensive,
            price=price,
            current_position_qty=qty,
            current_position_value=position_value,
            total_equity=total_equity,
            risk=self.risk,
            winding_down=winddown_liquidating is not None,
            winddown_liquidating=bool(winddown_liquidating),
            accumulation_mode=is_accumulation,
            avg_price=avg_price,
            exclusion_reason=exclusion_reason,
        )

        combined_preview = signal_engine.combine_signals(
            tech_signal, intraday_signal, sentiment_signal, valuation_signal, flow=flow_signal
        )
        if settings.KR_SELL_SHADOW_ENABLED:
            context["kr_combined"] = combined_preview

        if (
            self._cycle_reserve_plan is not None
            and self._cycle_reserve_plan.status == "ACTIVE"
            and qty >= 1
            and price > 0
        ):
            pol_row = await db.get_symbol_override_policy(self.conn, symbol)
            self._cycle_reserve_candidates.append(
                cash_reserve.HoldingCandidate(
                    symbol=symbol,
                    name=sym_name,
                    qty=qty,
                    price=price,
                    avg_price=avg_price,
                    current_weight=current_weight,
                    target_weight=target_weight,
                    combined_dir=str(combined_preview.get("direction") or "HOLD"),
                    combined_strength=float(combined_preview.get("strength") or 0.0),
                    is_defensive=is_defensive,
                    is_etf=is_krx_etf(symbol),
                    is_cash_parking=False,
                    disposal_owner=str((pol_row or {}).get("disposal_owner") or "AGENT"),
                )
            )

        # [Phase 2] Meta-Labeling 2차 확률 게이트 & 연속 사이징 (shadow / active)
        meta_mode = getattr(settings, "META_LABELING_MODE", "off").lower()
        if meta_mode in ("shadow", "active") and df is not None and not df.empty:
            self._cycle_domestic_dfs[symbol] = df
            meta_feat = meta_labeling.extract_signal_features(
                df,
                combined_strength=float(combined_preview.get("strength", 0.0)),
                flow_score=float(flow_signal.get("score", 0.0)) if isinstance(flow_signal, dict) else 0.0,
                benchmark_df=self._current_domestic_bench_df,
                regime_label=regime_label,
            )
            meta_dec = meta_labeling.evaluate_meta_decision(
                self._meta_model,
                meta_feat,
                min_prob=getattr(settings, "META_MIN_PROB", 0.42),
                is_accumulation=is_accumulation,
            )
            context["meta_labeling"] = {
                "mode": meta_mode,
                **meta_dec.to_audit_dict(),
                "features": meta_feat.to_dict(),
            }
            if meta_mode == "active":
                common_decide_kwargs["meta_buy_veto"] = not meta_dec.allow_buy
                common_decide_kwargs["meta_size_mult"] = meta_dec.size_mult
                common_decide_kwargs["meta_apply_to_onboarding"] = getattr(
                    settings, "META_APPLY_TO_ONBOARDING", False
                )

        # [Phase 3] 변동성 타겟팅 & 상관 클러스터 스로틀링 (shadow / active)
        risk_mode = getattr(settings, "RISK_SIZING_MODE", "off").lower()
        if risk_mode in ("shadow", "active") and df is not None and not df.empty:
            sym_vol = portfolio_risk.compute_ewma_volatility(df["close"])
            vol_mult = portfolio_risk.compute_vol_target_multiplier(
                sym_vol, target_vol=getattr(settings, "RISK_TARGET_STOCK_VOL", 0.28)
            )
            corr_res = portfolio_risk.compute_correlation_throttle(
                symbol,
                self._cycle_held_weights,
                self._cycle_cov_est,
                cluster_corr_th=getattr(settings, "RISK_CORR_CLUSTER_THRESHOLD", 0.70),
                max_cluster_weight=getattr(settings, "RISK_MAX_CORR_CLUSTER_PCT", 0.45),
                is_defensive=is_defensive,
            )
            combined_risk_mult = max(0.25, min(1.50, vol_mult * corr_res.multiplier))
            context["portfolio_risk"] = {
                "mode": risk_mode,
                "ewma_vol_pct": round(sym_vol * 100.0, 2),
                "vol_mult": round(vol_mult, 4),
                "corr_throttle": corr_res.to_audit_dict(),
                "combined_risk_mult": round(combined_risk_mult, 4),
            }
            if risk_mode == "active":
                common_decide_kwargs["risk_size_mult"] = combined_risk_mult

        action = await signal_engine.decide(
            **common_decide_kwargs,
            swing_signal_threshold=live_overlay.swing_buy_threshold,
            buy_size_mult=live_overlay.buy_size_mult,
            onboarding_budget_mult=live_overlay.onboarding_budget_mult,
            onboarding_days_override=live_overlay.onboarding_days_override(settings.ONBOARDING_DAYS),
            war_room_buy_veto=live_overlay.buy_vetoed,
        )
        await _record_signal_pair(
            context, action, common_decide_kwargs, bool(live_overlay.active_features)
        )
        # Shadow 모드: 미승격 Shadow 규칙이 실전(live_overlay) 결정을 바꿀 때만 증분 감사 원장에 기록
        if (
            wr_policy.is_shadow
            and not wr_policy.is_stale
            and not shadow_overlay.same_decision_params(live_overlay)
        ):
            shadow_action = await signal_engine.decide(
                **common_decide_kwargs,
                swing_signal_threshold=shadow_overlay.swing_buy_threshold,
                buy_size_mult=shadow_overlay.buy_size_mult,
                onboarding_budget_mult=shadow_overlay.onboarding_budget_mult,
                onboarding_days_override=shadow_overlay.onboarding_days_override(settings.ONBOARDING_DAYS),
                war_room_buy_veto=shadow_overlay.buy_vetoed,
            )
            diff_pair = _format_shadow_action_diff(action, shadow_action)
            if diff_pair is not None:
                base_desc, sh_desc = diff_pair
                shadow_added_veto = shadow_overlay.buy_vetoed and not live_overlay.buy_vetoed
                rule_tag = (
                    shadow_overlay.veto_rule
                    if (action and action.side == "buy" and shadow_action is None and shadow_added_veto)
                    else "FALSE_PANIC_ACCEL"
                    if (
                        wr_policy.hype_divergence_label == "FALSE_PANIC"
                        and shadow_action
                        and action
                        and shadow_action.qty > action.qty
                    )
                    else "HYPE_THRESHOLD_OR_SIZE"
                )
                reason_txt = (
                    (shadow_overlay.veto_reason if shadow_added_veto else "")
                    or f"DEFCON {wr_policy.defcon_level} / {wr_policy.hype_divergence_label} "
                    f"(문턱 {shadow_overlay.swing_buy_threshold:.2f}, 배수 {shadow_overlay.buy_size_mult:.2f})"
                )
                await log_war_room_shadow_event(
                    profile=settings.PROFILE_NAME,
                    integration_mode="shadow",
                    stage="MODE3_SIGNAL",
                    rule_name=rule_tag,
                    symbol=symbol,
                    market="KR",
                    baseline_action=base_desc,
                    war_room_action=sh_desc,
                    ref_price=price,
                    defcon_level=wr_policy.defcon_level,
                    regime=wr_policy.current_regime,
                    reason=reason_txt,
                )

        if action is None:
            wr_veto_note = f", war_room_veto={live_overlay.veto_rule}" if live_overlay.buy_vetoed else ""
            await self._log_no_op(
                cycle_id, symbol, target_weight,
                ("정리 대기 - 매도 신호 대기 중 " if winddown_liquidating is not None else "조건 미충족 ")
                + f"(tech={tech_signal}, intraday={intraday_signal}, flow={flow_signal}, "
                f"regime={regime_label}, news_veto={context['news_veto']}{wr_veto_note})",
                context,
            )
            return False

        context["action_before_recheck"] = {"side": action.side, "qty": action.qty, "reason": action.reason}

        # 주문 직전 항상 실시간으로 재확인 — 캐시/이전 조회 신뢰 금지.
        if action.side == "buy":
            ord_dvsn = "00" if action.order_type == "limit" else "01"
            psbl = await kis_domestic.get_buyable_cash(self.client, symbol, int(price), order_dvsn=ord_dvsn)
            context["buyable_check"] = psbl
            raw_buy_qty = psbl.get("nrcvb_buy_qty")
            if raw_buy_qty in (None, ""):
                raw_buy_qty = psbl.get("max_buy_qty")
            action.qty = min(action.qty, float(raw_buy_qty or 0))
            if self._cycle_free_buy_cash is not None and price > 0:
                reserve_cap = float(int(max(0.0, self._cycle_free_buy_cash) // price))
                action.qty = min(action.qty, reserve_cap)
                context["cash_reserve_buy_cap"] = {
                    "free_buy_cash": round(self._cycle_free_buy_cash, 2),
                    "qty_cap": reserve_cap,
                }
        else:
            # 매도가능수량조회(inquire-psbl-sell)는 모의투자에서 "EGW02006 모의투자 TR이
            # 아닙니다"로 거부되는 것을 실제로 확인했다 — 모의투자에서는 이번 사이클 시작에
            # 조회한 보유수량을 안전한(과대추정 없는) 상한으로 대신 사용한다.
            if settings.IS_MOCK:
                # inquire-balance 응답의 ord_psbl_qty(주문가능수량)가 있으면 우선 사용하여 미체결 주문으로 인한 초과 매도 방지
                ord_psbl = float(holding.get("ord_psbl_qty") or qty) if holding else qty
                action.qty = min(action.qty, ord_psbl)
                context["sellable_check"] = {"mock_fallback_to_ord_psbl_qty": ord_psbl}
            else:
                psbl = await kis_domestic.get_sellable_qty(self.client, symbol)
                context["sellable_check"] = psbl
                action.qty = min(action.qty, float(psbl.get("ord_psbl_qty") or 0))
        action.qty = float(int(action.qty))
        context["qty_after_recheck"] = action.qty

        if action.qty <= 0:
            await self._log_no_op(cycle_id, symbol, target_weight, "주문가능수량 0", context)
            return False

        # P1-3: 종목별 수동 개입·처분 담당자·수동 매도 후 재진입 보류 정책 검사
        if action.side == "buy":
            buy_block = await db.check_buy_blocked_by_override_policy(self.conn, symbol, market="domestic")
            if not buy_block:
                buy_block = await profit_protection.buy_block(self.conn, symbol, False, time.time())
            if buy_block:
                await self._log_no_op(cycle_id, symbol, target_weight, buy_block, context)
                return False
        else:
            policy = await db.get_symbol_override_policy(self.conn, symbol)
            if policy and policy.get("disposal_owner") == "MANUAL" and action.reason != "risk_excluded_liquidation":
                await self._log_no_op(
                    cycle_id, symbol, target_weight,
                    f"override_policy:disposal_owner=MANUAL ({policy.get('reason') or ''})", context,
                )
                return False

        exec_mode = getattr(settings, "EXECUTION_MODE", "off").lower()
        sig_strength = float(tech_signal.get("strength") or 0.5) if isinstance(tech_signal, dict) else 0.5
        exec_plan = await self._plan_domestic_execution(
            symbol=symbol,
            side=action.side,
            reason=action.reason,
            arrival_price=price,
            signal_strength=sig_strength,
            ws_snapshot=ws_snap,
            context=context,
        )
        if exec_plan is not None and exec_mode == "active" and exec_plan.should_defer:
            await self._log_no_op(cycle_id, symbol, target_weight, exec_plan.defer_reason, context)
            return False

        effective_order_type = action.order_type
        effective_price = action.price
        exec_style = exec_plan.urgency if exec_plan is not None else None
        if exec_plan is not None and exec_mode == "active":
            effective_order_type = exec_plan.order_type
            if exec_plan.order_type == "limit" and exec_plan.limit_price is not None and exec_plan.limit_price > 0:
                effective_price = exec_plan.limit_price
            elif exec_plan.order_type == "market":
                effective_price = None

        # KRX 호가 단위(Tick size) 보정을 intent 생성 이전에 수행해 DB price와 브로커 ord_unpr을 일치시킨다.
        clean_price = None
        if effective_price is not None and effective_price > 0:
            clean_price = adjust_to_tick_size(
                effective_price, market="domestic", is_etf=is_krx_etf(symbol), side=action.side
            )

        if action.side == "buy" and qty > 0 and settings.PROFIT_TREND_LOCK:
            requested = action.qty
            for fill_price in {price, clean_price or price}:
                action.qty = profit_protection.domestic_add_limit(
                    qty, action.qty, avg_price, peak_price, price, fill_price, atr_pct,
                    is_uptrend if tech_signal else None,
                )
            if action.qty < requested:
                context["profit_add_limit"] = {"requested": requested, "allowed": action.qty,
                                               "limit_price": clean_price}
                if not action.qty:
                    await self._log_no_op(cycle_id, symbol, target_weight,
                                          "추가 매수 시 즉시 익절 조건 충족", context)
                    return False

        try:
            intent_id = await db.create_order_intent(
                self.conn, cycle_id, symbol, action.side, action.qty, effective_order_type,
                clean_price if clean_price is not None else effective_price, action.reason,
                arrival_price=price, execution_style=exec_style, expected_target=target_weight, sell_basis=avg_price,
            )
        except db.StaleTargetError as exc:
            await self._log_no_op(cycle_id, symbol, target_weight, str(exc), context)
            return False
        except aiosqlite.IntegrityError:
            # (symbol, cycle_id) UNIQUE 위반 — 이번 사이클에 이미 이 종목 intent 존재. 이중주문 방지.
            logger.warning(f"'{symbol}' 이번 사이클에 이미 intent 존재 — 주문 스킵")
            return False

        try:
            result = await guarded_send(
                self.conn, intent_id, kis_domestic.order_cash,
                self.client, symbol, action.side, int(action.qty), clean_price,
            )
            kis_order_no = result.get("ODNO") or result.get("odno")
            await db.update_order_intent(self.conn, intent_id, status="SUBMITTED", kis_order_no=kis_order_no)
            await db.record_execution_telemetry(
                self.conn, intent_id,
                ack_price=float(clean_price if clean_price is not None else (effective_price or price)),
                ack_ts=time.time(), exchange_code="KRX",
            )
            self._orders_submitted_in_cycle += 1
            if action.side == "buy" and self._cycle_free_buy_cash is not None:
                est_used = float(action.qty) * float(clean_price if clean_price is not None else price)
                self._cycle_free_buy_cash = max(0.0, self._cycle_free_buy_cash - est_used)
            if winddown_liquidating is not None:
                await db.mark_winddown_sell_started(self.conn, symbol)
        except KisApiError as e:
            await db.update_order_intent(self.conn, intent_id, status="REJECTED")
            await self.risk.record_order_rejection()
            await db.log_decision(
                self.conn, cycle_id, symbol, current_weight, target_weight,
                current_weight - target_weight, tech_signal["direction"], str(sentiment_signal),
                action.side.upper(), action.qty, f"주문 거부: {e.msg1}", intent_id,
                context=context,
            )
            return False

        # 접수 완료 후에만 비교한다. 섀도 계산 오류는 실제 주문·감사 로그에 영향을 주지 않는다.
        if settings.KR_SELL_SHADOW_ENABLED:
            try:
                alternative = await kr_sell_shadow.evaluate(
                    self.conn, symbol, cycle_id, action, context, combined_preview, datetime.now(KST)
                )
                if alternative:
                    context["kr_sell_shadow"] = alternative
            except Exception:
                logger.warning("%s 매도 섀도 비교 실패", symbol, exc_info=True)

        await db.log_decision(
            self.conn, cycle_id, symbol, current_weight, target_weight,
            current_weight - target_weight, tech_signal["direction"], str(sentiment_signal),
            action.side.upper(), action.qty, action.reason, intent_id,
            context=context,
        )
        return False

    async def _submit_exit_order_overseas(
        self, cycle_id: int, symbol: str, exchange: str, target_weight: float, current_weight: float,
        qty: float, price_foreign: float, price_krw: float, avg_price_krw: float,
        exit_reason: str, context: dict, atr_pct: Optional[float] = None,
        eval_avg_price: Optional[float] = None,
    ) -> bool:
        """해외 손절/트레일링익절 강제매도. 해외는 시장가를 지원하지 않으므로(FX 리스크로
        의도적 배제) 지정가 할인을 적용한다(active 모드: ATR 적응형, off/shadow: 기존 -2%)."""
        qty = float(int(qty))
        if not settings.SHADOW_MODE:
            qty = await self._confirmed_exit_quantity(symbol, qty, overseas=True)
            if qty <= 0:
                logger.warning("해외 매도 가능수량 없음 %s", symbol)
                return False
        discounted_price = round(price_foreign * 0.98, 2)
        exec_mode = getattr(settings, "EXECUTION_MODE", "off").lower()
        exec_plan = self._plan_overseas_execution(
            side="sell",
            reason=exit_reason,
            arrival_price=price_foreign,
            atr_pct=atr_pct,
            context=context,
            is_exit_order=True,
        )
        if exec_plan is not None and exec_mode == "active" and exec_plan.limit_price and exec_plan.limit_price > 0:
            discounted_price = float(exec_plan.limit_price)
        if self.is_meritz and settings.PROFIT_FAST_SCAN and exit_reason in profit_protection.PROFITS:
            income = context.get("exit_check", {}).get("income_tr") or {}
            discounted_price = profit_protection.us_profit_limit(
                price_foreign, discounted_price, eval_avg_price or 0.,
                income.get("tr_factor", 1.), settings.BACKTEST_DEFAULT_FEE_PCT,
            )
            if discounted_price is None:
                await self._log_no_op(cycle_id, symbol, target_weight,
                                      "미국장 익절 보류 - 추정 비용 차감 후 수익 미확인", context)
                return False
            context["profit_limit_usd"] = discounted_price
        try:
            intent_id = await db.create_order_intent(
                self.conn, cycle_id, symbol, "sell", qty, "limit", discounted_price, exit_reason,
                market="overseas",
                arrival_price=price_foreign,
                expected_target=target_weight if allocation.enabled() else None,
                execution_style=exec_plan.urgency if exec_plan is not None else None,
                sell_basis=eval_avg_price or 0, partial_exit=qty < context.get("qty_before", 0),
            )
        except (aiosqlite.IntegrityError, db.StaleTargetError):
            logger.warning(f"'{symbol}' 중복 또는 미확정 주문 존재 — 손절/익절 주문 스킵")
            return False

        try:
            shadow = getattr(settings, "SHADOW_MODE", False)
            result = await guarded_send(
                self.conn, intent_id, meritz_overseas.order,
                self.client, exchange, symbol, "sell", int(qty), discounted_price, shadow=shadow,
            )
            order_no = result.get("ODNO") or result.get("odno")
            status = "FILLED" if shadow else "SUBMITTED"
            await db.update_order_intent(self.conn, intent_id, status=status, kis_order_no=order_no)
            await db.record_execution_telemetry(
                self.conn, intent_id,
                ack_price=float(discounted_price), ack_ts=time.time(), exchange_code=exchange,
            )
            self._orders_submitted_in_cycle += 1
            if shadow:
                await db.record_rest_fill(self.conn, intent_id, float(qty), discounted_price)
        except (KisApiError, MeritzApiError) as e:
            await db.update_order_intent(self.conn, intent_id, status="REJECTED")
            rsp_cd = str(getattr(e, "rsp_cd", "") or "")
            if rsp_cd not in ("MAX_NOTIONAL_EXCEEDED", "NO_USD_CASH_AUTO_FX_PREVENTED", "USD_CASH_VERIFY_FAILED"):
                await self.risk.record_order_rejection()
            err_msg = getattr(e, "msg1", None) or getattr(e, "rsp_msg", None) or str(e)
            await db.log_decision(
                self.conn, cycle_id, symbol, current_weight, target_weight, current_weight - target_weight,
                "N/A", "N/A", "SELL", qty, f"{exit_reason} 주문 거부: {err_msg}", intent_id, context=context,
            )
            return False

        await db.log_decision(
            self.conn, cycle_id, symbol, current_weight, target_weight, current_weight - target_weight,
            "N/A", "N/A", "SELL", qty, exit_reason, intent_id, context=context,
        )
        return True

    async def _fetch_overseas_daily_df(
        self, exchange: str, symbol: str, *, include_tr: bool = False
    ):
        """해외 일봉 조회 + 3-Sleeve 활성 시 배당보정(adj_close/dividends) 캐시 병합."""
        chart_rows = await meritz_overseas.get_daily_chart(self.client, exchange, symbol)
        df = indicators.chart_rows_to_dataframe_overseas(chart_rows)
        if not include_tr or not self.is_meritz or df is None or df.empty or "adj_close" in df.columns:
            return df

        clean_sym = symbol.strip().upper()
        now_ts = time.time()
        yf_df = None
        cached = self._overseas_tr_cache.get(clean_sym)
        if cached is not None and (now_ts - cached[0]) < 1800:
            yf_df = cached[1]
        else:
            try:
                from core.us_market.client import get_us_daily_bars
                fetched = await get_us_daily_bars(clean_sym, period="6mo")
                if fetched is not None and not fetched.empty:
                    yf_df = fetched
                    self._overseas_tr_cache[clean_sym] = (now_ts, fetched)
            except Exception as e:
                logger.debug(f"'{clean_sym}' Total-Return 배당보정 일봉 조회 스킵(브로커 일봉 유지): {e}")

        if yf_df is not None and not yf_df.empty:
            from core.us_market.strategy import merge_total_return_columns
            return merge_total_return_columns(df, yf_df)
        return df

    async def _resolve_overseas_price_and_exchange(
        self, symbol: str, exchange: str, holding: Optional[dict]
    ) -> tuple[str, dict, float]:
        """해외주식 현재가 조회 및 거래소 불일치(예: 상장이전/ETF 거래소 오기) 자동 보정."""
        clean_sym = symbol.strip().upper()
        held_excg = str((holding or {}).get("ovrs_excg_cd") or "").strip().upper()
        initial_exch = held_excg if held_excg in ("NASD", "NYSE", "AMEX") else (exchange or "NASD").strip().upper()

        price_info = await meritz_overseas.get_price(self.client, initial_exch, clean_sym)
        price_foreign = float(price_info.get("last") or 0)
        resolved_exch = initial_exch

        if price_foreign <= 0 and self.is_meritz:
            for alt_exch in ("NASD", "NYSE", "AMEX"):
                if alt_exch == initial_exch:
                    continue
                try:
                    alt_info = await meritz_overseas.get_price(self.client, alt_exch, clean_sym)
                    alt_price = float(alt_info.get("last") or 0)
                    if alt_price > 0:
                        logger.info(
                            f"'{clean_sym}' 메리츠 거래소 자동 보정: {initial_exch} -> {alt_exch} (${alt_price:.2f})"
                        )
                        resolved_exch = alt_exch
                        price_info = alt_info
                        price_foreign = alt_price
                        break
                except Exception:
                    continue

        if price_foreign > 0 and resolved_exch != (exchange or "").strip().upper() and self.conn is not None:
            try:
                await self.conn.execute(
                    "UPDATE portfolio_symbols SET exchange = ? WHERE symbol = ? AND market = 'overseas'",
                    (resolved_exch, clean_sym),
                )
                await self.conn.commit()
            except Exception as e:
                logger.debug(f"'{clean_sym}' 보정 거래소 DB 반영 스킵: {e}")

        return resolved_exch, price_info, price_foreign

    async def _process_overseas_symbol(
        self, cycle_id: int, symbol: str, exchange: str, target_weight: float,
        holding: Optional[dict], total_equity: float, ws_ok: bool,
        winddown_liquidating: Optional[bool] = None, *, profit_only: bool = False,
    ) -> None:
        """해외주식 처리 (현재 미국 NASD/NYSE/AMEX만 실증). VI 개념이 없어 국내와 달리
        halted 반환이 없다 — 시장전체 이상 감지는 국내 종목 수만으로 판단한다."""
        assert self.conn is not None and self.risk is not None

        context: dict = {"target_weight": target_weight, "total_equity": total_equity, "exchange": exchange}

        # 국내와 동일: 웹소켓 비정상은 신규 재량주문만 막고, 보유분 손절/트레일링 평가는 계속한다.
        held_qty = float(holding.get("cblc_qty13") or 0) if holding else 0.0
        if not ws_ok and held_qty <= 0:
            await self._log_no_op(cycle_id, symbol, target_weight, "체결통보 웹소켓 비정상 - 신규주문 차단", context)
            return

        exchange, price_info, price_foreign = await self._resolve_overseas_price_and_exchange(
            symbol, exchange, holding
        )
        context["exchange"] = exchange
        context["price_foreign"] = price_foreign
        if price_foreign <= 0:
            await self._log_no_op(cycle_id, symbol, target_weight, "현재가 조회 실패", context)
            return

        # 메리츠 해외 계좌: 원화 환산 없이 순수 USD로 포지션 가치, 비중, 손절, 목표 수량을 계산한다.
        # 원화(KRW)는 일체 개입하지 않으며 환율 변동으로 인한 왜곡이나 원화 자동환전을 원천 방지한다.
        if self.is_meritz:
            eval_price = price_foreign
            eval_avg_price = float(holding.get("avg_unpr3") or 0) if holding else 0.0
            qty = float(holding.get("cblc_qty13") or 0) if holding else 0.0
            position_value = qty * eval_price
            current_weight = (position_value / total_equity) if total_equity > 0 else 0.0
            price_krw = 0.0
            avg_price_krw = 0.0
            bass_exrt = 1.0
            context.update({
                "currency": "USD",
                "price_usd": price_foreign,
                "qty_before": qty,
                "position_value_usd": position_value,
                "current_weight": current_weight,
            })
        else:
            # 비중 계산은 KRW 기준으로 통일해야 하므로 기준환율(bass_exrt)이 필요하다 — 이미
            # 보유 중이면 이번 사이클 시작에 조회한 present_balance 값을 재사용하고, 신규
            # 종목(보유 없음)이면 매수가능금액조회에서 환율(exrt)만 얻어온다.
            bass_exrt = float(holding.get("bass_exrt")) if holding and holding.get("bass_exrt") else 0.0
            if bass_exrt <= 0:
                exrt_probe = await meritz_overseas.get_buyable_cash(self.client, exchange, symbol, price_foreign)
                bass_exrt = float(exrt_probe.get("exrt") or 0)
                context["exrt_probe"] = exrt_probe
            if bass_exrt <= 0:
                bass_exrt = await meritz_overseas.get_fx_rate(self.client, "USD")
            if bass_exrt <= 0:
                await self._log_no_op(cycle_id, symbol, target_weight, "환율 조회 실패", context)
                return

            eval_price = price_foreign * bass_exrt
            price_krw = eval_price
            avg_price_foreign = float(holding.get("avg_unpr3") or 0) if holding else 0.0
            eval_avg_price = avg_price_foreign * bass_exrt
            avg_price_krw = eval_avg_price
            qty = float(holding.get("cblc_qty13") or 0) if holding else 0.0
            position_value = qty * price_krw
            current_weight = (position_value / total_equity) if total_equity > 0 else 0.0
            context.update({
                "bass_exrt": bass_exrt, "price_krw": price_krw, "qty_before": qty,
                "position_value": position_value, "current_weight": current_weight,
            })

        # --- 손절/트레일링익절: 쿨다운/일일손실한도보다 먼저, 그것들과 무관하게 평가한다.
        # 해외는 시장가 미지원(FX 리스크로 의도적 배제)이라 직전가 대비 소폭 할인된 지정가로
        # 체결확률을 확보한다. 메리츠 해외 계좌는 순수 USD 기준, KIS 프록시는 원화(KRW) 기준으로 일관되게 비교한다.
        from core.us_market.strategy import (
            CASH_PARKING_ETFS,
            classify_us_symbol_role,
            compute_income_tr_prices,
            evaluate_us_income_guard,
            evaluate_us_live_symbol_signal,
            get_active_us_three_sleeve_config,
        )

        is_cash_parking_etf = symbol.strip().upper() in CASH_PARKING_ETFS
        sym_role = classify_us_symbol_role(symbol)
        use_3sleeve = bool(settings.us_allocation_enabled)
        ts_cfg = get_active_us_three_sleeve_config() if use_3sleeve else None
        df = None
        tech_signal = None
        us_sortino_sig = None
        if qty > 0:
            if profit_only and is_cash_parking_etf:
                return
            atr_pct = None
            is_uptrend = False
            try:  # 일봉은 아래 시그널 계산에서도 재사용. 실패해도 폴백값으로 청산 평가는 계속한다.
                df = await self._fetch_overseas_daily_df(exchange, symbol, include_tr=use_3sleeve)
                atr_pct = indicators.compute_atr_pct(df, settings.ATR_LENGTH)
                tech_signal = indicators.compute_technical_signal(df)
                us_sortino_sig = evaluate_us_live_symbol_signal(symbol, df, three_sleeve_config=ts_cfg)
                is_uptrend = bool(us_sortino_sig.get("is_uptrend") or tech_signal.get("is_uptrend", False))
            except Exception:
                logger.exception(f"'{symbol}' 일봉 조회 실패 - ATR 없이 고정값으로 청산 평가")
            session_high = eval_price
            segment_start = None
            fast_us = self.is_meritz and settings.PROFIT_FAST_SCAN and not is_cash_parking_etf
            if fast_us:
                pos = await db.get_position(self.conn, symbol)
                if pos and pos["qty"] > 0:
                    segment_start = await profit_protection.us_segment_start(self.conn, symbol, pos)
                    try:
                        session_high = await profit_protection.us_session_high(
                            self.client, exchange, symbol, segment_start, datetime.now(NY), df, eval_price,
                        )
                    except Exception:
                        logger.warning("%s 미국 정규장 고가 조회 실패, 현재가 사용", symbol, exc_info=True)
            await db.update_position_peak(self.conn, symbol, session_high)
            position_row = await db.get_position(self.conn, symbol)
            peak_price = position_row["peak_price_since_entry"] if position_row else None
            entry_opened_at = position_row["entry_opened_at"] if position_row else None
            is_accumulation = (settings.PROFILE_NAME == "isa" or getattr(settings, "ACCUMULATION_MODE", False))
            exit_decision = None
            income_tr_snap = None
            # 1) 초단기 국채 파킹 ETF(SGOV 등)는 기계적 손절/트레일링 익절에서 면제
            if is_cash_parking_etf:
                exit_decision = None
            # 2) 3-Sleeve 인컴 슬리브(고배당 커버드콜 ETF): NAV 붕괴(SMA20 -4% 이탈) / TR 손절(-6%) / TR 트레일링 익절
            elif use_3sleeve and sym_role == "TACTICAL_HIGH_BETA" and ts_cfg is not None:
                nav_sma20 = us_sortino_sig.get("nav_sma20") if us_sortino_sig else None
                peak_tr_state_key = f"us_income_peak_tr:{symbol.upper()}"
                peak_epoch = segment_start if fast_us else entry_opened_at
                persisted_peak_tr = None
                try:
                    raw_peak_tr = await db.get_state(self.conn, peak_tr_state_key)
                    if raw_peak_tr:
                        parsed_pt = json.loads(raw_peak_tr)
                        if (
                            peak_epoch is not None
                            and parsed_pt.get("segment_start", parsed_pt.get("entry_opened_at")) == peak_epoch
                        ):
                            persisted_peak_tr = float(parsed_pt.get("peak_tr") or 0.0) or None
                except Exception:
                    persisted_peak_tr = None
                income_tr_snap = compute_income_tr_prices(
                    entry_price=eval_avg_price,
                    current_price=eval_price,
                    raw_peak_price=peak_price,
                    df=df,
                    entry_opened_at=entry_opened_at,
                    persisted_peak_tr=persisted_peak_tr,
                    segment_start=segment_start,
                    session_high=session_high,
                )
                if entry_opened_at is not None and income_tr_snap["peak_tr_price"] > 0:
                    try:
                        await db.set_state(
                            self.conn,
                            peak_tr_state_key,
                            json.dumps({
                                "entry_opened_at": float(entry_opened_at),
                                "segment_start": peak_epoch,
                                "peak_tr": round(income_tr_snap["peak_tr_price"], 6),
                            }),
                        )
                    except Exception:
                        pass
                inc_dec = evaluate_us_income_guard(
                    current_price=price_foreign,
                    nav_sma20=nav_sma20,
                    entry_tr_price=income_tr_snap["entry_tr_price"],
                    peak_tr_price=income_tr_snap["peak_tr_price"],
                    current_tr_price=income_tr_snap["current_tr_price"],
                    config=ts_cfg,
                )
                if inc_dec is not None:
                    exit_decision = exit_guard.ExitDecision(reason=inc_dec.reason, sell_ratio=inc_dec.sell_ratio)
            # 3) 코어 슬리브: 완화된 ATR 트레일링 분할 익절 (평시 15%, 미래전략실 경계/과열 시 20% Scale-Out)
            elif use_3sleeve and ts_cfg is not None:
                from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

                wr_us_exit_pol = await load_active_war_room_policy(profile_type=settings.us_strategy_mode if settings.US_CORE_SGOV_ENABLED else "us_3sleeve")
                eff_us_core_sell = (
                    wr_us_exit_pol.core_trailing_sell_ratio_us
                    if (wr_us_exit_pol.is_active_mode3 and not wr_us_exit_pol.is_stale)
                    else ts_cfg.core_trailing_sell_ratio_uptrend
                )
                exit_decision = exit_guard.evaluate_exit(
                    eval_avg_price,
                    peak_price,
                    eval_price,
                    atr_pct,
                    is_uptrend=is_uptrend,
                    accumulation_mode=True,
                    has_target_weight=(target_weight > 0),
                    min_current_gain_pct=0.05,
                    atr_mult=ts_cfg.core_trailing_atr_mult,
                    arm_atr_mult=ts_cfg.core_trailing_arm_atr_mult,
                    min_pct=ts_cfg.core_trailing_min_pct,
                    max_pct=ts_cfg.core_trailing_max_pct,
                    min_arm_pct=ts_cfg.core_trailing_min_arm_pct,
                    uptrend_mult=ts_cfg.core_trailing_uptrend_mult,
                    uptrend_sell_ratio=eff_us_core_sell,
                )
                if (
                    exit_decision is not None
                    and exit_decision.reason == "TRAILING_TAKE_PROFIT"
                    and wr_us_exit_pol.is_shadow
                    and not wr_us_exit_pol.is_stale
                    and abs(wr_us_exit_pol.core_trailing_sell_ratio_us - exit_decision.sell_ratio) >= 0.04
                ):
                    await log_war_room_shadow_event(
                        profile=settings.PROFILE_NAME,
                        integration_mode="shadow",
                        stage="MODE3_EXIT",
                        rule_name="US_CORE_EXIT_RATIO_BOOST",
                        symbol=symbol,
                        market="US",
                        baseline_action=f"코어 분할익절 {exit_decision.sell_ratio:.0%}",
                        war_room_action=f"코어 분할익절 {wr_us_exit_pol.core_trailing_sell_ratio_us:.0%}",
                        ref_price=eval_price,
                        defcon_level=wr_us_exit_pol.defcon_level,
                        regime=wr_us_exit_pol.current_regime,
                        reason=f"미국장 경계/과열(DEFCON {wr_us_exit_pol.defcon_level}) 코어 익절 비율 상향",
                    )
            else:
                exit_decision = exit_guard.evaluate_exit(
                    eval_avg_price, peak_price, eval_price, atr_pct,
                    is_uptrend=is_uptrend, accumulation_mode=is_accumulation,
                    has_target_weight=(target_weight > 0),
                )
            if not is_cash_parking_etf:
                tr = income_tr_snap or {}
                core_cfg = ts_cfg if not tr else None
                ratio = eff_us_core_sell if core_cfg else 0.5
                exit_decision = await profit_protection.apply(
                    self.conn, symbol, position_row, exit_decision,
                    tr.get("entry_tr_price", eval_avg_price), tr.get("peak_tr_price", peak_price),
                    tr.get("current_tr_price", eval_price), atr_pct, is_uptrend if tech_signal else None,
                    ratio if is_uptrend or target_weight > 0 else 1.,
                    us=True, core=core_cfg, income=ts_cfg if tr else None)
            risk_qty = 0
            if allocation.enabled() and not is_cash_parking_etf and sym_role != "TACTICAL_HIGH_BETA" and target_weight > 0:
                risk_qty, risk_reason = allocation.risk_trim(
                    qty, eval_price, eval_avg_price, total_equity, allocation.core_cap(), settings.STOP_LOSS_PCT)
                if risk_qty and not profit_only:
                    exit_decision = exit_guard.ExitDecision(risk_reason, risk_qty / qty)
            if profit_only:
                context["profit_only"] = True
                if not exit_decision or exit_decision.reason not in profit_protection.PROFITS:
                    return
            context["exit_check"] = {
                "role": sym_role,
                "eval_avg_price": eval_avg_price, "peak_price": peak_price, "atr_pct": atr_pct,
                "is_uptrend": is_uptrend,
                "is_cash_parking_etf": is_cash_parking_etf,
                "nav_sma20": us_sortino_sig.get("nav_sma20") if us_sortino_sig else None,
                "income_tr": income_tr_snap,
                "fired": exit_decision.reason if exit_decision else None,
                "sell_ratio": exit_decision.sell_ratio if exit_decision else None,
            }
            if exit_decision is not None:
                sell_qty = qty if exit_decision.sell_ratio >= 1.0 else max(1.0, float(int(qty * exit_decision.sell_ratio)))
                policy = await db.get_symbol_override_policy(self.conn, symbol)
                if policy and policy.get("disposal_owner") == "MANUAL":
                    await self._log_no_op(cycle_id, symbol, target_weight, "수동 처분 종목", context)
                    return
                if (allocation.enabled() or (fast_us and exit_decision.reason in profit_protection.PROFITS)) and risk_qty and not profit_only:
                    sell_qty = risk_qty
                await self._submit_exit_order_overseas(
                    cycle_id, symbol, exchange, target_weight, current_weight, sell_qty,
                    price_foreign, price_krw, avg_price_krw, exit_decision.reason, context,
                    atr_pct=atr_pct, eval_avg_price=eval_avg_price,
                )
                return

        if not ws_ok:
            await self._log_no_op(cycle_id, symbol, target_weight, "체결통보 웹소켓 비정상 - 신규주문 차단", context)
            return

        if await self.risk.is_cooldown_active(symbol):
            await self._log_no_op(cycle_id, symbol, target_weight, "쿨다운 중", context)
            return
        if await self.risk.is_daily_loss_limit_hit(total_equity):
            await self._log_no_op(cycle_id, symbol, target_weight, "일일 손실 한도 도달", context)
            return

        if df is None:
            df = await self._fetch_overseas_daily_df(exchange, symbol, include_tr=use_3sleeve)
        if tech_signal is None:
            tech_signal = indicators.compute_technical_signal(df)
        if us_sortino_sig is None:
            us_sortino_sig = evaluate_us_live_symbol_signal(symbol, df, three_sleeve_config=ts_cfg)

        # 백테스트에서 검증된 미국장 Dual-Sortino 시그널 및 자산 역할 규칙을 실시간 tech_signal에 결합
        if is_cash_parking_etf:
            tech_signal = {
                **tech_signal,
                "direction": "HOLD",
                "strength": 0.0,
                "is_uptrend": True,
                "is_downtrend": False,
            }
        elif df is not None and len(df) >= 15:
            if us_sortino_sig["direction"] in ("BUY", "SELL"):
                tech_signal = {
                    **tech_signal,
                    "direction": us_sortino_sig["direction"],
                    "strength": max(float(tech_signal.get("strength", 0.0)), float(us_sortino_sig["strength"])),
                    "is_uptrend": us_sortino_sig["is_uptrend"],
                    "is_downtrend": us_sortino_sig["is_downtrend"],
                }
            else:
                tech_signal = {
                    **tech_signal,
                    "is_uptrend": us_sortino_sig["is_uptrend"],
                    "is_downtrend": us_sortino_sig["is_downtrend"],
                }

        context["tech_signal"] = tech_signal
        context["us_sortino_signal"] = us_sortino_sig

        intraday_signal = await intraday.get_intraday_signal_overseas(
            self.client, self.conn, symbol, exchange, self._intraday_backfill_budget
        )
        context["intraday_signal"] = intraday_signal

        sentiment_signal = None
        if self.llm_provider is not None:
            try:
                sentiment_signal = await news_sentiment.get_symbol_sentiment(self.conn, self.llm_provider, symbol)
            except Exception:
                logger.exception(f"'{symbol}' 뉴스 감성분석 파이프라인 오류 - 기술적 지표만 사용")
        context["sentiment_signal"] = sentiment_signal

        valuation_signal = None
        try:
            valuation_signal = await fundamental_valuation.get_valuation_signal_overseas(
                self.conn, symbol, exchange=exchange, current_price=price_foreign
            )
        except Exception:
            logger.exception(f"'{symbol}' 해외 밸류에이션 시그널 계산 오류 - 기술적 지표만 사용")

        is_defensive = market_regime.is_defensive_asset(symbol)
        flow_signal = flow_signals.get_overseas_flow_signal(df, is_defensive=is_defensive)
        context["flow_signal"] = flow_signal
        context["news_veto"] = signal_engine.is_bad_news_veto(sentiment_signal)

        is_accumulation = (settings.PROFILE_NAME == "isa" or getattr(settings, "ACCUMULATION_MODE", False))
        # 3-Sleeve 현금 파킹 ETF(SGOV)는 배당/부분익절 유휴 달러를 의도적으로 흡수하므로,
        # 목표비중 > 0인 과비중 상태에서 30분 시그널 루프가 강제 축소 매도하지 않는다 (매수 자금 재배치는 리밸런싱 전담).
        if use_3sleeve and is_cash_parking_etf and target_weight > 0 and current_weight > target_weight:
            await self._log_no_op(
                cycle_id, symbol, target_weight,
                "SGOV 등 현금성 ETF 과비중 유지 (유휴 달러 파킹 보존)",
                context,
            )
            return

        if use_3sleeve and ts_cfg is not None:
            effective_band = (
                ts_cfg.income_drift_band_pct
                if sym_role == "TACTICAL_HIGH_BETA"
                else ts_cfg.core_band_ceiling_pct
            )
        else:
            effective_band = settings.REBALANCE_BAND_PCT
        from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

        wr_us_policy = await load_active_war_room_policy(profile_type=settings.us_strategy_mode if settings.US_CORE_SGOV_ENABLED else "us_3sleeve")
        wr_us_vetoed, wr_us_rule, wr_us_reason = wr_us_policy.is_symbol_buy_vetoed(
            symbol, "", is_defensive=is_defensive, is_accumulation=is_accumulation
        )
        ovs_exclusion_reason = "candidate_dropout"
        if target_weight <= 0 and qty > 0:
            try:
                rem_info = await kr_sell_shadow.resolve_removal_info(self.conn, symbol)
                if rem_info.get("exit_type") in ("RISK", "THESIS_BREAK"):
                    ovs_exclusion_reason = "risk_limit"
                context["exclusion_reason"] = ovs_exclusion_reason
            except Exception:
                logger.debug("'%s' 해외 제외 사유 조회 실패 - 기본값 사용", symbol, exc_info=True)

        ovs_combined = signal_engine.combine_signals(
            tech_signal, intraday_signal, sentiment_signal, valuation_signal, flow=flow_signal
        )
        if (
            self._cycle_reserve_plan is not None
            and self._cycle_reserve_plan.status == "ACTIVE"
            and self.is_meritz
            and qty >= 1
            and price_foreign > 0
        ):
            pol_ovs = await db.get_symbol_override_policy(self.conn, symbol)
            self._cycle_reserve_candidates.append(
                cash_reserve.HoldingCandidate(
                    symbol=symbol,
                    name=symbol,
                    qty=qty,
                    price=price_foreign,
                    avg_price=eval_avg_price,
                    current_weight=current_weight,
                    target_weight=target_weight,
                    combined_dir=str(ovs_combined.get("direction") or "HOLD"),
                    combined_strength=float(ovs_combined.get("strength") or 0.0),
                    is_defensive=is_defensive or (symbol.upper() in cash_reserve.CASH_PARKING_SYMBOLS),
                    is_etf=(symbol.upper() in cash_reserve.CASH_PARKING_SYMBOLS),
                    is_cash_parking=(symbol.upper() in cash_reserve.CASH_PARKING_SYMBOLS),
                    disposal_owner=str((pol_ovs or {}).get("disposal_owner") or "AGENT"),
                    exchange=exchange,
                )
            )

        ovs_decide_kwargs = dict(
            symbol=symbol,
            current_weight=current_weight,
            target_weight=target_weight,
            band=effective_band,
            tech_signal=tech_signal,
            intraday_signal=intraday_signal,
            sentiment_signal=sentiment_signal,
            valuation_signal=valuation_signal,
            flow_signal=flow_signal,
            is_defensive=is_defensive,
            price=eval_price,  # 메리츠 해외는 USD price, KIS 프록시는 KRW price로 total_equity와 100% 일치
            current_position_qty=qty,
            current_position_value=position_value,
            total_equity=total_equity,
            risk=self.risk,
            winding_down=winddown_liquidating is not None,
            winddown_liquidating=bool(winddown_liquidating),
            accumulation_mode=is_accumulation,
            avg_price=eval_avg_price,
            exclusion_reason=ovs_exclusion_reason,
        )
        if wr_us_policy.is_active_mode3 and not wr_us_policy.is_stale:
            action = await signal_engine.decide(
                **ovs_decide_kwargs,
                swing_signal_threshold=wr_us_policy.swing_buy_threshold,
                buy_size_mult=wr_us_policy.buy_size_mult,
                war_room_buy_veto=wr_us_vetoed,
            )
        else:
            action = await signal_engine.decide(**ovs_decide_kwargs)
            if wr_us_policy.is_shadow and not wr_us_policy.is_stale:
                sh_ovs = await signal_engine.decide(
                    **ovs_decide_kwargs,
                    swing_signal_threshold=wr_us_policy.swing_buy_threshold,
                    buy_size_mult=wr_us_policy.buy_size_mult,
                    war_room_buy_veto=wr_us_vetoed,
                )
                diff_ovs = _format_shadow_action_diff(action, sh_ovs)
                if diff_ovs is not None:
                    base_d, sh_d = diff_ovs
                    rule_tag_ovs = (
                        wr_us_rule
                        if (action and action.side == "buy" and sh_ovs is None and wr_us_vetoed and wr_us_rule)
                        else "HYPE_THRESHOLD_OR_SIZE"
                    )
                    await log_war_room_shadow_event(
                        profile=settings.PROFILE_NAME,
                        integration_mode="shadow",
                        stage="MODE3_SIGNAL",
                        rule_name=rule_tag_ovs,
                        symbol=symbol,
                        market="US",
                        baseline_action=base_d,
                        war_room_action=sh_d,
                        ref_price=eval_price,
                        defcon_level=wr_us_policy.defcon_level,
                        regime=wr_us_policy.current_regime,
                        reason=wr_us_reason or f"DEFCON {wr_us_policy.defcon_level} 해외장 진입 필터",
                    )

        await _record_signal_pair(
            context, action, ovs_decide_kwargs,
            wr_us_policy.is_active_mode3 and not wr_us_policy.is_stale,
        )
        if action is None:
            await self._log_no_op(
                cycle_id, symbol, target_weight,
                ("정리 대기 - 매도 신호 대기 중 " if winddown_liquidating is not None else "조건 미충족 ")
                + f"(tech={tech_signal}, intraday={intraday_signal}, flow={flow_signal}, news_veto={context['news_veto']})",
                context,
            )
            return

        # 3-Sleeve 인컴 ETF 실전 재매수 가드:
        # 1) TR 손절/NAV 붕괴 후 10일 쿨다운(`us_income_cooldown_until:{symbol}`) 만료 전 신규 매수 차단
        # 2) NAV 안정성 미달(`현재가 < SMA20`) 구간에서의 추격/물타기 신규 매수 차단 (매도는 허용)
        if action.side == "buy" and use_3sleeve and sym_role == "TACTICAL_HIGH_BETA":
            cd_str = await db.get_state(self.conn, f"us_income_cooldown_until:{symbol.upper()}")
            if cd_str:
                try:
                    if float(cd_str) > time.time():
                        await self._log_no_op(
                            cycle_id, symbol, target_weight,
                            "3-Sleeve 인컴 ETF 10일 손절/NAV 쿨다운 중 - 신규 매수 차단",
                            context,
                        )
                        return
                except ValueError:
                    pass
            if (
                us_sortino_sig is not None
                and us_sortino_sig.get("nav_sma20") is not None
                and not us_sortino_sig.get("nav_ok", True)
            ):
                await self._log_no_op(
                    cycle_id, symbol, target_weight,
                    f"3-Sleeve 인컴 ETF NAV 미달(SMA20=${us_sortino_sig.get('nav_sma20'):.2f} 하회) - 신규 매수 차단",
                    context,
                )
                return

        if allocation.enabled() and target_weight > 0:
            # One automatic allocator. Keep risk exits, target removals and income NAV checks here.
            if (sym_role != "TACTICAL_HIGH_BETA" and winddown_liquidating is None
                    and await allocation.automatic(self.conn)):
                await self._log_no_op(cycle_id, symbol, target_weight, "정기 리밸런싱에서 수량 결정", context)
                return
            if action.side == "buy":
                room = await allocation.buy_room(self.conn, symbol, eval_price, eval_avg_price,
                                                 qty, total_equity, target_weight)
                action.qty = min(room, action.qty)
                if action.qty <= 0:
                    await self._log_no_op(cycle_id, symbol, target_weight, "비중·손실 방어 또는 1주 미달", context)
                    return

        context["action_before_recheck"] = {"side": action.side, "qty": action.qty, "reason": action.reason}

        # --- 해외 원주 발굴 ➔ 국내 대체 ETF 대리 매매 (Proxy Trading) ---
        # 메리츠 계좌는 직접 해외 주식을 거래하므로 대리 매매를 하지 않는다 (국내 KIS 전용).
        proxy_enabled = (not self.is_meritz) and await get_effective_proxy_trading(self.conn)
        proxy_info = proxy_mapping.get_proxy_etf(symbol) if proxy_enabled else None
        if proxy_info:
            proxy_symbol = proxy_info["proxy_symbol"]
            proxy_name = proxy_info["proxy_name"]
            context["proxy_trading"] = {
                "original_symbol": symbol,
                "proxy_symbol": proxy_symbol,
                "proxy_name": proxy_name,
            }
            logger.info(
                f"'{symbol}' {action.side.upper()} 신호 발생 ➔ "
                f"국내 대체 ETF '{proxy_name}' ({proxy_symbol})로 대리 매매 집행"
            )

            # 국내 대체 ETF 현재가 조회
            dom_price_info = await kis_domestic.get_price(self.client, proxy_symbol)
            dom_price = float(dom_price_info.get("stck_prpr") or 0)
            if dom_price <= 0:
                await self._log_no_op(cycle_id, symbol, target_weight, f"대체 ETF({proxy_symbol}) 현재가 조회 실패", context)
                return

            if action.side == "buy":
                target_notional_krw = action.qty * price_krw
                proxy_qty = max(1.0, float(int(target_notional_krw / dom_price)))
                psbl = await kis_domestic.get_buyable_cash(self.client, proxy_symbol, int(dom_price))
                context["proxy_buyable_check"] = psbl
                proxy_qty = min(proxy_qty, float(psbl.get("max_buy_qty") or 0))
                proxy_qty = float(int(proxy_qty))
            else:
                dom_sellable = await kis_domestic.get_sellable_qty(self.client, proxy_symbol)
                context["proxy_sellable_check"] = dom_sellable
                proxy_qty = float(dom_sellable.get("ord_psbl_qty") or 0)
                proxy_qty = float(int(proxy_qty))

            if proxy_qty <= 0:
                await self._log_no_op(
                    cycle_id, symbol, target_weight,
                    f"대체 ETF({proxy_symbol}) 주문가능수량 0", context
                )
                return

            reason_str = f"[{symbol} ➔ {proxy_name} 대리매매] {action.reason}"
            try:
                intent_id = await db.create_order_intent(
                    self.conn, cycle_id, proxy_symbol, action.side, proxy_qty, "limit", dom_price,
                    reason_str, market="domestic",
                )
            except (aiosqlite.IntegrityError, db.StaleTargetError):
                logger.warning(f"'{proxy_symbol}' 이번 사이클에 이미 intent 존재 — 주문 스킵")
                return

            try:
                clean_dom_price = adjust_to_tick_size(
                    dom_price, market="domestic", is_etf=True, side=action.side
                )
                result = await guarded_send(
                    self.conn, intent_id, kis_domestic.order_cash,
                    self.client, proxy_symbol, action.side, int(proxy_qty), clean_dom_price,
                )
                kis_order_no = result.get("ODNO") or result.get("odno")
                await db.update_order_intent(self.conn, intent_id, status="SUBMITTED", kis_order_no=kis_order_no)
                self._orders_submitted_in_cycle += 1
                if winddown_liquidating is not None:
                    await db.mark_winddown_sell_started(self.conn, proxy_symbol)
            except KisApiError as e:
                await db.update_order_intent(self.conn, intent_id, status="REJECTED")
                await self.risk.record_order_rejection()
                await db.log_decision(
                    self.conn, cycle_id, proxy_symbol, current_weight, target_weight,
                    current_weight - target_weight, tech_signal["direction"], str(sentiment_signal),
                    action.side.upper(), proxy_qty, f"대리주문 거부: {e.msg1}", intent_id, context=context,
                )
                return

            await db.log_decision(
                self.conn, cycle_id, proxy_symbol, current_weight, target_weight,
                current_weight - target_weight, tech_signal["direction"], str(sentiment_signal),
                action.side.upper(), proxy_qty, reason_str, intent_id, context=context,
            )
            return

        # 주문 직전 항상 실시간으로 재확인 — 캐시/이전 조회 신뢰 금지.
        if action.side == "buy":
            psbl = await meritz_overseas.get_buyable_cash(self.client, exchange, symbol, price_foreign)
            context["buyable_check"] = psbl
            action.qty = min(action.qty, float(psbl.get("max_ord_psbl_qty") or 0))
            if self._cycle_free_buy_cash is not None and price_foreign > 0:
                reserve_cap_ovs = float(int(max(0.0, self._cycle_free_buy_cash) // price_foreign))
                action.qty = min(action.qty, reserve_cap_ovs)
                context["cash_reserve_buy_cap"] = {
                    "free_buy_cash": round(self._cycle_free_buy_cash, 2),
                    "qty_cap": reserve_cap_ovs,
                }
        else:
            # 해외는 매도가능수량 전용 실시간 재조회 API를 아직 연결하지 않았다 — 이번 사이클
            # 시작에 조회한 present_balance의 주문가능수량(ord_psbl_qty1)을 상한으로 쓴다.
            sellable = float(holding.get("ord_psbl_qty1") or 0) if holding else 0.0
            context["sellable_check"] = {"present_balance_ord_psbl_qty1": sellable}
            action.qty = min(action.qty, sellable)
        action.qty = float(int(action.qty))
        context["qty_after_recheck"] = action.qty

        if action.qty <= 0:
            await self._log_no_op(cycle_id, symbol, target_weight, "주문가능수량 0", context)
            return

        # P1-3: 종목별 수동 개입·처분 담당자·수동 매도 후 재진입 보류 정책 검사
        if action.side == "buy":
            buy_block = await db.check_buy_blocked_by_override_policy(self.conn, symbol, market="overseas")
            if not buy_block:
                buy_block = await profit_protection.buy_block(self.conn, symbol, True, time.time())
            if buy_block:
                await self._log_no_op(cycle_id, symbol, target_weight, buy_block, context)
                return
        else:
            policy = await db.get_symbol_override_policy(self.conn, symbol)
            if policy and policy.get("disposal_owner") == "MANUAL" and action.reason != "risk_excluded_liquidation":
                await self._log_no_op(
                    cycle_id, symbol, target_weight,
                    f"override_policy:disposal_owner=MANUAL ({policy.get('reason') or ''})", context,
                )
                return

        clean_overseas_price = float(adjust_to_tick_size(price_foreign, market="overseas"))
        exec_mode_ovs = getattr(settings, "EXECUTION_MODE", "off").lower()
        ovs_atr = indicators.compute_atr_pct(df, settings.ATR_LENGTH) if df is not None else None
        exec_plan_ovs = self._plan_overseas_execution(
            side=action.side,
            reason=action.reason,
            arrival_price=price_foreign,
            atr_pct=ovs_atr,
            context=context,
            is_exit_order=False,
        )
        if exec_plan_ovs is not None and exec_mode_ovs == "active" and exec_plan_ovs.should_defer:
            await self._log_no_op(cycle_id, symbol, target_weight, exec_plan_ovs.defer_reason, context)
            return
        if exec_plan_ovs is not None and exec_mode_ovs == "active" and exec_plan_ovs.limit_price and exec_plan_ovs.limit_price > 0:
            clean_overseas_price = float(exec_plan_ovs.limit_price)

        try:
            intent_id = await db.create_order_intent(
                self.conn, cycle_id, symbol, action.side, action.qty, "limit", clean_overseas_price,
                action.reason, market="overseas",
                arrival_price=price_foreign,
                expected_target=target_weight if allocation.enabled() else None,
                execution_style=exec_plan_ovs.urgency if exec_plan_ovs is not None else None,
                sell_basis=eval_avg_price,
            )
        except (aiosqlite.IntegrityError, db.StaleTargetError):
            logger.warning(f"'{symbol}' 중복 또는 미확정 주문 존재 — 주문 스킵")
            return

        try:
            shadow = getattr(settings, "SHADOW_MODE", False)
            avail_usd = float(psbl.get("ovrs_ord_psbl_amt") or 0.0) if action.side == "buy" else None
            if avail_usd is not None and self.is_meritz:
                await db.set_state(self.conn, "us_last_known_available_usd", str(round(avail_usd, 2)))
            result = await guarded_send(
                self.conn, intent_id, meritz_overseas.order,
                self.client, exchange, symbol, action.side, int(action.qty), clean_overseas_price,
                shadow=shadow, available_usd=avail_usd,
            )
            order_no = result.get("ODNO") or result.get("odno")
            status = "FILLED" if shadow else "SUBMITTED"
            await db.update_order_intent(self.conn, intent_id, status=status, kis_order_no=order_no)
            await db.record_execution_telemetry(
                self.conn, intent_id,
                ack_price=float(clean_overseas_price), ack_ts=time.time(), exchange_code=exchange,
            )
            self._orders_submitted_in_cycle += 1
            if action.side == "buy" and self._cycle_free_buy_cash is not None:
                self._cycle_free_buy_cash = max(0.0, self._cycle_free_buy_cash - float(action.qty) * float(clean_overseas_price))
            if shadow:
                await db.record_rest_fill(self.conn, intent_id, float(action.qty), clean_overseas_price)
            if winddown_liquidating is not None:
                await db.mark_winddown_sell_started(self.conn, symbol)
        except (KisApiError, MeritzApiError) as e:
            await db.update_order_intent(self.conn, intent_id, status="REJECTED")
            rsp_cd = str(getattr(e, "rsp_cd", "") or "")
            if rsp_cd not in ("MAX_NOTIONAL_EXCEEDED", "NO_USD_CASH_AUTO_FX_PREVENTED", "USD_CASH_VERIFY_FAILED"):
                await self.risk.record_order_rejection()
            err_msg = getattr(e, "msg1", None) or getattr(e, "rsp_msg", None) or str(e)
            await db.log_decision(
                self.conn, cycle_id, symbol, current_weight, target_weight,
                current_weight - target_weight, tech_signal["direction"], str(sentiment_signal),
                action.side.upper(), action.qty, f"주문 거부: {err_msg}", intent_id, context=context,
            )
            return

        await db.log_decision(
            self.conn, cycle_id, symbol, current_weight, target_weight,
            current_weight - target_weight, tech_signal["direction"], str(sentiment_signal),
            action.side.upper(), action.qty, action.reason, intent_id, context=context,
        )

    async def _backfill_reserve_candidates(
        self,
        *,
        market: str,
        total_equity: float,
        holdings_by_symbol: dict,
        active_weights: Optional[dict] = None,
    ) -> list:
        """조기 return(SGOV 과비중 유지, 쿨다운, 일일손실 등)으로 누락된 실제 보유 종목을 보충한다."""
        candidates = list(self._cycle_reserve_candidates)
        seen_syms = {c.symbol for c in candidates}
        w_map = active_weights or {}
        for sym, h in (holdings_by_symbol or {}).items():
            if not sym or sym in seen_syms:
                continue
            if market == "overseas":
                qty = float(h.get("cblc_qty13") or h.get("ord_psbl_qty1") or 0)
                price = float(h.get("ovrs_now_pric1") or h.get("now_pric") or h.get("pchs_avg_pric") or h.get("avg_unpr3") or 0)
                avg_px = float(h.get("avg_unpr3") or h.get("pchs_avg_pric") or 0)
                nm = str(h.get("ovrs_item_name") or sym)
                ex = str(h.get("ovrs_excg_cd") or "NASD")
                is_park = sym.upper() in cash_reserve.CASH_PARKING_SYMBOLS
                is_etf = is_park
                is_def = is_park or market_regime.is_defensive_asset(sym, nm)
            else:
                qty = float(h.get("hldg_qty") or h.get("ord_psbl_qty") or 0)
                price = float(h.get("prpr") or h.get("pchs_avg_pric") or 0)
                avg_px = float(h.get("pchs_avg_pric") or 0)
                nm = str(h.get("prdt_name") or sym)
                ex = None
                is_park = False
                is_etf = is_krx_etf(sym)
                is_def = market_regime.is_defensive_asset(sym, nm)
            if qty < 1 or price <= 0:
                continue
            pol = await db.get_symbol_override_policy(self.conn, sym)
            candidates.append(
                cash_reserve.HoldingCandidate(
                    symbol=sym,
                    name=nm,
                    qty=qty,
                    price=price,
                    avg_price=avg_px,
                    current_weight=(qty * price / total_equity) if total_equity > 0 else 0.0,
                    target_weight=float(w_map.get(sym, 0.0)),
                    combined_dir="HOLD",
                    combined_strength=0.0,
                    is_defensive=is_def,
                    is_etf=is_etf,
                    is_cash_parking=is_park,
                    disposal_owner=str((pol or {}).get("disposal_owner") or "AGENT"),
                    exchange=ex,
                )
            )
            seen_syms.add(sym)
        return candidates

    async def _run_cash_reserve_pass(
        self,
        *,
        cycle_id: int,
        total_equity: float,
        holdings_by_symbol: dict,
        active_weights: Optional[dict] = None,
    ) -> None:
        """선언적 현금 확보(Cash Reserve) 전용 매도 패스 (국내 KIS + 해외 Meritz 공용).

        기한 여유 시 매도 시그널·수익 과비중 종목부터 PASSIVE_ADAPTIVE 분할 매도하고,
        마감일 오후/기한 초과(FINAL_DEADLINE)에는 최소 손실 순으로 확정 매도한다.
        """
        from datetime import date as _date

        plan = self._cycle_reserve_plan
        budget = self._cycle_reserve_budget
        if plan is None or budget is None or plan.status != "ACTIVE" or budget.shortfall <= 0:
            return

        market = "overseas" if self.is_meritz else "domestic"
        if market == "overseas":
            if not _is_us_market_open_now():
                return
            now_local = datetime.now(tz=NY)
            sell_by = _date.fromisoformat(plan.sell_by_date)
            rem_days = count_us_trading_days(now_local.date(), sell_by)
        else:
            if not _is_krx_open_now():
                return
            now_local = datetime.now(tz=KST)
            sell_by = _date.fromisoformat(plan.sell_by_date)
            rem_days = count_krx_trading_days(now_local.date(), sell_by)

        # 동일 사이클 선행 매도(손절/익절/리밸런싱)로 발생한 미체결 금액을 재차감해 과잉 매도를 차단한다.
        pending_sell = await db.get_pending_sell_notional(self.conn, market=market)
        budget = cash_reserve.compute_reserve_budget(
            total_equity=total_equity,
            settled_cash=budget.settled_cash,
            d0_cash=budget.d0_cash,
            pending_sell_notional=pending_sell,
            plan=plan,
        )
        if budget.shortfall <= 0:
            logger.info("[CashReserve] #%s 동일 사이클 선행 매도로 부족액 해소 — 추가 매도 스킵", plan.id)
            return

        candidates = await self._backfill_reserve_candidates(
            market=market,
            total_equity=total_equity,
            holdings_by_symbol=holdings_by_symbol,
            active_weights=active_weights,
        )

        if not candidates:
            return

        phase = cash_reserve.compute_urgency_phase(
            remaining_trading_days=rem_days,
            local_hour=now_local.hour,
            market=market,
        )
        max_notional = self.risk.get_max_order_notional(market=market) if self.risk is not None else None
        orders = cash_reserve.plan_reserve_sells(
            candidates,
            budget.shortfall,
            phase,
            max_order_notional=max_notional,
        )
        if not orders:
            logger.info(
                "[CashReserve] #%s %s 단계(%s일 남음) 적격 매도 후보 없음 (부족액 %s)",
                plan.id, phase, rem_days, f"{budget.shortfall:,.2f}",
            )
            return

        cand_by_sym = {c.symbol: c for c in candidates}
        for order in orders:
            if self._stop_event.is_set() or await self.risk.is_kill_switch_active():
                break
            live_plan = await db.get_active_cash_reserve_plan(self.conn, market=market)
            if live_plan is None or int(live_plan["id"]) != plan.id or live_plan["status"] != "ACTIVE":
                logger.info(
                    "[CashReserve] #%s 사이클 중 계획 종료/상태변경 감지 — 잔여 매도 중단",
                    plan.id,
                )
                break
            sym = order.symbol
            cand = cand_by_sym.get(sym)
            holding = holdings_by_symbol.get(sym) or {}
            sell_qty = float(int(order.qty))

            if market == "overseas":
                sellable = float(holding.get("ord_psbl_qty1") or holding.get("cblc_qty13") or sell_qty)
                sell_qty = min(sell_qty, sellable)
            else:
                if settings.IS_MOCK:
                    sellable = float(holding.get("ord_psbl_qty") or holding.get("hldg_qty") or sell_qty)
                    sell_qty = min(sell_qty, sellable)
                else:
                    psbl = await kis_domestic.get_sellable_qty(self.client, sym)
                    sell_qty = min(sell_qty, float(psbl.get("ord_psbl_qty") or 0))
            sell_qty = float(int(sell_qty))
            if sell_qty <= 0:
                continue

            ctx = {
                "cash_reserve_plan_id": plan.id,
                "cash_reserve_phase": phase,
                "cash_reserve_priority": order.priority_tag,
                "cash_reserve_shortfall": round(budget.shortfall, 2),
                "cash_reserve_remaining_days": rem_days,
                "price": order.price,
                "total_equity": total_equity,
                "current_weight": cand.current_weight if cand else 0.0,
                "target_weight": cand.target_weight if cand else 0.0,
            }
            if market == "overseas":
                ex = order.exchange or "NASD"
                exec_mode = getattr(settings, "EXECUTION_MODE", "off").lower()
                exec_plan = self._plan_overseas_execution(
                    side="sell",
                    reason=order.reason,
                    arrival_price=order.price,
                    atr_pct=None,
                    context=ctx,
                    is_exit_order=(order.reason == "cash_reserve_urgent"),
                )
                eff_price = float(adjust_to_tick_size(order.price, market="overseas"))
                if exec_plan is not None and exec_mode == "active" and exec_plan.limit_price and exec_plan.limit_price > 0:
                    eff_price = float(exec_plan.limit_price)
                try:
                    intent_id = await db.create_order_intent(
                        self.conn, cycle_id, sym, "sell", sell_qty, "limit", eff_price,
                        order.reason, market="overseas",
                        arrival_price=order.price,
                        execution_style=exec_plan.urgency if exec_plan is not None else None,
                        sell_basis=cand.avg_price if cand else None,
                    )
                except (aiosqlite.IntegrityError, db.StaleTargetError):
                    continue
                try:
                    shadow = getattr(settings, "SHADOW_MODE", False)
                    res = await guarded_send(
                        self.conn, intent_id, meritz_overseas.order,
                        self.client, ex, sym, "sell", int(sell_qty), eff_price, shadow=shadow,
                    )
                    order_no = res.get("ODNO") or res.get("odno")
                    await db.update_order_intent(
                        self.conn, intent_id, status="FILLED" if shadow else "SUBMITTED", kis_order_no=order_no
                    )
                    await db.record_execution_telemetry(
                        self.conn, intent_id, ack_price=eff_price, ack_ts=time.time(), exchange_code=ex
                    )
                    if shadow:
                        await db.record_rest_fill(self.conn, intent_id, sell_qty, eff_price)
                    self._orders_submitted_in_cycle += 1
                    await db.log_decision(
                        self.conn, cycle_id, sym,
                        cand.current_weight if cand else 0.0, cand.target_weight if cand else 0.0,
                        (cand.current_weight - cand.target_weight) if cand else 0.0,
                        cand.combined_dir if cand else "HOLD", "None",
                        "SELL", sell_qty, order.reason, intent_id, context=ctx,
                    )
                except TradingHalted as e:
                    logger.warning("[CashReserve] '%s' 해외 매도 보류(TradingHalted): %s", sym, e)
                    continue
                except (KisApiError, MeritzApiError) as e:
                    await db.update_order_intent(self.conn, intent_id, status="REJECTED")
                    err_msg = getattr(e, "msg1", None) or getattr(e, "rsp_msg", None) or str(e)
                    await db.log_decision(
                        self.conn, cycle_id, sym,
                        cand.current_weight if cand else 0.0, cand.target_weight if cand else 0.0,
                        0.0, "HOLD", "None", "SELL", sell_qty, f"현금확보 매도 거부: {err_msg}",
                        intent_id, context=ctx,
                    )
            else:
                exec_mode = getattr(settings, "EXECUTION_MODE", "off").lower()
                exec_plan = await self._plan_domestic_execution(
                    symbol=sym, side="sell", reason=order.reason, arrival_price=order.price,
                    signal_strength=cand.combined_strength if cand else 0.5,
                    ws_snapshot=self._stream_aggregator.get_snapshot(sym), context=ctx,
                )
                eff_order_type = "limit"
                eff_price: Optional[float] = order.price
                exec_style = exec_plan.urgency if exec_plan is not None else None
                if exec_plan is not None and exec_mode == "active":
                    eff_order_type = exec_plan.order_type
                    eff_price = exec_plan.limit_price if eff_order_type == "limit" else None
                clean_px = (
                    adjust_to_tick_size(eff_price, market="domestic", is_etf=is_krx_etf(sym), side="sell")
                    if eff_price is not None and eff_price > 0
                    else None
                )
                try:
                    intent_id = await db.create_order_intent(
                        self.conn, cycle_id, sym, "sell", sell_qty, eff_order_type, clean_px,
                        order.reason, market="domestic",
                        arrival_price=order.price, execution_style=exec_style,
                        sell_basis=cand.avg_price if cand else None,
                    )
                except (aiosqlite.IntegrityError, db.StaleTargetError):
                    continue
                try:
                    res = await guarded_send(
                        self.conn, intent_id, kis_domestic.order_cash,
                        self.client, sym, "sell", int(sell_qty), clean_px,
                    )
                    odno = res.get("ODNO") or res.get("odno")
                    await db.update_order_intent(self.conn, intent_id, status="SUBMITTED", kis_order_no=odno)
                    await db.record_execution_telemetry(
                        self.conn, intent_id,
                        ack_price=float(clean_px if clean_px is not None else order.price),
                        ack_ts=time.time(), exchange_code="KRX",
                    )
                    self._orders_submitted_in_cycle += 1
                    await db.log_decision(
                        self.conn, cycle_id, sym,
                        cand.current_weight if cand else 0.0, cand.target_weight if cand else 0.0,
                        (cand.current_weight - cand.target_weight) if cand else 0.0,
                        cand.combined_dir if cand else "HOLD", "None",
                        "SELL", sell_qty, order.reason, intent_id, context=ctx,
                    )
                except TradingHalted as e:
                    logger.warning("[CashReserve] '%s' 국내 매도 보류(TradingHalted): %s", sym, e)
                    continue
                except KisApiError as e:
                    await db.update_order_intent(self.conn, intent_id, status="REJECTED")
                    await self.risk.record_order_rejection()
                    await db.log_decision(
                        self.conn, cycle_id, sym,
                        cand.current_weight if cand else 0.0, cand.target_weight if cand else 0.0,
                        0.0, "HOLD", "None", "SELL", sell_qty, f"현금확보 매도 거부: {e.msg1}",
                        intent_id, context=ctx,
                    )

