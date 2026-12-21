"""Atomic projection into the legacy fills/status read model."""
from contextlib import asynccontextmanager
from decimal import Decimal
import json
import time

import aiosqlite

from .model import Conflict, canonical_payload_hash, number, shares
from .schema import VALID_ATTRIBUTIONS


async def rows(conn, sql, args=()):
    async with conn.execute(sql, args) as cur:
        return await cur.fetchall()


@asynccontextmanager
async def writer(conn):
    # No other coroutine can commit the production writer's transaction.
    path = (await rows(conn, "PRAGMA database_list"))[0][2]
    own = bool(path)
    if own:
        conn = await aiosqlite.connect(path, timeout=10)
        conn.row_factory = aiosqlite.Row
    try:
        if own:
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.execute("BEGIN IMMEDIATE")
        await conn.execute("SAVEPOINT ledger_write")
        try:
            yield conn
        except BaseException:
            await conn.execute("ROLLBACK TO ledger_write")
            raise
        finally:
            await conn.execute("RELEASE ledger_write")
        if own:
            await conn.commit()
    finally:
        if own:
            await conn.close()


async def log(c, market, symbol, kind, detail, iid=None):
    await c.execute(
        "INSERT INTO reconciliation_log(observed,market,symbol,intent_id,kind,detail) VALUES(?,?,?,?,?,?)",
        (time.time(), market, symbol, iid, kind, detail),
    )


async def hold(c, market, symbol, reason, detail):
    cur = await c.execute(
        "INSERT INTO ledger_holds VALUES(?,?,?,?,?) ON CONFLICT(market,symbol,reason) "
        "DO UPDATE SET detail=excluded.detail WHERE detail<>excluded.detail",
        (market, symbol, reason, detail, time.time()),
    )
    if cur.rowcount:
        await log(c, market, symbol, reason, detail)


async def project(c, intent, qty, amount, status, source, *, stamp=None):
    """Called inside a writer transaction. Never replace, delete or subtract a fill."""
    iid = intent["intent_id"]
    market, symbol = intent["market"], intent["symbol"]
    prior = await rows(c, "SELECT f.qty,f.price,a.amount FROM fills f "
                       "LEFT JOIN ledger_amounts a USING(fill_id) WHERE f.intent_id=?", (iid,))
    count = sum(shares(r["qty"]) for r in prior)
    cost = sum((number(r["amount"]) if r["amount"] is not None else
                number(r["qty"]) * number(r["price"]) for r in prior), Decimal(0))
    delta = qty - count
    diff = amount - cost
    if qty > shares(intent["qty"]) or delta < 0:
        raise Conflict("cumulative quantity regression or excess")
    if not delta and abs(diff) > Decimal("0.00000001"):
        raise Conflict("same quantity, different amount")
    if status == "FILLED" and qty != intent["qty"]:
        raise Conflict("incomplete final fill")
    if intent["status"] == "FILLED" and status != "FILLED":
        raise Conflict("terminal status regression")
    if intent["status"] in ("CANCELLED", "REJECTED") and status not in ("CANCELLED", "REJECTED", "FILLED"):
        raise Conflict("terminal order still open")
    if delta:
        if diff <= 0:
            raise Conflict("nonpositive incremental amount")
        price = float(diff / delta)
        cur = await c.execute(
            "INSERT INTO fills(intent_id,qty,price,filled_at,source) VALUES(?,?,?,?,?)",
            (iid, delta, price, stamp or time.time(), source),
        )
        await c.execute("INSERT INTO ledger_amounts VALUES(?,?,?)", (cur.lastrowid, str(diff), time.time()))
        await c.execute(
            "INSERT INTO execution_telemetry(intent_id, partial_fill_count, net_amount, updated_at) "
            "VALUES(?, 1, ?, ?) ON CONFLICT(intent_id) DO UPDATE SET "
            "partial_fill_count = execution_telemetry.partial_fill_count + 1, "
            "net_amount = COALESCE(execution_telemetry.net_amount, 0) + excluded.net_amount, "
            "updated_at = excluded.updated_at",
            (iid, float(diff), time.time()),
        )
        await log(c, market, symbol, source, f"+{delta} / {diff}", iid)
    if delta and market == "overseas" and intent["reason"].startswith("US Rebalance ("):
        from core import db
        await db.set_state(c, "us_last_rebalance_executed_at", str(stamp or time.time()), commit=False)
    if delta and market == "overseas" and intent["side"] == "sell":
        from core import db
        from core.config import settings
        if intent["reason"] in ("INCOME_STOP_LOSS", "INCOME_NAV_BREAK"):
            until = (stamp or time.time()) + settings.STOP_LOSS_COOLDOWN_DAYS * 86400
            k = f"us_income_cooldown_until:{symbol.upper()}"
            if until > float(await db.get_state(c, k) or 0):
                await db.set_state(c, k, str(until), commit=False)
        if status == "FILLED" and intent["reason"] in ("INCOME_STOP_LOSS", "INCOME_NAV_BREAK", "INCOME_TRAILING_TP"):
            await db.set_state(c, f"us_income_peak_tr:{symbol.upper()}", "", commit=False)
    if status != intent["status"]:
        await c.execute("UPDATE order_intents SET status=?,updated_at=? WHERE intent_id=?",
                        (status, time.time(), iid))
    return (delta, price) if delta else None


async def ws_fill(conn, intent, qty, price, stamp):
    """The first notice is usable. Additional notices without stable IDs require cumulative REST."""
    async with writer(conn) as c:
        current = (await rows(c, "SELECT * FROM order_intents WHERE intent_id=?", (intent["intent_id"],)))[0]
        if current["status"] not in ("PENDING", "SUBMITTED", "PARTIALLY_FILLED", "UNKNOWN"):
            return None
        if current["kis_order_no"] != intent["kis_order_no"]:
            return None
        if await rows(c, "SELECT 1 FROM fills WHERE intent_id=? LIMIT 1", (intent["intent_id"],)):
            return None
        status = "FILLED" if qty == current["qty"] else "PARTIALLY_FILLED"
        return await project(c, current, shares(qty), number(qty)*number(price), status, "WS", stamp=stamp)


async def save_raw_page(
    c,
    market: str,
    day: str,
    endpoint: str,
    records,
    *,
    exchange_scope: str = "",
    pages: int = 1,
    complete: bool = True,
) -> str:
    """증권사 원본 응답을 불변 보존한다. 동일 SHA-256의 직전 스냅샷과 같으면 중복 저장을 피한다."""
    payload_sha = canonical_payload_hash(records)
    last = await rows(
        c,
        "SELECT payload_sha256, complete, exchange_scope FROM broker_raw_pages "
        "WHERE market=? AND trading_day=? AND endpoint=? ORDER BY id DESC LIMIT 1",
        (market, day, endpoint),
    )
    if (
        last
        and last[0]["payload_sha256"] == payload_sha
        and bool(last[0]["complete"]) == bool(complete)
        and (last[0]["exchange_scope"] or "") == (exchange_scope or "")
    ):
        return payload_sha
    raw_json = json.dumps(records, sort_keys=True, ensure_ascii=False, default=str)
    await c.execute(
        "INSERT INTO broker_raw_pages(market,trading_day,endpoint,exchange_scope,"
        "page_count,complete,fetched_at,payload_sha256,raw_json) VALUES(?,?,?,?,?,?,?,?,?)",
        (market, day, endpoint, exchange_scope or "", int(pages), int(bool(complete)),
         time.time(), payload_sha, raw_json),
    )
    return payload_sha


async def record_adjustment(c, market: str, day: str, adj: dict) -> None:
    """누적 응답의 감소·정정 이력을 기존 체결을 덮어쓰지 않고 별도 감사 테이블에 남긴다."""
    await c.execute(
        "INSERT INTO broker_order_adjustments(observed,market,trading_day,order_no,symbol,"
        "kind,prev_executed,new_executed,prev_amount,new_amount,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            time.time(),
            market,
            day,
            str(adj.get("order_no") or ""),
            str(adj.get("symbol") or ""),
            str(adj.get("kind") or "ADJUSTMENT"),
            adj.get("prev_executed"),
            adj.get("new_executed"),
            None if adj.get("prev_amount") is None else str(adj.get("prev_amount")),
            None if adj.get("new_amount") is None else str(adj.get("new_amount")),
            str(adj.get("detail") or ""),
        ),
    )


async def observe(c, market, day, order, iid, *, attribution: str | None = None):
    identity = (market, day, order.no)
    resolved_attr = "AGENT" if iid else (attribution or "MANUAL_OWNER")
    if resolved_attr not in VALID_ATTRIBUTIONS:
        raise Conflict(f"invalid attribution: {resolved_attr}")
    prev = await rows(c, "SELECT * FROM broker_orders WHERE market=? AND trading_day=? AND order_no=?", identity)
    if prev:
        old = prev[0]
        if (old["intent_id"] not in (None, iid) or old["symbol"] != order.symbol
                or old["side"] != order.side or old["parent_no"] != order.parent
                or old["ordered"] != order.ordered):
            raise Conflict("order identity changed")
        if old["executed"] > order.executed or number(old["amount"]) > order.amount:
            raise Conflict(
                "older broker snapshot",
                adjustment={
                    "order_no": order.no,
                    "symbol": order.symbol,
                    "kind": "CUMULATIVE_DECREASE",
                    "prev_executed": old["executed"],
                    "new_executed": order.executed,
                    "prev_amount": old["amount"],
                    "new_amount": str(order.amount),
                    "detail": f"qty {old['executed']}->{order.executed}, amt {old['amount']}->{order.amount}",
                },
            )
        if old["executed"] == order.executed and number(old["amount"]) != order.amount:
            raise Conflict(
                "amount correction needs review",
                adjustment={
                    "order_no": order.no,
                    "symbol": order.symbol,
                    "kind": "AMOUNT_CORRECTION",
                    "prev_executed": old["executed"],
                    "new_executed": order.executed,
                    "prev_amount": old["amount"],
                    "new_amount": str(order.amount),
                    "detail": f"same qty={order.executed}, amt {old['amount']}->{order.amount}",
                },
            )
        meta_rows = await rows(
            c, "SELECT exchange_code, attribution FROM broker_order_meta WHERE market=? AND trading_day=? AND order_no=?",
            identity,
        )
        old_excg = meta_rows[0]["exchange_code"] if meta_rows else ""
        old_attr = meta_rows[0]["attribution"] if meta_rows else ("AGENT" if old["intent_id"] else "MANUAL_OWNER")
        if (
            old["status"] == order.status
            and old["executed"] == order.executed
            and old["intent_id"] == iid
            and old_attr == resolved_attr
            and (not order.exchange or old_excg == order.exchange)
            and bool(meta_rows)
        ):
            return
    await c.execute(
        "INSERT INTO broker_orders(market,trading_day,order_no,parent_no,intent_id,symbol,side,"
        "ordered,executed,amount,status,observed) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(market,trading_day,order_no) DO UPDATE SET intent_id=excluded.intent_id,"
        "executed=excluded.executed,amount=excluded.amount,status=excluded.status,"
        "observed=excluded.observed",
        (*identity, order.parent, iid, order.symbol, order.side, order.ordered,
         order.executed, str(order.amount), order.status, time.time()),
    )
    await c.execute(
        "INSERT INTO broker_order_meta(market,trading_day,order_no,exchange_code,attribution,updated_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(market,trading_day,order_no) DO UPDATE SET "
        "exchange_code=CASE WHEN excluded.exchange_code<>'' THEN excluded.exchange_code ELSE broker_order_meta.exchange_code END,"
        "attribution=excluded.attribution, updated_at=excluded.updated_at",
        (*identity, order.exchange or "", resolved_attr, time.time()),
    )
    if iid is None:
        await c.execute(
            "INSERT OR IGNORE INTO manual_trade_info(market,trading_day,order_no,basis) "
            "VALUES(?,?,?,(SELECT avg_price FROM positions WHERE symbol=? AND qty>0 AND avg_price>0))",
            (*identity, order.symbol))
    log_kind = "BROKER" if iid else ("UNCLASSIFIED" if resolved_attr == "UNCLASSIFIED" else "EXTERNAL")
    await log(c, market, order.symbol, log_kind,
              f"{day}/{order.no} parent={order.parent} {order.status} {order.executed}/{order.amount} [{resolved_attr}]", iid)
