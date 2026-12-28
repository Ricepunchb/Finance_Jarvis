"""Session-aligned factors and labels. The caller supplies point-in-time observations."""

import re
from collections import defaultdict

import numpy as np
import pandas as pd

HORIZONS = (1, 5, 20)
FACTORS = (
    "rs20",
    "rs60",
    "residual20",
    "volume_surprise",
    "revision5",
    "revision20",
    "recommendation_change",
    "news_novelty",
    "disagreement",
    "target_range",
    "eps_revision",
)


def relative(values, period):
    if len(values) > period and values[-period - 1] > 0:
        return values[-1] / values[-period - 1] - 1


def price_factors(stock, benchmark, volume):
    result = {}
    for period in (20, 60):
        a, b = relative(stock, period), relative(benchmark, period)
        if a is not None and b is not None:
            result[f"rs{period}"] = a - b
    if len(stock) >= 61 and len(benchmark) >= 61:
        s, b = np.array(stock[-61:]), np.array(benchmark[-61:])
        y, x = np.diff(s) / s[:-1], np.diff(b) / b[:-1]
        if np.std(x) > 1e-10:
            slope, intercept = np.polyfit(x, y, 1)
            result["residual20"] = float((y - slope * x - intercept)[-20:].sum())
    if len(volume) > 20 and (avg := np.mean(volume[-21:-1])) > 0:
        result["volume_surprise"] = volume[-1] / avg
    return result


def tokens(item):
    titles = item.get("news_titles") or [item.get("latest_news_title") or ""]
    return set(re.findall(r"\w+", " ".join(titles).lower()))


def information(item, history, days, day):
    result = {}
    i = days.index(day)

    def prior(n):
        return history.get(days[i - n], {}) if i >= n else {}

    for k in (5, 20):
        a, b = item.get("target_mean_price"), prior(k).get("target_mean_price")
        if a and b and b > 0:
            result[f"revision{k}"] = a / b - 1
    old = prior(20)
    a, b = item.get("recommendation_mean"), old.get("recommendation_mean")
    if a is not None and b is not None:
        result["recommendation_change"] = b - a
    if (
        item.get("fiscal_period")
        and item["fiscal_period"] == old.get("fiscal_period")
        and old.get("eps")
        and item.get("eps") is not None
    ):
        result["eps_revision"] = (item["eps"] - old["eps"]) / abs(old["eps"])
    targets = item.get("analyst_targets") or []
    if len(targets) >= 2 and np.mean(targets) > 0:
        result["disagreement"] = np.std(targets) / np.mean(targets)
    elif (
        item.get("target_low")
        and item.get("target_high")
        and item.get("target_mean_price")
    ):
        result["target_range"] = (item["target_high"] - item["target_low"]) / item[
            "target_mean_price"
        ]
    new = tokens(item)
    past = [
        tokens(r)
        for d, r in history.items()
        if 0 < (pd.Timestamp(day) - pd.Timestamp(d)).days <= 30
    ]
    past = [p for p in past if p]
    if new and past:
        result["news_novelty"] = 1 - max(len(new & p) / len(new | p) for p in past)
    return result


def forward(bars, symbol, dates):
    # Cash dividends are earned only after the opening purchase session.
    series = [bars.get((symbol, d)) for d in dates]
    if not series or not all(series) or series[0]["open"] <= 0:
        return None
    return (
        series[-1]["close"] + sum(r.get("dividend") or 0 for r in series[1:])
    ) / series[0]["open"] - 1


def benchmark_return(bars, dates, us):
    if not us:
        return forward(bars, "069500", dates)
    spy, sgov = (forward(bars, s, dates) for s in ("SPY", "SGOV"))
    if spy is not None and sgov is not None:
        return 0.65 * spy + 0.35 * sgov


def rank_panel(panel):
    if panel.empty:
        return panel
    group = panel.groupby(["day", "asset"])
    ranks = group[list(FACTORS)].rank(pct=True, method="average")
    panel["composite"] = ranks.mean(axis=1).where(ranks.notna().sum(axis=1) >= 2)
    panel["percentile"] = group.composite.rank(pct=True)
    return panel


def block_interval(values, length, seed=42):
    n = len(values)
    if n < max(10, length * 2):
        return None
    rng = np.random.default_rng(seed)
    offsets = rng.integers(0, n, size=(1000, int(np.ceil(n / length)), 1))
    idx = ((offsets + np.arange(length)) % n).reshape(1000, -1)[:, :n]
    return np.quantile(np.asarray(values)[idx].mean(axis=1), [0.025, 0.975]).tolist()


def statistics(panel):
    records = defaultdict(list)
    if panel.empty:
        return []
    for (day, asset), g in panel.groupby(["day", "asset"]):
        if len(g) < 20:
            continue
        for h in HORIZONS:
            for factor in (*FACTORS, "baseline", "composite"):
                rows = g[
                    [factor, f"net{h}", f"return{h}", "symbol", "cost", "regime"]
                ].dropna()
                if (
                    len(rows) < 20
                    or rows[factor].nunique() < 2
                    or rows[f"net{h}"].nunique() < 2
                ):
                    continue
                n = len(rows) // 5
                order = rows.sort_values([factor, "symbol"])
                low, high = order.head(n), order.tail(n)
                ic = rows[factor].rank().corr(rows[f"net{h}"].rank())
                spread = (
                    high[f"return{h}"].mean()
                    - low[f"return{h}"].mean()
                    - high.cost.mean()
                    - low.cost.mean()
                )
                trimmed = (
                    (high[f"return{h}"] - high.cost).sort_values().iloc[:-1].mean()
                    - low[f"return{h}"].mean()
                    - low.cost.mean()
                )
                for regime in ("ALL", rows.regime.iloc[0]):
                    records[asset, regime, h, factor].append(
                        (ic, spread, trimmed, len(rows))
                    )
    out = []
    for (asset, regime, h, factor), data in records.items():
        ic, spread, trimmed, n = np.asarray(data).T
        out.append(
            dict(
                asset=asset,
                regime=regime,
                horizon=h,
                factor=factor,
                sessions=len(ic),
                observations=int(n.sum()),
                rank_ic=ic.mean(),
                icir=ic.mean() / ic.std(ddof=1)
                if len(ic) > 1 and ic.std(ddof=1) > 0
                else None,
                net_spread=spread.mean(),
                trimmed_spread=trimmed.mean(),
                ci95=block_interval(spread, h),
            )
        )
    return out
