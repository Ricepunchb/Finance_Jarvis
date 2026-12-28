"""배당 이력 및 KIS 권리조회 동기화 Repository."""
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

async def migrate_local_currency(conn):
    """Make the legacy converted amount optional, preserving indexes and old rows."""
    cur = await conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='dividends'"
    )
    row = await cur.fetchone()
    if not row or "net_amount_krw REAL NOT NULL" not in row[0]:
        return
    await conn.execute("SAVEPOINT local_dividend")
    try:
        objects = await conn.execute_fetchall(
            "SELECT sql FROM sqlite_master WHERE tbl_name='dividends' AND type IN ('index','trigger') AND sql IS NOT NULL"
        )
        ddl = (
            row[0]
            .replace("net_amount_krw REAL NOT NULL", "net_amount_krw REAL")
            .replace("dividends (", "dividends_local (", 1)
        )
        await conn.execute(ddl)
        await conn.execute("INSERT INTO dividends_local SELECT * FROM dividends")
        await conn.execute("DROP TABLE dividends")
        await conn.execute("ALTER TABLE dividends_local RENAME TO dividends")
        for obj in objects:
            await conn.execute(obj[0])
    except BaseException:
        await conn.execute("ROLLBACK TO local_dividend")
        raise
    finally:
        await conn.execute("RELEASE local_dividend")


async def add_dividend(conn: aiosqlite.Connection, data: Dict[str, Any]) -> int:
    """새 배당/분배금 기록을 추가하고 id를 반환한다."""
    now = time.time()
    gross = float(data.get("gross_amount") or 0.0)
    tax = float(data.get("tax_amount") or 0.0)
    net = float(data.get("net_amount") if data.get("net_amount") is not None else (gross - tax))
    fx_rate = float(data.get("fx_rate") or 1.0)
    net_krw = None if data.get("currency") == "USD" else net

    cur = await conn.execute(
        """
        INSERT INTO dividends (
            symbol, market, dividend_type, record_date, payment_date,
            qty, dps, gross_amount, tax_amount, net_amount,
            currency, fx_rate, net_amount_krw, source, kis_mgmt_no,
            notes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            data["symbol"],
            data.get("market") or "domestic",
            data.get("dividend_type") or "CASH",
            data.get("record_date"),
            data["payment_date"],
            float(data.get("qty") or 0.0),
            float(data["dps"]) if data.get("dps") is not None else None,
            gross,
            tax,
            net,
            data.get("currency") or "KRW",
            fx_rate,
            net_krw,
            data.get("source") or "MANUAL",
            data.get("kis_mgmt_no"),
            data.get("notes"),
            now,
            now,
        ),
    )
    await conn.commit()
    return cur.lastrowid or 0


async def get_dividend(conn: aiosqlite.Connection, dividend_id: int) -> Optional[Dict[str, Any]]:
    """배당 기록 단건 조회."""
    cur = await conn.execute("SELECT * FROM dividends WHERE id = ?", (dividend_id,))
    row = await cur.fetchone()
    return dict(row) if row else None


async def list_dividends(
    conn: aiosqlite.Connection,
    symbol: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """조건에 맞는 배당/분배금 목록을 최신 지급일 순으로 조회."""
    clauses: List[str] = []
    params: List[Any] = []
    if symbol:
        clauses.append("symbol = ?")
        params.append(symbol)
    if start_date:
        clauses.append("payment_date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("payment_date <= ?")
        params.append(end_date)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"SELECT * FROM dividends {where} ORDER BY payment_date DESC, id DESC"
    cur = await conn.execute(query, params)
    return [dict(r) for r in await cur.fetchall()]


async def update_dividend(conn: aiosqlite.Connection, dividend_id: int, data: Dict[str, Any]) -> bool:
    """배당 기록 수정."""
    now = time.time()
    current = await get_dividend(conn, dividend_id)
    if not current:
        return False
    if data and data.get("currency", current["currency"]) == "USD":
        data = {**data, "net_amount_krw": None}
    elif data and "net_amount" in data:
        data = {**data, "net_amount_krw": data["net_amount"]}
    fields = []
    params = []
    updatable = [
        "symbol", "market", "dividend_type", "record_date", "payment_date",
        "qty", "dps", "gross_amount", "tax_amount", "net_amount",
        "currency", "fx_rate", "net_amount_krw", "notes", "source",
    ]
    for key in updatable:
        if key in data:
            fields.append(f"{key} = ?")
            params.append(data[key])
    if not fields:
        return False
    fields.append("updated_at = ?")
    params.append(now)
    params.append(dividend_id)

    cur = await conn.execute(
        f"UPDATE dividends SET {', '.join(fields)} WHERE id = ?", params
    )
    await conn.commit()
    return cur.rowcount > 0


async def delete_dividend(conn: aiosqlite.Connection, dividend_id: int) -> bool:
    """배당 기록 삭제."""
    cur = await conn.execute("DELETE FROM dividends WHERE id = ?", (dividend_id,))
    await conn.commit()
    return cur.rowcount > 0


async def get_dividend_summary_by_symbol(
    conn: aiosqlite.Connection, currency: str = "KRW"
) -> Dict[str, Dict[str, Any]]:
    """종목별 배당금 합계(세후, 세전, 세금) 및 건수 집계."""
    cur = await conn.execute(
        """
        SELECT symbol,
               SUM(net_amount) as total_net,
               SUM(gross_amount) as total_gross,
               SUM(tax_amount) as total_tax,
               COUNT(*) as count,
               MAX(payment_date) as last_payment_date
        FROM dividends WHERE currency=?
        GROUP BY symbol
        """,
        (currency,),
    )
    rows = await cur.fetchall()
    return {
        r["symbol"]: {
            "currency": currency,
            "total_net": float(r["total_net"]),
            "total_net_krw": float(r["total_net"]) if currency == "KRW" else None,
            "total_gross": float(r["total_gross"] or 0.0),
            "total_tax": float(r["total_tax"] or 0.0),
            "count": int(r["count"]),
            "last_payment_date": r["last_payment_date"],
        }
        for r in rows
    }


async def get_monthly_dividends(
    conn: aiosqlite.Connection, currency: str = "KRW"
) -> List[Dict[str, Any]]:
    """월별 배당금 합계(세후, 세전, 세금) 및 건수 집계."""
    cur = await conn.execute(
        """
        SELECT SUBSTR(payment_date, 1, 7) as month,
               SUM(net_amount) as total_net,
               SUM(gross_amount) as total_gross,
               SUM(tax_amount) as total_tax,
               COUNT(*) as count
        FROM dividends WHERE currency=?
        GROUP BY SUBSTR(payment_date, 1, 7)
        ORDER BY month ASC
        """,
        (currency,),
    )
    rows = await cur.fetchall()
    return [
        {
            "month": r["month"],
            "currency": currency,
            "total_net": float(r["total_net"]),
            "total_net_krw": float(r["total_net"]) if currency == "KRW" else None,
            "total_gross": float(r["total_gross"] or 0.0),
            "total_tax": float(r["total_tax"] or 0.0),
            "count": int(r["count"]),
        }
        for r in rows
    ]


async def upsert_kis_dividends(conn: aiosqlite.Connection, items: List[Dict[str, Any]]) -> Tuple[int, int]:
    """KIS API 등에서 수집한 배당 목록을 삽입/스킵한다. (inserted_count, skipped_count) 반환."""
    inserted = 0
    skipped = 0
    now = time.time()
    for it in items:
        kis_mgmt_no = it.get("kis_mgmt_no")
        if kis_mgmt_no:
            cur = await conn.execute("SELECT id FROM dividends WHERE kis_mgmt_no = ?", (kis_mgmt_no,))
            if await cur.fetchone():
                skipped += 1
                continue

        gross = float(it.get("gross_amount") or 0.0)
        tax = float(it.get("tax_amount") or 0.0)
        net = float(it.get("net_amount") if it.get("net_amount") is not None else (gross - tax))
        fx_rate = float(it.get("fx_rate") or 1.0)
        net_krw = float(it.get("net_amount_krw") if it.get("net_amount_krw") is not None else (net * fx_rate))

        await conn.execute(
            """
            INSERT INTO dividends (
                symbol, market, dividend_type, record_date, payment_date,
                qty, dps, gross_amount, tax_amount, net_amount,
                currency, fx_rate, net_amount_krw, source, kis_mgmt_no,
                notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                it["symbol"],
                it.get("market") or "domestic",
                it.get("dividend_type") or "CASH",
                it.get("record_date"),
                it["payment_date"],
                float(it.get("qty") or 0.0),
                float(it["dps"]) if it.get("dps") is not None else None,
                gross,
                tax,
                net,
                it.get("currency") or "KRW",
                fx_rate,
                net_krw,
                it.get("source") or "AUTO_KIS",
                kis_mgmt_no,
                it.get("notes"),
                now,
                now,
            ),
        )
        inserted += 1
    await conn.commit()
    return inserted, skipped


