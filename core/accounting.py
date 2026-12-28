"""Account-local money and daily close performance, independent of broker I/O."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from core.pnl import compute_gips_twr
from core.utils.krx_calendar import is_krx_trading_day
from core.utils.us_calendar import is_us_trading_day


class Currency(StrEnum):
    KRW = "KRW"
    USD = "USD"


class CurrencyMismatchError(ValueError):
    pass


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: Currency

    def __post_init__(self):
        object.__setattr__(self, "currency", Currency(self.currency))
        object.__setattr__(self, "amount", Decimal(str(self.amount)))
        if not self.amount.is_finite():
            raise ValueError("Invalid amount")

    def __add__(self, other):
        if self.currency != other.currency:
            raise CurrencyMismatchError("Different books")
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other):
        return self + Money(-other.amount, other.currency)

    def settled(self):
        return self.amount.quantize(
            Decimal("1" if self.currency == "KRW" else "0.01"), rounding=ROUND_HALF_UP
        )


def currency_for(market):
    return {"domestic": Currency.KRW, "overseas": Currency.USD}[market]


def sessions(market, start, end):
    trading = is_us_trading_day if market == "overseas" else is_krx_trading_day
    d = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while d <= last:
        if trading(d):
            yield d.strftime("%Y%m%d")
        d += timedelta(days=1)


def performance(market, navs, flows, confirmed, covered, start=None, end=None):
    """start is an opening NAV date. A missing statement is never evidence of zero flows."""
    currency = currency_for(market)
    if any(r["currency"] != currency for r in [*navs, *flows]):
        raise CurrencyMismatchError(market)
    by_day = {r["trading_day"].replace("-", ""): r for r in navs}
    lo = (start or min(by_day, default="")).replace("-", "")
    hi = (end or max(by_day, default="")).replace("-", "")
    if lo and hi and hi < lo:
        raise ValueError("Invalid date interval")
    expected = list(sessions(market, lo, hi)) if lo and hi else []
    missing = [d for d in expected if d not in by_day]
    unchecked = [
        d
        for d in expected
        if d not in confirmed or not by_day.get(d, {}).get("reconciled_with_broker")
    ]
    gaps = [d for d in expected[1:] if d not in covered]
    dates = [d for d in expected if d in by_day]
    daily = []
    uncertain = []
    for row in flows:
        day = row["flow_date"].replace("-", "")
        if not dates or not dates[0] < day <= dates[-1]:
            continue
        effective = next(d for d in dates if d >= day)
        daily.append({**row, "flow_date": effective})
        if not row["verified"]:
            uncertain.append(day)
    result = compute_gips_twr([{**by_day[d], "trading_day": d} for d in dates], daily)
    status = "VERIFIED"
    if gaps or unchecked or uncertain:
        status = "PROVISIONAL"
    invalid = len(dates) < 2 or missing or any(by_day[d]["nav"] <= 0 for d in dates)
    if invalid:
        status = "INSUFFICIENT"
        result.update(
            twr=None, max_drawdown=None, sub_periods=[], net_external_cash_flow=None
        )
    net = None
    if not invalid and not gaps and not uncertain:
        net = float(
            (
                Money(result["end_nav"], currency)
                - Money(result["start_nav"], currency)
                - Money(result["net_external_cash_flow"], currency)
            ).settled()
        )
    if gaps or uncertain:
        result.update(
            twr=None, max_drawdown=None, sub_periods=[], net_external_cash_flow=None
        )
    return {
        **result,
        "market": market,
        "currency": currency,
        "status": status,
        "all_reconciled": status == "VERIFIED",
        "net_pnl": net,
        "method": "DAILY_EOD_FLOW",
        "missing_nav": missing,
        "missing_flow_coverage": gaps,
        "unverified_days": sorted(set(unchecked + uncertain)),
        "observations": len(dates),
    }
