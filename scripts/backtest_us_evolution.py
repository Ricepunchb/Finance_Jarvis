"""Run with python -m scripts.backtest_us_evolution from the repository root."""
import json
from pathlib import Path

import numpy as np
import pandas as pd

from core.us_market.evolution import allocate_core, select_additions

OUT = Path("docs/us_evolution")
SEEDS = json.loads(Path("data/us_candidate_universe_seed.json").read_text())
SECTORS = {r["symbol"]: r["sector_etf"] for r in SEEDS
           if r["universe_tag"] != "US_CORE_ETF" and r["symbol"] not in {"VST", "FBY"}}
# Common starting equity sleeve. Unallocated capital stays in cash.
INITIAL = {"WMT": 0.4513, "LMT": 0.0471}
COST = 0.003


def scores(bars):
    close = bars.Close
    ret = close.pct_change(fill_method=None)
    momentum = close.pct_change(20, fill_method=None) * 100
    quarter = close.pct_change(62, fill_method=None) * 100
    sharpe = (ret.rolling(62).mean()*252 - .04) / (ret.rolling(62).std()*np.sqrt(252))
    average = close.rolling(20).mean()
    trend = (close >= average) & (average >= close.rolling(60).mean()*.98)
    volume = bars.Volume / bars.Volume.rolling(20).mean()
    sector = (50 + 2.5*momentum.sub(momentum.SPY, axis=0)
              + 1.5*quarter.sub(quarter.SPY, axis=0) + trend*15 - 5)
    sector = (sector.clip(15, 98)*.22).clip(4, 20)
    quant = np.select([trend, momentum > 0], [8, 4])
    quant = quant + np.select([sharpe >= 1.8, sharpe >= 1, sharpe >= .3], [6, 4.5, 2.5])
    quant += np.select([quarter >= 15, quarter >= 5, quarter > 0], [4, 2.5, 1])
    quant += np.select([volume >= 1.3, volume >= 1], [2.5, 1])
    # Approximate technical direction. Missing analyst, valuation and news scores
    # are held constant across names and dates, with sensitivity runs below.
    quant += np.select([trend, momentum < 0], [4.5, 0], default=2.5)
    frame = pd.DataFrame(quant, index=close.index, columns=close.columns)
    return pd.DataFrame({s: frame[s] + sector[etf] for s, etf in SECTORS.items()}).where(
        quarter[list(SECTORS)].notna()).round(1)


def replay(days, prices, ranks, evaluate, update, k, cost, lots=None):
    weights = INITIAL.copy()
    symbols = list(SECTORS)
    positions = np.zeros(len(symbols))
    cash = 1.
    turnover = 0.
    next_eval = next_update = 0
    values = [1.]
    for index, (day, price, candidates) in enumerate(zip(days, prices, ranks)):
        value = cash + positions @ price
        evaluation_due = day >= next_eval
        if evaluation_due:
            next_eval = day + evaluate
        if evaluation_due and day >= next_update:
            next_update = day + update
            additions = select_additions(candidates, weights, k) if k else []
            if additions:
                weights = allocate_core(weights, [x["symbol"] for x in additions])
            if additions or day == 0:
                target = np.array([weights.get(s, 0.) for s in symbols]) * value
                if lots is not None:
                    unit = lots[index] / 4000
                    target = np.floor(target / unit) * unit
                traded = np.abs(target - positions * price).sum()
                cash = value - target.sum() - traded * cost
                positions = target / price
                turnover += traded / value
        values.append(cash + positions @ price)
    nav = np.array(values)
    returns = np.diff(nav) / nav[:-1]
    return (nav[-1]-1, (nav/np.maximum.accumulate(nav)-1).min(),
            returns.mean()/returns.std()*np.sqrt(252), turnover, len(weights)-len(INITIAL))


def main():
    bars = pd.read_csv(OUT/"bars.csv", header=[0, 1], index_col=0, parse_dates=True)
    raw = scores(bars).shift(1)
    prices = bars.Open[list(SECTORS)].copy()
    assert not prices.isna().any().any() or all(not x.dropna().empty and x.loc[x.first_valid_index():].notna().all() for _, x in prices.items())
    prices = prices.fillna(1.)
    grid = [(e, u, k) for e in [1, 3, 7, 14, 28] for u in [7, 14, 28, 56]
            if e <= u for k in range(1, 5)] + [(7, 14, 0)]
    historical = pd.read_csv("docs/us_income_portfolio/market.csv", parse_dates=["date"])
    historical["unit"] = historical.open * historical.factor
    units = historical.pivot(index="date", columns="symbol", values="unit").reindex(
        index=prices.index, columns=prices.columns)
    keys = ["eval_days", "update_days", "k"]
    records = []
    extra = []
    for neutral, cost in [(33, COST), (29, COST), (37, COST), (33, .00065)]:
        ranks = [[{"symbol": s, "total_score": v + neutral} for s, v in row.dropna().items()]
                 for _, row in raw.iterrows()]
        if neutral == 33 and cost == COST:
            for start in ["2022-01-01", "2024-01-01", "2025-01-01"]:
                for offset in [0, 3, 6, 9, 12]:
                    sample = np.where(prices.index >= start)[0][offset:]
                    dates = prices.index[sample]
                    days = (dates-dates[0]).days.to_numpy()
                    inputs = (days, prices.iloc[sample].to_numpy(), [ranks[i] for i in sample])
                    lots = None
                    if start != "2022-01-01":
                        unit = units.iloc[sample]
                        assert not (unit.isna() & raw.iloc[sample].notna()).any().any()
                        lots = unit.fillna(1.).to_numpy()
                    for params in grid:
                        extra.append((start, offset, *params, *replay(*inputs, *params, cost, lots)))
        for year in range(2022, 2027):
            indices = np.where(prices.index.year == year)[0]
            for offset in [0, 3, 6, 9, 12]:
                sample = indices[offset:]
                dates = prices.index[sample]
                days = (dates-dates[0]).days.to_numpy()
                inputs = (days, prices.iloc[sample].to_numpy(), [ranks[i] for i in sample])
                for params in grid:
                    outcome = replay(*inputs, *params, cost)
                    records.append((neutral, cost, year, offset, *params, *outcome))
    df = pd.DataFrame(records, columns=["neutral", "cost", "year", "offset", *keys,
                                       "return", "drawdown", "sharpe", "turnover", "added"])
    df.to_csv(OUT/"runs.csv", index=False)
    base = df[(df.neutral == 33) & (df.cost == COST)]
    metrics = ["return", "drawdown", "sharpe", "turnover", "added"]
    continuous = pd.DataFrame(extra, columns=["start", "offset", *keys, *metrics])
    continuous.to_csv(OUT/"continuous.csv", index=False)
    train = base[base.year <= 2024].groupby(keys)[metrics].mean()
    test = base[base.year > 2024].groupby(keys)[metrics].mean()
    table = train.add_prefix("train_").join(test.add_prefix("test_")).reset_index()
    table = table.sort_values(["train_sharpe", "train_turnover", "eval_days"], ascending=[False, True, False])
    # Select by worst mean Sharpe across cost and missing-factor assumptions
    # on training years only. Prefer less turnover and fewer evaluations on ties.
    stress = df[df.year <= 2024].groupby(keys + ["neutral", "cost"]).sharpe.mean()
    table = table.join(stress.groupby(keys).min().rename("train_floor"), on=keys)
    table = table.sort_values(["train_floor", "train_turnover", "eval_days"], ascending=[False, True, False])
    table.to_csv(OUT/"comparison.csv", index=False)
    print(table[table.k > 0].head(5).to_string(index=False))
    print(table[(table.eval_days == 7) & (table.update_days == 14)].to_string(index=False))


if __name__ == "__main__":
    main()
