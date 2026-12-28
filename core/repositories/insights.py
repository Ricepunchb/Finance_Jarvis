"""인사이트 배치·항목·증권사 리포트 Repository."""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiosqlite

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")

# --- insight_batches & insight_items & research_reports ---

async def create_insight_batch(
    conn: aiosqlite.Connection,
    trigger_type: str = "SCHEDULED",
    started_at: Optional[float] = None,
    window_start: Optional[float] = None,
) -> int:
    started_at = started_at or time.time()
    cur = await conn.execute(
        "INSERT INTO insight_batches(trigger_type, status, started_at, window_start) "
        "VALUES (?, 'RUNNING', ?, ?)",
        (trigger_type, started_at, window_start),
    )
    await conn.commit()
    return cur.lastrowid


async def finish_insight_batch(
    conn: aiosqlite.Connection,
    batch_id: int,
    status: str,
    finished_at: Optional[float] = None,
    counts_json: Optional[str] = None,
    refresh_summary_json: Optional[str] = None,
    digest_json: Optional[str] = None,
    digest_error: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    finished_at = finished_at or time.time()
    await conn.execute(
        "UPDATE insight_batches SET status = ?, finished_at = ?, counts_json = ?, "
        "refresh_summary_json = ?, digest_json = ?, digest_error = ?, error = ? "
        "WHERE id = ?",
        (status, finished_at, counts_json, refresh_summary_json, digest_json, digest_error, error, batch_id),
    )
    await conn.commit()


async def add_insight_items(conn: aiosqlite.Connection, items: List[Dict[str, Any]]) -> None:
    if not items:
        return
    rows = [
        (
            item["batch_id"],
            item["kind"],
            item.get("symbol"),
            item.get("name"),
            item.get("title"),
            item.get("source"),
            item.get("url"),
            item.get("published_at"),
            str(item["ref_id"]) if item.get("ref_id") is not None else None,
            1 if item.get("is_new") else 0,
            item.get("payload_json"),
        )
        for item in items
    ]
    await conn.executemany(
        "INSERT INTO insight_items(batch_id, kind, symbol, name, title, source, url, "
        "published_at, ref_id, is_new, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    await conn.commit()


async def list_insight_batches(conn: aiosqlite.Connection, limit: int = 30) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT id, trigger_type, status, started_at, finished_at, window_start, counts_json, "
        "refresh_summary_json, digest_json, digest_error, error "
        "FROM insight_batches ORDER BY started_at DESC LIMIT ?",
        (limit,),
    )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_insight_batch(conn: aiosqlite.Connection, batch_id: int) -> Optional[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM insight_batches WHERE id = ?", (batch_id,))
    row = await cur.fetchone()
    return dict(row) if row else None


async def list_insight_items(
    conn: aiosqlite.Connection, batch_id: int, kind: Optional[str] = None
) -> List[Dict[str, Any]]:
    if kind:
        cur = await conn.execute(
            "SELECT * FROM insight_items WHERE batch_id = ? AND kind = ? ORDER BY id ASC",
            (batch_id, kind),
        )
    else:
        cur = await conn.execute(
            "SELECT * FROM insight_items WHERE batch_id = ? ORDER BY id ASC",
            (batch_id,),
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def list_symbol_insights(
    conn: aiosqlite.Connection, symbol: str, limit: int = 50
) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT i.*, b.started_at as batch_started_at, b.trigger_type as batch_trigger_type "
        "FROM insight_items i JOIN insight_batches b ON i.batch_id = b.id "
        "WHERE i.symbol = ? ORDER BY i.id DESC LIMIT ?",
        (symbol, limit),
    )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_research_reports(
    conn: aiosqlite.Connection, research_ids: List[int]
) -> Dict[int, Dict[str, Any]]:
    if not research_ids:
        return {}
    placeholders = ", ".join("?" for _ in research_ids)
    cur = await conn.execute(
        f"SELECT * FROM research_reports WHERE research_id IN ({placeholders})",
        research_ids,
    )
    rows = await cur.fetchall()
    return {row["research_id"]: dict(row) for row in rows}


async def upsert_research_reports(conn: aiosqlite.Connection, reports: List[Dict[str, Any]]) -> None:
    if not reports:
        return
    now = time.time()
    for r in reports:
        await conn.execute(
            "INSERT INTO research_reports("
            "research_id, symbol, name, broker, title, write_date, read_count, "
            "opinion, target_price, price_at_write, content_text, attach_url, end_url, fetched_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(research_id) DO UPDATE SET "
            "read_count = excluded.read_count, "
            "opinion = COALESCE(excluded.opinion, research_reports.opinion), "
            "target_price = COALESCE(excluded.target_price, research_reports.target_price), "
            "price_at_write = COALESCE(excluded.price_at_write, research_reports.price_at_write), "
            "content_text = COALESCE(excluded.content_text, research_reports.content_text), "
            "attach_url = COALESCE(excluded.attach_url, research_reports.attach_url), "
            "end_url = COALESCE(excluded.end_url, research_reports.end_url)",
            (
                r["research_id"],
                r.get("symbol") or "",
                r.get("name"),
                r.get("broker"),
                r.get("title"),
                r.get("write_date") or r.get("date"),
                r.get("read_count", 0),
                r.get("opinion"),
                r.get("target_price"),
                r.get("price_at_write"),
                r.get("content_text"),
                r.get("attach_url"),
                r.get("end_url"),
                now,
            ),
        )
    await conn.commit()


async def update_research_report_detail(
    conn: aiosqlite.Connection,
    research_id: int,
    content_text: str,
    opinion: Optional[str] = None,
    target_price: Optional[float] = None,
    price_at_write: Optional[float] = None,
    attach_url: Optional[str] = None,
) -> None:
    await conn.execute(
        "UPDATE research_reports SET "
        "content_text = COALESCE(?, content_text), "
        "opinion = COALESCE(?, opinion), "
        "target_price = COALESCE(?, target_price), "
        "price_at_write = COALESCE(?, price_at_write), "
        "attach_url = COALESCE(?, attach_url) "
        "WHERE research_id = ?",
        (content_text, opinion, target_price, price_at_write, attach_url, research_id),
    )
    await conn.commit()


async def save_report_analysis(
    conn: aiosqlite.Connection,
    research_id: int,
    analysis_json: str,
    analyzed_at: Optional[float] = None,
) -> None:
    analyzed_at = analyzed_at or time.time()
    await conn.execute(
        "UPDATE research_reports SET analysis_json = ?, analyzed_at = ? WHERE research_id = ?",
        (analysis_json, analyzed_at, research_id),
    )
    await conn.commit()


async def get_last_insight_batch_finished_at(conn: aiosqlite.Connection) -> Optional[float]:
    cur = await conn.execute(
        "SELECT finished_at FROM insight_batches WHERE status IN ('DONE', 'PARTIAL') "
        "AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1"
    )
    row = await cur.fetchone()
    return float(row["finished_at"]) if row and row["finished_at"] is not None else None


async def cleanup_old_insights(conn: aiosqlite.Connection, retention_days: int = 365) -> int:
    """1년(retention_days) 지난 인사이트 묶음 및 하위 항목을 정리한다."""
    cutoff = time.time() - retention_days * 86400
    cur = await conn.execute(
        "SELECT id FROM insight_batches WHERE started_at < ?", (cutoff,)
    )
    old_ids = [r["id"] for r in await cur.fetchall()]
    if not old_ids:
        return 0
    placeholders = ", ".join("?" for _ in old_ids)
    await conn.execute(f"DELETE FROM insight_items WHERE batch_id IN ({placeholders})", old_ids)
    await conn.execute(f"DELETE FROM insight_batches WHERE id IN ({placeholders})", old_ids)
    await conn.commit()
    return len(old_ids)



async def get_symbol_semantic_profile(
    conn: aiosqlite.Connection, symbol: str, lookback_days: int = 7
) -> Dict[str, Any]:
    """종목의 최근 뉴스 감성 및 증권사 리포트 LLM 분석 결과를 통합한 정형 시맨틱 프로필을 반환한다."""
    clean_sym = symbol.strip().upper()
    cutoff_ts = time.time() - lookback_days * 86400
    cutoff_date = (datetime.now(tz=ZoneInfo("Asia/Seoul")) - timedelta(days=14)).strftime("%Y%m%d")

    news_rows: List[Dict[str, Any]] = []
    report_rows: List[Dict[str, Any]] = []

    # 1. 공유 인텔리전스 DB(jarvis_intel.db) 최우선 조회 (consumer 계좌의 로컬 news_cache 동결 대응)
    try:
        from core.intel.db import get_intel_connection, resolve_intel_db_path
        intel_path = resolve_intel_db_path()
        if intel_path.exists() and intel_path.stat().st_size > 0:
            intel_conn = await get_intel_connection()
            try:
                cur_n = await intel_conn.execute(
                    "SELECT sentiment_score, sentiment_reasoning, created_at AS fetched_at "
                    "FROM news_event_nodes WHERE symbol = ? AND created_at >= ? "
                    "AND sentiment_score IS NOT NULL "
                    "ORDER BY created_at DESC LIMIT 20",
                    (clean_sym, cutoff_ts),
                )
                news_rows = [dict(r) for r in await cur_n.fetchall()]

                cur_r = await intel_conn.execute(
                    "SELECT broker, title, opinion, target_price, price_at_write, write_date, analysis_json "
                    "FROM shared_research_reports "
                    "WHERE symbol = ? AND REPLACE(write_date, '-', '') >= ? "
                    "ORDER BY REPLACE(write_date, '-', '') DESC LIMIT 5",
                    (clean_sym, cutoff_date),
                )
                report_rows = [dict(r) for r in await cur_r.fetchall()]
            finally:
                await intel_conn.close()
    except Exception:
        pass

    # 2. 뉴스 감성 로컬 폴백 (news_cache)
    if not news_rows:
        cur = await conn.execute(
            "SELECT sentiment_score, sentiment_reasoning, fetched_at "
            "FROM news_cache WHERE symbol = ? AND fetched_at >= ? "
            "ORDER BY fetched_at DESC LIMIT 20",
            (clean_sym, cutoff_ts),
        )
        news_rows = [dict(r) for r in await cur.fetchall()]

    news_scores = [float(r["sentiment_score"]) for r in news_rows if r["sentiment_score"] is not None]
    avg_news_sentiment = (sum(news_scores) / len(news_scores)) if news_scores else None
    latest_news_reasoning = news_rows[0]["sentiment_reasoning"] if news_rows else None

    # 3. 증권사 리포트 로컬 우선/보강 조회 (YYYY-MM-DD 및 YYYYMMDD 포맷 정규화)
    if not report_rows:
        cur = await conn.execute(
            "SELECT broker, title, opinion, target_price, price_at_write, write_date, analysis_json "
            "FROM research_reports WHERE symbol = ? AND REPLACE(write_date, '-', '') >= ? "
            "ORDER BY REPLACE(write_date, '-', '') DESC LIMIT 5",
            (clean_sym, cutoff_date),
        )
        report_rows = [dict(r) for r in await cur.fetchall()]

    latest_stance = None
    latest_summary = None
    target_price = None
    stance_counts = {"POSITIVE": 0, "NEUTRAL": 0, "CAUTION": 0}

    for r in report_rows:
        if target_price is None and r["target_price"]:
            try:
                target_price = float(r["target_price"])
            except (ValueError, TypeError):
                pass
        if r["analysis_json"]:
            try:
                ad = json.loads(r["analysis_json"])
                st = (ad.get("stance") or "").upper()
                mapped_st = "CAUTION" if st == "NEGATIVE" else st
                if mapped_st in stance_counts:
                    stance_counts[mapped_st] += 1
                if latest_stance is None and st:
                    latest_stance = st
                    latest_summary = ad.get("summary")
            except Exception:
                pass

    return {
        "symbol": symbol,
        "news_count": len(news_rows),
        "avg_news_sentiment": avg_news_sentiment,
        "latest_news_reasoning": latest_news_reasoning,
        "report_count": len(report_rows),
        "latest_report_stance": latest_stance,
        "latest_report_summary": latest_summary,
        "report_stance_counts": stance_counts,
        "target_price": target_price,
    }


async def get_latest_insight_digest(
    conn: aiosqlite.Connection, max_age_hours: float = 48.0
) -> Optional[Dict[str, Any]]:
    """가장 최근 완료된 인사이트 배치의 AI 다이제스트 JSON을 신선도(TTL) 검증 후 반환한다."""
    min_ts = time.time() - max(1.0, float(max_age_hours)) * 3600.0
    cur = await conn.execute(
        "SELECT digest_json FROM insight_batches WHERE status IN ('DONE', 'PARTIAL') "
        "AND digest_json IS NOT NULL AND COALESCE(finished_at, started_at) >= ? "
        "ORDER BY started_at DESC LIMIT 1",
        (min_ts,),
    )
    row = await cur.fetchone()
    if not row or not row["digest_json"]:
        return None
    try:
        return json.loads(row["digest_json"])
    except Exception:
        return None


# =========================================================================
# 배당 및 ETF 분배금 관리
# =========================================================================
