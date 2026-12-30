"""Monthly KRW allocation for the ISA research portfolio. No broker calls."""
from itertools import product
from math import floor, isfinite


GROWTH = {"360750": .50, "379810": .20, "161510": .15}
DIVIDEND = {"161510": .85}
LEGACY = {"088980": .30, "032640": .20, "028050": .18, "015760": .17}
GRID = tuple(range(25, 81, 5))


def etf_mix(us_pct):
    """S&P 500 / Nasdaq 100 at 5:2, two domestic dividend indices, 15% cash."""
    if us_pct not in GRID:
        raise ValueError("Outside the tested allocation grid")
    sp = us_pct / 280
    kr = (85 - us_pct) / 200
    return {"360750": sp, "379800": sp, "379810": us_pct / 350,
            "161510": kr, "279530": kr}


def monthly_targets(weights, prices, holdings, cash, cost=.00065, sell_tax=None, *, cap=1.):
    """Minimize squared weight error over adjacent whole-share lots.

    Only the named sleeve and available cash are eligible. Other holdings
    stay untouched. The residual cash weight is a minimum at decision time.
    """
    if (not weights or not 0 < cap <= 1 or not all(0 < w <= cap for w in weights.values())
            or sum(weights.values()) > 1 or not isfinite(cash) or cash < 0
            or not 0 <= cost < 1):
        raise ValueError("Invalid allocation or cash")
    sell_tax = sell_tax or {}
    symbols = list(weights)
    nav = cash
    for s in symbols:
        qty = holdings.get(s, 0)
        if (not isfinite(prices[s]) or prices[s] <= 0 or not isinstance(qty, int)
                or qty < 0 or not 0 <= sell_tax.get(s, 0) < 1 - cost):
            raise ValueError(f"Invalid price, quantity or tax for {s}")
        nav += qty * prices[s]
    floor_cash = nav * (1 - sum(weights.values()))
    choices = []
    for s in symbols:
        n = floor(nav * weights[s] / prices[s])
        choices.append(sorted(k for k in {max(0, n - 1), n, n + 1}
                              if k * prices[s] <= cap * nav + 1e-7))
    best = None
    for lots in product(*choices):
        remaining, turnover, error = cash, 0., 0.
        for s, n in zip(symbols, lots):
            trade = (n - holdings.get(s, 0)) * prices[s]
            remaining -= trade + abs(trade) * cost + max(0, -trade) * sell_tax.get(s, 0)
            turnover += abs(trade)
            error += (n * prices[s] - nav * weights[s]) ** 2
        # At an exact weight boundary 15% of KRW 1,000 may round to 150.00000000000003.
        if remaining >= floor_cash - 1e-7:
            score = (error + (remaining - floor_cash) ** 2, turnover, lots)
            if best is None or score < best:
                best = score
    if best is None:
        raise ValueError("No feasible whole-share allocation")
    return dict(zip(symbols, best[2]))
