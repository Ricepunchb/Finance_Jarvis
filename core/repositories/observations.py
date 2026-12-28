"""Immutable research observations. No access to order submission."""

import json
import logging
import math
import time
from datetime import date, datetime
from datetime import time as clock

from core.accounting import sessions
from core.ledger.model import zone
from core.ledger.store import writer
from core.utils.us_calendar import regular_close

logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS discovery_runs(
 id INTEGER PRIMARY KEY, market TEXT NOT NULL, decision_at REAL NOT NULL, session TEXT,
 universe_size INTEGER NOT NULL, config_json TEXT NOT NULL, UNIQUE(market,decision_at));
CREATE TABLE IF NOT EXISTS candidate_observations(
 run_id INTEGER REFERENCES discovery_runs(id), symbol TEXT NOT NULL, published_at REAL,
 available_at REAL NOT NULL, observed_at REAL NOT NULL, features TEXT NOT NULL,
 PRIMARY KEY(run_id,symbol));
CREATE TABLE IF NOT EXISTS selection_events(
 id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES discovery_runs(id), symbol TEXT, ts REAL,
 action TEXT, reason TEXT, decision_id INTEGER UNIQUE);
CREATE TRIGGER IF NOT EXISTS research_decision AFTER INSERT ON decision_log
BEGIN
 INSERT INTO selection_events(run_id,symbol,ts,action,reason,decision_id)
 VALUES((SELECT id FROM discovery_runs WHERE decision_at<=NEW.ts ORDER BY decision_at DESC LIMIT 1),
 NEW.symbol,NEW.ts,NEW.action,NEW.reason,NEW.id);
END;
CREATE TABLE IF NOT EXISTS market_observations(
 market TEXT,symbol TEXT,day TEXT,observed_at REAL,source TEXT,open REAL,high REAL,low REAL,
 close REAL,volume REAL,dividend REAL,PRIMARY KEY(market,symbol,day,observed_at));
CREATE INDEX IF NOT EXISTS observation_session ON discovery_runs(market,session,decision_at);
"""


def session_at(market, ts):
    local = datetime.fromtimestamp(ts, zone(market))
    day = local.date()
    end = regular_close(day) if market == "overseas" else clock(15, 30)
    if local.time() >= end and list(sessions(market, str(day), str(day))):
        return str(day)
    return None


def completed_bars(frame, market, ts):
    try:
        return _bars(frame, market, ts)
    except (ValueError, TypeError, OverflowError, AttributeError):
        logger.warning("Unusable research bars for %s", market)
        return []


def _bars(frame, market, ts):
    now = datetime.fromtimestamp(ts, zone(market))
    if frame.empty or not {"date", "open", "high", "low", "close", "volume"} <= set(
        frame
    ):
        return []
    result = []
    for row in frame.tail(100).to_dict("records"):
        day = date.fromisoformat(str(row["date"])[:10])
        if day > now.date() or (day == now.date() and not session_at(market, ts)):
            continue
        values = tuple(
            float(row[k]) for k in ("open", "high", "low", "close", "volume")
        )
        if (
            min(values[:4]) > 0
            and all(map(math.isfinite, values))
            and values[1] >= values[2]
        ):
            result.append((str(day), *values, row.get("dividends")))
    return result


async def save_bars(c, market, symbol, ts, bars, source):
    if not bars:
        return
    # Append only new sessions or revised prices. Never rewrite a historical snapshot.
    prev = await c.execute_fetchall(
        """SELECT day,open,high,low,close,volume,dividend FROM market_observations
        WHERE market=? AND symbol=? AND day>=? ORDER BY observed_at""",
        (market, symbol, bars[0][0]),
    )
    known = {r[0]: tuple(r)[1:] for r in prev}
    await c.executemany(
        "INSERT OR IGNORE INTO market_observations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (market, symbol, d, ts, source, *v)
            for d, *v in bars
            if known.get(d) != tuple(v)
        ],
    )


async def record_scan(conn, market, ts, universe, entries, bars, config, selected=None):
    try:
        async with writer(conn) as c:
            result = await c.execute(
                """INSERT OR IGNORE INTO discovery_runs
                (market,decision_at,session,universe_size,config_json) VALUES(?,?,?,?,?)""",
                (
                    market,
                    ts,
                    session_at(market, ts),
                    len(universe),
                    json.dumps(config, sort_keys=True),
                ),
            )
            if result.rowcount != 1:
                return
            run = result.lastrowid
            features = {e["symbol"]: e for e in entries}
            events = []
            for symbol in sorted(set(universe)):
                item = features.get(symbol)
                if item is None:
                    events.append((run, symbol, ts, "SKIPPED", "scoring_failed"))
                    continue
                published = item.get("news_published_at")
                available = max(
                    float(item.get("available_at") or ts), float(published or 0)
                )
                if available > ts:
                    events.append((run, symbol, ts, "SKIPPED", "future_information"))
                    continue
                await c.execute(
                    "INSERT INTO candidate_observations VALUES(?,?,?,?,?,?)",
                    (
                        run,
                        symbol,
                        published,
                        available,
                        ts,
                        json.dumps(item, default=str, ensure_ascii=False),
                    ),
                )
                if selected is not None:
                    events.append(
                        (
                            run,
                            symbol,
                            ts,
                            "SHORTLIST" if symbol in selected else "EXCLUDED",
                            "us_discovery",
                        )
                    )
                await save_bars(c, market, symbol, ts, bars.get(symbol), "discovery")
            await c.executemany(
                "INSERT INTO selection_events(run_id,symbol,ts,action,reason) VALUES(?,?,?,?,?)",
                events,
            )
    except Exception:
        logger.exception("Research scan unavailable")


async def shortlist(conn, ts, chosen, eligible, excluded):
    try:
        async with writer(conn) as c:
            await c.execute(
                """INSERT INTO selection_events(run_id,symbol,ts,action,reason)
                SELECT id,symbol,?,CASE WHEN symbol IN (SELECT value FROM json_each(?)) THEN 'SHORTLIST' ELSE 'EXCLUDED' END,
                CASE WHEN symbol IN (SELECT value FROM json_each(?)) THEN 'already_held'
                WHEN symbol NOT IN (SELECT value FROM json_each(?)) THEN 'eligibility_or_budget'
                ELSE 'quota_or_score' END
                FROM discovery_runs JOIN candidate_observations ON run_id=id
                WHERE market='domestic' AND decision_at=?""",
                (
                    time.time(),
                    json.dumps(sorted(chosen)),
                    json.dumps(sorted(excluded)),
                    json.dumps(sorted(eligible)),
                    ts,
                ),
            )
    except Exception:
        logger.exception("Research selection unavailable")
