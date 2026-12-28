"""Isolated, event-driven execution with no broker client or order interface."""

from dataclasses import dataclass, field
from decimal import Decimal
from math import floor

import numpy as np

from core.accounting import Money
from core.research.factors import block_interval

PATHS = (
    "Benchmark",
    "Selection",
    "Timing",
    "Risk",
    "AI",
    "RankingMeta",
    "Control",
    "TrimPause",
    "SwingPause",
    "BuyHold",
    "EntryThreshold",
)


@dataclass(frozen=True)
class CostModel:
    currency: str
    etfs: frozenset = frozenset()
    fee: float = 0.00015
    slippage: float = 0.0005
    tax: float = 0.0018

    def rate(self, symbol, sell):
        return (
            self.fee
            + self.slippage
            + (
                self.tax
                if sell and self.currency == "KRW" and symbol not in self.etfs
                else 0
            )
        )

    def roundtrip(self, symbol):
        return self.rate(symbol, True) + self.rate(symbol, False)


@dataclass(frozen=True)
class Event:
    symbol: str
    qty: int
    reason: str
    timestamp: float = 0
    rank: float | None = None
    probability: float | None = None
    strength: float | None = None
    before_ai: int | None = None
    risk_mult: float = 1
    mandatory: bool = False


@dataclass
class Book:
    cash: Money
    shares: dict
    peaks: dict = field(default_factory=dict)
    sold: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    missed: int = 0

    def trade(self, event, qty, price, day, index, costs, scale):
        symbol = event.symbol
        if not qty:
            return
        if not price or not np.isfinite(price) or price <= 0:
            self.missed += 1
            return
        rate = scale * costs.rate(symbol, qty < 0)
        unit = Decimal(str(price))
        if qty > 0:
            qty = min(
                qty, max(0, floor(float(self.cash.amount) / (price * (1 + rate))))
            )
        else:
            qty = max(qty, -self.shares.get(symbol, 0))
        if not qty:
            self.missed += 1
            return
        gross = unit * qty
        cost = Money(abs(gross) * Decimal(str(rate)), costs.currency).settled()
        self.cash -= Money(
            Money(gross, costs.currency).settled() + cost, costs.currency
        )
        self.shares[symbol] = self.shares.get(symbol, 0) + qty
        if qty < 0:
            self.sold[symbol] = (index, event.reason)
        if not self.shares[symbol]:
            self.peaks.pop(symbol, None)
        self.trades.append(
            dict(
                day=day,
                symbol=symbol,
                qty=qty,
                price=price,
                reason=event.reason,
                cost=float(cost),
            )
        )


def policy(path, event, book, index, isa):
    s = event.symbol
    q = event.qty
    if path in ("Benchmark", "SPY"):
        return 0
    if event.mandatory:
        return q
    if path == "Selection":
        return 0
    if path in ("Timing", "Risk") and event.before_ai is not None:
        q = event.before_ai
    if q <= 0:
        return q
    held = book.shares.get(s, 0) > 0
    last, reason = book.sold.get(s, (-99, None))
    if path == "TrimPause" and last == index and reason == "band_ceiling_forced_trim":
        return 0
    if path == "SwingPause" and index - last <= 1 and reason == "swing_signal":
        return 0
    if isa and event.reason == "onboarding_tranche":
        return q
    if (
        path == "BuyHold"
        and event.rank is not None
        and event.rank < (0.60 if held else 0.80)
    ):
        return 0
    if (
        path == "EntryThreshold"
        and event.reason == "swing_signal"
        and event.strength is not None
    ):
        if event.strength < (0.65 if held else 0.50):
            return 0
    if path in ("Risk", "AI", "RankingMeta"):
        q = min(q, max(0, int(q * event.risk_mult)))
    if (
        path == "RankingMeta"
        and event.probability is not None
        and event.probability < 0.5
    ):
        return 0
    return q


def run_path(
    path, days, bars, events, initial, costs, flows, isa=False, scale=1, intraday=None
):
    """A day is executable only at its open, or a strictly later intraday bucket."""
    cash, shares, marks = initial
    book = Book(Money(cash, costs.currency), dict(shares))
    initial_nav = cash + sum(q * marks[s] for s, q in shares.items() if q)
    if initial_nav <= 0:
        raise ValueError("Non-positive starting NAV")
    prior = initial_nav
    daily = []
    us = costs.currency == "USD"
    benchmark = (
        {"SPY": 1}
        if path == "SPY"
        else ({"SPY": 0.65, "SGOV": 0.35} if us else {"069500": 1})
    )
    if path in ("Benchmark", "SPY"):
        book = Book(Money(initial_nav, costs.currency), {})
    for index, day in enumerate(days):
        for s, n in book.shares.items():
            if n:
                bar = bars.get((s, day))
                if not bar:
                    raise ValueError(f"No valuation for {s} {day}")
                dividend = Money(
                    n * Decimal(str(bar.get("dividend") or 0)), costs.currency
                )
                book.cash += Money(dividend.settled(), costs.currency)
        orders = list(events.get(day, []))
        if path in ("Benchmark", "SPY"):
            orders = []
            if index % 30 == 0:
                prices = {s: bars[s, day]["open"] for s in benchmark}
                capital = float(book.cash.amount) + sum(
                    book.shares.get(s, 0) * prices[s] for s in prices
                )
                for s, w in benchmark.items():
                    units = int(capital * w / prices[s]) - book.shares.get(s, 0)
                    orders.append(Event(s, units, "benchmark", mandatory=True))

        def order_key(e):
            return (
                e.timestamp if intraday is not None or path != "RankingMeta" else 0,
                e.qty > 0,
                -(e.rank or 0) if path == "RankingMeta" and e.qty > 0 else 0,
                e.timestamp,
            )

        start_missed = book.missed
        for e in sorted(orders, key=order_key):
            qty = (
                e.qty if e.reason == "benchmark" else policy(path, e, book, index, isa)
            )
            if not qty:
                continue
            bar = bars.get((e.symbol, day))
            price = bar["open"] if bar else None
            if intraday is not None and e.reason != "benchmark":
                price = next(
                    (
                        px
                        for ts, px in intraday.get((e.symbol, day), ())
                        if ts > e.timestamp
                    ),
                    None,
                )
            book.trade(e, qty, price, day, index, costs, scale)
        cf = flows.get(day, 0)
        book.cash += Money(cf, costs.currency)
        if book.cash.amount < 0:
            raise ValueError("Unfunded withdrawal")
        nav = float(book.cash.amount)
        for s, n in book.shares.items():
            if n:
                price = bars[s, day]["close"]
                book.peaks[s] = max(book.peaks.get(s, 0), price)
                nav += n * price
        if prior <= 0 or nav <= 0:
            raise ValueError("Non-positive NAV")
        daily.append(
            {
                "day": day,
                "nav": nav,
                "return": (nav - cf) / prior - 1,
                "unfilled": book.missed - start_missed,
            }
        )
        prior = nav
    returns = np.array([r["return"] for r in daily])
    wealth = np.r_[1, np.cumprod(1 + returns)]
    downside = np.sqrt(np.mean(np.minimum(returns, 0) ** 2))
    return dict(
        twr=wealth[-1] - 1,
        mdd=(wealth / np.maximum.accumulate(wealth) - 1).min(),
        net_pnl=prior - initial_nav - sum(flows.get(d, 0) for d in days),
        turnover=sum(abs(t["qty"]) * t["price"] for t in book.trades) / initial_nav,
        costs=sum(t["cost"] for t in book.trades),
        unfilled=book.missed,
        sharpe=returns.mean() * np.sqrt(252) / returns.std()
        if returns.std() > 0
        else None,
        sortino=returns.mean() * np.sqrt(252) / downside if downside else None,
        daily=daily,
        trades=book.trades,
    )


def compare(
    days,
    bars,
    events,
    initial,
    costs,
    flows,
    *,
    isa=False,
    intraday=None,
    probabilities=False,
):
    if not days:
        return {"status": "INSUFFICIENT"}

    def run(path, scale=1, source=events):
        return run_path(
            path, days, bars, source, initial, costs, flows, isa, scale, intraday
        )

    results = {}
    skipped = {}
    discretionary = [e for day in days for e in events.get(day, []) if not e.mandatory]
    paired = bool(discretionary) and all(e.before_ai is not None for e in discretionary)
    for path in PATHS + (("SPY",) if costs.currency == "USD" else ()):
        if not paired and path in ("Timing", "Risk", "AI"):
            skipped[path] = "missing_pre_overlay_decisions"
            continue
        if path in ("BuyHold", "RankingMeta") and not any(
            e.rank is not None for d in days for e in events.get(d, [])
        ):
            skipped[path] = "no_point_in_time_ranks"
            continue
        if path == "RankingMeta" and (
            not probabilities
            or not any(
                e.probability is not None and e.rank is not None for e in discretionary
            )
        ):
            skipped[path] = "missing_valid_oos_predictions"
            continue
        try:
            results[path] = run(path)
        except (ValueError, KeyError) as exc:
            skipped[path] = str(exc)
    if "Control" not in results:
        return {"status": "INSUFFICIENT", "skipped": skipped}
    base = results["Control"]
    for path, r in results.items():
        excess = np.array(
            [a["return"] - b["return"] for a, b in zip(r["daily"], base["daily"])]
        )
        r.update(excess=r["twr"] - base["twr"], ci95_daily=block_interval(excess, 20))
        if path in ("Benchmark", "SPY", "Selection", "Control"):
            continue
        try:
            stressed = run(path, 2)
            stressed_control = run("Control", 2)
            r["double_cost_excess"] = stressed["twr"] - stressed_control["twr"]
            r["stress_today"] = [
                stressed["daily"][-1]["return"],
                stressed_control["daily"][-1]["return"],
            ]
            # Remove the highest incremental contributor by rerunning without its discretionary trades.
            names = {
                e.symbol for d in days for e in events.get(d, []) if not e.mandatory
            }
            if len(names) >= 2:

                def without(s):
                    restricted = {
                        d: [
                            e for e in events.get(d, []) if e.mandatory or e.symbol != s
                        ]
                        for d in days
                    }
                    return (
                        run(path, source=restricted)["twr"]
                        - run("Control", source=restricted)["twr"]
                    )

                r["worst_leave_one_out"] = min(without(s) for s in names)
        except (ValueError, KeyError):
            r["sensitivity_unavailable"] = True
    deltas = {
        f"{b}-{a}": results[b]["twr"] - results[a]["twr"]
        for a, b in zip(PATHS, PATHS[1:6])
        if a in results and b in results
    }
    return {
        "status": "SHADOW",
        "sessions": len(days),
        "paths": results,
        "skipped": skipped,
        "deltas": deltas,
        "execution": "intraday" if intraday is not None else "next_open",
    }


def review_gate(candidate, control, fold_excess, oos_days, shadow_days, model=None):
    if (
        oos_days < 120
        or shadow_days < 60
        or len(fold_excess) < 3
        or "worst_leave_one_out" not in candidate
        or "double_cost_excess" not in candidate
    ):
        return "COLLECTING"
    valid = (
        candidate["excess"] > 0
        and candidate["mdd"] >= control["mdd"]
        and candidate["double_cost_excess"] > 0
        and candidate["worst_leave_one_out"] > 0
        and sum(e > 0 for e in fold_excess) * 3 >= 2 * len(fold_excess)
        and (
            model is None
            or ((model.get("auc") or 0) > 0.52 and (model.get("brier_skill") or 0) > 0)
        )
    )
    return "REVIEW" if valid else "REJECTED"
