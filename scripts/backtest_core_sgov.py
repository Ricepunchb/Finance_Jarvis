"""Run python -m scripts.backtest_core_sgov. Add --download to fetch missing data."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from core.backtest.metrics import calculate_backtest_metrics
from core.backtest.us_strategy import run_us_three_sleeve_backtest
from core.us_market.strategy import USThreeSleeveConfig


DATA = Path("data/core_sgov_20261225")
OUTPUT = Path("docs/2026-12-25-core-sgov.csv")
# Meritz Core anchors on 2026-12-25, fixed retrospectively.
ANCHORS = dict(SCHD=.0577, WMT=.5037, VST=.0728, GOOGL=.126, AMZN=.1112, ANGX=.1286)
START, END = "2023-12-26", "2026-12-24"
CAP = .35
MAR = .035
METRICS = ["sortino", "return_pct", "mdd_pct"]  # signed drawdown, higher is better


def download_missing():
    import yfinance as yf

    missing = [s for s in [*ANCHORS, "SGOV"] if not (DATA / f"{s}.csv").exists()]
    if not missing:
        return
    prices = yf.download(missing, start="2021-07-01", end="2026-12-25",
                         auto_adjust=False, actions=True, progress=False)
    DATA.mkdir(parents=True, exist_ok=True)
    for symbol in missing:
        frame = prices.xs(symbol, level=1, axis=1).dropna(subset=["Close"]).reset_index()
        if frame.empty:
            raise ValueError(f"No bars for {symbol}")
        frame.columns = [c.lower().replace(" ", "_") for c in frame.columns]
        frame.to_csv(DATA / f"{symbol}.csv", index=False)


def load_bars():
    bars = {s: pd.read_csv(DATA / f"{s}.csv") for s in [*ANCHORS, "SGOV"]}
    dates = bars["SGOV"].date
    assert dates.iloc[-1] == END and dates.is_monotonic_increasing and dates.is_unique
    for frame in bars.values():
        assert frame.date.tolist() == dates[dates >= frame.date.iloc[0]].tolist()
        assert (frame[["open", "high", "low", "close", "adj_close"]] > 0).all().all()
        assert (frame.dividends >= 0).all()
    return bars


def simulate(bars, core, start, end, cash, fee, equal):
    cfg = USThreeSleeveConfig(core_budget=core/100, income_budget=0,
                              sgov_floor=1-core/100, rebalance_trading_days=30,
                              core_weight_mode="equal" if equal else "user_weights")
    r = run_us_three_sleeve_backtest(
        list(bars), bars, start, end, initial_cash=cash, target_weights=ANCHORS,
        fee_rate=fee, slippage_pct=.0005, div_tax_rate=.15, config=cfg,
        core_risk=(CAP, .08, 10))
    snaps = r.daily_snapshots
    assert snaps[0].date == start and snaps[-1].date == end
    assert min(s.cash for s in snaps) >= -1e-6
    nav = np.array([cash] + [s.total_equity for s in snaps])
    assert np.isfinite(nav).all() and nav.min() > 0
    excess = np.diff(nav) / nav[:-1] - MAR/252
    sortino = excess.mean() * np.sqrt(252 / np.mean(np.minimum(excess, 0)**2))
    mdd = (nav / np.maximum.accumulate(nav) - 1).min() * 100
    ref = calculate_backtest_metrics(r, risk_free_rate_annual=MAR)["strategy"]
    assert abs(ref["sortino"] - sortino) <= .00501 and abs(ref["mdd_pct"] - mdd) <= .00501
    avg_core = np.mean([sum(p["value"] for sym, p in s.positions.items() if sym != "SGOV")
                        / s.total_equity for s in snaps])
    weights = [1/len(ANCHORS)]*len(ANCHORS) if equal else ANCHORS.values()
    return dict(core_pct=core, sgov_pct=100-core,
                capped_core_pct=sum(min(w*core, CAP*100) for w in weights),
                mean_core_pct=100*avg_core, sortino=sortino, return_pct=r.total_return_pct,
                mdd_pct=mdd, final_usd=r.final_equity, trades=len(r.trades), sessions=len(snaps))


def run_scenario(scenario):
    name, start, end, cash, fee, equal = scenario
    bars = load_bars()
    step = 1 if name in ("base", "nav") else 5
    rows = [simulate(bars, pct, start, end, cash, fee, equal) for pct in range(65, 96, step)]
    table = pd.DataFrame(rows)
    table["beats_65_all"] = (table[METRICS] > table.loc[0, METRICS]).all(axis=1)
    print(name, "beats 65/35:", table.loc[table.beats_65_all, "core_pct"].tolist(), flush=True)
    return table.assign(scenario=name, start=start, end=end, initial_usd=cash, fee=fee)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    if parser.parse_args().download:
        download_missing()
    scenarios = [
        ("base", START, END, 4000, .00015, False),
        ("nav", START, END, 4069.21, .00015, False),
        ("early", START, "2025-12-31", 4000, .00015, False),
        ("recent", "2026-01-02", END, 4000, .00015, False),
        ("post_splits", "2024-11-01", END, 4000, .00015, False),
        ("full_history", "2022-01-03", END, 4000, .00015, False),
        ("higher_fee", START, END, 4000, .0025, False),
        ("larger", START, END, 100000, .00015, False),
        ("equal", START, END, 4000, .00015, True),
    ]
    with ProcessPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(run_scenario, scenarios))
    OUTPUT.parent.mkdir(exist_ok=True)
    pd.concat(results, ignore_index=True).to_csv(OUTPUT, index=False, float_format="%.8f")


if __name__ == "__main__":
    main()
