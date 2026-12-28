# core/cash_reserve.py
"""선언적 현금 확보(Cash Reserve / Liquidity Target) 순수 도메인 모듈.

설계 원칙 (Clean Architecture & SRP):
- I/O 없음, DB/네트워크/전역 시계(`time.time()`) 의존성 없음.
- 불변 Value Object(`CashReservePlan`, `ReserveBudget`, `HoldingCandidate`, `ReserveSellOrder`)만 사용.
- 상태 머신 불변식: `FULFILLED` 상태는 외부 출금으로 예수금이 줄어도 절대 `ACTIVE`로 회귀하지 않는다.
- 국내(KRW, KRX T+2)와 해외(USD, US T+1) 양 시장에서 동일한 순수 함수를 공유한다.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional

ReserveStatus = Literal["ACTIVE", "FULFILLED", "COMPLETED", "CANCELLED"]
ReservePhase = Literal["OPPORTUNISTIC", "BALANCED", "FINAL_DEADLINE"]

CASH_PARKING_SYMBOLS: frozenset[str] = frozenset({"SGOV", "BIL", "SHV"})
RESERVE_SELL_REASONS: frozenset[str] = frozenset({"cash_reserve_liquidation", "cash_reserve_urgent"})

VALID_STATUS_TRANSITIONS: Dict[ReserveStatus, frozenset[ReserveStatus]] = {
    "ACTIVE": frozenset({"FULFILLED", "CANCELLED"}),
    "FULFILLED": frozenset({"COMPLETED", "CANCELLED"}),
    "COMPLETED": frozenset(),
    "CANCELLED": frozenset(),
}


def can_transition_reserve_status(current: str, target: str) -> bool:
    """현금 확보 계획 상태 머신(FSM)의 허용 전이 여부를 순수 판정한다."""
    allowed = VALID_STATUS_TRANSITIONS.get(current)  # type: ignore[arg-type]
    if allowed is None:
        return False
    return target in allowed


@dataclass(frozen=True)
class CashReservePlan:
    id: int
    market: str                     # "domestic" | "overseas"
    currency: str                   # "KRW" | "USD"
    target_cash_amount: float       # 계좌 총 보유 현금 목표 (A안)
    sell_by_date: str               # "YYYY-MM-DD" 매도 체결 완료 기한 (A안)
    withdraw_date: str              # "YYYY-MM-DD" 은행 출금 가능일 (KRX T+2 / US T+1)
    status: ReserveStatus
    created_at: float
    fulfilled_at: Optional[float] = None
    closed_at: Optional[float] = None
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "market": self.market,
            "currency": self.currency,
            "target_cash_amount": round(self.target_cash_amount, 2),
            "sell_by_date": self.sell_by_date,
            "withdraw_date": self.withdraw_date,
            "status": self.status,
            "created_at": self.created_at,
            "fulfilled_at": self.fulfilled_at,
            "closed_at": self.closed_at,
            "note": self.note,
        }

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "CashReservePlan":
        return cls(
            id=int(row["id"]),
            market=str(row.get("market") or "domestic"),
            currency=str(row.get("currency") or "KRW"),
            target_cash_amount=float(row.get("target_cash_amount") or 0.0),
            sell_by_date=str(row.get("sell_by_date") or ""),
            withdraw_date=str(row.get("withdraw_date") or ""),
            status=str(row.get("status") or "ACTIVE"),  # type: ignore[arg-type]
            created_at=float(row.get("created_at") or 0.0),
            fulfilled_at=float(row["fulfilled_at"]) if row.get("fulfilled_at") is not None else None,
            closed_at=float(row["closed_at"]) if row.get("closed_at") is not None else None,
            note=str(row.get("note") or ""),
        )


@dataclass(frozen=True)
class ReserveBudget:
    total_equity: float
    settled_cash: float
    d0_cash: float
    pending_sell_notional: float
    reserved_cash: float
    shortfall: float
    free_buy_cash: float
    investable_equity: float
    max_invested_weight: float
    is_fulfilled: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_equity": round(self.total_equity, 2),
            "settled_cash": round(self.settled_cash, 2),
            "d0_cash": round(self.d0_cash, 2),
            "pending_sell_notional": round(self.pending_sell_notional, 2),
            "projected_cash": round(max(0.0, self.settled_cash) + max(0.0, self.pending_sell_notional), 2),
            "reserved_cash": round(self.reserved_cash, 2),
            "shortfall": round(self.shortfall, 2),
            "free_buy_cash": round(self.free_buy_cash, 2),
            "investable_equity": round(self.investable_equity, 2),
            "max_invested_weight": self.max_invested_weight,
            "is_fulfilled": self.is_fulfilled,
        }


@dataclass(frozen=True)
class HoldingCandidate:
    symbol: str
    name: str
    qty: float
    price: float
    avg_price: float
    current_weight: float
    target_weight: float
    combined_dir: str = "HOLD"
    combined_strength: float = 0.0
    is_defensive: bool = False
    is_etf: bool = False
    is_cash_parking: bool = False
    disposal_owner: str = "AGENT"
    exchange: Optional[str] = None


@dataclass(frozen=True)
class ReserveSellOrder:
    symbol: str
    qty: float
    price: float
    est_proceeds: float
    reason: str
    priority_tag: str
    exchange: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "qty": self.qty,
            "price": round(self.price, 4),
            "est_proceeds": round(self.est_proceeds, 2),
            "reason": self.reason,
            "priority_tag": self.priority_tag,
            "exchange": self.exchange,
        }


def compute_reserve_budget(
    *,
    total_equity: float,
    settled_cash: float,
    d0_cash: float,
    pending_sell_notional: float,
    plan: Optional[CashReservePlan],
) -> ReserveBudget:
    """활성/유보 현금 확보 계획에 따른 매수 가용금·부족액·투자 가능 비중 상한을 순수 계산한다."""
    safe_equity = max(0.0, float(total_equity or 0.0))
    safe_settled = max(0.0, float(settled_cash or 0.0))
    safe_d0 = max(0.0, float(d0_cash or 0.0))
    safe_pending = max(0.0, float(pending_sell_notional or 0.0))

    if plan is None or plan.status not in ("ACTIVE", "FULFILLED"):
        return ReserveBudget(
            total_equity=safe_equity,
            settled_cash=safe_settled,
            d0_cash=safe_d0,
            pending_sell_notional=safe_pending,
            reserved_cash=0.0,
            shortfall=0.0,
            free_buy_cash=safe_settled,
            investable_equity=safe_equity,
            max_invested_weight=1.0,
            is_fulfilled=False,
        )

    reserved = max(0.0, float(plan.target_cash_amount))
    projected = safe_settled + safe_pending

    if plan.status == "FULFILLED":
        # CRITICAL FSM INVARIANT: 외부 출금으로 예수금이 줄어도 FULFILLED는 절대 추가 매도하지 않는다.
        shortfall = 0.0
        is_fulfilled = True
        free_buy_cash = max(0.0, safe_settled - reserved)
    else:
        shortfall = max(0.0, reserved - projected)
        is_fulfilled = shortfall <= 1e-6
        free_buy_cash = 0.0 if shortfall > 1e-6 else max(0.0, safe_settled - reserved)

    investable = max(0.0, safe_equity - reserved)
    max_w = round(max(0.0, min(1.0, investable / safe_equity)), 4) if safe_equity > 0 else 0.0

    return ReserveBudget(
        total_equity=safe_equity,
        settled_cash=safe_settled,
        d0_cash=safe_d0,
        pending_sell_notional=safe_pending,
        reserved_cash=reserved,
        shortfall=shortfall,
        free_buy_cash=free_buy_cash,
        investable_equity=investable,
        max_invested_weight=max_w,
        is_fulfilled=is_fulfilled,
    )


def compute_urgency_phase(
    *,
    remaining_trading_days: int,
    local_hour: int,
    market: str = "domestic",
) -> ReservePhase:
    """남은 거래일 수와 현지 시각에 따른 현금 확보 긴급도 단계."""
    if remaining_trading_days >= 2:
        return "OPPORTUNISTIC"
    if remaining_trading_days == 1:
        return "BALANCED"
    if remaining_trading_days == 0:
        cutoff_hour = 14 if market == "overseas" else 13
        return "FINAL_DEADLINE" if local_hour >= cutoff_hour else "BALANCED"
    return "FINAL_DEADLINE"


def _pnl_pct(c: HoldingCandidate) -> float:
    return (c.price / c.avg_price - 1.0) if c.avg_price > 0 and c.price > 0 else 0.0


def _priority_tag(c: HoldingCandidate, *, is_sell_sig: bool, pnl_pct: float, overweight: float, phase: ReservePhase) -> str:
    if c.is_cash_parking:
        return "CASH_PARKING"
    if is_sell_sig:
        return "SELL_SIGNAL"
    if phase == "FINAL_DEADLINE":
        if c.is_etf and pnl_pct >= -0.01:
            return "DEFENSIVE_ETF"
        if pnl_pct >= 0.0:
            return "PROFIT_TRIM"
        return "MIN_LOSS_DEADLINE"
    if overweight > 0.005 and pnl_pct >= 0.0:
        return "PROFIT_OVERWEIGHT"
    if c.is_etf and c.is_defensive:
        return "DEFENSIVE_ETF"
    if pnl_pct >= 0.0:
        return "PROFIT_TRIM"
    return "MIN_LOSS_DEADLINE"


def plan_reserve_sells(
    candidates: List[HoldingCandidate],
    shortfall: float,
    phase: ReservePhase,
    *,
    max_order_notional: Optional[float] = None,
    opportunistic_cycle_ratio: float = 0.5,
) -> List[ReserveSellOrder]:
    """부족액을 최소화 훼손 우선순위로 정수 주수 분할 매도 계획으로 변환한다."""
    if shortfall <= 0 or not candidates:
        return []

    scored: List[tuple[tuple, HoldingCandidate, str]] = []
    for c in candidates:
        if c.qty < 1 or c.price <= 0 or str(c.disposal_owner or "AGENT").upper() == "MANUAL":
            continue
        pnl = _pnl_pct(c)
        overweight = c.current_weight - c.target_weight
        is_sell_sig = c.combined_dir == "SELL" and c.combined_strength >= 0.30

        if phase == "OPPORTUNISTIC":
            eligible = (
                c.is_cash_parking
                or is_sell_sig
                or (overweight > 0.005 and pnl >= 0.0)
                or (c.is_etf and c.is_defensive and pnl >= 0.0)
            )
            if not eligible:
                continue
            rank = (
                2 if c.is_cash_parking else (1 if is_sell_sig else 0),
                1 if pnl >= 0.0 else 0,
                round(overweight, 4),
                round(pnl, 4),
            )
        elif phase == "BALANCED":
            eligible = (
                c.is_cash_parking
                or is_sell_sig
                or (overweight > 0.005 and pnl >= 0.0)
                or pnl >= -0.005
                or (c.is_etf and c.is_defensive)
            )
            if not eligible:
                continue
            rank = (
                3 if c.is_cash_parking else (2 if is_sell_sig else (1 if (c.is_etf and c.is_defensive) else 0)),
                1 if pnl >= 0.0 else 0,
                round(overweight, 4),
                round(pnl, 4),
            )
        else:
            # FINAL_DEADLINE: 전 보유 종목 허용, 손실 최소화 순
            rank = (
                3 if c.is_cash_parking else (2 if (c.is_etf and pnl >= -0.01) else (1 if pnl >= 0.0 else 0)),
                round(pnl, 4),
                round(overweight, 4),
            )

        tag = _priority_tag(c, is_sell_sig=is_sell_sig, pnl_pct=pnl, overweight=overweight, phase=phase)
        scored.append((rank, c, tag))

    if not scored:
        return []

    scored.sort(key=lambda item: item[0], reverse=True)
    ordered = [(c, tag) for _, c, tag in scored]

    if phase == "OPPORTUNISTIC":
        min_price = min(c.price for c, _ in ordered)
        ratio = max(0.1, min(1.0, float(opportunistic_cycle_ratio)))
        remaining = min(float(shortfall), max(min_price, float(shortfall) * ratio))
    else:
        remaining = float(shortfall)

    reason = "cash_reserve_urgent" if phase == "FINAL_DEADLINE" else "cash_reserve_liquidation"
    orders: List[ReserveSellOrder] = []

    for idx, (c, tag) in enumerate(ordered):
        if remaining <= 1e-6:
            break

        max_qty = int(c.qty)
        if max_order_notional is not None and max_order_notional > 0 and phase != "FINAL_DEADLINE":
            max_qty = min(max_qty, max(1, int(max_order_notional // c.price)))
        if max_qty <= 0:
            continue

        later_min_price = min((oc.price for oc, _ in ordered[idx + 1:]), default=float("inf"))
        need_floor = int(remaining // c.price)

        if need_floor >= 1:
            take = min(max_qty, need_floor)
            leftover = remaining - take * c.price
            if leftover > 1e-6 and take < max_qty and (leftover < later_min_price or idx == len(ordered) - 1):
                # 남은 자투리를 뒤 종목 1주로도 더 싸게 메울 수 없으면 현재 종목 +1주로 깔끔하게 마무리
                take += 1
        else:
            # 1주 가격 > 남은 부족액: 뒤쪽에 더 싼 종목이 없으면 최소 초과로 1주 매도
            if later_min_price == float("inf") or c.price <= later_min_price:
                take = 1
            else:
                continue

        if take <= 0:
            continue
        est = take * c.price
        orders.append(
            ReserveSellOrder(
                symbol=c.symbol,
                qty=float(take),
                price=c.price,
                est_proceeds=est,
                reason=reason,
                priority_tag=tag,
                exchange=c.exchange,
            )
        )
        remaining -= est

    # 잔여 부족액 마감 보정: 앞 단계에서 1주가 > remaining이라 스킵했으나 뒤 종목 총액으로도
    # 부족액을 완전히 채우지 못한 경우, 여유 수량이 남은 적격 종목 중 최소 초과 단가 1주를 추가한다.
    if remaining > 1e-6:
        used_qty = {o.symbol: int(o.qty) for o in orders}
        max_qty_map = {}
        for c, _ in ordered:
            mq = int(c.qty)
            if max_order_notional is not None and max_order_notional > 0 and phase != "FINAL_DEADLINE":
                mq = min(mq, max(1, int(max_order_notional // c.price)))
            max_qty_map[c.symbol] = mq

        spare = [(c, tag) for c, tag in ordered if used_qty.get(c.symbol, 0) < max_qty_map[c.symbol]]
        while remaining > 1e-6 and spare:
            # remaining을 1주로 덮을 수 있는 가장 싼 종목 우선, 없으면 가장 큰 종목으로 빠르게 축소
            covering = [(c, tag) for c, tag in spare if c.price >= remaining]
            if covering:
                pick_c, pick_tag = min(covering, key=lambda x: x[0].price)
            else:
                pick_c, pick_tag = max(spare, key=lambda x: x[0].price)

            used_qty[pick_c.symbol] = used_qty.get(pick_c.symbol, 0) + 1
            remaining -= pick_c.price
            updated = False
            for i, o in enumerate(orders):
                if o.symbol == pick_c.symbol:
                    new_qty = o.qty + 1.0
                    orders[i] = ReserveSellOrder(
                        symbol=o.symbol,
                        qty=new_qty,
                        price=o.price,
                        est_proceeds=new_qty * o.price,
                        reason=o.reason,
                        priority_tag=o.priority_tag,
                        exchange=o.exchange,
                    )
                    updated = True
                    break
            if not updated:
                orders.append(
                    ReserveSellOrder(
                        symbol=pick_c.symbol,
                        qty=1.0,
                        price=pick_c.price,
                        est_proceeds=pick_c.price,
                        reason=reason,
                        priority_tag=pick_tag,
                        exchange=pick_c.exchange,
                    )
                )
            spare = [(c, tag) for c, tag in ordered if used_qty.get(c.symbol, 0) < max_qty_map[c.symbol]]

    return orders


def external_withdrawal_suspected(*, plan: Optional[CashReservePlan], settled_cash: float) -> bool:
    """FULFILLED 상태에서 정산 현금이 목표의 85% 미만으로 줄어든 경우 외부 출금 완료 안내를 띄운다."""
    if plan is None or plan.status != "FULFILLED" or plan.target_cash_amount <= 0:
        return False
    return float(settled_cash) < float(plan.target_cash_amount) * 0.85
