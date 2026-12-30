"""Read-only broker polling, settlement checks and per-symbol quarantine."""
import asyncio
from datetime import datetime, timedelta, time as clock
import logging
import time

from core import db, kis_domestic, meritz_overseas
from core.config import settings
from core.utils.krx_calendar import is_krx_trading_day
from core.utils.us_calendar import is_us_trading_day, regular_close
from .model import Conflict, shares, trading_day, zone
from .reconcile import audit_day, audit_eod_bidirectional
from .store import hold, log, rows, writer

logger = logging.getLogger(__name__)
_poll_lock = asyncio.Lock()


def market_name():
    return "overseas" if settings.BROKER.lower() == "meritz" else "domestic"


def schedule(market, now):
    """Local exchange clock. Recheck at close, next session and over the weekend."""
    us = market == "overseas"
    trading = is_us_trading_day if us else is_krx_trading_day
    today = now.date()
    start = clock(9, 30) if us else clock(9)
    end = regular_close(today) if us else clock(15, 30)
    jobs = []
    if trading(today):
        if start <= now.time() < end:
            jobs.append((today.strftime("%Y%m%d"), "session"))
        if now >= datetime.combine(today, end, now.tzinfo) + timedelta(minutes=15):
            jobs.append((today.strftime("%Y%m%d"), "close"))
    day = today
    for i in range(5 if today.weekday() >= 5 else 1):
        day -= timedelta(days=1)
        while not trading(day):
            day -= timedelta(days=1)
        date_key = day.strftime("%Y%m%d")
        if i == 0:
            jobs.append((date_key, "close"))
        if today.weekday() >= 5:
            jobs.append((date_key, "weekend"))
        elif now.time() >= start and trading(today):
            jobs.append((date_key, "next"))
    return jobs


_inflight = {}


async def fetch_day(client, market, day):
    """Share only concurrent reads. Never reuse a completed response for a later poll."""
    key = (asyncio.get_running_loop(), id(client), market, day)
    task = _inflight.get(key)
    if task is None or task.done():
        fetch = meritz_overseas.get_ccnl if market == "overseas" else kis_domestic.get_daily_ccld
        task = asyncio.create_task(fetch(client, start_date=day, end_date=day, strict=True))
        _inflight[key] = task

        def forget(done):
            if _inflight.get(key) is done:
                _inflight.pop(key)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(forget)
    return await asyncio.shield(task)


async def notify(changes):
    from core.us_market.notifier import notify_trade_fill
    for i, qty, price in changes:
        try:
            await notify_trade_fill(side=i["side"], symbol=i["symbol"], qty=qty, price=price,
                                    market=i["market"], reason=i["reason"], order_no=i["kis_order_no"] or "")
        except Exception:
            logger.exception("체결 알림 전송 실패")


async def poll_open(client, conn, pending):
    """No blind retries or cancellation inferred from an empty response."""
    market = market_name()
    grouped = {}
    for i in pending:
        if i["market"] != market:
            continue
        if str(i["kis_order_no"] or "").startswith(("SHADOW_", "SIM_")):
            if i["price"] and i["price"] > 0:
                await db.record_rest_fill(conn, i["intent_id"], i["qty"], i["price"])
                await db.update_order_intent(conn, i["intent_id"], "FILLED")
            continue
        grouped.setdefault(trading_day(i["created_at"], market), set()).add(i["symbol"])
    for day, symbols in grouped.items():
        try:
            records = await fetch_day(client, market, day)
            async with _poll_lock:
                changes = await audit_day(
                    conn, market, day, records, only=symbols,
                    exchange_scope=getattr(records, "exchange_scope", ""),
                    pages=getattr(records, "pages", 1),
                    complete=getattr(records, "complete", True),
                )
        except Exception:
            logger.exception("주문 대조 실패 — 미확정 주문 유지")
            continue
        await notify(changes)


async def snapshot(conn, market, holdings, *, positions=None):
    """Use a fixed opening baseline. A discrepancy never creates an artificial trade."""
    async with writer(conn) as c:
        if positions is not None:
            # First upgrade also covers manual executions observed by the previous ledger.
            await c.execute(
                "INSERT OR IGNORE INTO manual_trade_info(market,trading_day,order_no,basis) "
                "SELECT o.market,o.trading_day,o.order_no,p.avg_price FROM broker_orders o "
                "LEFT JOIN positions p ON p.symbol=o.symbol AND p.qty>0 AND p.avg_price>0 "
                "WHERE o.market=? AND o.intent_id IS NULL AND o.executed>0", (market,))
            await db.apply_positions(c, positions, market == "overseas")
            await db.set_state(c, "ledger_balance_at", str(time.time()), commit=False)
        baseline = await db.get_state(c, "ledger_baseline")
        baseline_day = baseline or trading_day(time.time(), market)
        if not baseline:
            await db.set_state(c, "ledger_baseline", baseline_day, commit=False)
        net = {r[0]: r[1] for r in await rows(c,
            "SELECT symbol,SUM(CASE side WHEN 'buy' THEN executed ELSE -executed END) "
            "FROM broker_orders WHERE market=? AND trading_day>=? GROUP BY symbol",
            (market, baseline_day))}
        last = await rows(c, "SELECT * FROM position_snapshots WHERE id IN "
                          "(SELECT MAX(id) FROM position_snapshots WHERE market=? GROUP BY symbol)", (market,))
        prior = {r["symbol"]: r for r in last}
        for symbol in holdings.keys() | prior.keys() | net.keys():
            qty, flow = holdings.get(symbol, 0), net.get(symbol, 0)
            prev = prior.get(symbol)
            expected = flow if baseline else qty
            if prev:
                expected = prev["expected"] + flow - prev["broker_net"]
            await c.execute("INSERT INTO position_snapshots(market,symbol,observed,qty,broker_net,expected) "
                            "VALUES(?,?,?,?,?,?)", (market, symbol, time.time(), qty, flow, expected))
            if expected != qty:
                await hold(c, market, symbol, "POSITION", f"expected={expected}, broker={qty}")
            else:
                cleared = await c.execute("DELETE FROM ledger_holds WHERE market=? AND symbol=? AND reason='POSITION'",
                                          (market, symbol))
                if cleared.rowcount:
                    await log(c, market, symbol, "RESOLVED", "POSITION")


async def read_holdings(client, market):
    if market == "overseas":
        data = await meritz_overseas.get_holdings(client, strict=True)
        field = "cblc_qty13"
    else:
        data = (await kis_domestic.get_balance(client, strict=True))["holdings"]
        field = "hldg_qty"
    result = {}
    for row in data:
        if not row.get("pdno") or row["pdno"] in result:
            raise Conflict("incomplete holdings")
        qty = shares(row[field])
        currency = "USD" if market == "overseas" else "KRW"
        basis = float(row["avg_unpr3" if market == "overseas" else "pchs_avg_pric"])
        result[row["pdno"]] = (qty, basis, currency)
    return result


async def tick(conn, client):
    market = market_name()
    now = datetime.now(zone(market))
    jobs = schedule(market, now)
    pending = await db.get_unresolved_intents(conn, min_age_sec=5)
    external = await rows(conn, "SELECT reason FROM ledger_holds WHERE market=? AND reason LIKE 'EXTERNAL:%'", (market,))
    for row in external:
        day = row[0].split(":")[1].split("/")[0]
        if (day, "session") not in jobs and (day, "open") not in jobs:
            jobs.append((day, "open"))
    hot = bool(external) or any(time.time() - i["created_at"] < 86400 for i in pending)
    checks = {(r["trading_day"], r["stage"]): r["checked_at"] for r in await rows(
        conn, "SELECT * FROM ledger_checks WHERE market=? AND checked_at>?", (market, time.time()-15*86400))}
    for i in pending:
        date = trading_day(i["created_at"], market)
        if (date, "session") not in jobs and (date, "open") not in jobs:
            jobs.append((date, "open"))
    due = {}
    for day, stage in jobs:
        interval = (30 if hot else 1200) if stage in ("session", "open") else 15*86400
        if time.time()-checks.get((day, stage), 0) < interval:
            continue
        due.setdefault(day, []).append(stage)
    failure = None
    eod_days = []
    for day, stages in due.items():
        try:
            records = await fetch_day(client, market, day)
            async with _poll_lock:
                changes = await audit_day(
                    conn, market, day, records, stage=stages,
                    exchange_scope=getattr(records, "exchange_scope", ""),
                    pages=getattr(records, "pages", 1),
                    complete=getattr(records, "complete", True),
                )
            if "session" in stages or "open" in stages:
                await notify(changes)
            if any(s in ("close", "next", "weekend") for s in stages):
                eod_days.append(day)
            elif day < trading_day(time.time(), market):
                ps = await rows(
                    conn,
                    "SELECT status FROM ledger_period_status WHERE market=? AND trading_day=?",
                    (market, day),
                )
                if changes or (ps and ps[0]["status"] != "CONFIRMED"):
                    eod_days.append(day)
        except Exception as exc:
            failure = exc
        if settings.IS_MOCK:
            await asyncio.sleep(1.1)
    # Do not take an opening baseline before the entire first history sweep.
    if failure:
        raise failure
    if due or not await db.get_state(conn, "ledger_balance_at") or await db.get_state(conn, "ledger_health") != "ok":
        positions = await read_holdings(client, market)
        await snapshot(conn, market, {s: p[0] for s, p in positions.items()}, positions=positions)
    # 최근 15일 내 close/next/weekend 체크가 끝났지만 ledger_period_status가 누락된 날짜도 복구한다.
    orphan_rows = await rows(
        conn,
        """
        SELECT DISTINCT c.trading_day
        FROM ledger_checks c
        WHERE c.market = ?
          AND c.stage IN ('close', 'next', 'weekend')
          AND c.checked_at > ?
          AND NOT EXISTS (
              SELECT 1 FROM ledger_period_status s
              WHERE s.market = c.market AND s.trading_day = c.trading_day
          )
        """,
        (market, time.time() - 15 * 86400),
    )
    for r in orphan_rows:
        if r["trading_day"] not in eod_days:
            eod_days.append(r["trading_day"])
    for day in eod_days:
        try:
            await audit_eod_bidirectional(conn, market, day)
        except Exception:
            logger.exception("장 마감 양방향 감사 실패: %s/%s", market, day)
    return 15 if hot else 30


async def run(client):
    delay = 0
    failures = 0
    while True:
        await asyncio.sleep(delay)
        conn = None
        try:
            conn = await db.get_connection()
            delay = await tick(conn, client)
            failures = 0
            await db.set_state(conn, "ledger_health", "ok")
            await db.set_state(conn, "ledger_heartbeat", str(time.time()))
        except Exception as exc:
            failures += 1
            delay = min(600, 15 * 2**min(6, failures))
            logger.exception("체결 원장 대조 지연, %s초 후 재시도", delay)
            if conn:
                try:
                    await conn.execute(
                        "INSERT INTO ledger_failures(observed,kind,incomplete) VALUES(?,?,?)",
                        (time.time(), type(exc).__name__, int(isinstance(exc, (ValueError, KeyError)))),
                    )
                    await db.set_state(conn, "ledger_health", type(exc).__name__)
                except Exception:
                    logger.exception("원장 상태 저장 실패")
        finally:
            if conn:
                await conn.close()


async def report(conn):
    holds = await rows(conn, "SELECT symbol,reason,detail,since FROM ledger_holds ORDER BY since DESC")
    last = await rows(conn, "SELECT trading_day,stage,checked_at,row_count,pages,complete,exchange_scope "
                      "FROM ledger_checks ORDER BY checked_at DESC LIMIT 8")
    period_rows = await rows(
        conn,
        "SELECT trading_day,status,broker_missing_cnt,internal_missing_cnt,qty_diff_cnt,"
        "unexplained_amount,unclassified_cnt,replay_idempotent,baseline_verified,balance_ok,detail_json,evaluated_at "
        "FROM ledger_period_status WHERE market=? ORDER BY trading_day DESC LIMIT 15",
        (market_name(),),
    )
    unclassified_broker = (await rows(
        conn, "SELECT COUNT(*) FROM broker_order_meta WHERE market=? AND attribution='UNCLASSIFIED'", (market_name(),)
    ))[0][0]
    unclassified_override = (await rows(
        conn, "SELECT COUNT(*) FROM intent_attribution_overrides WHERE attribution='UNCLASSIFIED'"
    ))[0][0]
    adjustments_count = (await rows(
        conn, "SELECT COUNT(*) FROM broker_order_adjustments WHERE market=?", (market_name(),)
    ))[0][0]
    counts = (await rows(conn, "SELECT COUNT(*),COUNT(*) FILTER(WHERE intent_id IS NULL) FROM broker_orders"))[0]
    missing = await rows(conn, "SELECT o.symbol FROM order_intents o LEFT JOIN fills f USING(intent_id) "
                         "GROUP BY o.intent_id HAVING (o.status='FILLED' AND COALESCE(SUM(f.qty),0)<>o.qty) "
                         "OR SUM(f.qty)>o.qty")
    heartbeat = await db.get_state(conn, "ledger_heartbeat")
    health = await db.get_state(conn, "ledger_health")
    if health == "ok" and time.time() - float(heartbeat or 0) > 180:
        health = "stale"
    gaps = await rows(conn, """
        WITH latest AS (SELECT symbol,qty FROM position_snapshots WHERE id IN
        (SELECT MAX(id) FROM position_snapshots WHERE market=? GROUP BY symbol))
        SELECT symbol,qty,observed_qty FROM (SELECT symbol,qty FROM positions WHERE qty>0 AND
        (currency='KRW')=?) FULL OUTER JOIN (SELECT symbol,qty observed_qty FROM latest)
        USING(symbol) WHERE COALESCE(qty,0)<>COALESCE(observed_qty,0)
    """, (market_name(), market_name() == "domestic"))
    manual = await rows(conn, """
        SELECT DISTINCT o.symbol FROM broker_orders o JOIN active_target_weights a USING(symbol)
        LEFT JOIN positions p USING(symbol) WHERE o.intent_id IS NULL AND o.side='sell' AND o.executed>0
        AND a.weight>0 AND COALESCE(p.qty,0)=0 AND a.approved_at<=o.observed
    """)
    failures = (await rows(conn, "SELECT COUNT(*),COALESCE(SUM(incomplete),0),MAX(observed) "
                           "FROM ledger_failures WHERE observed>=?", (time.time()-86400,)))[0]
    unknown_actions = await rows(conn, "SELECT DISTINCT symbol FROM broker_order_actions "
                                      "WHERE action_source='정정·취소 주체 미확인'")
    pending_external = await rows(conn, """
        SELECT DISTINCT symbol FROM broker_orders o WHERE intent_id IS NULL
        AND status IN ('SUBMITTED','PARTIALLY_FILLED') AND NOT EXISTS (
            SELECT 1 FROM broker_orders r WHERE (r.market,r.trading_day,r.parent_no)=
            (o.market,o.trading_day,o.order_no))
    """)
    return {"enabled": settings.ORDER_LEDGER_ENABLED, "errors_24h": failures[0],
            "invalid_24h": failures[1], "last_error_at": failures[2],
            "unknown_actions": [r[0] for r in unknown_actions],
            "manual_open": [r[0] for r in pending_external], "health": health,
            "balance_at": await db.get_state(conn, "ledger_balance_at"),
            "balance_gaps": [dict(r) for r in gaps], "reentry_review": [r[0] for r in manual],
            "heartbeat": heartbeat, "orders": counts[0],
            "external": counts[1], "mismatches": len(missing), "holds": [dict(r) for r in holds],
            "checks": [dict(r) for r in last],
            "period_status": [dict(r) for r in period_rows],
            "provisional_days": [r["trading_day"] for r in period_rows if r["status"] != "CONFIRMED"],
            "confirmed_days": [r["trading_day"] for r in period_rows if r["status"] == "CONFIRMED"],
            "unclassified_count": int(unclassified_broker) + int(unclassified_override),
            "adjustments_count": int(adjustments_count)}
