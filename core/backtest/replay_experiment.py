"""P1-4: 3-경로 병행 리플레이 및 단일 변인(One-at-a-Time) 정책 실험 하네스.

동일한 시작 잔고·외부 현금흐름·다음 체결 가능 가격·정수 수량·위험 강제매도/수동 지시
조건에서 아래 세 경로를 결정론적으로 병행 재생한다:
1. HOLD_BASELINE: 기존 목표(기초 수량) 유지
2. CURRENT_AUTO: 현재 자동 목표 변경 경로
3. WEEKLY_CONSOLIDATED: 주간 변경(또는 장 시작 전 단일 계획 통합) 경로

개별 변인(ISA 후보 탈락 청산 유예, 장 시작 전 최종 계획 통합, 비용 반영 정수 주문 기준)은
한 번에 하나씩 켜고 끌 수 있으며 순손익·최대 낙폭·총매매대금·미체결·재진입 건수로 비교한다.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Literal, Optional

from core.signal_engine import should_skip_integer_lot_trade

PathMode = Literal["HOLD_BASELINE", "CURRENT_AUTO", "WEEKLY_CONSOLIDATED"]


@dataclass(frozen=True)
class ReplayEvent:
    date: str  # 실행 가능 최초 거래일 'YYYY-MM-DD'
    ts: float
    weights: Dict[str, float]
    trigger_type: str = "DISCOVERY"
    event_id: Optional[int] = None


@dataclass(frozen=True)
class MandatoryDirective:
    """세 경로에 동일하게 적용되는 위험 강제매도 또는 계좌주 수동 지시."""
    date: str
    symbol: str
    side: Literal["buy", "sell"]
    qty: int = 0
    all_shares: bool = False
    kind: Literal["RISK_FORCED_SELL", "MANUAL_INSTRUCTION"] = "RISK_FORCED_SELL"


@dataclass(frozen=True)
class ReplayPolicyFlags:
    isa_defer_dropout: bool = False
    premarket_consolidate: bool = False
    integer_lot_cost_guard: bool = False
    est_cost_bps: float = 5.0          # 편도 거래비용(bp)
    cost_margin_mult: float = 2.0
    band_pct: float = 0.05


@dataclass
class ReplayConfig:
    dates: List[str]
    prices: Dict[str, Dict[str, float]]        # {symbol: {YYYY-MM-DD: executable_price}}
    initial_holdings: Dict[str, int]           # {symbol: qty}
    initial_cash: float
    initial_targets: Dict[str, float]          # {symbol: weight}
    target_events: List[ReplayEvent] = field(default_factory=list)
    cash_flows: Dict[str, float] = field(default_factory=dict)  # {YYYY-MM-DD: net_cf}
    directives: List[MandatoryDirective] = field(default_factory=list)


def _price_on(prices: Dict[str, Dict[str, float]], symbol: str, day: str) -> Optional[float]:
    series = prices.get(symbol)
    if not series:
        return None
    if day in series and series[day] and series[day] > 0:
        return float(series[day])
    prior = [d for d in series if d < day and series[d] and series[d] > 0]
    return float(series[max(prior)]) if prior else None


def _consolidate_events_for_day(events: List[ReplayEvent], *, consolidate: bool) -> List[ReplayEvent]:
    if not events:
        return []
    ordered = sorted(events, key=lambda e: (e.ts, e.event_id or 0))
    if consolidate:
        # 장 시작 전 단일 유효 계획: 같은 거래일 개장 전 누적 제안을 최신 1건으로 통합
        return [ordered[-1]]
    return ordered


def _compute_twr_and_mdd(daily_navs: List[Dict[str, Any]]) -> tuple[float, float]:
    """외부 현금흐름을 조정한 일별 시간가중수익률(TWR)과 최대 낙폭(MDD)을 계산한다."""
    if not daily_navs:
        return 0.0, 0.0
    wealth = 1.0
    peak = 1.0
    mdd = 0.0
    prev_nav = None
    for row in daily_navs:
        nav = float(row["nav"])
        cf = float(row["cash_flow"])
        if prev_nav is not None and prev_nav > 0:
            r = (nav - cf) / prev_nav - 1.0
            wealth *= (1.0 + r)
            if wealth > peak:
                peak = wealth
            dd = (wealth / peak) - 1.0 if peak > 0 else 0.0
            if dd < mdd:
                mdd = dd
        prev_nav = nav
    return wealth - 1.0, mdd


def run_single_path(
    cfg: ReplayConfig,
    path_mode: PathMode,
    flags: Optional[ReplayPolicyFlags] = None,
) -> Dict[str, Any]:
    """단일 정책 경로를 결정론적으로 재생한다."""
    flg = flags or ReplayPolicyFlags()
    cost_rate = max(0.0, float(flg.est_cost_bps)) / 10_000.0

    dates = sorted(cfg.dates)
    if not dates:
        return {
            "path": path_mode, "net_pnl": 0.0, "gross_pnl": 0.0, "total_cost": 0.0,
            "twr": 0.0, "max_drawdown": 0.0, "total_turnover_notional": 0.0,
            "trade_count": 0, "unfilled_count": 0, "reentry_count": 0,
            "same_day_roundtrip_count": 0, "daily_nav": [], "trades": [],
        }

    holdings: Dict[str, int] = {s: int(q) for s, q in cfg.initial_holdings.items() if int(q) > 0}
    cash = float(cfg.initial_cash)
    active_targets = dict(cfg.initial_targets)

    events_by_day: Dict[str, List[ReplayEvent]] = defaultdict(list)
    for ev in cfg.target_events:
        events_by_day[ev.date].append(ev)
    directives_by_day: Dict[str, List[MandatoryDirective]] = defaultdict(list)
    for dr in cfg.directives:
        directives_by_day[dr.date].append(dr)

    def _portfolio_nav(day: str) -> float:
        eq = cash
        for sym, q in holdings.items():
            if q <= 0:
                continue
            px = _price_on(cfg.prices, sym, day)
            if px:
                eq += q * px
        return eq

    start_nav = _portfolio_nav(dates[0])
    total_external_cf = 0.0
    total_cost = 0.0
    total_turnover = 0.0
    unfilled_count = 0
    reentry_count = 0
    same_day_roundtrip_count = 0
    ever_sold: set[str] = set()
    trades_log: List[Dict[str, Any]] = []
    daily_nav: List[Dict[str, Any]] = []
    last_weekly_iso: Optional[tuple[int, int]] = None
    pending_weekly_targets: Optional[Dict[str, float]] = None

    for day in dates:
        day_cf = float(cfg.cash_flows.get(day, 0.0))
        cash += day_cf
        total_external_cf += day_cf

        day_sides: Dict[str, set[str]] = defaultdict(set)

        def _execute(sym: str, side: Literal["buy", "sell"], qty: int, reason: str) -> bool:
            nonlocal cash, total_cost, total_turnover, unfilled_count, reentry_count
            if qty <= 0:
                return False
            px = cfg.prices.get(sym, {}).get(day)
            if not px or px <= 0:
                unfilled_count += 1
                return False
            px = float(px)
            if side == "sell":
                avail = holdings.get(sym, 0)
                exec_qty = min(qty, avail)
                if exec_qty <= 0:
                    unfilled_count += 1
                    return False
                notional = exec_qty * px
                cost = notional * cost_rate
                holdings[sym] = avail - exec_qty
                if holdings[sym] == 0:
                    holdings.pop(sym, None)
                cash += notional - cost
                total_cost += cost
                total_turnover += notional
                ever_sold.add(sym)
                day_sides[sym].add("sell")
                trades_log.append({
                    "date": day, "symbol": sym, "side": "sell",
                    "qty": exec_qty, "price": px, "cost": cost, "reason": reason,
                })
                return True

            # buy
            max_affordable = int(cash // (px * (1.0 + cost_rate))) if px > 0 else 0
            exec_qty = min(qty, max_affordable)
            if exec_qty <= 0:
                unfilled_count += 1
                return False
            notional = exec_qty * px
            cost = notional * cost_rate
            cash -= notional + cost
            holdings[sym] = holdings.get(sym, 0) + exec_qty
            total_cost += cost
            total_turnover += notional
            if sym in ever_sold:
                reentry_count += 1
            day_sides[sym].add("buy")
            trades_log.append({
                "date": day, "symbol": sym, "side": "buy",
                "qty": exec_qty, "price": px, "cost": cost, "reason": reason,
            })
            return True

        # 1. 세 경로에 공통 적용되는 위험 강제매도 / 수동 지시
        for dr in directives_by_day.get(day, []):
            q = holdings.get(dr.symbol, 0) if dr.all_shares else int(dr.qty)
            _execute(dr.symbol, dr.side, q, dr.kind)

        # 2. 경로별 목표 비중 업데이트 스케줄 결정
        day_events = events_by_day.get(day, [])
        if path_mode == "HOLD_BASELINE":
            plans_to_apply: List[Dict[str, float]] = []
        elif path_mode == "CURRENT_AUTO":
            eff_events = _consolidate_events_for_day(day_events, consolidate=flg.premarket_consolidate)
            plans_to_apply = [ev.weights for ev in eff_events]
        else:  # WEEKLY_CONSOLIDATED
            if day_events:
                ordered = sorted(day_events, key=lambda e: (e.ts, e.event_id or 0))
                pending_weekly_targets = ordered[-1].weights
            iso_wk = date.fromisoformat(day).isocalendar()[:2]
            if pending_weekly_targets is not None and last_weekly_iso != iso_wk:
                plans_to_apply = [pending_weekly_targets]
                pending_weekly_targets = None
                last_weekly_iso = iso_wk
            else:
                plans_to_apply = []

        # 3. 계획별 정수 주식 매매 (매도 우선 → 매수)
        for plan_weights in plans_to_apply:
            active_targets = dict(plan_weights)
            nav_now = _portfolio_nav(day)
            if nav_now <= 0:
                continue
            symbols = sorted(set(holdings) | set(active_targets))

            # 매도 먼저
            for sym in symbols:
                cur_qty = holdings.get(sym, 0)
                if cur_qty <= 0:
                    continue
                px = cfg.prices.get(sym, {}).get(day)
                if not px or px <= 0:
                    continue
                target_w = float(active_targets.get(sym, 0.0))
                cur_val = cur_qty * px
                cur_w = cur_val / nav_now

                if target_w <= 0:
                    if flg.isa_defer_dropout:
                        continue  # ISA 후보 탈락 청산 유예
                    _execute(sym, "sell", cur_qty, "excluded_liquidation")
                    continue

                if cur_w > target_w + flg.band_pct:
                    excess_val = (cur_w - target_w) * nav_now
                    sell_qty = min(cur_qty, int(excess_val // px))
                    if sell_qty <= 0:
                        continue
                    if flg.integer_lot_cost_guard and should_skip_integer_lot_trade(
                        side="sell", qty=float(sell_qty), price=px,
                        current_position_value=cur_val, target_weight=target_w,
                        total_equity=nav_now, est_cost_bps=flg.est_cost_bps * 2.0,
                        margin_mult=flg.cost_margin_mult,
                    ):
                        continue
                    _execute(sym, "sell", sell_qty, "rebalance_trim")

            # 매수
            nav_after_sells = _portfolio_nav(day)
            for sym in symbols:
                target_w = float(active_targets.get(sym, 0.0))
                if target_w <= 0:
                    continue
                px = cfg.prices.get(sym, {}).get(day)
                if not px or px <= 0:
                    continue
                cur_qty = holdings.get(sym, 0)
                cur_val = cur_qty * px
                cur_w = cur_val / nav_after_sells if nav_after_sells > 0 else 0.0
                if cur_w < target_w - flg.band_pct or (cur_qty == 0 and target_w > 0):
                    gap_val = max(0.0, (target_w - cur_w) * nav_after_sells)
                    buy_qty = int(gap_val // px)
                    if buy_qty <= 0:
                        continue
                    if flg.integer_lot_cost_guard and should_skip_integer_lot_trade(
                        side="buy", qty=float(buy_qty), price=px,
                        current_position_value=cur_val, target_weight=target_w,
                        total_equity=nav_after_sells, est_cost_bps=flg.est_cost_bps * 2.0,
                        margin_mult=flg.cost_margin_mult,
                    ):
                        continue
                    _execute(sym, "buy", buy_qty, "rebalance_buy")

        for sides in day_sides.values():
            if "buy" in sides and "sell" in sides:
                same_day_roundtrip_count += 1

        end_nav = _portfolio_nav(day)
        daily_nav.append({"date": day, "nav": end_nav, "cash": cash, "cash_flow": day_cf})

    final_nav = daily_nav[-1]["nav"] if daily_nav else start_nav
    net_pnl = final_nav - start_nav - total_external_cf
    gross_pnl = net_pnl + total_cost
    twr, mdd = _compute_twr_and_mdd(daily_nav)

    return {
        "path": path_mode,
        "flags": {
            "isa_defer_dropout": flg.isa_defer_dropout,
            "premarket_consolidate": flg.premarket_consolidate,
            "integer_lot_cost_guard": flg.integer_lot_cost_guard,
            "est_cost_bps": flg.est_cost_bps,
        },
        "start_nav": start_nav,
        "end_nav": final_nav,
        "external_cash_flow": total_external_cf,
        "gross_pnl": gross_pnl,
        "total_cost": total_cost,
        "net_pnl": net_pnl,
        "twr": twr,
        "max_drawdown": mdd,
        "total_turnover_notional": total_turnover,
        "trade_count": len(trades_log),
        "unfilled_count": unfilled_count,
        "reentry_count": reentry_count,
        "same_day_roundtrip_count": same_day_roundtrip_count,
        "final_holdings": dict(holdings),
        "daily_nav": daily_nav,
        "trades": trades_log,
    }


def run_three_path_comparison(
    cfg: ReplayConfig,
    flags: Optional[ReplayPolicyFlags] = None,
) -> Dict[str, Any]:
    """기존 목표 유지 / 현재 자동 변경 / 주간 변경 3경로를 병행 재생한다."""
    hold_res = run_single_path(cfg, "HOLD_BASELINE", flags)
    auto_res = run_single_path(cfg, "CURRENT_AUTO", flags)
    weekly_res = run_single_path(cfg, "WEEKLY_CONSOLIDATED", flags)
    return {
        "paths": {
            "HOLD_BASELINE": hold_res,
            "CURRENT_AUTO": auto_res,
            "WEEKLY_CONSOLIDATED": weekly_res,
        },
        "deltas": {
            "auto_vs_hold_net_pnl": auto_res["net_pnl"] - hold_res["net_pnl"],
            "weekly_vs_hold_net_pnl": weekly_res["net_pnl"] - hold_res["net_pnl"],
            "weekly_vs_auto_net_pnl": weekly_res["net_pnl"] - auto_res["net_pnl"],
            "weekly_vs_auto_turnover": weekly_res["total_turnover_notional"] - auto_res["total_turnover_notional"],
        },
    }


def run_ablation_suite(
    cfg: ReplayConfig,
    *,
    est_cost_bps: float = 5.0,
    band_pct: float = 0.05,
) -> Dict[str, Any]:
    """ISA 제외 청산 유예, 장 시작 전 계획 통합, 비용 반영 정수 주문 기준을 한 번에 하나씩 비교한다."""
    base = ReplayPolicyFlags(est_cost_bps=est_cost_bps, band_pct=band_pct)
    variants = {
        "baseline_current_auto": base,
        "only_isa_defer_dropout": ReplayPolicyFlags(
            isa_defer_dropout=True, est_cost_bps=est_cost_bps, band_pct=band_pct
        ),
        "only_premarket_consolidate": ReplayPolicyFlags(
            premarket_consolidate=True, est_cost_bps=est_cost_bps, band_pct=band_pct
        ),
        "only_integer_lot_cost_guard": ReplayPolicyFlags(
            integer_lot_cost_guard=True, est_cost_bps=est_cost_bps, band_pct=band_pct
        ),
        "all_three_combined": ReplayPolicyFlags(
            isa_defer_dropout=True,
            premarket_consolidate=True,
            integer_lot_cost_guard=True,
            est_cost_bps=est_cost_bps,
            band_pct=band_pct,
        ),
    }
    results = {}
    for name, flg in variants.items():
        r = run_single_path(cfg, "CURRENT_AUTO", flg)
        results[name] = {
            k: r[k]
            for k in (
                "net_pnl", "gross_pnl", "total_cost", "twr", "max_drawdown",
                "total_turnover_notional", "trade_count", "unfilled_count",
                "reentry_count", "same_day_roundtrip_count",
            )
        }
    return {"est_cost_bps": est_cost_bps, "variants": results}
