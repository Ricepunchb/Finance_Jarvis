"""One low-priority bar refresh per minute after the local close."""

import asyncio
import logging
import time
from datetime import datetime, timedelta

from core import db
from core.config import get_effective_domestic_only
from core.ledger.model import zone
from core.ledger.settlement import capture
from core.ledger.store import writer
from core.repositories.observations import completed_bars, save_bars, session_at

logger = logging.getLogger(__name__)


async def warm(conn, client, market, day, attempted):
    import pandas as pd

    from core.backtest.data import HistoricalDataManager
    from core.us_market.client import get_us_daily_bars

    candidates = await conn.execute_fetchall(
        """SELECT DISTINCT symbol FROM candidate_observations
        JOIN discovery_runs ON id=run_id WHERE market=? AND decision_at>=?""",
        (market, time.time() - 45 * 86400),
    )
    done = await conn.execute_fetchall(
        "SELECT symbol FROM market_observations WHERE market=? AND day=?", (market, day)
    )
    held = await conn.execute_fetchall("SELECT symbol FROM positions WHERE qty>0")
    targets = (
        (["SPY", "SGOV"] if market == "overseas" else ["069500"])
        + sorted(r[0] for r in held)
        + sorted(r[0] for r in candidates)
    )
    missing = set(targets) - {r[0] for r in done} - attempted
    symbol = next((s for s in targets if s in missing), None)
    if not symbol:
        return
    attempted.add(symbol)
    if market == "overseas":
        frame = await get_us_daily_bars(symbol, period="6mo")
    else:
        start = (datetime.fromisoformat(day) - timedelta(days=150)).date().isoformat()
        frame = pd.DataFrame(
            await HistoricalDataManager(conn, client)._fetch_domestic_chunks(
                symbol, start, day
            )
        )
    ts = time.time()
    async with writer(conn) as c:
        await save_bars(
            c, market, symbol, ts, completed_bars(frame, market, ts), "off_hours"
        )


async def run(client, market):
    last = None
    attempted = set()
    while True:
        try:
            now = datetime.now(zone(market))
            day = session_at(market, now.timestamp())
            if day:
                if last != day:
                    last = day
                    attempted.clear()
                conn = await db.get_connection()
                try:
                    disabled = (
                        market == "overseas" and await get_effective_domestic_only(conn)
                    )
                    if (
                        not disabled
                        and await db.get_state(conn, "kill_switch_active") != "1"
                    ):
                        try:
                            await capture(conn, client, market, now)
                        except Exception:
                            logger.exception("Close snapshot unavailable")
                        await warm(conn, client, market, day, attempted)
                finally:
                    await conn.close()
        except Exception:
            logger.exception("After-close research refresh failed")
        await asyncio.sleep(60)
