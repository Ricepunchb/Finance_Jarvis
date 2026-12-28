"""After-close reads only, independent from the execution path."""

import logging
import time as clock
from datetime import datetime, time, timedelta
from decimal import Decimal

from core import kis_domestic, meritz_overseas
from core.accounting import sessions
from core.ledger.store import rows, writer
from core.repositories.settlement import save_close, save_flow
from core.utils.us_calendar import regular_close

logger = logging.getLogger(__name__)


async def transactions(client, day):
    params = {"from": day, "to": day, "sort": "ASC"}
    seen = set()
    result = []
    while True:
        page = await client.request(
            method="GET", path="/accounts/v1/me/transactions", params=dict(params)
        )
        if str(page.get("rsp_cd")) not in ("5762", "5766") or not isinstance(
            page.get("data"), list
        ):
            raise ValueError("Incomplete transaction history")
        result.extend(page["data"])
        if str(page["rsp_cd"]) == "5766" and str(page.get("tr_cont")) != "1":
            return result
        token = page.get("tr_cont_key")
        if not token or token in seen:
            raise ValueError("Incomplete transaction pages")
        seen.add(token)
        params.update(tr_cont="1", tr_cont_key=token)


async def capture(conn, client, market, now):
    us = market == "overseas"
    day = now.strftime("%Y%m%d")
    if not list(sessions(market, day, day)):
        return
    close = datetime.combine(
        now.date(), regular_close(now.date()) if us else time(15, 30), now.tzinfo
    )
    if not close + timedelta(minutes=15) <= now < close + timedelta(hours=2):
        return
    if us and not await rows(
        conn,
        "SELECT 1 FROM transaction_fetch WHERE market=? AND broker_day=?",
        (market, day),
    ):
        try:
            await collect_transactions(conn, client, day)
        except Exception:
            logger.exception("Transaction history unavailable, close capture continues")
    if await rows(
        conn,
        "SELECT 1 FROM close_evidence WHERE market=? AND trading_day=?",
        (market, day),
    ):
        return
    if us:
        data = await meritz_overseas.get_present_balance_usd(client)
        row = data["account_summary"][0]
        nav, cash = row["entm_aset_vltn_amt"], row["frcr_amt"]
        positions = []
        for h in data["holdings"]:
            qty = Decimal(str(h["cblc_qty13"]))
            if qty:
                value = (
                    Decimal(str(h["frcr_vltn_amt"]))
                    if h.get("frcr_vltn_amt") not in ("", None)
                    else qty * Decimal(str(h["psnt_prc"]))
                )
                positions.append((h["pdno"], qty, value))
        holdings = sum(item[2] for item in positions)
        available = None
    else:
        data = await kis_domestic.get_balance(client, strict=True)
        row = data["summary"]
        nav, cash, holdings = row["nass_amt"], row["dnca_tot_amt"], row["scts_evlu_amt"]
        positions = [
            (h["pdno"], Decimal(str(h["hldg_qty"])), Decimal(str(h["evlu_amt"])))
            for h in data["holdings"]
            if Decimal(str(h["hldg_qty"]))
        ]
        available = None
        if not positions and Decimal(str(holdings)):
            raise ValueError("Missing domestic positions")
    async with writer(conn) as c:
        await save_close(
            c, market, day, nav, holdings, cash, available, positions=positions
        )


async def collect_transactions(conn, client, day):
    # Foreign amounts without an explicit currency and timestamp are evidence only.
    items = await transactions(client, day)
    async with writer(conn) as c:
        for item in items:
            if item.get("cncl_yn") != "N" or item.get("tran_srno") is None:
                continue
            kind = {
                "외화입금": "DEPOSIT",
                "외화출금": "WITHDRAWAL",
                "외화배당금": "DIVIDEND",
                "외화이자": "INTEREST",
            }.get(item.get("smcd_name"))
            ref = f"{day}/{item['tran_srno']}"
            amount = item.get("frcr_tr_amt")
            if (
                kind
                and item.get("crcd") == "USD"
                and amount
                and item.get("tr_date") == day
            ):
                await save_flow(
                    c,
                    "overseas",
                    ref,
                    day,
                    kind,
                    amount,
                    source="MERITZ",
                    verified=False,
                )
            elif amount and Decimal(str(amount)):
                await c.execute(
                    "INSERT OR IGNORE INTO transaction_review VALUES(?,?,?,?,?)",
                    ("overseas", day, ref, item.get("smcd_name"), amount),
                )
        await c.execute(
            "INSERT OR REPLACE INTO transaction_fetch VALUES('overseas',?,?)",
            (day, clock.time()),
        )
