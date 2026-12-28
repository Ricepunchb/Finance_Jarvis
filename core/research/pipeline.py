"""Build research datasets from a bounded, local read-only snapshot."""

import json
import math
from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from core.accounting import currency_for
from core.exit_guard import trailing_params
from core.ledger.model import zone
from core.meta_labeling import label_triple_barrier
from core.repositories.observations import session_at
from core.research import factors, models, replay
from core.research.history import (
    day_of,
    days_in,
    diagnostic,
    executions,
    opening_holdings,
    prices,
    scans,
    tables,
)

PROFILES = {
    "meritz": ("overseas", 20),
    "real": ("domestic", 5),
    "isa": ("domestic", 20),
}


def panel_for(scored, market, days, bars, history, costs):
    us = market == "overseas"
    benchmark = "SPY" if us else "069500"
    versions = {}
    index = 0
    rows = []
    previous = defaultdict(dict)
    # Latest scan and last observable bar as of local EOD. Only the next session can trade.
    daily = {}
    for ts, (source, n, items) in scored:
        day = day_of(ts, market) if source == "snapshot" else session_at(market, ts)
        if day in days:
            daily[day] = (ts, source, n, items)
    for day, (ts, source, n, items) in sorted(daily.items()):
        cutoff = datetime.combine(
            date.fromisoformat(day) + timedelta(days=1),
            datetime.min.time(),
            zone(market),
        ).timestamp()
        while index < len(history) and history[index][0] < cutoff:
            _, pair, row = history[index]
            versions[pair] = row
            index += 1
        j = days.index(day)
        past = days[max(0, j - 60) : j + 1]
        market_close = [
            versions[benchmark, d]["close"] for d in past if (benchmark, d) in versions
        ]
        if source == "snapshot" and not any((s, day) in versions for s in items):
            continue
        trend = (
            factors.relative(market_close, 20)
            if len(market_close) == len(past)
            else None
        )
        for symbol, item in items.items():
            if symbol in ("SPY", "SGOV", "069500"):
                continue
            row = dict.fromkeys(factors.FACTORS, np.nan)
            group = (
                "etf"
                if symbol in costs.etfs or "ETF" in str(item.get("universe_tag", ""))
                else "stock"
            )
            row.update(
                day=day,
                symbol=symbol,
                asset=group,
                source=source,
                scan_at=ts,
                universe_size=n,
                regime="UNKNOWN" if trend is None else ("UP" if trend >= 0 else "DOWN"),
                baseline=item.get("score", item.get("total_score")),
                cost=costs.roundtrip(symbol),
            )
            if len(market_close) == len(past) and all(
                (symbol, d) in versions for d in past
            ):
                row.update(
                    factors.price_factors(
                        [versions[symbol, d]["close"] for d in past],
                        market_close,
                        [versions[symbol, d]["volume"] for d in past],
                    )
                )
            row.update(factors.information(item, previous[symbol], days, day))
            previous[symbol][day] = item
            for h in factors.HORIZONS:
                dates = days[j + 1 : j + 1 + h]
                value = bench = None
                if len(dates) == h:
                    value = factors.forward(bars, symbol, dates)
                    bench = factors.benchmark_return(bars, dates, us)
                row[f"return{h}"] = value if value is not None else np.nan
                row[f"net{h}"] = (
                    value - bench - row["cost"]
                    if value is not None and bench is not None
                    else np.nan
                )
            rows.append(row)
    return factors.rank_panel(pd.DataFrame(rows))


def signal_features(ctx, kind):
    tech = ctx.get("tech_signal") or {}
    meta = (ctx.get("meta_labeling") or {}).get("features") or {}
    if not isinstance(tech, dict) or "strength" not in tech:
        return None
    flow = ctx.get("flow_signal") or {}
    common = (
        float(tech["strength"]),
        float(tech.get("is_uptrend") or 0),
        float(flow.get("score") or 0),
        float(ctx.get("current_weight") or 0),
        float(ctx.get("target_weight") or 0),
        float(kind == "add"),
        float(kind == "reentry"),
        float(kind == "dca"),
    )
    return common + tuple(
        float(meta.get(k) or 0)
        for k in (
            "combined_strength",
            "dist_sma20_atr",
            "rsi_norm",
            "atr_pct_rank_60d",
            "rel_strength_20d",
            "regime_score",
        )
    )


def sample_sets(log, market, days, bars, costs, horizon, isa):
    data = {"barrier": [], "excess": []}
    seen = set()
    sold = set()
    for d, s, side, qty, reason, ts, ctx in log:
        if side == "SELL":
            sold.add(s)
        if side != "BUY" or qty <= 0 or d not in days or s == "SGOV":
            continue
        kind = (
            "dca"
            if isa and reason == "onboarding_tranche"
            else (
                "add" if ctx.get("qty_before") else ("reentry" if s in sold else "new")
            )
        )
        if (d, s, kind) in seen:
            continue
        seen.add((d, s, kind))
        features = signal_features(ctx, kind)
        if not features or not np.isfinite(features).all():
            continue
        i = days.index(d)
        for name, h in (("barrier", 15), ("excess", horizon)):
            future = days[i + 1 : i + 1 + h]
            if len(future) != h:
                if name == "excess":
                    data[name].append(
                        models.Sample(d, None, s, features, None, kind, np.nan, ts)
                    )
                continue
            raw = factors.forward(bars, s, future)
            bench = factors.benchmark_return(bars, future, market == "overseas")
            if raw is None or bench is None:
                continue
            net = raw - bench - costs.roundtrip(s)
            label = int(net > 0)
            if name == "barrier":
                atr = (ctx.get("exit_check") or {}).get("atr_pct")
                kw = (
                    {"arm_atr_mult": 5.5, "min_arm_pct": 0.25, "uptrend_mult": 1.25}
                    if market == "overseas"
                    else {}
                )
                _, arm = trailing_params(atr, is_uptrend=bool(features[1]), **kw)
                label = label_triple_barrier(
                    pd.DataFrame([bars[s, t] for t in future]),
                    entry_price=bars[s, future[0]]["open"],
                    stop_loss_pct=0.06,
                    arm_pct=arm,
                    horizon_days=h,
                    min_vert_return=costs.roundtrip(s),
                )
            data[name].append(
                models.Sample(d, future[-1], s, features, label, kind, net, ts)
            )
    return data


def decision_log(c, market, days):
    result = []
    for row in c.execute(
        "SELECT symbol,action,qty,reason,ts,context_json FROM decision_log ORDER BY ts,id"
    ):
        s, side, n, r, ts, body = row
        d = day_of(ts, market)
        if d in days:
            result.append((d, s, side, int(n or 0), r, ts, json.loads(body or "{}")))
    return result


def event_map(log, days, ranks, probabilities, intraday=False):
    events = defaultdict(list)
    for d, s, side, n, r, ts, ctx in log:
        pair = ctx.get("signal_pair")
        base = (pair or {}).get("base")
        if (side not in ("BUY", "SELL") or n <= 0) and not (
            base and not pair.get("live")
        ):
            continue
        i = bisect_right(days, d)
        if i >= len(days) and not intraday:
            continue
        qty = n * (1 if side == "BUY" else -1) if side in ("BUY", "SELL") else 0
        forced = r in (
            "STOP_LOSS",
            "risk_excluded_liquidation",
            "US_CORE_CAP",
            "TRAILING_TAKE_PROFIT",
            "TRAILING_BREAKEVEN_EXIT",
        )
        baseline = (
            None
            if not pair
            else (
                0
                if not base
                else int(base["qty"]) * (1 if base["side"] == "buy" else -1)
            )
        )
        if pair and pair["base"] == pair["live"]:
            baseline = qty
        score = (ctx.get("kr_combined") or ctx.get("tech_signal") or {}).get("strength")
        rank_day = days[i - 2] if intraday and i >= 2 else (None if intraday else d)
        events[d if intraday else days[i]].append(
            replay.Event(
                s,
                qty,
                r,
                ts,
                ranks.get((rank_day, s)),
                probabilities.get((ts, s)) if qty > 0 else None,
                score,
                baseline,
                1.0
                if (ctx.get("portfolio_risk") or {}).get("mode") == "active"
                else float(
                    (ctx.get("portfolio_risk") or {}).get("combined_risk_mult", 1)
                ),
                forced,
            )
        )
    return events


def replay_period(
    c, market, days, log, fills, marks, bars, costs, isa, ranks, probs, mode, quality
):
    if not days:
        return {"status": "INSUFFICIENT"}
    anchor = days_in(
        market, str(date.fromisoformat(days[0]) - timedelta(days=15)), days[0]
    )[-2]
    row = c.execute(
        """SELECT trading_day,cash_balance FROM daily_nav_snapshots WHERE market=?
        AND currency=? AND trading_day>=? AND trading_day<? ORDER BY trading_day LIMIT 1""",
        (market, costs.currency, anchor.replace("-", ""), days[-1].replace("-", "")),
    ).fetchone()
    if not row:
        return {"status": "INSUFFICIENT", "reason": "missing_start_nav"}
    start = date.fromisoformat(row[0]).isoformat()
    if market == "overseas":
        stamp = c.execute(
            "SELECT recorded_at FROM daily_nav_snapshots WHERE trading_day=? AND market=?",
            (row[0], market),
        ).fetchone()[0]
        evidence = (
            "close_evidence" in tables(c)
            and c.execute(
                "SELECT 1 FROM close_evidence WHERE trading_day=? AND market=?",
                (row[0], market),
            ).fetchone()
        )
        if not evidence and session_at(market, stamp) != start:
            return {"status": "INSUFFICIENT", "reason": "pre_market_baseline"}
    actual = c.execute(
        "SELECT symbol,qty FROM close_positions WHERE market=? AND trading_day=?",
        (market, row[0]),
    ).fetchall()
    holdings = opening_holdings(c, market, start, fills)
    if actual:
        from collections import Counter

        holdings = Counter({s: int(n) for s, n in actual})
        if any(int(n) != n for _, n in actual):
            return {"status": "INSUFFICIENT", "reason": "fractional_positions"}
    if holdings is None or any(
        n < 0 or (n and (s, start) not in marks) for s, n in holdings.items()
    ):
        return {
            "status": "INSUFFICIENT",
            "reason": "missing_initial_positions_or_marks",
        }
    snapshot = c.execute(
        """SELECT nav,holdings_value FROM daily_nav_snapshots
        WHERE market=? AND trading_day=?""",
        (market, row[0]),
    ).fetchone()
    valuation_gap = (
        sum(n * marks[s, start] for s, n in (+holdings).items())
        - snapshot["holdings_value"]
    )
    if quality["status"] == "VERIFIED" and abs(valuation_gap) > (
        1 if costs.currency == "KRW" else 0.01
    ):
        return {
            "status": "INSUFFICIENT",
            "reason": "initial_valuation_mismatch",
            "difference": valuation_gap,
        }
    residual = snapshot["nav"] - snapshot["holdings_value"] - row[1]
    initial = (
        row[1] + residual,
        dict(+holdings),
        {s: marks[s, start] for s in +holdings},
    )
    dates = [d for d in days if d > start]
    flows = defaultdict(float)
    for r in c.execute(
        "SELECT * FROM cash_flows WHERE market=? AND verified=1 AND flow_type IN ('DEPOSIT','WITHDRAWAL')",
        (market,),
    ):
        d = date.fromisoformat(r["flow_date"]).isoformat()
        if r["currency"] == costs.currency and start < d <= days[-1]:
            flows[next(t for t in dates if t >= d)] += abs(r["amount"]) * (
                1 if r["flow_type"] == "DEPOSIT" else -1
            )
    intraday = None
    if mode == "intraday":
        intraday = defaultdict(list)
        for s, ts, px in c.execute(
            "SELECT symbol,bar_start,open FROM intraday_bars WHERE market=? AND open>0 ORDER BY bar_start",
            (market,),
        ):
            intraday[s, day_of(ts, market)].append((ts, px))
        if not any(d in dates for s, d in intraday):
            return {"status": "INSUFFICIENT", "reason": "no_intraday_bars"}
    events = event_map(
        [r for r in log if r[0] > start], days, ranks, probs, intraday is not None
    )
    for d, s, n, v, r in fills:
        if r == "manual_or_unclassified" and d in dates:
            events[d].append(replay.Event(s, n, r, mandatory=True))
    result = replay.compare(
        dates,
        bars,
        events,
        initial,
        costs,
        flows,
        isa=isa,
        intraday=intraday,
        probabilities=bool(probs),
    )
    result.update(
        opening=start,
        opening_unsettled=residual,
        opening_valuation_gap=valuation_gap,
        account_quality=quality["status"],
        assumptions=[
            "historical_decision_stream",
            "opening_unsettled_as_cash",
            "verified_flows_only",
            "known_dividends_only",
            "unobserved_fills_excluded",
        ],
    )
    return result


def run(
    c,
    profile,
    start,
    end,
    quality,
    adjustments=(),
    other_marks=None,
    mode="daily",
    cost_config=None,
):
    market, horizon = PROFILES[profile]
    days = days_in(market, start, end)
    if not days:
        raise ValueError("No trading days")
    asof = (
        datetime.combine(
            date.fromisoformat(end) + timedelta(days=1),
            datetime.min.time(),
            zone(market),
        ).timestamp()
        - 1e-5
    )
    bars, marks, history = prices(c, market, end, asof)
    if other_marks:
        marks = {**other_marks, **marks}
    scored = [r for r in scans(c, market) if r[0] <= asof]
    names = dict(c.execute("SELECT symbol,name FROM stock_master"))
    etfs = {"069500", "SPY", "SGOV", "SCHD", "VOO", "QQQ"}
    etfs.update(
        s
        for s, n in names.items()
        if (n or "").startswith(
            (
                "KODEX",
                "ACE ",
                "TIGER",
                "PLUS ",
                "SOL ",
                "RISE ",
                "HANARO",
                "KIWOOM",
                "KoAct",
            )
        )
    )
    costs = replay.CostModel(
        currency_for(market), frozenset(etfs), **(cost_config or {})
    )
    lookback = days_in(
        market, str(date.fromisoformat(start) - timedelta(days=150)), end
    )
    panel = panel_for(scored, market, lookback, bars, history, costs)
    ranks = {}
    if not panel.empty:
        panel = panel[panel.day >= start]
        ranks = {
            (r.day, r.symbol): r.percentile
            for r in panel.itertuples()
            if math.isfinite(r.percentile)
        }
    log = decision_log(c, market, days)
    sets = sample_sets(log, market, days, bars, costs, horizon, profile == "isa")
    evaluations = []
    probs = {}
    for label, samples in sets.items():
        for estimator in ("ridge", "lightgbm"):
            result, preds = models.evaluate(
                samples, days, 15 if label == "barrier" else horizon, estimator
            )
            evaluations.append(dict(label=label, **result))
            if label == "excess" and estimator == "ridge":
                probs.update({(r.timestamp, r.symbol): p for r, p, b in preds})
    late = []
    fills = executions(c, market, adjustments, late)
    mtm = diagnostic(c, market, start, days[-1], marks, fills)
    mtm["delayed_records"] = [
        x
        for x in late
        if start <= x["trade_day"] <= end or start <= x["recorded"] <= end
    ]
    if adjustments:
        mtm["estimated_adjustments"] = list(adjustments)
    # Realized decision labels are observational diagnostics only.
    labels = [s for s in sets["excess"] if s.label is not None]
    mtm["buy_labels"] = {
        kind: {
            "horizon": horizon,
            "count": len(group),
            "mean_net_excess": float(np.mean([s.net for s in group])),
            "positive_fraction": sum(s.net > 0 for s in group) / len(group),
        }
        for kind in ("all", "new", "add", "reentry", "dca")
        if (group := [s for s in labels if kind == "all" or s.kind == kind])
    }
    comparison = replay_period(
        c,
        market,
        days,
        log,
        fills,
        marks,
        bars,
        costs,
        profile == "isa",
        ranks,
        probs,
        mode,
        quality,
    )
    by_path = comparison.get("paths", {})
    for name, data in by_path.items():
        if name in ("Control", "Benchmark", "Selection", "SPY"):
            continue
        base = by_path["Control"]
        # Never count a historical reconstruction as forward shadow evidence.
        delta = np.array(
            [a["return"] - b["return"] for a, b in zip(data["daily"], base["daily"])]
        )
        data["diagnostic_fold_excess"] = [
            float(x.sum()) for x in np.array_split(delta, 3) if len(x)
        ]
        data["gate"] = "COLLECTING"
    observed = [r for r in scored if start <= day_of(r[0], market) <= end]
    universe = {s for _, (_, _, items) in observed for s in items}
    coverage = {
        "scans": len(observed),
        "candidates": len(universe),
        "after_close_rows": len(panel),
        "candidates_with_daily_bars": len(
            {s for s, d in bars if s in universe and d >= start}
        ),
        "decision_count": len(log),
        "buy_count": sum(row[2] == "BUY" for row in log),
        "paired_decisions": sum("signal_pair" in row[-1] for row in log),
        "holds": c.execute("SELECT count(*) FROM ledger_holds").fetchone()[0],
    }
    if "discovery_score_history" in tables(c):
        coverage["legacy_daily_only"] = c.execute(
            "SELECT count(*) FROM discovery_score_history WHERE scored_date BETWEEN ? AND ?",
            (start, end),
        ).fetchone()[0]
    return {
        "profile": profile,
        "market": market,
        "currency": costs.currency,
        "start": start,
        "end": end,
        "benchmark": "SPY 65% + SGOV 35%" if market == "overseas" else "069500",
        "mode": mode,
        "version": "research-v1",
        "seed": 42,
        "costs": {
            "fee": costs.fee,
            "slippage": costs.slippage,
            "stock_sell_tax": costs.tax if market == "domestic" else 0,
        },
        "quality": quality,
        "coverage": coverage,
        "diagnostic": mtm,
        "factors": factors.statistics(panel),
        "models": evaluations,
        "attribution": comparison,
    }, panel
