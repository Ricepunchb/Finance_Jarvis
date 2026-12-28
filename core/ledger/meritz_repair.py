"""One-off correction of unlinked, fully executed NASDAQ orders on a stopped copy."""

import json
import sqlite3
import time
from datetime import datetime
from decimal import Decimal

from core.ledger.model import (
    Conflict,
    canonical_payload_hash,
    key,
    normalize,
    trading_day,
)


def repair_day(conn: sqlite3.Connection, day: str) -> list[str]:
    datetime.strptime(day, "%Y%m%d")
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN IMMEDIATE")
    try:
        page = conn.execute(
            """SELECT * FROM broker_raw_pages WHERE market='overseas'
            AND trading_day=? AND endpoint='daily_ccld' ORDER BY id DESC LIMIT 1""",
            (day,),
        ).fetchone()
        if not page or not page["complete"]:
            raise Conflict("Missing complete history")
        records = json.loads(page["raw_json"])
        if canonical_payload_hash(records) != page["payload_sha256"]:
            raise Conflict("History digest mismatch")
        affected = []
        for row in records:
            raw = row.get("raw_symbol") or row["pdno"]
            if not raw.endswith(".OQ"):
                continue
            order = normalize(row, "overseas")
            ident = ("overseas", day, order.no)
            old = conn.execute(
                """SELECT o.*,m.exchange_code,m.attribution FROM broker_orders o
                JOIN broker_order_meta m USING(market,trading_day,order_no)
                WHERE market=? AND trading_day=? AND order_no=?""",
                ident,
            ).fetchone()
            if not old or sum(key(r.get("odno")) == order.no for r in records) != 1:
                raise Conflict("Non-unique order")
            if (
                row.get("crcd") != "USD"
                or row.get("oder_date") != day
                or order.exchange != "NASD"
                or old["exchange_code"] != "NASD"
                or row.get("cntg_camt") in ("", None)
                or raw[:-3] != order.symbol
                or order.parent
                or old["parent_no"]
                or order.status != "FILLED"
                or old["status"] != "FILLED"
                or old["side"] != order.side
                or old["ordered"] != order.ordered
                or old["executed"] != order.executed
                or Decimal(old["amount"]) != order.amount
            ):
                raise Conflict("History differs from projection")
            matches = [
                r
                for r in conn.execute(
                    """SELECT * FROM order_intents WHERE market='overseas'
                AND ltrim(kis_order_no,'0')=?""",
                    (order.no,),
                )
                if trading_day(r["created_at"], "overseas") == day
            ]
            if len(matches) != 1:
                raise Conflict("Ambiguous intent")
            intent = matches[0]
            iid = intent["intent_id"]
            fills = conn.execute(
                "SELECT qty,price,source FROM fills WHERE intent_id=?", (iid,)
            ).fetchall()
            if (
                intent["symbol"] != order.symbol
                or intent["side"] != order.side
                or intent["status"] != "FILLED"
                or intent["qty"] != order.ordered
                or intent["revise_count"]
                or intent["exchange_code"] not in (None, "", "NASD")
                or any(r["source"] != "WS" for r in fills)
                or sum(r["qty"] for r in fills) != order.executed
                or sum(Decimal(str(r["qty"])) * Decimal(str(r["price"])) for r in fills)
                != order.amount
            ):
                raise Conflict("Intent or fill mismatch")
            if (
                old["symbol"] == order.symbol
                and old["intent_id"] == iid
                and old["attribution"] == "AGENT"
            ):
                continue
            if (
                old["symbol"] != raw
                or old["intent_id"]
                or old["attribution"] != "MANUAL_OWNER"
            ):
                raise Conflict("Unexpected ownership")
            if conn.execute(
                "SELECT 1 FROM broker_orders WHERE intent_id=?", (iid,)
            ).fetchone():
                raise Conflict("Intent already linked")
            for symbol, sign in ((order.symbol, 1), (raw, -1)):
                prior = conn.execute(
                    """SELECT * FROM position_snapshots WHERE market='overseas'
                    AND symbol=? ORDER BY id DESC LIMIT 1""",
                    (symbol,),
                ).fetchone()
                delta = sign * order.executed * (1 if order.side == "buy" else -1)
                if (
                    not prior
                    or prior["expected"] + delta != prior["qty"]
                    or (symbol == raw and prior["qty"])
                ):
                    raise Conflict("Position mismatch")
                conn.execute(
                    """INSERT INTO position_snapshots(market,symbol,observed,qty,broker_net,expected)
                    VALUES('overseas',?,?,?,?,?)""",
                    (
                        symbol,
                        time.time(),
                        prior["qty"],
                        prior["broker_net"] + delta,
                        prior["qty"],
                    ),
                )
                if (
                    conn.execute(
                        """DELETE FROM ledger_holds WHERE market='overseas'
                    AND symbol=? AND reason='POSITION'""",
                        (symbol,),
                    ).rowcount
                    != 1
                ):
                    raise Conflict("Missing position quarantine")
            if (
                conn.execute(
                    """DELETE FROM ledger_holds WHERE market='overseas' AND symbol=?
                AND reason=? AND detail='broker record missing'""",
                    (order.symbol, "ORDER:" + day),
                ).rowcount
                != 1
            ):
                raise Conflict("Unexpected order quarantine")
            conn.execute(
                "UPDATE broker_orders SET symbol=?,intent_id=? WHERE market=? AND trading_day=? AND order_no=?",
                (order.symbol, iid, *ident),
            )
            conn.execute(
                """UPDATE broker_order_meta SET attribution='AGENT',updated_at=?
                WHERE market=? AND trading_day=? AND order_no=?""",
                (time.time(), *ident),
            )
            conn.execute(
                """INSERT INTO reconciliation_log(observed,market,symbol,kind,detail,intent_id)
                VALUES(?,'overseas',?,'SYMBOL_REPAIR',?,?)""",
                (time.time(), order.symbol, f"{day} {raw} MANUAL_OWNER -> AGENT", iid),
            )
            affected.append(order.symbol)
        if affected:
            conn.execute(
                "DELETE FROM ledger_period_status WHERE market='overseas' AND trading_day>=?",
                (day,),
            )
        conn.commit()
        return affected
    except BaseException:
        conn.rollback()
        raise


def verify_repair(path, day, apply=False):
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as src:
        copy = sqlite3.connect(":memory:")
        src.backup(copy)
    src.close()

    def summary():
        return {
            "holds": copy.execute("SELECT count(*) FROM ledger_holds").fetchone()[0],
            "fills": copy.execute("SELECT count(*) FROM fills").fetchone()[0],
            "usd": str(
                sum(
                    Decimal(x[0])
                    for x in copy.execute(
                        "SELECT amount FROM broker_orders WHERE market='overseas' AND trading_day=?",
                        (day,),
                    )
                )
            ),
        }

    before = summary()
    fixed = repair_day(copy, day)
    after = summary()
    if (
        repair_day(copy, day)
        or summary() != after
        or before["fills"] != after["fills"]
        or before["usd"] != after["usd"]
    ):
        raise Conflict("Non-idempotent repair")
    copy.close()
    if apply:
        if path.stat().st_nlink != 1 or (
            path.parent.name == "data" and path.name.startswith("jarvis")
        ):
            raise Conflict("Only an independent database copy may be repaired")
        target = sqlite3.connect(path)
        try:
            repair_day(target, day)
        finally:
            target.close()
    return {
        "mode": "APPLY" if apply else "DRY_RUN",
        "symbols": fixed,
        "before": before,
        "after": after,
        "idempotent": True,
    }
