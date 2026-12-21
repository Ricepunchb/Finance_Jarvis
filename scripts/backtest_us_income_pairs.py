"""Run with python -m scripts.backtest_us_income_pairs from the repository root.

Offline input: Yahoo Finance split-adjusted opens/closes, issuer ETF ex/pay
histories and Stock Analysis equity dividends on a split-adjusted basis.
All trades and distributions use split-adjusted units. No broker connections.
"""
from pathlib import Path

import numpy as np
import pandas as pd

from core.us_market.strategy import compute_dual_sortino_matrices

OUT = Path("docs/us_income_20261217")
PAIRS = {"META": "META", "FBY": "META", "METW": "META",
         "NVDA": "NVDA", "NVDY": "NVDA", "NVDW": "NVDA"}
START, COMMON, END = "2023-12-18", "2025-06-18", "2026-12-17"
FEE, SLIP = 0.00015, 0.0005
BASE = 10_000


def prepare(frame):
    stocks = {}
    for sym, g in frame.groupby("symbol"):
        g = g.sort_values("date").set_index("date")
        assert g.index.is_unique and (g[["open", "close"]] > 0).all().all()
        assert (g.amount.isna() == g.pay.isna()).all()
        assert (g.dropna().pay > g.dropna().index).all()
        g["amount"] = g.amount.fillna(0)
        # Time-forward total return for indicators only.
        g["adj_close"] = ((g.close + g.amount) / g.close.shift()).fillna(1).cumprod()
        stocks[sym] = g
    calendar = stocks["META"].index
    for g in stocks.values():
        assert g.index.equals(calendar[calendar >= g.index[0]])
    matrices = compute_dual_sortino_matrices(["META", "NVDA"], stocks)
    feeds = {}
    for sym, underlying in PAIRS.items():
        g = stocks[sym].copy()
        tr = stocks[underlying].adj_close
        eligible = matrices.score_a[underlying] > 0
        eligible.index = eligible.index.strftime("%Y-%m-%d")
        g["model"] = eligible.shift(1).reindex(g.index)
        g["trend"] = (tr > tr.rolling(60).mean()).shift(1).reindex(g.index)
        g["lot"] = np.where((sym == "NVDA") & (g.index < "2024-06-10"), 10, 1)
        assert g.loc[START:, ["model", "trend"]].notna().all().all()
        feeds[sym] = list(g.loc[START:].itertuples())
    return feeds


def simulate(bars, rule="hold", tax=.15, interval=10, phase=0, initial=BASE):
    """Process entitlement before opening trades, payments after trading."""
    cash = initial
    qty = paid = realized = basis = 0
    pending, ledger, daily = {}, [], []
    invested = entries = 0
    for i, bar in enumerate(bars):
        date = bar.Index
        if qty and bar.amount:
            net = qty * bar.amount * (1 - tax)
            pending[bar.pay] = pending.get(bar.pay, 0) + net
            ledger.append((date, "EX", qty, bar.amount, net, bar.pay))

        def sell(price, event):
            nonlocal cash, realized, qty, basis
            net = qty * price * (1 - SLIP) * (1 - FEE)
            ledger.append((date, event, qty, price, net, ""))
            cash += net
            realized += net - basis
            qty = basis = 0

        if rule in ("hold", "drip") or i % interval == phase:
            target = rule in ("hold", "drip") or getattr(bar, rule)
            if qty and not target:
                sell(bar.open, "SELL")
            elif target and (not qty or rule == "drip"):
                price = bar.open * (1 + SLIP) * (1 + FEE)
                n = int(cash / (price * bar.lot)) * bar.lot
                if n:
                    entries += int(qty == 0)
                    basis += n * price
                    cash -= n * price
                    qty += n
                    ledger.append((date, "BUY", n, bar.open, -n * price, ""))
        invested += int(qty > 0)
        if i == len(bars) - 1 and qty:
            sell(bar.close, "FINAL")
        for due in [d for d in pending if d <= date]:
            payment = pending.pop(due)
            paid += payment
            if rule == "drip":
                cash += payment
            ledger.append((date, "PAY", 0, 0, payment, due))
        wealth = cash + qty * bar.close + sum(pending.values())
        if rule != "drip":
            wealth += paid
        daily.append((date, wealth, paid, realized, qty))
    assert abs(wealth - initial - realized - paid - sum(pending.values())) < 1e-6
    nav = np.array([initial] + [r[1] for r in daily])
    summary = dict(trade=realized, paid=paid, pnl=realized + paid,
                   pct=100 * (paid + realized) / initial, due=sum(pending.values()),
                   economic_pct=100 * (wealth / initial - 1),
                   mdd=100 * (nav / np.maximum.accumulate(nav) - 1).min(),
                   entries=entries, exposure=100 * invested / len(bars))
    return summary, daily, ledger


def match_income(stock_bars, distributions, tax=.15):
    """Spend ETF payments on the same dates from a stock account.

    Each ETF payment is known by its ex date. Use cash first, then sell
    whole shares at the payment-day open. Ignore settlement lags.
    """
    import math

    first = stock_bars[0]
    cost = first.open * (1 + SLIP) * (1 + FEE)
    qty = int(BASE / (cost * first.lot)) * first.lot
    cash = BASE - qty * cost
    pending = {}
    records = []
    sales = stock_income = 0
    for bar in stock_bars:
        day = bar.Index
        if day != first.Index and bar.amount:
            pending[bar.pay] = qty * bar.amount * (1 - tax)
        need = distributions.get(day, 0)
        if need:
            price = bar.open * (1 - SLIP) * (1 - FEE)
            n = max(0, math.ceil((need - cash) / (price * bar.lot))) * bar.lot
            if n > qty:
                raise ValueError(f"Stock account depleted on {day}")
            qty -= n
            sales += int(n > 0)
            cash += n * price - need
            records.append((day, need, n, price, qty, cash))
        for due in [d for d in pending if d <= day]:
            stock_income += pending[due]
            cash += pending.pop(due)
    assert abs(sum(r[1] for r in records) - sum(distributions.values())) < 1e-6
    end_cash = cash + qty * stock_bars[-1].close * (1 - SLIP) * (1 - FEE)
    return dict(stock_left=end_cash, stock_paid=stock_income, stock_due=sum(pending.values()),
                sales=sales), records


def main():
    feeds = prepare(pd.read_csv(OUT / "inputs.csv"))
    summaries, paths, flows, sensitivity, rolling = [], [], [], [], []
    matches, withdrawals = [], []
    for sym, history in feeds.items():
        windows = {"common": COMMON}
        if sym != "METW":
            windows["launch" if sym == "NVDW" else "3y"] = history[0].Index
        for period, start in windows.items():
            bars = [r for r in history if r.Index >= start]
            assert bars[0].Index == start and bars[-1].Index == END
            meta = dict(period=period, start=start, symbol=sym)
            for rule in ("hold", "model", "trend", "drip"):
                s, nav, ledger = simulate(bars, rule)
                gross = simulate(bars, rule, tax=0)[0]
                if rule == "hold" and sym != PAIRS[sym]:
                    target = {r[0]: r[4] for r in ledger if r[1] == "PAY"}
                    stock = [b for b in feeds[PAIRS[sym]] if b.Index >= start]
                    result, sales_log = match_income(stock, target)
                    matches.append(dict(**meta, stock=PAIRS[sym], withdrawn=s["paid"],
                                        etf_left=BASE + s["trade"], etf_due=s["due"], **result))
                    withdrawals.extend((period, sym, PAIRS[sym], *r) for r in sales_log)
                summaries.append(dict(**meta, rule=rule, **s, gross_pct=gross["pct"],
                                      gross_paid=gross["paid"]))
                paths.extend((period, sym, rule, *r) for r in nav)
                flows.extend((period, sym, rule, *r) for r in ledger)
            for rule in ("model", "trend"):
                for gap in (5, 10, 20):
                    for phase in range(gap):
                        s = simulate(bars, rule, interval=gap, phase=phase)[0]
                        sensitivity.append(dict(**meta, rule=rule, gap=gap, phase=phase, **s))
        for i in range(len(history) - 251):
            window = history[i:i+252]
            s = simulate(window)[0]
            rolling.append(dict(symbol=sym, start=window[0].Index, end=window[-1].Index, **s))
    tables = {
        "matched": pd.DataFrame(matches),
        "withdrawals": pd.DataFrame(withdrawals, columns=(
            "period symbol stock date withdrawn sold net_price shares_left cash_left".split())),
        "summary": pd.DataFrame(summaries),
        "daily": pd.DataFrame(paths, columns="period symbol rule date wealth paid trade qty".split()),
        "ledger": pd.DataFrame(flows, columns="period symbol rule date event qty quote amount pay_date".split()),
        "timing": pd.DataFrame(sensitivity),
        "rolling252": pd.DataFrame(rolling),
    }
    for name, table in tables.items():
        table.to_csv(OUT / (name + ".csv"), index=False, float_format="%.8f")
    print(tables["summary"].round(2).to_string(index=False))


if __name__ == "__main__":
    main()
