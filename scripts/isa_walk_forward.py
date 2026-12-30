"""Expanding-window ISA research. This program cannot change live weights."""
import argparse
import asyncio

import pandas as pd

from core.isa_growth import GRID, LEGACY, etf_mix
from scripts.backtest_isa_growth import DATA, download, load, simulate


ETF = list(etf_mix(GRID[0]))
OUT = DATA / "walk_forward"


def rank(data, test_year):
    train = [(d, v) for d, v in data if d < str(test_year)]
    rows = []
    for pct in GRID:
        for monthly in (0, 100_000):
            stats, _, _ = simulate(train, etf_mix(pct), end=f"{test_year-1}-12",
                                   monthly=monthly, cap=.30)
            rows.append(dict(us=pct, monthly=monthly, year=test_year,
                             calmar=stats["cagr"] / abs(stats["mdd"]), **stats))
    table = pd.DataFrame(rows)
    scores = table.groupby("us")[["calmar", "cagr"]].mean()
    best = scores.sort_values(["calmar", "cagr"], ascending=False, kind="stable").index[0]
    return int(best), table


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    if parser.parse_args().download:
        asyncio.run(download(ETF + list(LEGACY)))
    data = load(ETF + list(LEGACY))
    OUT.mkdir(exist_ok=True)
    training, forward = [], []
    for year in range(2023, 2027):
        winner, table = rank(data, year)
        training.append(table)
        print(year, "selected US %", winner, flush=True)
        for us in GRID:
            for monthly in (0, 100_000):
                stats, _, _ = simulate(data, etf_mix(us), start=f"{year}-01",
                                       end=f"{year}-12", monthly=monthly, cap=.30)
                forward.append(dict(year=year, us=us, selected=us == winner, monthly=monthly, **stats))
    train, test = pd.concat(training), pd.DataFrame(forward)
    train.to_csv(OUT / "fit.csv", index=False)
    test.to_csv(OUT / "oos.csv", index=False)
    summary = train[train.year == 2026].groupby("us")[["calmar", "cagr", "mdd"]].mean()
    final = test[test.year == 2026].groupby("us")[["twr", "mdd"]].mean()
    summary = summary.join(final.add_prefix("test_")).assign(kr=lambda x: 85-x.index)
    summary.to_csv(OUT / "grid.csv")
    print(summary.round(4).to_string())
    print(test[test.selected][["year","monthly","us","twr","mdd"]].round(3).to_string(index=False))
    checks = []
    for name, params in (("base", {}), ("monthly", dict(monthly=100_000)),
                         ("stress", dict(cost=.002)), ("larger", dict(initial=5_000_000)),
                         ("transition", dict(retain_legacy=True, monthly=100_000))):
        stats, daily, trades = simulate(data, etf_mix(winner), cap=.30, **params)
        checks.append(dict(scenario=name, us=winner, **stats))
        for kind, rows in [("daily", daily), ("orders", trades)]:
            pd.DataFrame(rows).to_csv(OUT / f"{name}_{kind}.csv", index=False)
    pd.DataFrame(checks).to_csv(OUT / "sensitivity.csv", index=False)
    print(pd.DataFrame(checks).round(2).to_string(index=False))


if __name__ == "__main__":
    main()
