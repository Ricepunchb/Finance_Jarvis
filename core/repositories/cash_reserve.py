"""선언적 현금 확보(Cash Reserve) 및 시계열 TTL 정리 Repository."""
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

async def get_active_cash_reserve_plan(
    conn: aiosqlite.Connection,
    market: str = "domestic",
) -> Optional[Dict[str, Any]]:
    """해당 시장의 활성(ACTIVE) 또는 유보 잠금(FULFILLED) 현금 확보 계획 1건을 반환한다."""
    cur = await conn.execute(
        """
        SELECT id, market, currency, target_cash_amount, sell_by_date, withdraw_date,
               status, note, created_at, fulfilled_at, closed_at
        FROM cash_reserve_plans
        WHERE market = ? AND status IN ('ACTIVE', 'FULFILLED')
        ORDER BY id DESC
        LIMIT 1
        """,
        (market,),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


async def create_cash_reserve_plan(
    conn: aiosqlite.Connection,
    *,
    market: str = "domestic",
    currency: str = "KRW",
    target_cash_amount: float,
    sell_by_date: str,
    withdraw_date: str,
    status: str = "ACTIVE",
    note: str = "",
) -> int:
    """새 현금 확보 계획을 생성한다. 이미 ACTIVE/FULFILLED 계획이 있으면 ValueError를 발생시킨다."""
    if status not in ("ACTIVE", "FULFILLED"):
        raise ValueError(f"Invalid initial cash reserve status: {status}")
    existing = await get_active_cash_reserve_plan(conn, market=market)
    if existing is not None:
        raise ValueError(f"이미 진행 중인 현금 확보 계획(#{existing['id']}, {existing['status']})이 있습니다.")
    now = time.time()
    fulfilled_at = now if status == "FULFILLED" else None
    cur = await conn.execute(
        """
        INSERT INTO cash_reserve_plans
            (market, currency, target_cash_amount, sell_by_date, withdraw_date, status, note, created_at, fulfilled_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (market, currency, float(target_cash_amount), sell_by_date, withdraw_date, status, note or "", now, fulfilled_at),
    )
    await conn.commit()
    return int(cur.lastrowid)


async def mark_cash_reserve_fulfilled(conn: aiosqlite.Connection, plan_id: int) -> bool:
    """목표 현금 도달 시 ACTIVE -> FULFILLED 상태로 전환해 매도를 중단하고 재매수 잠금을 유지한다."""
    cur = await conn.execute(
        "UPDATE cash_reserve_plans SET status = 'FULFILLED', fulfilled_at = ? "
        "WHERE id = ? AND status = 'ACTIVE'",
        (time.time(), int(plan_id)),
    )
    await conn.commit()
    return cur.rowcount > 0


async def get_cash_reserve_plan_by_id(
    conn: aiosqlite.Connection,
    plan_id: int,
) -> Optional[Dict[str, Any]]:
    """ID로 현금 확보 계획 단건을 조회한다."""
    cur = await conn.execute(
        """
        SELECT id, market, currency, target_cash_amount, sell_by_date, withdraw_date,
               status, note, created_at, fulfilled_at, closed_at
        FROM cash_reserve_plans
        WHERE id = ?
        """,
        (int(plan_id),),
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


async def close_cash_reserve_plan(conn: aiosqlite.Connection, plan_id: int, status: str) -> bool:
    """현금 확보 계획을 COMPLETED(출금 완료) 또는 CANCELLED(취소)로 종료해 잠금을 해제한다.

    FSM 불변식: COMPLETED는 반드시 FULFILLED 상태에서만 전이할 수 있다(ACTIVE -> COMPLETED 차단).
    """
    if status == "COMPLETED":
        allowed_from = ("FULFILLED",)
        where_clause = "id = ? AND status = ?"
        params: Tuple[Any, ...] = (status, time.time(), int(plan_id), allowed_from[0])
    elif status == "CANCELLED":
        where_clause = "id = ? AND status IN ('ACTIVE', 'FULFILLED')"
        params = (status, time.time(), int(plan_id))
    else:
        raise ValueError(f"Invalid closing status: {status}")
    cur = await conn.execute(
        f"UPDATE cash_reserve_plans SET status = ?, closed_at = ? WHERE {where_clause}",
        params,
    )
    await conn.commit()
    return cur.rowcount > 0


async def list_open_order_intents_by_reasons(
    conn: aiosqlite.Connection,
    *,
    market: str,
    side: str,
    reasons: Iterable[str],
) -> List[Dict[str, Any]]:
    """지정 reason 집합에 해당하는 미체결/부분체결 주문 의도를 최신순으로 조회한다."""
    reason_list = [str(r) for r in reasons if r]
    if not reason_list:
        return []
    placeholders = ",".join("?" for _ in reason_list)
    cur = await conn.execute(
        f"""
        SELECT *
        FROM order_intents
        WHERE market = ?
          AND side = ?
          AND reason IN ({placeholders})
          AND status IN ('SUBMITTED', 'PARTIALLY_FILLED')
          AND kis_order_no IS NOT NULL
        ORDER BY created_at DESC
        """,
        (market, side, *reason_list),
    )
    return [dict(row) for row in await cur.fetchall()]


async def list_cash_reserve_plans(
    conn: aiosqlite.Connection,
    *,
    market: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    if market:
        cur = await conn.execute(
            """
            SELECT id, market, currency, target_cash_amount, sell_by_date, withdraw_date,
                   status, note, created_at, fulfilled_at, closed_at
            FROM cash_reserve_plans
            WHERE market = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (market, int(limit)),
        )
    else:
        cur = await conn.execute(
            """
            SELECT id, market, currency, target_cash_amount, sell_by_date, withdraw_date,
                   status, note, created_at, fulfilled_at, closed_at
            FROM cash_reserve_plans
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(limit),),
        )
    return [dict(row) for row in await cur.fetchall()]


async def prune_historical_tables(
    conn: aiosqlite.Connection,
    *,
    insight_days: int = 30,
    us_signal_days: int = 30,
    news_cache_days: int = 30,
    keep_recent_batches: int = 20,
) -> Dict[str, int]:
    """무제한 누적되는 시계열/캐시 테이블(insight_batches/items, us_signal_history, news_cache)을 TTL 정리한다.

    실거래 DB 락을 장시간 잡는 VACUUM은 호출하지 않는다(일 1회 백그라운드 실행 전용).
    """
    now = time.time()
    insight_cutoff = now - max(1, int(insight_days)) * 86400
    us_signal_cutoff = now - max(1, int(us_signal_days)) * 86400
    news_cutoff = now - max(1, int(news_cache_days)) * 86400
    keep_n = max(1, int(keep_recent_batches))

    cur_keep = await conn.execute(
        "SELECT id FROM insight_batches ORDER BY started_at DESC, id DESC LIMIT ?",
        (keep_n,),
    )
    keep_ids = [int(r[0]) for r in await cur_keep.fetchall()]

    deleted: Dict[str, int] = {
        "insight_batches": 0,
        "insight_items": 0,
        "us_signal_history": 0,
        "news_cache": 0,
    }

    if keep_ids:
        ph = ",".join("?" for _ in keep_ids)
        cur_items = await conn.execute(
            f"DELETE FROM insight_items WHERE batch_id NOT IN ({ph}) "
            "AND published_at IS NOT NULL AND published_at < ?",
            (*keep_ids, insight_cutoff),
        )
        deleted["insight_items"] = max(0, cur_items.rowcount or 0)
        cur_batches = await conn.execute(
            f"DELETE FROM insight_batches WHERE id NOT IN ({ph}) AND started_at < ?",
            (*keep_ids, insight_cutoff),
        )
        deleted["insight_batches"] = max(0, cur_batches.rowcount or 0)
    else:
        cur_batches = await conn.execute(
            "DELETE FROM insight_batches WHERE started_at < ?",
            (insight_cutoff,),
        )
        deleted["insight_batches"] = max(0, cur_batches.rowcount or 0)

    cur_us = await conn.execute(
        "DELETE FROM us_signal_history WHERE ts < ?",
        (us_signal_cutoff,),
    )
    deleted["us_signal_history"] = max(0, cur_us.rowcount or 0)

    cur_news = await conn.execute(
        "DELETE FROM news_cache WHERE fetched_at < ?",
        (news_cutoff,),
    )
    deleted["news_cache"] = max(0, cur_news.rowcount or 0)

    await conn.commit()
    return deleted


async def get_pending_sell_notional(
    conn: aiosqlite.Connection,
    market: str = "domestic",
) -> float:
    """미체결/부분체결 매도 주문의 잔여 예상 체결금액 합계를 반환한다(이중 매도 방지용)."""
    cur = await conn.execute(
        """
        SELECT o.qty, o.price, o.arrival_price, COALESCE(SUM(f.qty), 0) AS filled_qty
        FROM order_intents o
        LEFT JOIN fills f ON o.intent_id = f.intent_id
        WHERE o.market = ?
          AND o.side = 'sell'
          AND o.status IN ('PENDING', 'SUBMITTED', 'PARTIALLY_FILLED', 'UNKNOWN')
        GROUP BY o.intent_id
        """,
        (market,),
    )
    total = 0.0
    for row in await cur.fetchall():
        rem_qty = max(0.0, float(row["qty"] or 0.0) - float(row["filled_qty"] or 0.0))
        px = float(row["price"] or row["arrival_price"] or 0.0)
        if rem_qty > 0 and px > 0:
            total += rem_qty * px
    return total





