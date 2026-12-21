"""Read-only replay of observed US five-factor scores and coverage of the timing grid.

Run with JARVIS_PROFILE=meritz .venv/bin/python -m scripts.verify_us_evolution.
Inputs are saved score snapshots plus the same adjusted bars as the original grid.
"""
import asyncio
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import aiosqlite
import pandas as pd

from core.us_market.discovery import STATE_US_DISCOVERY_CACHE, load_us_seed_candidates
from core.us_market.discovery_news import discovery_alerts, news_points
from core.us_market.evolution import select_additions

OUT = Path("docs/us_evolution")
NY = ZoneInfo("America/New_York")
FACTORS = ("quant_tech_pts", "consensus_pts", "sector_macro_pts", "valuation_pts")
COST = .003


async def observations():
    """Preserve the public score fields from other profiles before their caches rotate."""
    archive = OUT / "observed_factors.csv"
    records = []
    if archive.exists():
        records = pd.read_csv(archive).to_dict("records")
    for profile in ("isa", "real", "meritz"):
        async with aiosqlite.connect(f"file:data/jarvis_{profile}.db?mode=ro", uri=True) as conn:
            conn.row_factory = aiosqlite.Row
            if profile == "meritz":
                rows = await conn.execute_fetchall(
                    "SELECT snapshot, decision FROM us_evolution_history ORDER BY scored_at"
                )
                before = json.loads(rows[0]["decision"])["before"]
            else:
                rows = await conn.execute_fetchall(
                    "SELECT value AS snapshot FROM engine_state WHERE key=?", (STATE_US_DISCOVERY_CACHE,)
                )
            for row in rows:
                snapshot = json.loads(row["snapshot"])
                ts = snapshot["scored_at"]
                feed = snapshot.get("news_feed")
                news, _ = await discovery_alerts(conn, ts) if not feed else ({}, {})
                for candidate in snapshot["candidates"]:
                    symbol = candidate["symbol"]
                    if candidate["universe_tag"] == "US_CORE_ETF":
                        continue
                    components = {key: candidate[key] for key in FACTORS}
                    published = candidate["news_surprise_pts"]
                    subtotal = sum(components.values())
                    if abs(subtotal + published - candidate["total_score"]) > .01:
                        raise ValueError(f"Factor sum mismatch: {symbol} at {ts}")
                    points = published if feed else news_points(news.get(symbol))
                    records.append(dict(
                        profile=profile, ts=ts, symbol=symbol, **components,
                        original_news=published, news_surprise_pts=points,
                        total_score=round(subtotal + points, 1),
                        live_feed=bool(feed and feed.get("healthy")),
                        original_total=candidate["total_score"],
                    ))
    data = pd.DataFrame(records).drop_duplicates(["profile", "ts", "symbol"], keep="last")
    data = data.sort_values(["ts", "symbol"])
    data.to_csv(archive, index=False)
    return data, before


def verify(data, before, bars):
    stocks = {s["symbol"] for s in load_us_seed_candidates() if s["universe_tag"] != "US_CORE_ETF"}
    available = stocks - {"FBY", "VST"}
    sessions = bars.index
    candidates = []
    after_close = {}
    for ts, rows in data.groupby("ts"):
        scored = pd.Timestamp(ts, unit="s", tz=NY)
        day = scored.tz_localize(None).normalize()
        pool = rows[rows.symbol.isin(available)]
        if set(pool.symbol) != available:
            continue
        if scored.hour >= 16 and rows.live_feed.all() and day in sessions:
            after_close[day] = pool.to_dict("records")
        entry = sessions.searchsorted(day, side="right" if (scored.hour, scored.minute) >= (9, 30) else "left")
        for k in range(1, 5):
            picks = select_additions(pool.to_dict("records"), before, k)
            symbols = [p["symbol"] for p in picks]
            outcome = None
            if symbols and entry + 4 < len(sessions):
                start = bars.Open.iloc[entry][symbols]
                end = bars.Close.iloc[entry+4][symbols]
                if start.notna().all() and end.notna().all():
                    outcome = ((end/start * (1-COST)/(1+COST) - 1).mean()) * 100
            candidates.append(dict(
                timestamp_ny=scored.isoformat(), profile=rows.profile.iloc[0], k=k,
                symbols=" ".join(symbols), prices_from=sessions[entry] if entry < len(sessions) else None,
                prices_to=sessions[entry+4] if entry+4 < len(sessions) else None,
                five_session_return_pct=outcome,
            ))
    result = pd.DataFrame(candidates)
    result.to_csv(OUT/"observed_picks.csv", index=False)
    # The live scheduler performs updates only on evaluation days. A missing
    # observation cannot stand in for a different date or a future quote.
    grid = pd.read_csv(OUT/"comparison.csv").query("k > 0")
    calendar = sessions[sessions >= pd.Timestamp(data.ts.min(), unit="s", tz=NY).date().isoformat()]
    counts = []
    for row in grid.itertuples():
        evaluations = updates = matched = 0
        next_eval = next_update = calendar[0]
        for session in calendar:
            if session < next_eval:
                continue
            evaluations += 1
            next_eval = session + pd.Timedelta(days=row.eval_days)
            if session >= next_update:
                updates += 1
                matched += int(session in after_close)
                next_update = session + pd.Timedelta(days=row.update_days)
        counts.append(dict(eval_days=row.eval_days, update_days=row.update_days, k=row.k,
                           evaluations=evaluations, updates=updates, observed_updates=matched,
                           missing_updates=updates-matched))
    coverage = pd.DataFrame(counts)
    coverage.to_csv(OUT/"observed_coverage.csv", index=False)
    print(result.to_string(index=False))
    print("complete schedules", len(coverage.query("missing_updates == 0")), "/", len(coverage))


async def main():
    data, before = await observations()
    bars = pd.read_csv(OUT/"bars.csv", header=[0, 1], index_col=0, parse_dates=True)
    verify(data, before, bars)


if __name__ == "__main__":
    asyncio.run(main())
