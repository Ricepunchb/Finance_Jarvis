# core/portfolio_scheduler.py
"""AI 포트폴리오 에이전트의 백그라운드 트리거 루프.

TradingEngine과 완전히 독립적으로 동작한다 — 트레이딩 엔진이 꺼져 있어도(주말 리서치 등)
리밸런싱 제안 자체는 가능해야 하고, 서로 다른 장애 도메인(주/월 단위 LLM 호출 vs 30분
주문 실행 핫루프)을 한 루프에 섞지 않기 위함이다. `api/main.py`가 만든 공유
AsyncKISClient(engine.client)를 그대로 받아쓴다 — KIS는 토큰을 새로 발급할 때마다
카카오톡 알림을 보내므로, 별도 클라이언트를 새로 만들어 불필요한 토큰을 추가로
발급받지 않기 위함이다.

기본적으로 아무 것도 하지 않는다 - engine_state의 ai_rebalance_scheduler_enabled가
"1"일 때만 실제로 트리거를 검사한다 (기본값 꺼짐, 사용자가 명시적으로 켜야 함).
"""
import ast
import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from core import db, discovery, discovery_sources, kis_domestic, portfolio_agent, proxy_mapping, rebalance_policy, rebalancer
from core.ai_rebalance_guard import compute_effective_max_symbols
from core.config import settings
from core.kis_client import AsyncKISClient
from core.us_market import allocation
from core.utils.krx_calendar import is_krx_trading_day

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")

CHECK_INTERVAL_SEC = 60  # 정밀 스케줄링 폴링 주기 (1분) - 정각(09, 12, 15, 21시) 도달 시 즉시 트리거
REBALANCE_CHECK_INTERVAL_SEC = 3600  # 리밸런스 드리프트/뉴스 감성 검사 주기 (1시간)
STATE_DISCOVERY_TRIGGERED = "ai_rebalance_discovery_triggered_json"


@dataclass(frozen=True)
class RebalanceTrigger:
    kind: str
    detail: str
    briefing_id: str = ""
    symbols: tuple[str, ...] = ()


class PortfolioScheduler:
    def __init__(self, client: Any, cycle_lock=None, ws_connected=None):
        self.ws_connected = ws_connected
        self.cycle_lock = cycle_lock or asyncio.Lock()
        self.client = client
        self.is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
        self._shadow_cache_day = None
        self._shadow_attempts = {}
        self._stopped = True
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._stopped = False
        self._task = asyncio.create_task(self._run_forever())

    async def stop(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run_forever(self) -> None:
        while not self._stopped:
            try:
                await self._tick()
            except Exception:
                logger.exception("포트폴리오 스케줄러 tick 처리 중 예외 - 다음 tick으로 계속")
            try:
                await asyncio.sleep(CHECK_INTERVAL_SEC)
            except asyncio.CancelledError:
                return

    async def _tick(self) -> None:
        if self.is_meritz:
            # 메리츠 해외 계좌: 국내 종목 발굴(discovery) 및 KIS 원화 스케줄러 배제
            # 대신 미국장 순수 USD 자산배분 드리프트 & 달러 입금 리밸런싱을 전담 처리
            await self._tick_meritz_overseas()
            return

        conn = await db.get_connection()
        try:
            from core import isa_live
            if await isa_live.enabled(conn):
                return
            refreshed = await self._maybe_refresh_discovery(conn)
            try:
                await self._warm_shadow_cache(conn, datetime.now(KST))
            except Exception:
                logger.warning("섀도 일봉 캐시 갱신 실패", exc_info=True)

            # 리밸런싱 트리거(드리프트/뉴스/발굴) 검사는 1시간(3600초) 간격으로만 실행하여 불필요한 KIS 잔고 조회 방지.
            # 단, 방금 발굴 갱신이 실행된 직후(refreshed=True)에는 신규 고득점 발굴 종목을 즉시 평가하도록 스로틀을 건너뛴다.
            last_reb_check = await db.get_state(conn, "last_rebalance_trigger_check_at")
            if (
                not refreshed
                and last_reb_check is not None
                and (time.time() - float(last_reb_check)) < REBALANCE_CHECK_INTERVAL_SEC
            ):
                return

            if not await self._may_update_targets(conn):
                return
            if await db.get_state(conn, "ai_rebalance_scheduler_enabled") != "1":
                return
            retry = await db.get_state(conn, "ai_rebalance_recheck")
            if retry:
                # 충돌한 제안은 폐기하고 다음 정규 점검에서 한 번만 새로 평가한다.
                await db.set_state(conn, "ai_rebalance_recheck", "")
                if await self._auto_enabled(conn):
                    res = await portfolio_agent.propose_rebalance(
                        conn, client=self.client, trigger_type="RECHECK", trigger_detail=retry,
                    )
                    await self._maybe_auto_apply(conn, res, retry=False)
                    await self._mark_decision(conn, res)
                    return
            if await self._cooldown_active(conn):
                return

            if not await self._within_consolidation_window(conn):
                return

            await db.set_state(conn, "last_rebalance_trigger_check_at", str(time.time()))

            trigger = await self._next_trigger(conn)
            if not trigger:
                return
            logger.info("AI 포트폴리오 재검토 %s — %s", trigger.kind, trigger.detail)
            result = await portfolio_agent.propose_rebalance(
                conn, client=self.client, trigger_type=trigger.kind, trigger_detail=trigger.detail,
            )
            if not result or result.get("status") in {"FAILED", "ERROR"}:
                return
            if trigger.briefing_id:
                await db.set_state(conn, "war_room_last_shift_briefing_id", trigger.briefing_id)
            if trigger.kind == "SCHEDULED":
                await db.set_state(conn, "ai_rebalance_last_scheduled_run_at", str(time.time()))
            if trigger.symbols:
                await self._mark_discovery_triggered(conn, list(trigger.symbols))
            await self._maybe_auto_apply(conn, result)
            await self._mark_decision(conn, result)
            mode = (settings.AI_REBALANCE_PLAN_CONSOLIDATION_MODE or "immediate").strip().lower()
            if mode in ("pre_market_single", "weekly_pre_market"):
                today_key = datetime.now(KST).strftime("%Y-%m-%d")
                await db.set_state(conn, "ai_rebalance_consolidated_day", today_key)
                if rebalance_policy.classify_trigger(trigger.kind) == "OPPORTUNITY":
                    await db.set_state(conn, "ai_rebalance_consolidated_at", str(time.time()))
        finally:
            await conn.close()

    async def _within_consolidation_window(self, conn, *, now: Optional[datetime] = None) -> bool:
        """P1-1: 장 시작 전 단일 유효 계획 통합 모드 가드.
        기본 모드('immediate')에서는 기존 동작 그대로 항상 True를 반환한다.
        'pre_market_single'/'weekly_pre_market'에서는 정보 수집(발굴/뉴스)은 계속하되
        목표 비중 확정은 KRX 거래일 장 시작 전(08:00~08:55 KST) 하루 1회 윈도우로 통합한다.
        (weekly_pre_market의 주간/격주 간격 제한은 _next_trigger 내 SCHEDULED/DISCOVERY 정책에서
        처리하므로, DEFENSE 트랙은 주간 대기를 우회해 거래일 장 전에 즉시 대응할 수 있다.)
        """
        mode = (settings.AI_REBALANCE_PLAN_CONSOLIDATION_MODE or "immediate").strip().lower()
        if mode == "immediate":
            return True
        dt = now or datetime.now(KST)
        last_day = await db.get_state(conn, "ai_rebalance_consolidated_day")
        return rebalance_policy.is_in_pre_market_window(
            dt,
            trading_day=is_krx_trading_day(dt.date()),
            last_consolidated_day=last_day,
        )

    async def _next_trigger(self, conn) -> Optional[RebalanceTrigger]:
        """매매 위험에 영향을 주는 국면·뉴스를 정기 검토와 신규 발굴보다 먼저 확인한다."""
        shift = await self._war_room_shift_trigger_detail(conn)
        if shift:
            return shift
        news = await self._news_event_trigger_detail(conn)
        if news:
            return RebalanceTrigger("NEWS_EVENT", news)
        # 현금 확보 진행 중(ACTIVE)에는 상충되는 DRIFT/DISCOVERY 리밸런싱을 보류한다.
        if conn is not None:
            reserve_plan = await db.get_active_cash_reserve_plan(conn, market="domestic")
            if reserve_plan and reserve_plan.get("status") == "ACTIVE":
                return None
        if await self._periodic_due(conn):
            return RebalanceTrigger("SCHEDULED", f"{settings.AI_REBALANCE_PERIODIC_INTERVAL_DAYS}일 정기 재검토")
        drift = await self._drift_trigger_detail(conn)
        if drift:
            return RebalanceTrigger("DRIFT", drift)
        discovery = await self._discovery_trigger_detail(conn, mark_triggered=False)
        if discovery:
            detail, symbols = discovery
            return RebalanceTrigger("DISCOVERY", detail, symbols=tuple(symbols))
        return None

    async def _warm_shadow_cache(self, conn, now: datetime) -> None:
        """장 종료 후 점검당 한 종목씩 학습·매도 사후 비교용 확정 일봉을 채운다."""
        if self.is_meritz or 8 <= now.hour < 16:
            return
        train = settings.META_LABELING_MODE.lower() in ("shadow", "active")
        compare = settings.KR_SELL_SHADOW_ENABLED
        if not train and not compare:
            return
        day = now.date() - timedelta(days=int(now.hour < 8))
        while not is_krx_trading_day(day):
            day -= timedelta(days=1)
        if self._shadow_cache_day == day or await db.get_state(conn, "engine_running") != "1":
            return
        if await db.get_state(conn, "kill_switch_active") == "1":
            return

        from core.backtest.data import HistoricalDataManager

        symbols = set()
        if train:
            info = await db.get_portfolio_symbol_info(conn)
            symbols.update(s for s, w in (await db.get_active_target_weights(conn)).items()
                           if w > 0 and info.get(s, {}).get("market") == "domestic")
            if symbols:
                symbols.add(settings.MARKET_REGIME_DOMESTIC_BENCHMARK)
        training = symbols.copy()
        if compare:
            rows = await conn.execute(
                "SELECT symbol,context_json FROM decision_log WHERE ts>=? AND intent_id IS NOT NULL "
                "AND context_json LIKE '%kr_sell_shadow%'", ((now - timedelta(days=16)).timestamp(),),
            )
            for row in await rows.fetchall():
                symbols.add(row["symbol"])
                symbols.update(json.loads(row["context_json"])["kr_sell_shadow"].get("candidates", []))

        for symbol in sorted(symbols):
            key = f"kr_shadow_cache:{symbol}"
            if await db.get_state(conn, key) == day.isoformat():
                continue
            # 실패 종목은 뒤로 미루고 하루 최대 두 번만 조회한다.
            attempts, last = self._shadow_attempts.get((day, symbol), (0, 0))
            if attempts >= 2 or now.timestamp() - last < 1800:
                continue
            self._shadow_attempts[(day, symbol)] = attempts + 1, now.timestamp()
            lookback = 540 if symbol in training else 20
            start = (day - timedelta(days=lookback)).isoformat()
            cached = await db.get_backtest_bars(conn, symbol, "domestic", start, day.isoformat())
            if cached and (len(cached) >= 200 or symbol not in training):
                start = cached[-1]["date"]
            manager = HistoricalDataManager(conn, self.client)
            if await manager.refresh_domestic_closes(symbol, start, day.isoformat()):
                await db.set_state(conn, key, day.isoformat())
                self._shadow_attempts.pop((day, symbol), None)
            return
        self._shadow_attempts = {k: v for k, v in self._shadow_attempts.items() if k[0] == day}
        if all(n >= 2 for n, _ in self._shadow_attempts.values()):
            self._shadow_cache_day = day

    async def _may_update_targets(self, conn):
        import os
        owner = await db.get_state(conn, "pid")
        if owner and owner != str(os.getpid()):
            return False
        return (await db.get_state(conn, "engine_running") == "1"
                and await db.get_state(conn, "manual_resume_required") != "1"
                and await db.get_state(conn, "kill_switch_active") != "1")

    async def _auto_enabled(self, conn) -> bool:
        state = await db.get_state(conn, "ai_rebalance_auto_apply")
        return settings.AI_REBALANCE_AUTO_APPLY if state is None else state == "1"

    async def _maybe_auto_apply(self, conn, res: Optional[dict], *, retry: bool = True) -> None:
        if not res or res.get("status") != "PROPOSED" or not await self._auto_enabled(conn):
            return
        event_id = res["event_id"]
        try:
            if await self._may_update_targets(conn):
                await db.apply_rebalance_event(conn, event_id, True, "auto_apply", client=self.client)
        except db.RebalanceConflict as exc:
            logger.warning("AI 리밸런싱 #%s 승인 보류 (%s)", event_id, exc)
            event = await db.get_rebalance_event(conn, event_id)
            if retry and event and event["status"] == "BLOCKED":
                await db.set_state(conn, "ai_rebalance_recheck", f"#{event_id} 승인 충돌. {exc}")

    async def _maybe_refresh_discovery(self, conn) -> bool:
        """AI 인사이트 및 종목 발굴을 정기 스케줄(아침 9시, 오후 12시, 오후 3시, 오후 9시 KST)에 맞춰 자동 실행한다."""
        if not settings.DISCOVERY_DYNAMIC_ENABLED and not settings.INSIGHT_ENABLED:
            return False

        now_kst = datetime.now(tz=KST)
        schedule_hours = getattr(settings, "INSIGHT_SCHEDULE_HOURS_KST", [9, 12, 15, 21])
        if now_kst.hour not in schedule_hours:
            return False

        # 당일 해당 시각 슬롯(예: '20261023_09')에 이미 실행되었는지 검사 (동일 슬롯 중복 실행 방지)
        slot_key = f"{now_kst.strftime('%Y%m%d')}_{now_kst.hour:02d}"
        last_slot = await db.get_state(conn, "last_insight_schedule_slot")
        if last_slot == slot_key:
            return False

        logger.info(
            f"AI 인사이트 & 발굴 정기 스케줄러 트리거 ({now_kst.strftime('%Y-%m-%d %H:%M:%S')} KST, 슬롯={slot_key})"
        )
        try:
            await discovery_sources.refresh_dynamic_universe(conn, self.client, trigger_type="SCHEDULED")
            await db.set_state(conn, "last_insight_schedule_slot", slot_key)
            return True
        except Exception:
            logger.exception("AI 인사이트 & 동적 종목 발굴 갱신 실패 - 다음 tick에 재시도")
            return False

    async def _cooldown_active(self, conn) -> bool:
        mode = (settings.AI_REBALANCE_PLAN_CONSOLIDATION_MODE or "immediate").strip().lower()
        if mode in ("pre_market_single", "weekly_pre_market"):
            # 통합 윈도우 모드는 거래일 장 전(08:00~08:55 KST) 1회 실행을 ai_rebalance_consolidated_day/at으로
            # 직접 통제하므로, 24시간 초 단위 쿨다운으로 인한 윈도우 밀림·누락을 방지한다.
            return False
        raw = await db.get_state(conn, "ai_rebalance_last_decision_at")
        if raw is None:
            return False
        return (time.time() - float(raw)) < settings.AI_REBALANCE_MIN_INTERVAL_SEC

    async def _mark_decision(self, conn, result) -> None:
        if not result or result.get("status") in {"FAILED", "ERROR"}:
            return
        await db.set_state(conn, "ai_rebalance_last_decision_at", str(time.time()))

    async def _periodic_due(self, conn) -> bool:
        raw = await db.get_state(conn, "ai_rebalance_last_scheduled_run_at")
        last_ts = float(raw) if raw is not None else None
        mode = (settings.AI_REBALANCE_PLAN_CONSOLIDATION_MODE or "immediate").strip().lower()
        return rebalance_policy.is_periodic_due(
            now_ts=time.time(),
            last_scheduled_ts=last_ts,
            interval_days=settings.AI_REBALANCE_PERIODIC_INTERVAL_DAYS,
            margin_days=0.5 if mode == "weekly_pre_market" else 0.0,
        )

    async def _compute_portfolio_capacity(
        self, conn, active_weights: dict[str, float]
    ) -> Optional[rebalance_policy.PortfolioCapacity]:
        """DISCOVERY 단독 트리거의 무퇴출 편입 가능 여부를 판단할 계좌 수용력을 조회한다."""
        if self.client is None or self.is_meritz:
            return None
        try:
            balance = await kis_domestic.get_balance(self.client)
            summary = balance.get("summary") or {}
            total_equity = float(summary.get("nass_amt") or 0)
            if total_equity <= 0:
                return None
            # 주문 가능 현금 우선, 없으면 예수금 총액(dnca_tot_amt)으로 계산하되 유보 현금은 차감
            raw_cash = summary.get("dnca_tot_amt")
            cash = float(raw_cash) if raw_cash not in (None, "") else 0.0
            reserve_plan = await db.get_active_cash_reserve_plan(conn, market="domestic")
            if reserve_plan:
                cash = max(0.0, cash - float(reserve_plan.get("target_cash_amount") or 0.0))
            cash_ratio = max(0.0, min(1.0, cash / total_equity))
            active_count = sum(1 for w in active_weights.values() if (w or 0.0) > 0)
            eff_max = compute_effective_max_symbols(
                settings.AI_REBALANCE_MAX_PORTFOLIO_SYMBOLS,
                total_equity,
                settings.AI_REBALANCE_MIN_POSITION_VALUE_KRW,
                settings.AI_REBALANCE_MIN_PORTFOLIO_SYMBOLS_FLOOR,
            )
            return rebalance_policy.PortfolioCapacity(
                active_symbol_count=active_count,
                max_symbols=eff_max,
                cash_ratio=cash_ratio,
                min_slot_weight=settings.AI_REBALANCE_MIN_SYMBOL_WEIGHT_PCT,
            )
        except Exception:
            logger.debug("포트폴리오 수용력 조회 실패 - 보수적 폴백", exc_info=True)
            return None

    async def _mark_discovery_triggered(self, conn, symbols: list[str]) -> None:
        if not symbols:
            return
        now = time.time()
        raw = await db.get_state(conn, STATE_DISCOVERY_TRIGGERED)
        try:
            triggered_map = json.loads(raw) if raw else {}
        except Exception:
            triggered_map = {}
        cutoff = now - 7 * 86400
        triggered_map = {k: float(v) for k, v in triggered_map.items() if float(v) >= cutoff}
        for sym in symbols:
            triggered_map[sym] = now
        await db.set_state(conn, STATE_DISCOVERY_TRIGGERED, json.dumps(triggered_map, ensure_ascii=False))

    async def _discovery_trigger_detail(self, conn, *, mark_triggered: bool = True):
        """신선한 발굴 캐시에서 아직 보유하지 않았고 최근 트리거된 적 없는 고득점(>= AI_REBALANCE_DISCOVERY_TRIGGER_SCORE)
        우량 후보가 출현했을 때 정기 주기를 기다리지 않고 즉시 리밸런싱을 트리거한다 (KIS 호출 없음)."""
        active_weights = await db.get_active_target_weights(conn)
        if not active_weights:
            return None

        cache = await discovery.load_scored_cache(conn)
        if not cache:
            return None
        now = time.time()
        scored_at = float(cache.get("scored_at") or 0.0)
        if (now - scored_at) >= settings.DISCOVERY_SHORTLIST_TTL_HOURS * 3600:
            return None

        enabled = {c["symbol"] for c in await db.list_candidate_universe(conn)}
        entries = list(cache.get("entries", []))
        try:
            entries = await discovery.apply_conviction(conn, entries)
        except Exception:
            logger.debug("DISCOVERY 트리거 숙성도 조회 실패 - 기본 점수 유지", exc_info=True)

        recently_removed = set(
            await db.list_recently_removed_symbols(conn, settings.AI_REBALANCE_REMOVED_COOLDOWN_DAYS)
        )
        min_score = settings.AI_REBALANCE_DISCOVERY_TRIGGER_SCORE
        # 쿨다운 면제는 다일 숙성(is_matured=True)까지 통과한 고득점 지속 종목에만 부여한다.
        high_score_exemptions = {
            e["symbol"]
            for e in entries
            if e.get("is_matured", False) and float(e.get("score") or 0.0) >= min_score
        }
        recently_removed -= high_score_exemptions
        active_held = {s for s, w in active_weights.items() if (w or 0.0) > 0}
        held_or_excluded = active_held | recently_removed
        proxy_enabled = await portfolio_agent.get_effective_proxy_trading(conn)

        expiry_sec = settings.AI_REBALANCE_PERIODIC_INTERVAL_DAYS * 86400
        raw_trig = await db.get_state(conn, STATE_DISCOVERY_TRIGGERED)
        try:
            triggered_map = json.loads(raw_trig) if raw_trig else {}
        except Exception:
            triggered_map = {}
        triggered_map = {
            s: float(ts) for s, ts in triggered_map.items() if (now - float(ts)) < expiry_sec
        }

        qualifying = []
        for e in entries:
            sym = e.get("symbol")
            if not sym or sym not in enabled or sym in held_or_excluded or sym in triggered_map:
                continue
            if not e.get("is_matured", False):
                continue
            if proxy_enabled:
                proxy_info = proxy_mapping.get_proxy_etf(sym)
                if proxy_info and (
                    proxy_info["proxy_symbol"] in held_or_excluded
                    or proxy_info["proxy_symbol"] in triggered_map
                ):
                    continue
            score = float(e.get("score") or 0.0)
            if score >= min_score:
                qualifying.append(e)

        mode = (settings.AI_REBALANCE_PLAN_CONSOLIDATION_MODE or "immediate").strip().lower()
        capacity = (
            await self._compute_portfolio_capacity(conn, active_weights)
            if (qualifying and settings.AI_REBALANCE_DISCOVERY_REQUIRE_OPEN_SLOT and mode in ("pre_market_single", "weekly_pre_market"))
            else None
        )
        gate = rebalance_policy.evaluate_trigger_gate(
            kind="DISCOVERY",
            consolidation_mode=mode,
            capacity=capacity,
            require_open_slot_for_discovery=settings.AI_REBALANCE_DISCOVERY_REQUIRE_OPEN_SLOT,
            has_matured_candidate=bool(qualifying),
        )
        if not gate.allowed:
            if qualifying:
                logger.info("DISCOVERY 단독 트리거 보류: %s", gate.reason)
            return None

        qualifying.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
        mark_syms: list[str] = []
        for e in qualifying:
            sym = e["symbol"]
            mark_syms.append(sym)
            if proxy_enabled:
                proxy_info = proxy_mapping.get_proxy_etf(sym)
                if proxy_info:
                    mark_syms.append(proxy_info["proxy_symbol"])

        if mark_triggered:
            await self._mark_discovery_triggered(conn, mark_syms)

        top = qualifying[0]
        angle_str = top.get("angle_label") or top.get("angle") or "복합"
        extra = f" 외 {len(qualifying) - 1}건" if len(qualifying) > 1 else ""
        detail = f"고득점 발굴 포착: {top['symbol']}({top.get('name', '')}) 점수 {float(top['score']):.2f} [{angle_str}]{extra}"
        return detail if mark_triggered else (detail, mark_syms)

    async def _reached_weight_floor(self, conn, symbol: str, floor: float) -> bool:
        """현재 목표 승인과 최근 진입 이후에 밴드 하단 이상을 관측했는지 확인한다."""
        # NO_OP는 current_weight 컬럼을 비우고 context_json에 관측 비중을 남긴다.
        cur = await conn.execute(
            """
            SELECT 1 FROM active_target_weights a
            JOIN positions p ON p.symbol = a.symbol
            JOIN decision_log d ON d.symbol = a.symbol
            WHERE a.symbol = ? AND p.qty > 0
              AND d.ts >= MAX(a.approved_at, COALESCE(p.entry_opened_at, 0))
              AND COALESCE(d.current_weight,
                    CASE WHEN json_valid(d.context_json)
                         THEN CAST(json_extract(d.context_json, '$.current_weight') AS REAL)
                    END) >= ?
            LIMIT 1
            """,
            (symbol, round(floor, 12)),
        )
        return await cur.fetchone() is not None

    async def _drift_trigger_detail(self, conn) -> Optional[str]:
        """국내 종목만 검사한다 - 해외는 환율까지 조회해야 해 이 저빈도 체크의 범위를
        벗어난다 (해외 종목의 드리프트는 정기(SCHEDULED) 트리거가 대신 커버한다)."""
        active_weights = await db.get_active_target_weights(conn)
        if not active_weights:
            return None
        symbol_info = await db.get_portfolio_symbol_info(conn)
        positions = await db.get_positions(conn)
        # 진입 대기와 편출 후 청산 대기는 매매 엔진이 처리한다.
        domestic_symbols = [
            s for s, target in active_weights.items()
            if target > 0 and float(positions.get(s, {}).get("qty") or 0) > 0
            and symbol_info.get(s, {}).get("market", "domestic") == "domestic"
        ]
        if not domestic_symbols:
            return None

        try:
            balance = await kis_domestic.get_balance(self.client)
        except Exception:
            logger.exception("드리프트 트리거 확인 중 잔고조회 실패 - 이번 tick은 건너뜀")
            return None
        total_equity = float(balance["summary"].get("nass_amt") or 0)
        if total_equity <= 0:
            return None

        for symbol in domestic_symbols:
            try:
                price_info = await kis_domestic.get_price(self.client, symbol)
                price = float(price_info.get("stck_prpr") or 0)
            except Exception:
                continue
            if price <= 0:
                continue
            qty = float(positions[symbol]["qty"])
            current_weight = (qty * price) / total_equity
            target = active_weights[symbol]
            drift = rebalancer.compute_drift(current_weight, target, settings.REBALANCE_BAND_PCT)
            threshold = drift.band + settings.AI_REBALANCE_DRIFT_TRIGGER_BUFFER_PCT
            exceeds_threshold = round(abs(drift.drift), 12) > round(threshold, 12)
            if drift.in_band or not exceeds_threshold:
                continue
            # 분할 매수 중인 저비중은 허용한다. 밴드에 도달한 뒤 다시 이탈하면 재검토한다.
            if drift.required_direction == "BUY" and not await self._reached_weight_floor(
                conn, symbol, drift.edge_weight(),
            ):
                continue
            return f"{symbol} 드리프트 {drift.drift:+.1%} (목표 {target:.1%}, 현재 {current_weight:.1%})"
        return None

    async def _news_event_trigger_detail(self, conn) -> Optional[str]:
        """TradingEngine이 30분 사이클마다 이미 계산해 decision_log에 남긴 뉴스감성을
        재사용한다 - 별도 뉴스 폴링 인프라를 새로 만들지 않는다."""
        active_weights = await db.get_active_target_weights(conn)
        if not active_weights:
            return None
        raw = await db.get_state(conn, "ai_rebalance_last_decision_at")
        since_ts = float(raw) if raw is not None else (time.time() - 86400)

        cur = await conn.execute(
            "SELECT symbol, sentiment_signal, context_json FROM decision_log WHERE ts > ? "
            "ORDER BY id DESC LIMIT 300",
            (since_ts,),
        )
        rows = await cur.fetchall()
        for row in rows:
            if row["symbol"] not in active_weights:
                continue
            parsed = None
            raw_sent = row["sentiment_signal"]
            if raw_sent and raw_sent not in ("None", "N/A"):
                try:
                    parsed = ast.literal_eval(raw_sent)
                except Exception:
                    parsed = None
            # NO_OP(예: news_veto) 행은 sentiment_signal 컬럼이 'N/A'이고 context_json 안에 실제 dict가 들어있다.
            if not isinstance(parsed, dict) and row["context_json"]:
                try:
                    ctx = json.loads(row["context_json"])
                    cand_sent = ctx.get("sentiment_signal")
                    if isinstance(cand_sent, dict):
                        parsed = cand_sent
                except Exception:
                    parsed = None
            if not isinstance(parsed, dict):
                continue
            try:
                strength = float(parsed.get("strength") or 0)
                direction = parsed.get("direction")
            except Exception:
                continue
            if strength >= settings.AI_REBALANCE_NEWS_TRIGGER_STRENGTH:
                return f"{row['symbol']} 뉴스감성 강도 {strength:.2f} ({direction})"
        return None

    async def _report_us_block(self, conn, reason):
        """Keep the dashboard current and alert once per uninterrupted block."""
        from core.us_market.notifier import notify_rebalance_event
        key = "us_rebalance_block"
        last = await db.get_state(conn, key)
        if not reason and not last:
            return
        previous = json.loads(last) if last else {}
        same = previous.get("reason") == reason
        now = time.time()
        if same and (previous.get("sent") or now - previous["at"] < 900):
            return
        if not reason:
            await db.set_state(conn, key, "")
            return
        logger.warning("미국 자동 리밸런싱 보류 %s", reason)
        state = dict(reason=reason, at=now, sent=False)
        await db.set_state(conn, key, json.dumps(state))
        ok, _ = await notify_rebalance_event(title="미국 자동 리밸런싱 보류", summary=reason,
                                             profile=settings.PROFILE_NAME)
        if ok:
            state["sent"] = True
            await db.set_state(conn, key, json.dumps(state))

    async def _tick_meritz_overseas(self) -> None:
        """메리츠 해외주식 전용 리밸런싱 & 글로벌 유망 종목 발굴 틱.
        국내 종목 발굴(discovery) 및 KIS 원화 스케줄러를 완전 배제하고,
        미국장 5대 멀티팩터 종목 발굴 캐시 갱신 및 순수 USD 가용 예수금 유입(Inflow)/밴드 드리프트(±5%p)를 처리한다.
        """
        block = None
        conn = await db.get_connection()
        try:
            # 1) 미국장 글로벌 유망 종목 발굴 스코어링 주기적 갱신 (내부 4시간 캐시 TTL 적용)
            try:
                from core.us_market.discovery import score_us_discovery_universe
                from core.us_market.evolution import refresh_evolution
                snapshot = await score_us_discovery_universe(conn, force_refresh=False)
                async with self.cycle_lock:
                    await refresh_evolution(conn, snapshot, time.time(),
                                            allow_apply=await self._may_update_targets(conn), client=self.client)
            except Exception as disc_err:
                logger.warning(f"미국장 발굴 엔진 백그라운드 스코어링 갱신 실패: {disc_err}")

            if not await self._may_update_targets(conn):
                return
            if await db.get_state(conn, "ai_rebalance_scheduler_enabled") != "1":
                return

            from core.us_market.client import get_us_market_status
            market_open = get_us_market_status().get("is_regular_open")
            last_reb_check = await db.get_state(conn, "last_rebalance_trigger_check_at")
            if last_reb_check is not None and (time.time() - float(last_reb_check)) < REBALANCE_CHECK_INTERVAL_SEC:
                return

            # Closed hours must not consume the next regular-session execution slot.
            from core.us_market.rebalance import (
                STATE_US_LAST_3SLEEVE_REBAL,
                STATE_US_LAST_REGIME,
                analyze_us_portfolio_drift,
                build_us_rebalance_plan,
                execute_us_rebalance_plan,
                propose_us_sortino_optimal_weights,
            )

            # 자동 적용 모드 확인
            is_auto = settings.AI_REBALANCE_AUTO_APPLY
            state_val = await db.get_state(conn, "ai_rebalance_auto_apply")
            if state_val is not None:
                is_auto = (state_val == "1")

            # 미국 시장 국면 전환과 실제 거래 세션 기준으로 목표 비중을 갱신한다.
            if settings.us_allocation_enabled:
                try:
                    last_3s_check_str = await db.get_state(conn, "us_3sleeve_last_regime_check_at")
                    last_3s_check = float(last_3s_check_str) if last_3s_check_str else 0.0
                    # 최소 4시간 간격으로 브레드스 국면 점검
                    if (time.time() - last_3s_check) >= 14400:
                        diag = await propose_us_sortino_optimal_weights(conn, client=self.client, apply_immediately=False)
                        cur_regime = str(diag.get("regime") or "")
                        prev_regime = await db.get_state(conn, STATE_US_LAST_REGIME)
                        if settings.US_CORE_SGOV_ENABLED and prev_regime:
                            # A strategy rename alone must not trigger a rebalance.
                            prev_regime = prev_regime.replace("THREE_SLEEVE_", "CORE_SGOV_", 1)
                        last_3s_rebal_str = await db.get_state(conn, STATE_US_LAST_3SLEEVE_REBAL)
                        last_3s_rebal = float(last_3s_rebal_str) if last_3s_rebal_str else 0.0

                        regime_flipped = bool(prev_regime and cur_regime and prev_regime != cur_regime)
                        periodic_due = allocation.rebalance_due(
                            last_3s_rebal, time.time(), settings.US_REBALANCE_TRADING_DAYS)

                        if regime_flipped or periodic_due:
                            trigger_lbl = f"국면 전환({prev_regime} -> {cur_regime})" if regime_flipped else f"{getattr(settings, 'US_REBALANCE_TRADING_DAYS', 20)}거래일 정기 갱신"
                            if is_auto and await self._may_update_targets(conn):
                                # 실제 목표비중 리밸런싱 반영 (내부에서 텔레그램 리밸런싱 이벤트 알림 발송)
                                if allocation.enabled():
                                    async with self.cycle_lock:
                                        if not await allocation.automatic(conn) or not await self._may_update_targets(conn):
                                            return
                                        if not cur_regime or not diag.get("full_weights"):
                                            raise ValueError("미국 국면 또는 목표 누락")
                                        await allocation.apply_targets(conn, diag["full_weights"], diag["prior_weights"], cur_regime)
                                else:
                                    await propose_us_sortino_optimal_weights(conn, client=self.client, apply_immediately=True)
                                logger.info(f"🇺🇸 미국 목표비중 자동 갱신 완료 ({trigger_lbl})")
                            elif not allocation.enabled():
                                # 수동 모드에서는 단순 권고 텔레그램을 발송하지 않고 기준 상태만 기록
                                await db.set_state(conn, STATE_US_LAST_REGIME, cur_regime)
                                if periodic_due:
                                    await db.set_state(conn, STATE_US_LAST_3SLEEVE_REBAL, str(time.time()))
                        elif not prev_regime and cur_regime:
                            await db.set_state(conn, STATE_US_LAST_REGIME, cur_regime)
                        await db.set_state(conn, "us_3sleeve_last_regime_check_at", str(time.time()))
                except Exception as s3_err:
                    logger.warning(f"미국장 국면 점검 중 예외: {s3_err}")

            if not market_open:
                return
            async with self.cycle_lock:
                if not await self._may_update_targets(conn) or not get_us_market_status().get("is_regular_open"):
                    return
                if allocation.enabled():
                    reasons = await allocation.ledger_blocks(conn)
                    if reasons:
                        block = ", ".join(reasons)
                        return
                if allocation.enabled() and settings.ENABLE_WEBSOCKET:
                    from core.risk import RiskManager
                    if not (self.ws_connected and self.ws_connected()) and not await RiskManager(conn).is_ws_healthy():
                        block = "체결 통신 확인 대기 중"
                        return
                drift = await analyze_us_portfolio_drift(conn, client=self.client, persist_cash_baseline=True)
                plan = build_us_rebalance_plan(drift)
                if plan.status == "BLOCKED":
                    block = plan.warning or "잔고와 주문가능액 확인 필요"
                    return
                await db.set_state(conn, "last_rebalance_trigger_check_at", str(time.time()))
                if (plan.items and plan.trigger_type in ("CASH_INFLOW", "BAND_DRIFT", "DEFICIT_REBALANCE")
                        and is_auto and await allocation.automatic(conn)):
                    result = await execute_us_rebalance_plan(conn, plan, client=self.client, require_market_open=True)
                    logger.info("메리츠 자동 리밸런싱 %s", result["status"])
                    if result["status"] == "BLOCKED":
                        block = result.get("message") or "주문 검증 실패"
                        return
                block = ""
        except Exception as e:
            logger.warning(f"메리츠 포트폴리오 스케줄러 틱 처리 중 예외: {e}")
        finally:
            try:
                if block is not None:
                    await self._report_us_block(conn, block)
            finally:
                await conn.close()

    async def _war_room_shift_trigger_detail(self, conn) -> Optional[RebalanceTrigger]:
        """[모드 2] 미래전략실 국면 악화 전환 또는 DEFCON<=2 격상 시 리밸런싱 트리거(briefing_id별 1회)."""
        try:
            from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

            is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
            prof_type = (
                ("us_core_sgov" if settings.US_CORE_SGOV_ENABLED else "us_3sleeve")
                if is_meritz
                else (
                    "isa_accumulation"
                    if (settings.PROFILE_NAME == "isa" or getattr(settings, "ACCUMULATION_MODE", False))
                    else "kr_swing"
                )
            )
            wr_policy = await load_active_war_room_policy(profile_type=prof_type)
            if wr_policy.is_stale or not wr_policy.rebalance_shift_recommended or not wr_policy.briefing_id:
                return None

            last_bid = await db.get_state(conn, "war_room_last_shift_briefing_id")
            if last_bid == str(wr_policy.briefing_id):
                return None

            if wr_policy.is_active_mode2:
                return RebalanceTrigger("WAR_ROOM_SHIFT", wr_policy.rebalance_shift_reason, str(wr_policy.briefing_id))

            if wr_policy.is_shadow:
                await db.set_state(conn, "war_room_last_shift_briefing_id", str(wr_policy.briefing_id))
                await log_war_room_shadow_event(
                    profile=settings.PROFILE_NAME,
                    integration_mode="shadow",
                    stage="MODE2_SHIFT",
                    rule_name="WAR_ROOM_SHIFT_TRIGGER",
                    symbol="PORTFOLIO",
                    market="KR",
                    baseline_action="정기 주기 대기",
                    war_room_action="즉시 방어 리밸런싱 기안",
                    defcon_level=wr_policy.defcon_level,
                    regime=wr_policy.current_regime,
                    reason=wr_policy.rebalance_shift_reason,
                )
        except Exception:
            logger.debug("미래전략실 국면전환 트리거 확인 생략", exc_info=True)
        return None

