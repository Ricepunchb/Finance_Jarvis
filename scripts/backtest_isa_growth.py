"""Run with JARVIS_PROFILE=isa python -m scripts.backtest_isa_growth [--download]."""
import argparse
import asyncio
from pathlib import Path

import numpy as np
import pandas as pd

from core.isa_growth import DIVIDEND, GROWTH, LEGACY, monthly_targets


DATA = Path("data/isa_growth_20261228")
FIRST, LAST = "2021-12-30", "2026-12-28"
PLANS = {"growth": GROWTH, "dividend": DIVIDEND, "legacy_targets": LEGACY,
         "kospi200": {"069500": 1.}, "sp500_cash": {"360750": .85}}
SYMBOLS = sorted(set().union(*PLANS.values()))
SELL_TAX = dict.fromkeys(LEGACY, .0018)
INITIAL = 526_900
DIVIDEND_COUNTS = {"360750": 20, "379810": 7, "161510": 34, "069500": 20,
                   "088980": 9, "032640": 9, "028050": 2, "015760": 2,
                   "279530": 39, "379800": 7}


async def download(symbols=SYMBOLS):
    import yfinance as yf
    from core.backtest.data import HistoricalDataManager
    from core.config import settings
    from core.kis_client import AsyncKISClient

    if settings.PROFILE_NAME != "isa":
        raise ValueError("Set JARVIS_PROFILE=isa for domestic quotes")
    DATA.mkdir(parents=True, exist_ok=True)
    actions = yf.download([s + ".KS" for s in symbols], start=FIRST, end="2026-12-29",
                          actions=True, auto_adjust=False, progress=False)
    client = AsyncKISClient()
    try:
        manager = HistoricalDataManager(None, client)
        for s in symbols:
            rows = await manager._fetch_domestic_chunks(s, FIRST, LAST)
            if len(rows) != 1220:
                raise ValueError(f"Incomplete KIS data for {s}")
            pd.DataFrame(rows).to_csv(DATA / f"{s}.csv", index=False)
            actions.xs(s + ".KS", axis=1, level=1).to_csv(DATA / f"{s}_yahoo.csv")
    finally:
        await client.close()


def load(symbols=SYMBOLS):
    frames = {}
    for s in symbols:
        f = pd.read_csv(DATA / f"{s}.csv", index_col="date")
        y = pd.read_csv(DATA / f"{s}_yahoo.csv", index_col="Date")
        if (len(f) != 1220 or f.index[0] != FIRST or f.index[-1] != LAST
                or not f.index.is_unique or not f.index.is_monotonic_increasing
                or (frames and not f.index.equals(next(iter(frames.values())).index))
                or not np.isfinite(f.values).all() or (f[["open", "close"]] <= 0).any().any()
                or y.Close.count() < 1190 or y["Stock Splits"].fillna(0).ne(0).any()
                or not y.index[y.Dividends > 0].isin(f.index).all()):
            raise ValueError(f"Check data for {s}")
        f["div"] = y.Dividends.reindex(f.index).fillna(0)
        # KRX 20220727000668 and KODEX 200 distribution history.
        if s == "360750":
            f.loc["2022-07-28", "div"] = 40
        if s == "069500":
            f.loc["2022-07-28", "div"] = 70
            f.loc["2022-10-27", "div"] = 0
            f.loc["2022-10-28", "div"] = 105
        if f["div"].lt(0).any() or f["div"].gt(0).sum() != DIVIDEND_COUNTS[s]:
            raise ValueError(f"Check distributions for {s}")
        if s not in LEGACY and (f.close - y.Close).abs().max() > 0:
            raise ValueError(f"ETF closing price mismatch for {s}")
        frames[s] = f
    return [(date, {s: (r.open, r.close, r.div) for s, r in zip(symbols, rows)})
            for date, rows in zip(f.index, zip(*(x.itertuples() for x in frames.values())))]


def simulate(data, weights, start="2022-01", end="2026-12", monthly=0, cost=.00065,
             initial=INITIAL, distribution_lag=5, retain_legacy=False, cap=1.):
    """Month-end sizing, next open execution. Accrue distributions before trading."""
    if initial <= 0 or monthly < 0 or distribution_lag < 0 or start > end:
        raise ValueError("Invalid simulation parameters")
    if retain_legacy and set(weights).intersection(LEGACY):
        raise ValueError("Legacy holdings must be separate")
    held = dict.fromkeys(weights, 0)
    cash, nav, wealth, peak, mdd = initial, initial, 1., 1., 0.
    pending, daily, trades = {}, [], []
    for i, (date, bars) in enumerate(data):
        if not start <= date[:7] <= end:
            continue
        if not i:
            raise ValueError("Prior close required")
        prev_date, prev = data[i-1]
        if not daily and retain_legacy:
            # Synthetic opening holdings, already owned at the prior close.
            old = monthly_targets(LEGACY, {s: prev[s][1] for s in LEGACY}, {}, initial, 0)
            held.update(old)
            cash -= sum(old[s] * prev[s][1] for s in old)
        pending[i + distribution_lag] = sum(held[s] * bars[s][2] for s in held)
        flow = 0
        # Outstanding distributions are part of NAV but cannot fund orders.
        if date[:7] != prev_date[:7]:
            flow = monthly if daily else 0
            cash += flow
            prices = {s: prev[s][1] for s in held}
            locked = sum(held[s]*prices[s] for s in held if s not in weights)
            free = max(0., cash - locked * (1 - sum(weights.values())) / sum(weights.values()))
            targets = monthly_targets(weights, prices, held, free, cost, SELL_TAX, cap=cap)
            reserve = (cash + sum(held[s]*prices[s] for s in held)) * (1 - sum(weights.values()))
            orders = sorted(weights, key=lambda s: (targets[s] - held[s]) * prices[s])
        else:
            orders = []
        for s in orders:
            qty = targets[s] - held[s]
            price = bars[s][0]
            if qty > 0:
                qty = min(qty, int(max(0, cash - reserve + 1e-7) / (price * (1 + cost))))
                if cap < 1:
                    opening = cash + sum(held[k] * bars[k][0] for k in held)
                    qty = min(qty, max(0, int(cap * opening / price) - held[s]))
            if qty:
                fees = abs(qty) * price * (cost + (SELL_TAX.get(s, 0) if qty < 0 else 0))
                held[s] += qty
                cash -= price * qty + fees
                trades.append(dict(date=date, symbol=s, qty=qty, price=price, cost=fees))
        cash += pending.pop(i, 0.)
        if cash < -1e-6 or min(held.values()) < 0:
            raise ValueError("Unfunded order")
        value = cash + sum(pending.values()) + sum(held[s]*bars[s][1] for s in held)
        wealth *= value / (nav + flow)
        nav = value
        bars_last = bars
        peak = max(peak, wealth)
        mdd = min(mdd, wealth / peak - 1)
        daily.append(dict(date=date, nav=nav, cash=cash, flow=flow, wealth=wealth,
                          drawdown=100*(wealth / peak - 1)))
    if not daily or daily[0]["date"][:7] != start or daily[-1]["date"][:7] != end:
        raise ValueError("Requested period not covered")
    years = ((pd.Timestamp(daily[-1]["date"]) - pd.Timestamp(daily[0]["date"])).days + 1) / 365.25
    retained = sum(held[s] * bars_last[s][1] for s in held if s not in weights)
    stats = dict(start=daily[0]["date"], end=daily[-1]["date"], sessions=len(daily),
                 retained_pct=100*retained/nav,
                 paid_in=initial + sum(d["flow"] for d in daily), final=nav,
                 twr=100*(wealth-1), cagr=100*(wealth**(1/years)-1), mdd=100*mdd,
                 costs=sum(t["cost"] for t in trades), orders=len(trades),
                 mean_cash=100*np.mean([d["cash"]/d["nav"] for d in daily]))
    return stats, daily, trades


def passes(results):
    growth, dividend = results["base", "growth"], results["base", "dividend"]
    return (growth["cagr"] > dividend["cagr"] and growth["mdd"] >= dividend["mdd"]
            and results["recent", "growth"]["twr"] > 0)


def rolling(data, months=36):
    calendar = sorted({d[:7] for d, _ in data if d > FIRST})
    rows = []
    for start, end in zip(calendar, calendar[months-1:]):
        pair = [simulate(data, w, start=start, end=end)[0] for w in (GROWTH, DIVIDEND)]
        g, d = pair
        rows.append(dict(start=start, end=end, growth=g["cagr"], dividend=d["cagr"],
                         gap=g["cagr"]-d["cagr"], growth_mdd=g["mdd"], dividend_mdd=d["mdd"]))
    return pd.DataFrame(rows)


def write_chart(windows):
    import plotly.graph_objects as go
    from plotly.subplots import make_subplots

    fig = make_subplots(rows=3, cols=1, vertical_spacing=.115,
                        subplot_titles=["누적 수익률", "고점 대비 낙폭",
                                        "36개월 CAGR 차이 (%p)  |  성장안 − 고배당 ETF, 시작 월 기준"])
    for key, label, color in [("growth", "성장안 50/20/15/15", "#006c71"),
                              ("dividend", "고배당 ETF 85%", "#ae5214"),
                              ("legacy_targets", "현재 4종목 목표 비중", "#646e96")]:
        d = pd.read_csv(DATA / f"base_{key}_daily.csv")
        for row, values in enumerate([(d.wealth-1)*100, d.drawdown], 1):
            fig.add_trace(go.Scatter(x=d.date, y=values, name=label, legendgroup=key,
                                     showlegend=row == 1, line=dict(color=color, width=2),
                                     hovertemplate="%{y:.2f}%"), row=row, col=1)
    fig.add_trace(go.Bar(x=windows.start, y=windows.gap, showlegend=False,
                         marker_color=["#006c71" if v > 0 else "#ae5214" for v in windows.gap],
                         hovertemplate="%{x} 시작  %{y:+.2f}%p<extra></extra>"), row=3, col=1)
    fig.update_yaxes(ticksuffix="%", row=1, col=1)
    fig.update_yaxes(ticksuffix="%", row=2, col=1)
    fig.update_xaxes(type="category", row=3, col=1)
    fig.update_layout(template="plotly_white", height=990, hovermode="x unified",
                      title="ISA 월간 Rebalancing  |  2022.01~2026.12.28, 분배금과 추정 비용 포함",
                      legend=dict(orientation="h", y=1.07), margin=dict(t=150))
    fig.write_html(DATA / "comparison.html", config={"displaylogo": False})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    if parser.parse_args().download:
        asyncio.run(download())
    data = load()
    scenarios = dict(base={}, recent=dict(start="2025-01"), early=dict(end="2024-12"),
                     monthly=dict(monthly=100_000), stress=dict(cost=.002),
                     larger=dict(initial=5_000_000))
    results = {}
    for name, params in scenarios.items():
        for strategy, weights in PLANS.items():
            stats, daily, trades = simulate(data, weights, **params)
            results[name, strategy] = stats
            if name in ("base", "monthly"):
                pd.DataFrame(daily).to_csv(DATA / f"{name}_{strategy}_daily.csv", index=False)
                pd.DataFrame(trades).to_csv(DATA / f"{name}_{strategy}_orders.csv", index=False)
    for strategy in ("growth", "dividend"):
        stats, daily, trades = simulate(data, PLANS[strategy], monthly=100_000, retain_legacy=True)
        results["transition", strategy] = stats
        pd.DataFrame(trades).to_csv(DATA / f"transition_{strategy}_orders.csv", index=False)
        pd.DataFrame(daily).to_csv(DATA / f"transition_{strategy}_daily.csv", index=False)
    windows = rolling(data)
    windows.to_csv(DATA / "rolling36.csv", index=False)
    write_chart(windows)
    print("36-month CAGR wins:", int((windows.gap > 0).sum()), "/", len(windows))
    summary = pd.DataFrame.from_dict(results, orient="index").rename_axis(["scenario", "plan"])
    summary.to_csv(DATA / "summary.csv", float_format="%.6f")
    print(summary.round(2).to_string())
    print("Performance gate:", "PASS" if passes(results) else "FAIL")


if __name__ == "__main__":
    main()
