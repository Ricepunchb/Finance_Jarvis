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
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from core import db, discovery, discovery_sources, kis_domestic, portfolio_agent, proxy_mapping, rebalancer
from core.config import settings
from core.kis_client import AsyncKISClient
from core.utils.krx_calendar import is_krx_trading_day

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")

CHECK_INTERVAL_SEC = 60  # 정밀 스케줄링 폴링 주기 (1분) - 정각(09, 12, 15, 21시) 도달 시 즉시 트리거
REBALANCE_CHECK_INTERVAL_SEC = 3600  # 리밸런스 드리프트/뉴스 감성 검사 주기 (1시간)
STATE_DISCOVERY_TRIGGERED = "ai_rebalance_discovery_triggered_json"


class PortfolioScheduler:
    def __init__(self, client: Any):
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
                    await self._mark_decision(conn)
                    return
            if await self._cooldown_active(conn):
                return

            await db.set_state(conn, "last_rebalance_trigger_check_at", str(time.time()))

            if await self._periodic_due(conn):
                logger.info("AI 포트폴리오 에이전트: 정기 재검토 트리거")
                res = await portfolio_agent.propose_rebalance(
                    conn, client=self.client, trigger_type="SCHEDULED",
                    trigger_detail=f"{settings.AI_REBALANCE_PERIODIC_INTERVAL_DAYS}일 정기 재검토",
                )
                await self._maybe_auto_apply(conn, res)
                await self._mark_decision(conn)
                return

            discovery_detail = await self._discovery_trigger_detail(conn)
            if discovery_detail:
                logger.info(f"AI 포트폴리오 에이전트: 발굴 트리거 - {discovery_detail}")
                res = await portfolio_agent.propose_rebalance(
                    conn, client=self.client, trigger_type="DISCOVERY", trigger_detail=discovery_detail,
                )
                await self._maybe_auto_apply(conn, res)
                await self._mark_decision(conn)
                return

            drift_detail = await self._drift_trigger_detail(conn)
            if drift_detail:
                logger.info(f"AI 포트폴리오 에이전트: 드리프트 트리거 - {drift_detail}")
                res = await portfolio_agent.propose_rebalance(
                    conn, client=self.client, trigger_type="DRIFT", trigger_detail=drift_detail,
                )
                await self._maybe_auto_apply(conn, res)
                await self._mark_decision(conn)
                return

            news_detail = await self._news_event_trigger_detail(conn)
            if news_detail:
                logger.info(f"AI 포트폴리오 에이전트: 뉴스이벤트 트리거 - {news_detail}")
                res = await portfolio_agent.propose_rebalance(
                    conn, client=self.client, trigger_type="NEWS_EVENT", trigger_detail=news_detail,
                )
                await self._maybe_auto_apply(conn, res)
                await self._mark_decision(conn)
                return

            war_room_detail = await self._war_room_shift_trigger_detail(conn)
            if war_room_detail:
                logger.info(f"AI 포트폴리오 에이전트: 미래전략실 국면전환 트리거 - {war_room_detail}")
                res = await portfolio_agent.propose_rebalance(
                    conn, client=self.client, trigger_type="WAR_ROOM_SHIFT", trigger_detail=war_room_detail,
                )
                await self._maybe_auto_apply(conn, res)
                await self._mark_decision(conn)
        finally:
            await conn.close()

    async def _warm_shadow_cache(self, conn, now: datetime) -> None:
        """장 종료 후 점검당 한 종목씩 학습·매도 사후 비교용 확정 일봉을 채운다."""
        if self.is_meritz or 8 <= now.hour < 16:
            return
        train = settings.META_LABELING_MODE.lower() == "shadow"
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

    async def _auto_enabled(self, conn) -> bool:
        state = await db.get_state(conn, "ai_rebalance_auto_apply")
        return settings.AI_REBALANCE_AUTO_APPLY if state is None else state == "1"

    async def _maybe_auto_apply(self, conn, res: Optional[dict], *, retry: bool = True) -> None:
        if not res or res.get("status") != "PROPOSED" or not await self._auto_enabled(conn):
            return
        event_id = res["event_id"]
        try:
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
        await db.set_state(conn, "last_insight_schedule_slot", slot_key)
        try:
            await discovery_sources.refresh_dynamic_universe(conn, self.client, trigger_type="SCHEDULED")
            return True
        except Exception:
            logger.exception("AI 인사이트 & 동적 종목 발굴 갱신 실패 - 다음 tick에 재시도")
            return False

    async def _cooldown_active(self, conn) -> bool:
        raw = await db.get_state(conn, "ai_rebalance_last_decision_at")
        if raw is None:
            return False
        return (time.time() - float(raw)) < settings.AI_REBALANCE_MIN_INTERVAL_SEC

    async def _mark_decision(self, conn) -> None:
        await db.set_state(conn, "ai_rebalance_last_decision_at", str(time.time()))

    async def _periodic_due(self, conn) -> bool:
        raw = await db.get_state(conn, "ai_rebalance_last_scheduled_run_at")
        if raw is None:
            due = True
        else:
            elapsed_days = (time.time() - float(raw)) / 86400
            due = elapsed_days >= settings.AI_REBALANCE_PERIODIC_INTERVAL_DAYS
        if due:
            await db.set_state(conn, "ai_rebalance_last_scheduled_run_at", str(time.time()))
        return due

    async def _discovery_trigger_detail(self, conn) -> Optional[str]:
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
        recently_removed = set(
            await db.list_recently_removed_symbols(conn, settings.AI_REBALANCE_REMOVED_COOLDOWN_DAYS)
        )
        # [방안 2] 우수 발굴 시 쿨다운 즉시 면제 (고득점 발굴 시 신규 편입 후보 및 트리거 허용)
        high_score_exemptions = {
            e["symbol"]
            for e in cache.get("entries", [])
            if float(e.get("score") or 0.0) >= settings.AI_REBALANCE_DISCOVERY_TRIGGER_SCORE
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

        min_score = settings.AI_REBALANCE_DISCOVERY_TRIGGER_SCORE
        qualifying = []
        for e in cache.get("entries", []):
            sym = e.get("symbol")
            if not sym or sym not in enabled or sym in held_or_excluded or sym in triggered_map:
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

        if not qualifying:
            return None

        qualifying.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
        for e in qualifying:
            sym = e["symbol"]
            triggered_map[sym] = now
            if proxy_enabled:
                proxy_info = proxy_mapping.get_proxy_etf(sym)
                if proxy_info:
                    triggered_map[proxy_info["proxy_symbol"]] = now

        await db.set_state(conn, STATE_DISCOVERY_TRIGGERED, json.dumps(triggered_map, ensure_ascii=False))

        top = qualifying[0]
        angle_str = top.get("angle_label") or top.get("angle") or "복합"
        extra = f" 외 {len(qualifying) - 1}건" if len(qualifying) > 1 else ""
        return f"고득점 발굴 포착: {top['symbol']}({top.get('name', '')}) 점수 {float(top['score']):.2f} [{angle_str}]{extra}"

    async def _drift_trigger_detail(self, conn) -> Optional[str]:
        """국내 종목만 검사한다 - 해외는 환율까지 조회해야 해 이 저빈도 체크의 범위를
        벗어난다 (해외 종목의 드리프트는 정기(SCHEDULED) 트리거가 대신 커버한다)."""
        active_weights = await db.get_active_target_weights(conn)
        if not active_weights:
            return None
        symbol_info = await db.get_portfolio_symbol_info(conn)
        positions = await db.get_positions(conn)
        domestic_symbols = [
            s for s in active_weights
            if (symbol_info.get(s) or {}).get("market", "domestic") == "domestic"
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
            qty = float((positions.get(symbol) or {}).get("qty") or 0)
            current_weight = (qty * price) / total_equity
            target = active_weights[symbol]
            drift = rebalancer.compute_drift(current_weight, target, settings.REBALANCE_BAND_PCT)
            if not drift.in_band and abs(drift.drift) > (
                settings.REBALANCE_BAND_PCT + settings.AI_REBALANCE_DRIFT_TRIGGER_BUFFER_PCT
            ):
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
            "SELECT symbol, sentiment_signal FROM decision_log WHERE ts > ? "
            "AND sentiment_signal IS NOT NULL AND sentiment_signal != 'None' "
            "ORDER BY id DESC LIMIT 200",
            (since_ts,),
        )
        rows = await cur.fetchall()
        for row in rows:
            if row["symbol"] not in active_weights:
                continue
            try:
                parsed = ast.literal_eval(row["sentiment_signal"])
                strength = float(parsed.get("strength") or 0)
                direction = parsed.get("direction")
            except Exception:
                continue
            if strength >= settings.AI_REBALANCE_NEWS_TRIGGER_STRENGTH:
                return f"{row['symbol']} 뉴스감성 강도 {strength:.2f} ({direction})"
        return None

    async def _tick_meritz_overseas(self) -> None:
        """메리츠 해외주식 전용 리밸런싱 & 글로벌 유망 종목 발굴 틱.
        국내 종목 발굴(discovery) 및 KIS 원화 스케줄러를 완전 배제하고,
        미국장 5대 멀티팩터 종목 발굴 캐시 갱신 및 순수 USD 가용 예수금 유입(Inflow)/밴드 드리프트(±5%p)를 처리한다.
        """
        conn = await db.get_connection()
        try:
            # 1) 미국장 글로벌 유망 종목 발굴 스코어링 주기적 갱신 (내부 4시간 캐시 TTL 적용)
            try:
                from core.us_market.discovery import score_us_discovery_universe
                await score_us_discovery_universe(conn, force_refresh=False)
            except Exception as disc_err:
                logger.warning(f"미국장 발굴 엔진 백그라운드 스코어링 갱신 실패: {disc_err}")

            if await db.get_state(conn, "ai_rebalance_scheduler_enabled") != "1":
                return

            last_reb_check = await db.get_state(conn, "last_rebalance_trigger_check_at")
            if last_reb_check is not None and (time.time() - float(last_reb_check)) < REBALANCE_CHECK_INTERVAL_SEC:
                return

            await db.set_state(conn, "last_rebalance_trigger_check_at", str(time.time()))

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

            # 2) 미국장 3-Sleeve 이벤트 기반 Risk-Off 전환 감지 + 20거래일(≈28달력일) 정기 목표비중 갱신
            if getattr(settings, "US_THREE_SLEEVE_ENABLED", False):
                try:
                    last_3s_check_str = await db.get_state(conn, "us_3sleeve_last_regime_check_at")
                    last_3s_check = float(last_3s_check_str) if last_3s_check_str else 0.0
                    # 최소 4시간 간격으로 브레드스 국면 점검
                    if (time.time() - last_3s_check) >= 14400:
                        await db.set_state(conn, "us_3sleeve_last_regime_check_at", str(time.time()))
                        diag = await propose_us_sortino_optimal_weights(conn, client=self.client, apply_immediately=False)
                        cur_regime = str(diag.get("regime") or "")
                        prev_regime = await db.get_state(conn, STATE_US_LAST_REGIME)
                        last_3s_rebal_str = await db.get_state(conn, STATE_US_LAST_3SLEEVE_REBAL)
                        last_3s_rebal = float(last_3s_rebal_str) if last_3s_rebal_str else 0.0
                        rebal_days_cal = max(14, int(getattr(settings, "US_REBALANCE_TRADING_DAYS", 20) * 1.4))

                        regime_flipped = bool(prev_regime and cur_regime and prev_regime != cur_regime)
                        periodic_due = (time.time() - last_3s_rebal) >= (rebal_days_cal * 86400)

                        if regime_flipped or periodic_due:
                            trigger_lbl = f"국면 전환({prev_regime} -> {cur_regime})" if regime_flipped else f"{getattr(settings, 'US_REBALANCE_TRADING_DAYS', 20)}거래일 정기 갱신"
                            if is_auto:
                                # 실제 목표비중 리밸런싱 반영 (내부에서 텔레그램 리밸런싱 이벤트 알림 발송)
                                await propose_us_sortino_optimal_weights(conn, client=self.client, apply_immediately=True)
                                logger.info(f"🇺🇸 3-Sleeve 목표비중 자동 갱신 완료 ({trigger_lbl})")
                            else:
                                # 수동 모드에서는 단순 권고 텔레그램을 발송하지 않고 기준 상태만 기록
                                await db.set_state(conn, STATE_US_LAST_REGIME, cur_regime)
                                if periodic_due:
                                    await db.set_state(conn, STATE_US_LAST_3SLEEVE_REBAL, str(time.time()))
                        elif not prev_regime and cur_regime:
                            await db.set_state(conn, STATE_US_LAST_REGIME, cur_regime)
                except Exception as s3_err:
                    logger.warning(f"미국장 3-Sleeve 국면 점검 중 예외: {s3_err}")

            drift = await analyze_us_portfolio_drift(conn, client=self.client)
            plan = build_us_rebalance_plan(drift)

            if plan.items and plan.trigger_type in ("CASH_INFLOW", "BAND_DRIFT"):
                # 단순 계획 브리핑은 발송하지 않고, 실제 리밸런싱이 집행될 때(execute_us_rebalance_plan 내부)만 텔레그램 발송
                if is_auto:
                    exec_res = await execute_us_rebalance_plan(conn, plan, client=self.client)
                    logger.info(f"🇺🇸 메리츠 포트폴리오 스케줄러 자동 리밸런싱 집행 결과: {exec_res}")
        except Exception as e:
            logger.warning(f"메리츠 포트폴리오 스케줄러 틱 처리 중 예외: {e}")
        finally:
            await conn.close()

    async def _war_room_shift_trigger_detail(self, conn) -> Optional[str]:
        """[모드 2] 미래전략실 국면 악화 전환 또는 DEFCON<=2 격상 시 리밸런싱 트리거(briefing_id별 1회)."""
        try:
            from core.war_room.policy import load_active_war_room_policy, log_war_room_shadow_event

            is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
            prof_type = (
                "us_3sleeve"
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
                await db.set_state(conn, "war_room_last_shift_briefing_id", str(wr_policy.briefing_id))
                return wr_policy.rebalance_shift_reason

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

