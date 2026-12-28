"""One book per account. Statements attest coverage even for days with no flows."""

import csv
import time
from datetime import date

from core.accounting import Money, currency_for, performance, sessions
from core.ledger.store import rows, writer

SCHEMA = """
CREATE TABLE IF NOT EXISTS close_evidence (
market TEXT, trading_day TEXT, source TEXT NOT NULL, settled REAL, available REAL,
pending REAL, flows_complete INTEGER NOT NULL, PRIMARY KEY(market,trading_day));
CREATE TABLE IF NOT EXISTS close_positions (
market TEXT,trading_day TEXT,symbol TEXT,qty REAL NOT NULL,amount REAL NOT NULL,
PRIMARY KEY(market,trading_day,symbol));
CREATE TABLE IF NOT EXISTS flow_refs (
market TEXT, reference TEXT, flow_id INTEGER UNIQUE REFERENCES cash_flows(id),
PRIMARY KEY(market,reference));
CREATE TABLE IF NOT EXISTS transaction_fetch (
market TEXT,broker_day TEXT,observed REAL,PRIMARY KEY(market,broker_day));
CREATE TABLE IF NOT EXISTS transaction_review (
market TEXT, broker_day TEXT, reference TEXT, description TEXT, foreign_amount TEXT,
PRIMARY KEY(market,broker_day,reference));
"""
TYPES = {"DEPOSIT", "WITHDRAWAL", "DIVIDEND", "INTEREST", "FEE", "TAX"}


async def save_close(
    conn,
    market,
    day,
    nav,
    holdings,
    settled,
    available=None,
    *,
    source="API",
    complete=False,
    positions=(),
):
    currency = currency_for(market)
    if not list(sessions(market, day, day)):
        raise ValueError("Not a session")
    nav, holdings, settled = [Money(v, currency) for v in (nav, holdings, settled)]
    if nav.amount <= 0 or holdings.amount < 0:
        raise ValueError("Invalid valuation")
    pending = nav - holdings - settled
    previous = await rows(
        conn,
        "SELECT source FROM close_evidence WHERE market=? AND trading_day=?",
        (market, day),
    )
    if previous and previous[0][0] == "STATEMENT" and source != "STATEMENT":
        return
    if positions:
        if any(not s or qty <= 0 or val <= 0 for s, qty, val in positions):
            raise ValueError("Invalid closing position")
        total = Money(sum(item[2] for item in positions), currency)
        if total.settled() != holdings.settled():
            raise ValueError("Unreconciled holdings")
    if not positions and source == "STATEMENT":
        existing = await rows(
            conn,
            "SELECT symbol,qty,amount FROM close_positions WHERE market=? AND trading_day=?",
            (market, day),
        )
        if (
            existing
            and Money(sum(r[2] for r in existing), currency).settled()
            == holdings.settled()
        ):
            positions = existing
    await conn.execute(
        "DELETE FROM close_positions WHERE market=? AND trading_day=?", (market, day)
    )
    await conn.executemany(
        "INSERT INTO close_positions VALUES(?,?,?,?,?)",
        [(market, day, s, float(qty), float(val)) for s, qty, val in positions],
    )
    await conn.execute(
        """INSERT OR REPLACE INTO daily_nav_snapshots
        (market,trading_day,cash_balance,holdings_value,nav,currency,reconciled_with_broker,recorded_at)
        VALUES(?,?,?,?,?,?,?,?)""",
        (
            market,
            day,
            float(settled.settled()),
            float(holdings.settled()),
            float(nav.settled()),
            currency,
            int(source == "STATEMENT" or pending.settled() == 0),
            time.time(),
        ),
    )
    await conn.execute(
        "INSERT OR REPLACE INTO close_evidence VALUES(?,?,?,?,?,?,?)",
        (
            market,
            day,
            source,
            float(settled.settled()),
            available,
            float(pending.settled()),
            int(complete),
        ),
    )


async def save_flow(
    conn, market, reference, day, kind, amount, *, source="STATEMENT", verified=True
):
    if not reference or kind not in TYPES:
        raise ValueError("Flow identity or type missing")
    currency = currency_for(market)
    absolute = abs(Money(amount, currency).settled())
    value = float(-absolute if kind in ("WITHDRAWAL", "FEE", "TAX") else absolute)
    prior = await rows(
        conn,
        """SELECT flow_date,flow_type,amount,currency,flow_id FROM flow_refs
        JOIN cash_flows ON flow_id=id WHERE flow_refs.market=? AND reference=?""",
        (market, reference),
    )
    if prior:
        if tuple(prior[0])[:4] != (day, kind, value, currency):
            raise ValueError("Conflicting statement row")
        if verified:
            await conn.execute(
                "UPDATE cash_flows SET verified=1 WHERE id=?", (prior[0][4],)
            )
        return
    cur = await conn.execute(
        """INSERT INTO cash_flows(market,flow_date,flow_type,amount,currency,source,verified,created_at)
        VALUES(?,?,?,?,?,?,?,?)""",
        (market, day, kind, value, currency, source, int(verified), time.time()),
    )
    await conn.execute(
        "INSERT INTO flow_refs VALUES(?,?,?)", (market, reference, cur.lastrowid)
    )


async def import_statement(conn, market, file):
    seen = set()
    async with writer(conn) as c:
        for item in csv.DictReader(file):
            day = date.fromisoformat(item["date"]).strftime("%Y%m%d")
            if item["currency"] != currency_for(market):
                raise ValueError("Currency differs from profile")
            if item["type"] == "NAV":
                if day in seen:
                    raise ValueError("Duplicate close")
                seen.add(day)
                await save_close(
                    c,
                    market,
                    day,
                    item["amount"],
                    item["holdings"],
                    item["cash"],
                    source="STATEMENT",
                    complete=item.get("flows_complete") == "1",
                )
            else:
                await save_flow(
                    c, market, item["reference"], day, item["type"], item["amount"]
                )


async def report(conn, market, start=None, end=None):
    async def get(table):
        return [
            dict(r)
            for r in await rows(
                conn, f"SELECT * FROM {table} WHERE market=?", (market,)
            )
        ]

    navs = await get("daily_nav_snapshots")
    flow = await get("cash_flows")
    confirmed = {
        r["trading_day"]
        for r in await get("ledger_period_status")
        if r["status"] == "CONFIRMED"
    }
    evidence = await get("close_evidence")
    covered = {r["trading_day"] for r in evidence if r["flows_complete"]}
    attested = {r["trading_day"] for r in evidence}
    return performance(market, navs, flow, confirmed & attested, covered, start, end)
