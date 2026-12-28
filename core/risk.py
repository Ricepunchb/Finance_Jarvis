# core/risk.py
"""리스크 관리 및 서킷브레이커 대체 게이트.

이 모듈이 내리는 판단은 전부 "의심스러우면 멈춘다" 방향으로만 편향되어야 한다.
자동 재개(re-enable)는 존재하지 않으며, kill-switch 해제는 항상 사람이 명시적으로
UI에서 조작해야 한다 (자동 복구가 아직 이상한 시장에 캐치업 주문을 쏟아내는
사고를 막기 위함).
"""
import time
from datetime import datetime
from typing import Dict, Optional
from zoneinfo import ZoneInfo

import aiosqlite

from core import db
from core.config import settings

KST = ZoneInfo("Asia/Seoul")
NEW_YORK = ZoneInfo("America/New_York")

# 관심 종목 중 이 비율 이상이 동시에 VI/거래정지 상태면 시장전체 이상으로 간주한다.
# (KIS에는 KOSPI 지수 단위 서킷브레이커 API가 없어 이것이 유일한 대체 신호)
MARKET_WIDE_HALT_BREADTH_THRESHOLD = 0.35


class RiskManager:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn

    # --- kill switch (수동 + 자동 트립, 해제는 항상 수동) ---

    async def is_kill_switch_active(self) -> bool:
        return await db.get_state(self.conn, "kill_switch_active") == "1"

    async def trip_kill_switch(self, reason: str) -> None:
        await db.set_state(self.conn, "kill_switch_active", "1")
        await db.set_state(self.conn, "kill_switch_reason", reason)

    async def clear_kill_switch(self) -> None:
        """사람이 UI에서 명시적으로 호출해야 한다. 엔진 내부에서 스스로 호출하지 않는다."""
        await db.set_state(self.conn, "kill_switch_active", "0")
        await db.set_state(self.conn, "kill_switch_reason", "")

    # --- 시장전체 이상 감지 (VI 확산 휴리스틱) ---

    async def check_market_wide_halt_breadth(self, halted_count: int, watched_count: int) -> bool:
        """관심종목 중 halted_count/watched_count가 임계치를 넘으면 kill switch를 트립한다."""
        if watched_count == 0:
            return False
        breadth = halted_count / watched_count
        if breadth >= MARKET_WIDE_HALT_BREADTH_THRESHOLD:
            await self.trip_kill_switch(
                f"관심종목의 {breadth:.0%}가 동시에 VI/거래정지 상태 — 시장전체 이상 의심"
            )
            return True
        return False

    async def record_order_rejection(self) -> None:
        """짧은 시간 내 주문거부가 몰리면(여러 종목) 시장전체 이상의 독립적 신호로 취급."""
        now = time.time()
        raw = await db.get_state(self.conn, "recent_rejections")
        timestamps = [float(t) for t in raw.split(",")] if raw else []
        timestamps = [t for t in timestamps if now - t < 60] + [now]
        await db.set_state(self.conn, "recent_rejections", ",".join(str(t) for t in timestamps))
        if len(timestamps) >= 3:
            await self.trip_kill_switch("60초 내 주문거부 3회 이상 — 시장전체 이상 의심")

    # --- 체결통보 웹소켓 staleness 게이트 ---

    async def is_ws_healthy(self) -> bool:
        if not settings.ENABLE_WEBSOCKET:
            return True
        raw = await db.get_state(self.conn, "last_ws_message_at")
        if raw is None:
            return False
        return (time.time() - float(raw)) <= settings.WS_STALENESS_THRESHOLD_SEC

    async def mark_ws_message_received(self) -> None:
        await db.set_state(self.conn, "last_ws_message_at", str(time.time()))

    # --- 쿨다운 ---

    async def is_cooldown_active(self, symbol: str) -> bool:
        now = time.time()
        cur = await self.conn.execute(
            "SELECT created_at FROM order_intents WHERE symbol = ? ORDER BY created_at DESC LIMIT 1",
            (symbol,),
        )
        row = await cur.fetchone()
        if row is not None and (now - row["created_at"]) < settings.ORDER_COOLDOWN_SEC:
            return True

        # 손절(STOP_LOSS) 발생 종목은 역추세 연속 손절(Whipsaw) 방지를 위해 STOP_LOSS_COOLDOWN_DAYS 동안 재진입 차단
        if settings.STOP_LOSS_COOLDOWN_DAYS > 0:
            sl_cutoff = now - (settings.STOP_LOSS_COOLDOWN_DAYS * 86400)
            sl_cur = await self.conn.execute(
                "SELECT 1 FROM order_intents WHERE symbol = ? AND reason = 'STOP_LOSS' "
                "AND created_at >= ? AND EXISTS(SELECT 1 FROM fills f WHERE f.intent_id=order_intents.intent_id) LIMIT 1",
                (symbol, sl_cutoff),
            )
            if await sl_cur.fetchone() is not None:
                return True

        return False

    def _trading_tz(self, symbol: Optional[str] = None) -> ZoneInfo:
        if symbol:
            from core.utils.symbol_mapper import is_overseas_symbol
            if is_overseas_symbol(symbol):
                return NEW_YORK
        is_meritz = (
            getattr(settings, "BROKER", "kis").lower() == "meritz"
            or getattr(settings, "PROFILE_NAME", "").lower() == "meritz"
        )
        return NEW_YORK if is_meritz else KST

    # --- 분할 온보딩 매수 일일 예산 ---

    async def onboarding_notional_today(self, symbol: str) -> float:
        """오늘(국내=KST, 해외/메리츠=ET) 이 종목에 이미 낸(실패/취소 제외) 온보딩 매수의 명목금액 합."""
        tz = self._trading_tz(symbol)
        midnight = datetime.now(tz=tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        cur = await self.conn.execute(
            "SELECT COALESCE(SUM(COALESCE(f.gross,0) + CASE WHEN status IN ('REJECTED','CANCELLED','NOT_SUBMITTED') "
            "THEN 0 ELSE MAX(0,qty-COALESCE(f.done,0))*COALESCE(price,0) END),0) AS v FROM order_intents "
            "LEFT JOIN (SELECT intent_id,SUM(qty) done,SUM(qty*price) gross FROM priced_fills GROUP BY intent_id) f USING(intent_id) "
            "WHERE symbol = ? AND side = 'buy' AND reason = 'onboarding_tranche' AND created_at >= ? "
            "AND COALESCE(kis_order_no,'') NOT GLOB 'SIM_*' AND COALESCE(kis_order_no,'') NOT GLOB 'SHADOW_*'",
            (symbol, midnight),
        )
        return float((await cur.fetchone())["v"])

    # --- 일일 손실 한도 ---

    def _today_key(self) -> str:
        return datetime.now(tz=self._trading_tz()).strftime("%Y%m%d")

    async def add_daily_pnl(self, amount: float) -> None:
        today = self._today_key()
        stored_date = await db.get_state(self.conn, "daily_loss_date")
        accum = 0.0
        if stored_date == today:
            accum = float(await db.get_state(self.conn, "daily_loss_accum") or 0.0)
        accum = min(0.0, accum + amount) if amount < 0 else accum
        await db.set_state(self.conn, "daily_loss_date", today)
        await db.set_state(self.conn, "daily_loss_accum", str(accum))

    async def is_daily_loss_limit_hit(self, total_equity: float) -> bool:
        now = datetime.now(tz=self._trading_tz())
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        cur = await self.conn.execute(
            "SELECT COALESCE(SUM(MIN(0, f.price-s.basis)*f.qty),0) "
            "FROM priced_fills f JOIN sell_context s USING(intent_id) JOIN order_intents o USING(intent_id) "
            "WHERE f.filled_at>=? AND s.basis>0 "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SIM_*' "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SHADOW_*' "
            "AND COALESCE(o.reason,'') NOT IN ('cash_reserve_liquidation', 'cash_reserve_urgent')", (midnight,),
        )
        accum = float((await cur.fetchone())[0])
        manual = await self.conn.execute_fetchall(
            "SELECT COALESCE(SUM(MIN(0,CAST(o.amount AS REAL)-m.basis*o.executed)),0) "
            "FROM broker_orders o JOIN manual_trade_info m USING(market,trading_day,order_no) "
            "WHERE o.trading_day=? AND o.intent_id IS NULL AND o.side='sell' AND m.basis>0",
            (self._today_key(),))
        accum += float(manual[0][0])
        # 배포 당일 이전 버전에서 누적한 금액도 보존한다.
        if await db.get_state(self.conn, "daily_loss_date") == self._today_key():
            accum += float(await db.get_state(self.conn, "daily_loss_accum") or 0)
        return abs(accum) >= settings.MAX_DAILY_LOSS_PCT * total_equity

    # --- P1-5: 현금흐름 조정 순자산(CF-adjusted NAV) 기준 MTM 일일 손실 및 고점 대비 낙폭 감시 ---

    async def evaluate_mtm_and_drawdown(
        self,
        current_nav: float,
        *,
        external_cash_flow_since_last: float = 0.0,
        prev_eod_nav: Optional[float] = None,
        external_cash_flow_today: float = 0.0,
    ) -> Dict[str, float | bool | None]:
        """보유분 미실현 평가손실을 포함한 일일 MTM 수익률과 고점 대비 낙폭(Peak-to-Trough)을 별도 감시한다.
        외부 입출금이 고점 낙폭을 왜곡하지 않도록 현금흐름 조정 부의 지수(wealth index)를 추적한다.
        """
        if current_nav <= 0:
            return {
                "daily_mtm_return": None,
                "drawdown": 0.0,
                "wealth_index": 1.0,
                "wealth_peak": 1.0,
                "daily_mtm_breached": False,
                "drawdown_breached": False,
            }

        today = self._today_key()
        stored_day = await db.get_state(self.conn, "mtm_nav_date")
        last_nav_raw = await db.get_state(self.conn, "cf_last_nav")
        wealth = float(await db.get_state(self.conn, "cf_wealth_index") or 1.0)
        peak = float(await db.get_state(self.conn, "cf_wealth_peak") or 1.0)

        if last_nav_raw is not None and float(last_nav_raw) > 0:
            last_nav = float(last_nav_raw)
            step_ret = (current_nav - external_cash_flow_since_last) / last_nav - 1.0
            wealth = max(0.0, wealth * (1.0 + step_ret))
            if wealth > peak:
                peak = wealth
        drawdown = (wealth / peak) - 1.0 if peak > 0 else 0.0

        # 일일 MTM 수익률 기준선 (전일 종가 순자산 우선, 없으면 당일 최초 관측 순자산)
        ref_nav = prev_eod_nav
        if ref_nav is None or ref_nav <= 0:
            if stored_day != today:
                ref_nav = float(last_nav_raw) if (last_nav_raw and float(last_nav_raw) > 0) else current_nav
                await db.set_state(self.conn, "mtm_prev_eod_nav", str(ref_nav))
                await db.set_state(self.conn, "mtm_nav_date", today)
            else:
                saved_ref = await db.get_state(self.conn, "mtm_prev_eod_nav")
                ref_nav = float(saved_ref) if (saved_ref and float(saved_ref) > 0) else current_nav
        else:
            await db.set_state(self.conn, "mtm_prev_eod_nav", str(ref_nav))
            await db.set_state(self.conn, "mtm_nav_date", today)

        daily_mtm_return = (current_nav - external_cash_flow_today) / ref_nav - 1.0 if ref_nav > 0 else 0.0

        await db.set_state(self.conn, "cf_last_nav", str(current_nav))
        await db.set_state(self.conn, "cf_wealth_index", str(wealth))
        await db.set_state(self.conn, "cf_wealth_peak", str(peak))

        mtm_limit = float(getattr(settings, "MTM_DAILY_LOSS_LIMIT_PCT", 0.0) or 0.0)
        dd_limit = float(getattr(settings, "PEAK_DRAWDOWN_LIMIT_PCT", 0.0) or 0.0)
        daily_mtm_breached = mtm_limit > 0 and daily_mtm_return <= -mtm_limit
        drawdown_breached = dd_limit > 0 and drawdown <= -dd_limit
        return {
            "daily_mtm_return": daily_mtm_return,
            "drawdown": drawdown,
            "wealth_index": wealth,
            "wealth_peak": peak,
            "daily_mtm_breached": daily_mtm_breached,
            "drawdown_breached": drawdown_breached,
        }

    # --- 주문 크기 클램프 (베토가 아니라 한도 안으로 축소) ---

    def get_max_order_notional(
        self,
        symbol: Optional[str] = None,
        market: Optional[str] = None,
        price: float = 0.0,
    ) -> float:
        """종목·시장별 1회 최대 주문 금액 한도(해외 메리츠=USD, 국내=KRW)를 반환한다."""
        is_overseas = False
        if market == "overseas":
            is_overseas = True
        elif market == "domestic":
            is_overseas = False
        elif symbol:
            from core.utils.symbol_mapper import is_overseas_symbol
            is_overseas = is_overseas_symbol(symbol)
        else:
            is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
            is_overseas = is_meritz and 0 < price < 3000.0

        if is_overseas and getattr(settings, "MAX_ORDER_NOTIONAL_USD", 0) > 0:
            return float(settings.MAX_ORDER_NOTIONAL_USD)
        return float(settings.MAX_ORDER_NOTIONAL_KRW)

    def clamp_qty_to_notional(
        self,
        qty: float,
        price: float,
        symbol: Optional[str] = None,
        market: Optional[str] = None,
    ) -> float:
        if price <= 0:
            return qty
        max_qty = self.get_max_order_notional(symbol=symbol, market=market, price=price) / price
        return min(qty, max_qty)

    def clamp_buy_qty_to_position_cap(
        self, qty: float, price: float, current_position_value: float, total_equity: float
    ) -> float:
        """매수 후 종목 비중이 MAX_POSITION_PCT를 넘지 않도록 수량을 축소한다."""
        if total_equity <= 0 or price <= 0:
            return 0.0
        max_position_value = settings.MAX_POSITION_PCT * total_equity
        room = max_position_value - current_position_value
        if room <= 0:
            return 0.0
        return min(qty, room / price)
