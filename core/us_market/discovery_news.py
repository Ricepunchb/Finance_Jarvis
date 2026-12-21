"""Point-in-time US discovery inputs from the shared feed and legacy account alerts."""
import logging
import sqlite3

import aiosqlite

from core.config import settings
from core.intel import db as intel_db

logger = logging.getLogger(__name__)


async def discovery_alerts(conn, as_of):
    """Keep the latest qualifying story per ticker, using its original publication time."""
    window = settings.NEWS_LOOKBACK_HOURS * 3600
    bounds = (as_of - window, as_of)
    local = await conn.execute_fetchall(
        """
        SELECT symbol, title, surprise_score, impact_type, sent_at AS received_at,
               COALESCE(NULLIF(published_at, 0), sent_at) AS published_at, 'account' AS source
        FROM us_news_alerts
        WHERE sent_at > ? AND sent_at <= ?
          AND (surprise_score >= 75 OR (impact_type = '악재' AND surprise_score >= 60))
        """, bounds,
    )
    rows = list(local)
    last_scan = None
    discovery_scan = None
    try:
        path = intel_db.resolve_intel_db_path().resolve()
        async with aiosqlite.connect(path.as_uri() + "?mode=ro", uri=True) as shared:
            shared.row_factory = aiosqlite.Row
            rows.extend(await shared.execute_fetchall(
                """
                SELECT n.symbol, n.canonical_title AS title, n.surprise_score, n.impact_type,
                       n.created_at AS received_at, 'intel' AS source,
                       COALESCE((
                          SELECT a.published_at FROM news_cluster_aliases a
                          WHERE a.node_id = n.node_id AND a.created_at <= ?
                            AND a.published_at > 0
                          ORDER BY a.created_at, a.rowid LIMIT 1
                       ), n.created_at) AS published_at
                FROM news_event_nodes n
                WHERE n.market = 'US'
                  AND (n.surprise_score >= 75 OR (n.impact_type = '악재' AND n.surprise_score >= 60))
                  AND n.created_at > ? AND n.created_at <= ? AND n.updated_at <= ?
                """, (as_of, *bounds, as_of),
            ))
            last_scan = float(await intel_db.get_daemon_state(shared, "last_us_scan_at") or 0)
            discovery_scan = float(await intel_db.get_daemon_state(shared, "last_discovery_scan_at") or 0)
    except (sqlite3.Error, OSError, ValueError):
        logger.warning("미국 뉴스 공유 DB 조회 실패, 유효한 계좌 알림만 표시", exc_info=True)

    latest = {}
    for row in rows:
        symbol = row["symbol"].strip().upper()
        published = row["published_at"]
        if not bounds[0] < published <= as_of:
            continue
        previous = latest.get(symbol)
        if previous and (published, row["received_at"]) <= (previous["published_at"], previous["received_at"]):
            continue
        latest[symbol] = dict(row)
    status = {
        "as_of": as_of,
        "last_scan": last_scan,
        "discovery_scan": discovery_scan,
        "healthy": bool(last_scan and 0 <= as_of - last_scan <= min(window, 2 * 3600)
                        and discovery_scan and 0 <= as_of - discovery_scan <= min(window, 8 * 3600)),
        "lookback_hours": settings.NEWS_LOOKBACK_HOURS,
        "expires_at": min((r["published_at"] + window for r in latest.values()), default=None),
    }
    return latest, status


def news_points(alert):
    if alert:
        score = int(alert.get("surprise_score") or 0)
        if alert.get("impact_type") == "호재":
            if score >= 75:
                return 15.0
            return 12.5 if score >= 60 else 10.5
        if alert.get("impact_type") == "악재":
            return 2.0 if score >= 75 else 5.0
    return 8.0
