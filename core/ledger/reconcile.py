"""Reconcile a complete day of orders. No trading methods in this module."""
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import time

from core.meritz_symbols import normalize_symbol, venue
from .model import Conflict, chain, currency_quantum, key, normalize, number, shares, trading_day, zone
from .store import hold, log, observe, project, record_adjustment, rows, save_raw_page, writer

logger = logging.getLogger(__name__)


async def _group(c, market, day, raw):
    by_no = defaultdict(list)
    for row in raw:
        order = normalize(row, market)
        if order not in by_no[order.no]:
            by_no[order.no].append(order)
    result = {}
    for no, versions in by_no.items():
        first = versions[0]
        if len(versions) > 1 and not all(o.execution for o in versions):
            raise Conflict("multiple rows without execution IDs")
        for order in versions:
            if (order.parent, order.side, order.ordered) != (first.parent, first.side, first.ordered):
                raise Conflict("inconsistent execution identities")
            if order.execution:
                ident = (market, day, no, order.execution)
                await c.execute("INSERT OR IGNORE INTO broker_executions VALUES(?,?,?,?,?,?)",
                                (*ident, order.executed, str(order.amount)))
                saved = (await rows(c, "SELECT qty,amount FROM broker_executions WHERE market=? "
                                    "AND trading_day=? AND order_no=? AND execution_no=?", ident))[0]
                if saved["qty"] != order.executed or number(saved["amount"]) != order.amount:
                    raise Conflict("execution ID reused with new values")
        if len({o.execution for o in versions}) != len(versions):
            raise Conflict("conflicting execution rows")
        qty = sum(o.executed for o in versions)
        if qty > first.ordered:
            raise Conflict("duplicate or cumulative execution rows")
        result[no] = replace(first, executed=qty, amount=sum(o.amount for o in versions),
                             status="FILLED" if qty == first.ordered else first.status)
    return result


async def _verify_mock_rounding(c, day, intent, row, order):
    """Legacy mock REST stored truncated whole-won averages. Keep raw fills immutable."""
    from core.config import settings
    if (not settings.IS_MOCK or intent["market"] != "domestic" or intent["status"] != "FILLED"
            or order.status != "FILLED" or not row.get("tot_ccld_amt") or not row.get("avg_prvs")
            or key(intent["kis_order_no"]) != order.no):
        return
    average = number(row["avg_prvs"])
    if average != order.amount // order.executed or order.amount != int(order.amount):
        return
    prior = await rows(c, """
        SELECT f.*,a.amount FROM fills f LEFT JOIN ledger_amounts a USING(fill_id)
        WHERE f.intent_id=? ORDER BY f.fill_id
    """, (intent["intent_id"],))
    if not prior or any(f["source"] != "REST_POLL" or f["amount"] is not None for f in prior):
        return
    if sum(f["qty"] for f in prior) != order.executed:
        return
    gross = [number(f["qty"]) * number(f["price"]) for f in prior]
    if abs(sum(gross) - average * order.executed) > number("0.00000001"):
        return
    correction = order.amount - average * order.executed
    if not 0 < correction < order.executed:
        return
    # Earlier incremental amounts must already be whole won.
    if any(x != int(x) for x in gross[:-1]):
        return
    await c.execute("INSERT INTO ledger_amounts VALUES(?,?,?)",
                    (prior[-1]["fill_id"], str(order.amount - sum(gross[:-1])), time.time()))
    detail = f"{day}/{order.no} qty={order.executed} avg={average} total={order.amount} diff={correction}"
    await log(c, "domestic", intent["symbol"], "MOCK_REST_ROUNDING", detail, intent["intent_id"])


async def _domestic_day_expired(c, day, path, raw, intent):
    """Resolve KIS domestic non-reservation orders that expired at market close."""
    today = trading_day(time.time(), "domestic")
    if day >= today:
        return path
    leaf = path[-1]
    if leaf.status not in ("SUBMITTED", "PARTIALLY_FILLED"):
        return path
    total_qty = sum(o.executed for o in path)
    if total_qty >= path[0].ordered:
        return path
    if intent is not None:
        if (intent["status"] not in ("SUBMITTED", "PARTIALLY_FILLED", "UNKNOWN", "CANCELLED")
                or path[0].side != intent["side"] or path[0].ordered != intent["qty"]):
            return path
    matches = [r for r in raw if key(r.get("odno")) == leaf.no]
    if not matches:
        return path
    for row in matches:
        ord_dt = str(row.get("ord_dt") or "").replace("-", "").strip()[:8]
        if ord_dt and ord_dt != day:
            return path
        rsvn_end = str(row.get("rsvn_ord_end_dt") or "").replace("-", "").strip()[:8]
        if rsvn_end and rsvn_end >= today:
            return path
    existing = await rows(
        c, "SELECT status FROM broker_orders WHERE market='domestic' AND trading_day=? AND order_no=?",
        (day, leaf.no),
    )
    already_cancelled = (
        bool(existing and existing[0]["status"] == "CANCELLED")
        and (intent is None or intent["status"] == "CANCELLED")
    )
    if not already_cancelled:
        await log(
            c, "domestic", leaf.symbol, "KIS_DAY_EXPIRED",
            f"{day}/{leaf.no} filled={total_qty}/{path[0].ordered}",
            intent["intent_id"] if intent else None,
        )
    return [*path[:-1], replace(leaf, status="CANCELLED")]


async def _meritz_usd_rounding(c, day, intent, order, row):
    """Settle unmodified, directly linked Meritz USD limit orders within half-cent rounding."""
    from core.config import settings
    if (settings.BROKER != "meritz" or intent["order_type"] != "limit"
            or intent["revise_count"] or key(intent["kis_order_no"]) != order.no
            or order.side != intent["side"] or order.ordered != intent["qty"]
            or str(row.get("oder_date")) != day or row.get("crcd") != "USD"
            or row.get("cntg_dqty") in ("", None) or shares(row["cntg_dqty"]) != order.executed
            or str(row.get("oder_rctf_cncl_cls_code")) != "0"):
        return
    iid = intent["intent_id"]
    if (order.status == "FILLED" and intent["status"] == "FILLED"
            and row.get("cntg_camt") not in ("", None)):
        prior = await rows(c, """SELECT f.*,a.amount FROM fills f LEFT JOIN ledger_amounts a
            USING(fill_id) WHERE f.intent_id=?""", (iid,))
        if len(prior) != 1 or prior[0]["source"] != "WS" or prior[0]["qty"] != order.executed:
            return
        f = prior[0]
        gross = number(f["price"]) * order.executed
        if (f["amount"] is not None and gross == number(f["amount"]) != order.amount
                and gross.quantize(currency_quantum("overseas"), rounding=ROUND_HALF_UP) == order.amount
                and abs(gross - order.amount) < Decimal("0.005")):
            # Preserve WS fills and the initial observation. Use REST for settlement.
            await c.execute("UPDATE ledger_amounts SET amount=?,recorded_at=? WHERE fill_id=?",
                            (str(order.amount), time.time(), f["fill_id"]))
            await c.execute("""UPDATE execution_telemetry SET net_amount=?,updated_at=?
                WHERE intent_id=? AND net_amount=? AND partial_fill_count=1
                AND COALESCE(final_fee,0)=0 AND COALESCE(final_tax,0)=0""",
                (float(order.amount), time.time(), iid, float(gross)))
            await log(c, "overseas", order.symbol, "MERITZ_USD_ROUNDING",
                      f"{day}/{order.no} qty={order.executed} WS={gross} REST={order.amount}", iid)


async def _meritz_day_expired(c, day, path, raw, intent):
    """Resolve Meritz Day limit orders (0-fill, partial-fill, revised, or manual) on complete history."""
    from core.config import settings
    if settings.BROKER != "meritz" or day >= trading_day(time.time(), "overseas"):
        return path
    leaf = path[-1]
    if leaf.status not in ("SUBMITTED", "PARTIALLY_FILLED"):
        return path
    total_qty = sum(o.executed for o in path)
    if total_qty >= path[0].ordered:
        return path
    if intent is not None:
        if (intent["order_type"] != "limit"
                or intent["status"] not in ("SUBMITTED", "PARTIALLY_FILLED", "UNKNOWN", "CANCELLED")
                or path[0].side != intent["side"] or path[0].ordered != intent["qty"]):
            return path
    matches = [r for r in raw if key(r.get("odno")) == leaf.no]
    if not matches:
        return path
    # A zero default generated by the adapter is not evidence of expiry.
    for row in matches:
        if (str(row.get("oder_date")) != day or row.get("crcd") != "USD"
                or row.get("cntg_dqty") in ("", None)
                or str(row.get("oder_rctf_cncl_cls_code")) not in ("0", "1")
                or str(row.get("oder_cond_cls_code")) != "0" or row.get("oder_cnfr_yn") != "Y"
                or str(row.get("ovrs_stck_oder_stat_cls_code")) != "0"
                or str(row.get("aspr_type_code")) != "2" or row.get("ncnt_odqt") in (None, "")
                or shares(row["ncnt_odqt"]) != 0 or shares(row.get("ncnt_qty", 0)) != 0
                or row.get("ovrs_stck_rfus_idnt_code") or row.get("ovrs_stck_rfus_reas")):
            return path
    if sum(shares(r["cntg_dqty"]) for r in matches) != leaf.executed:
        return path
    if leaf.executed == 0 and any(number(r.get("cntg_camt")) != 0 for r in matches):
        return path
    # Require a positive working quantity previously observed for this exact order.
    pages = await rows(c, """SELECT raw_json FROM broker_raw_pages WHERE market='overseas'
        AND trading_day=? AND endpoint='daily_ccld' AND complete=1 ORDER BY id""", (day,))
    prev_rem = None
    side_cd = matches[0].get("sll_buy_dvsn_cd")
    for page in pages:
        for old in json.loads(page[0]):
            if (key(old.get("odno")) == leaf.no
                    and normalize_symbol(old.get("pdno"), venue(old)) == leaf.symbol
                    and old.get("sll_buy_dvsn_cd") == side_cd
                    and str(old.get("oder_date")) == day):
                rem = shares(old.get("ncnt_odqt") or 0)
                if 0 < rem <= leaf.ordered and normalize(old, "overseas").status in ("SUBMITTED", "PARTIALLY_FILLED"):
                    prev_rem = rem
                    break
        if prev_rem is not None:
            break
    if prev_rem is None:
        return path
    existing = await rows(
        c, "SELECT status FROM broker_orders WHERE market='overseas' AND trading_day=? AND order_no=?",
        (day, leaf.no),
    )
    already_cancelled = (
        bool(existing and existing[0]["status"] == "CANCELLED")
        and (intent is None or intent["status"] == "CANCELLED")
    )
    if not already_cancelled:
        await log(
            c, "overseas", leaf.symbol, "MERITZ_DAY_EXPIRED",
            f"{day}/{leaf.no} filled={total_qty} remaining={prev_rem}->0",
            intent["intent_id"] if intent else None,
        )
    return [*path[:-1], replace(leaf, status="CANCELLED")]


async def _symbol(c, market, day, raw, intents, *, full, meritz_history=False, domestic_history=False, external_attribution="MANUAL_OWNER"):
    orders = await _group(c, market, day, raw)
    known = {}
    for i in intents:
        if not key(i["kis_order_no"]) and i["status"] in ("PENDING", "UNKNOWN", "SUBMITTED", "PARTIALLY_FILLED"):
            raise Conflict("unconfirmed submission without broker ID")
        aliases = await rows(c, "SELECT order_no,parent_no FROM order_events WHERE intent_id=?", (i["intent_id"],))
        ids = {key(i["kis_order_no"])} | {key(n) for pair in aliases for n in pair}
        for no in ids - {""}:
            if no in known and known[no]["intent_id"] != i["intent_id"]:
                raise Conflict("ambiguous broker order ID")
            known[no] = i
    covered, seen, changes = set(), set(), []
    for root in (o for o in orders.values() if not o.parent):
        path = chain(orders, root.no)
        covered.update(o.no for o in path)
        owners = {known[o.no]["intent_id"]: known[o.no] for o in path if o.no in known}
        if len(owners) > 1:
            raise Conflict("revision chain spans multiple intents")
        intent = next(iter(owners.values()), None)
        iid = intent["intent_id"] if intent else None
        if iid and iid in seen:
            raise Conflict("unlinked revisions")
        if iid:
            seen.add(iid)
        if meritz_history and intent and len(path) == 1:
            matches = [r for r in raw if key(r.get("odno")) == root.no]
            if len(matches) == 1:
                await _meritz_usd_rounding(c, day, intent, root, matches[0])
        if meritz_history:
            path = await _meritz_day_expired(c, day, path, raw, intent)
        elif domestic_history:
            path = await _domestic_day_expired(c, day, path, raw, intent)
        qty = 0
        for o in path:
            if o.side != root.side or o.ordered > root.ordered - qty:
                raise Conflict("inconsistent revision quantity or side")
            qty += o.executed
            await observe(c, market, day, o, iid, attribution=None if iid else external_attribution)
        reason = f"EXTERNAL:{day}/{root.no}"
        if not intent and path[-1].status in ("SUBMITTED", "PARTIALLY_FILLED"):
            await hold(c, market, root.symbol, reason, "external order still open")
        else:
            await c.execute("DELETE FROM ledger_holds WHERE market=? AND symbol=? AND reason=?",
                            (market, root.symbol, reason))
        if not intent:
            continue
        if intent["side"] != root.side or root.ordered != intent["qty"]:
            raise Conflict("broker and intent disagree")
        if key(intent["kis_order_no"]) not in {o.no for o in path}:
            raise Conflict("revision absent from response")
        leaf = path[-1]
        status = leaf.status
        if qty == root.ordered:
            status = "FILLED"
        elif qty and status == "SUBMITTED":
            status = "PARTIALLY_FILLED"
        if status == "FILLED" and qty != root.ordered:
            raise Conflict("revision leaves unaccounted shares")
        if leaf.no != key(intent["kis_order_no"]) and status in ("SUBMITTED", "PARTIALLY_FILLED"):
            raise Conflict("external revision still open")
        # Backfilled executions belong to the original session, not today's risk budget.
        stamp = intent["created_at"] if trading_day(time.time(), market) != day else None
        if len(path) == 1 and market == "domestic":
            matches = [r for r in raw if key(r.get("odno")) == root.no]
            if len(matches) == 1:
                await _verify_mock_rounding(c, day, intent, matches[0], root)
        result = await project(c, intent, qty, sum(o.amount for o in path), status, "REST_POLL", stamp=stamp)
        if result:
            changes.append((dict(intent), *result))
    if len(covered) != len(orders):
        raise Conflict("missing parent or cyclic chain")
    for i in intents:
        if not full and i["status"] in ("FILLED", "CANCELLED"):
            continue
        if i["intent_id"] not in seen and i["status"] not in ("NOT_SUBMITTED", "REJECTED"):
            raise Conflict("broker record missing")
    return changes


async def audit_day(
    conn,
    market,
    day,
    records,
    *,
    stage="poll",
    only=None,
    exchange_scope: str = "",
    pages: int = 1,
    complete: bool = True,
    raw_endpoint: str = "daily_ccld",
    external_attribution: str = "MANUAL_OWNER",
):
    """Per-symbol savepoints isolate a bad response without losing other symbols."""
    start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=zone(market))
    limits = (market, start.timestamp(), (start+timedelta(days=1)).timestamp())
    grouped = defaultdict(list)
    for row in records:
        if not row.get("pdno"):
            raise Conflict("missing symbol")
        row_day = str(row.get("ord_dt") or day).replace("-", "")[:8]
        if row_day == day:
            symbol = normalize_symbol(row["pdno"], venue(row)) if market == "overseas" else row["pdno"]
            grouped[symbol].append(row)
    changes = []
    async with writer(conn) as c:
        raw_sha = ""
        if only is None or records:
            raw_sha = await save_raw_page(
                c, market, day, raw_endpoint, list(records),
                exchange_scope=exchange_scope, pages=pages, complete=complete,
            )
        intents = defaultdict(list)
        for i in await rows(c, "SELECT * FROM order_intents WHERE market=? AND created_at>=? AND created_at<? "
                            "AND COALESCE(kis_order_no,'') NOT GLOB 'SHADOW_*' "
                            "AND COALESCE(kis_order_no,'') NOT GLOB 'SIM_*'", limits):
            intents[i["symbol"]].append(i)
        symbols = set(grouped) | set(intents)
        for symbol in sorted(symbols if only is None else symbols & only):
            await c.execute("SAVEPOINT per_symbol")
            reason = "ORDER:" + day
            try:
                fixed = await _symbol(
                    c, market, day, grouped[symbol], intents[symbol],
                    meritz_history=market == "overseas" and complete and raw_endpoint == "daily_ccld",
                    domestic_history=market == "domestic" and complete and raw_endpoint == "daily_ccld",
                    full=only is None, external_attribution=external_attribution,
                )
            except Conflict as exc:
                await c.execute("ROLLBACK TO per_symbol")
                if getattr(exc, "adjustment", None):
                    await record_adjustment(c, market, day, exc.adjustment)
                await hold(c, market, symbol, reason, str(exc))
                sample = [{k: r[k] for k in ("odno", "ord_qty", "tot_ccld_qty", "tot_ccld_amt",
                          "ft_ord_qty", "ft_ccld_qty", "cntg_camt", "orgn_odno", "orgl_oder_no",
                          "excg_id_dvsn_cd") if k in r}
                          for r in grouped[symbol]]
                payload = json.dumps([day, str(exc), sample], sort_keys=True, default=str)
                last = await rows(c, "SELECT detail FROM reconciliation_log WHERE market=? AND symbol=? "
                                   "AND kind='CONFLICT' ORDER BY id DESC LIMIT 1", (market, symbol))
                if not last or last[0][0] != payload:
                    await log(c, market, symbol, "CONFLICT", payload)
            else:
                changes.extend(fixed)
                for row in grouped[symbol]:
                    clock = str(row.get("ord_tmd") or "").replace(":", "")[:6]
                    if (len(clock) == 6 and clock.isdigit() and clock[:2] < "24"
                            and clock[2:4] < "60" and clock[4:] < "60"):
                        await c.execute(
                            "UPDATE manual_trade_info SET trade_time=? WHERE market=? AND trading_day=? AND order_no=?",
                            (clock, market, day, key(row.get("odno"))))
                removed = await c.execute("DELETE FROM ledger_holds WHERE market=? AND symbol=? AND reason=?",
                                          (market, symbol, reason))
                if removed.rowcount:
                    await log(c, market, symbol, "RESOLVED", reason)
                unresolved_cnt = (await rows(
                    c,
                    "SELECT COUNT(*) FROM order_intents WHERE market=? AND symbol=? "
                    "AND status IN ('PENDING','UNKNOWN','SUBMITTED','PARTIALLY_FILLED') "
                    "AND COALESCE(kis_order_no,'') NOT GLOB 'SHADOW_*' "
                    "AND COALESCE(kis_order_no,'') NOT GLOB 'SIM_*'",
                    (market, symbol),
                ))[0][0]
                if unresolved_cnt == 0:
                    for hold_reason in ("UNVERIFIED_OPEN_ORDER", "UNVERIFIED_ROUTE"):
                        cleared = await c.execute(
                            "DELETE FROM ledger_holds WHERE market=? AND symbol=? AND reason=?",
                            (market, symbol, hold_reason),
                        )
                        if cleared.rowcount:
                            await log(c, market, symbol, "RESOLVED", hold_reason)
            finally:
                await c.execute("RELEASE per_symbol")
        if only is None:
            stages = [stage] if isinstance(stage, str) else stage
            await c.executemany(
                "INSERT OR REPLACE INTO ledger_checks"
                "(market,trading_day,stage,checked_at,row_count,pages,complete,exchange_scope,raw_sha256) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                [(market, day, s, time.time(), len(records), int(pages), int(bool(complete)),
                  exchange_scope or "", raw_sha) for s in stages],
            )
    return changes


def pure_aggregate_broker_day(records, market: str, day: str) -> dict:
    """DB 접근 없이 원본 응답만 정규화·중복제거해 주문별 (qty, amount) 요약을 계산한다."""
    by_no = defaultdict(list)
    for row in records:
        row_day = str(row.get("ord_dt") or day).replace("-", "")[:8]
        if row_day != day:
            continue
        order = normalize(row, market)
        if order not in by_no[order.no]:
            by_no[order.no].append(order)
    summary = {}
    for no, versions in by_no.items():
        first = versions[0]
        if len(versions) > 1 and not all(o.execution for o in versions):
            raise Conflict("multiple rows without execution IDs")
        if len({o.execution for o in versions}) != len(versions):
            raise Conflict("conflicting execution rows")
        qty = sum(o.executed for o in versions)
        amt = sum((o.amount for o in versions), Decimal(0))
        if qty > first.ordered:
            raise Conflict("duplicate or cumulative execution rows")
        summary[no] = {
            "symbol": first.symbol,
            "side": first.side,
            "ordered": first.ordered,
            "executed": qty,
            "amount": str(amt),
            "exchange": first.exchange,
        }
    return summary


async def audit_eod_bidirectional(
    conn,
    market: str,
    day: str,
    *,
    verify_replay_rows=None,
    expected_cash: float | Decimal | None = None,
    actual_cash: float | Decimal | None = None,
    require_all_exchange_domestic: bool | None = None,
) -> dict:
    """장 마감 양방향 검사 (P0-3).

    증권사→내부 누락 0, 내부→증권사 미확인 0, 주문별 수량 차이 0주, 통화 최소 단위 기준
    미해명 금액 0, 미분류 귀속 0, 조정 이력/보류 0, 기초 명세 독립 검증, 잔고/현금 일치,
    연속 페이지 완료 및 동일 원본 2회 재생 일치 시에만 CONFIRMED를 부여한다.
    """
    from core.config import settings

    if require_all_exchange_domestic is None:
        require_all_exchange_domestic = (market == "domestic" and not settings.IS_MOCK)

    start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=zone(market))
    t0, t1 = start.timestamp(), (start + timedelta(days=1)).timestamp()
    quantum = currency_quantum(market)
    half_unit = quantum * Decimal("0.5")
    reasons: list[str] = []

    async with writer(conn) as c:
        b_rows = await rows(
            c,
            "SELECT b.*, m.exchange_code, "
            "COALESCE(m.attribution, CASE WHEN b.intent_id IS NOT NULL THEN 'AGENT' ELSE 'MANUAL_OWNER' END) AS attribution "
            "FROM broker_orders b LEFT JOIN broker_order_meta m USING(market,trading_day,order_no) "
            "WHERE b.market=? AND b.trading_day=?",
            (market, day),
        )
        i_rows = await rows(
            c,
            "SELECT o.*, ov.attribution AS override_attr FROM order_intents o "
            "LEFT JOIN intent_attribution_overrides ov USING(intent_id) "
            "WHERE o.market=? AND o.created_at>=? AND o.created_at<? "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SHADOW_*' "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SIM_*'",
            (market, t0, t1),
        )
        fill_rows = await rows(
            c,
            "SELECT f.intent_id, f.qty, f.price, a.amount "
            "FROM fills f LEFT JOIN ledger_amounts a USING(fill_id) "
            "JOIN order_intents o USING(intent_id) "
            "WHERE o.market=? AND o.created_at>=? AND o.created_at<? "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SHADOW_*' "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SIM_*'",
            (market, t0, t1),
        )
        fills_by_intent = defaultdict(list)
        for f in fill_rows:
            fills_by_intent[f["intent_id"]].append(f)

        broker_by_intent = defaultdict(list)
        broker_missing_cnt = 0
        unclassified_cnt = 0
        for b in b_rows:
            attr = b["attribution"] if "attribution" in b.keys() else ("AGENT" if b["intent_id"] else "MANUAL_OWNER")
            if attr == "UNCLASSIFIED":
                unclassified_cnt += 1
            if b["intent_id"]:
                broker_by_intent[b["intent_id"]].append(b)
            elif attr == "UNCLASSIFIED" and b["executed"] > 0:
                broker_missing_cnt += 1

        internal_missing_cnt = 0
        qty_diff_cnt = 0
        unexplained_amt = Decimal(0)

        for intent in i_rows:
            iid = intent["intent_id"]
            ov_attr = intent["override_attr"]
            if ov_attr == "UNCLASSIFIED":
                unclassified_cnt += 1
                continue
            if ov_attr == "MANUAL_OWNER":
                continue

            linked = broker_by_intent.get(iid, [])
            own_fills = fills_by_intent.get(iid, [])
            if not linked:
                if intent["status"] not in ("NOT_SUBMITTED", "REJECTED") or own_fills:
                    internal_missing_cnt += 1
                continue

            b_qty = sum(int(x["executed"]) for x in linked)
            b_amt = sum((number(x["amount"]) for x in linked), Decimal(0))
            f_qty = sum(int(round(float(x["qty"]))) for x in own_fills)
            f_amt = sum(
                (number(x["amount"]) if x["amount"] is not None else number(x["qty"]) * number(x["price"])
                 for x in own_fills),
                Decimal(0),
            )
            if b_qty > 0 and f_qty == 0:
                broker_missing_cnt += 1
            if b_qty != f_qty:
                qty_diff_cnt += 1
            diff = abs(b_amt - f_amt)
            if diff >= half_unit:
                unexplained_amt += diff

        # Adjustments & holds
        adj_rows = await rows(
            c,
            "SELECT COUNT(*) FROM broker_order_adjustments WHERE market=? AND trading_day=?",
            (market, day),
        )
        adjustments_cnt = int(adj_rows[0][0])

        hold_rows = await rows(
            c,
            "SELECT reason, symbol, detail FROM ledger_holds WHERE market=?",
            (market,),
        )
        day_holds = [
            h for h in hold_rows
            if h["reason"] in (f"ORDER:{day}", "UNVERIFIED_ROUTE", "UNVERIFIED_OPEN_ORDER")
            or h["reason"].startswith(f"EXTERNAL:{day}/")
        ]
        position_holds = [h for h in hold_rows if h["reason"] == "POSITION"]

        # Baseline statement check
        base_rows = await rows(
            c,
            "SELECT COUNT(*) FROM ledger_baseline_statements WHERE market=? AND statement_date<=?",
            (market, day),
        )
        baseline_verified = int(base_rows[0][0]) > 0

        # Balance & cash check
        cash_ok = True
        cash_diff = Decimal(0)
        if expected_cash is not None and actual_cash is not None:
            cash_diff = abs(Decimal(str(actual_cash)) - Decimal(str(expected_cash)))
            cash_ok = cash_diff < half_unit
        balance_ok = (len(position_holds) == 0) and cash_ok

        # Page completeness & exchange scope
        raw_page = await rows(
            c,
            "SELECT raw_json, complete, exchange_scope, page_count FROM broker_raw_pages "
            "WHERE market=? AND trading_day=? AND endpoint='daily_ccld' ORDER BY id DESC LIMIT 1",
            (market, day),
        )
        pages_complete = True
        exchange_scope_ok = True
        if raw_page:
            pages_complete = bool(raw_page[0]["complete"])
            scope = (raw_page[0]["exchange_scope"] or "").upper()
            if require_all_exchange_domestic and scope != "ALL":
                exchange_scope_ok = False
        elif b_rows or i_rows:
            pages_complete = False

        # Idempotent replay verification (run twice on same raw source)
        replay_idempotent = False
        replay_source = verify_replay_rows
        if replay_source is None and raw_page:
            replay_source = json.loads(raw_page[0]["raw_json"])
        if replay_source is not None:
            try:
                pass1 = pure_aggregate_broker_day(replay_source, market, day)
                pass2 = pure_aggregate_broker_day(replay_source, market, day)
                db_map = {
                    b["order_no"]: (int(b["executed"]), number(b["amount"]))
                    for b in b_rows
                }
                replay_map = {
                    no: (int(v["executed"]), number(v["amount"]))
                    for no, v in pass1.items()
                }
                replay_idempotent = (pass1 == pass2) and (replay_map == db_map)
            except Conflict:
                replay_idempotent = False
        elif not b_rows and not i_rows and raw_page:
            replay_idempotent = True

        if broker_missing_cnt:
            reasons.append(f"broker_missing_in_internal={broker_missing_cnt}")
        if internal_missing_cnt:
            reasons.append(f"internal_missing_in_broker={internal_missing_cnt}")
        if qty_diff_cnt:
            reasons.append(f"qty_diff_orders={qty_diff_cnt}")
        if unexplained_amt >= half_unit:
            reasons.append(f"unexplained_amount={unexplained_amt}")
        if unclassified_cnt:
            reasons.append(f"unclassified_orders={unclassified_cnt}")
        if adjustments_cnt:
            reasons.append(f"broker_adjustments={adjustments_cnt}")
        if day_holds:
            reasons.append(f"active_holds={len(day_holds)}")
        if not pages_complete:
            reasons.append("incomplete_broker_pages")
        if not exchange_scope_ok:
            reasons.append("domestic_exchange_scope_not_ALL")
        if not baseline_verified:
            reasons.append("baseline_statement_unverified")
        if not balance_ok:
            reasons.append(f"balance_or_cash_mismatch(pos_holds={len(position_holds)},cash_diff={cash_diff})")
        if not replay_idempotent:
            reasons.append("replay_not_idempotent_or_missing_raw")

        status = "CONFIRMED" if not reasons else "PROVISIONAL"
        detail = {
            "reasons": reasons,
            "adjustments_cnt": adjustments_cnt,
            "day_holds_cnt": len(day_holds),
            "position_holds_cnt": len(position_holds),
            "pages_complete": pages_complete,
            "exchange_scope_ok": exchange_scope_ok,
            "cash_diff": str(cash_diff),
        }
        await c.execute(
            "INSERT OR REPLACE INTO ledger_period_status("
            "market,trading_day,status,broker_missing_cnt,internal_missing_cnt,"
            "qty_diff_cnt,unexplained_amount,unclassified_cnt,replay_idempotent,"
            "baseline_verified,balance_ok,detail_json,evaluated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                market, day, status, broker_missing_cnt, internal_missing_cnt,
                qty_diff_cnt, str(unexplained_amt), unclassified_cnt,
                int(replay_idempotent), int(baseline_verified), int(balance_ok),
                json.dumps(detail, ensure_ascii=False), time.time(),
            ),
        )
    return {
        "market": market,
        "trading_day": day,
        "status": status,
        "broker_missing_cnt": broker_missing_cnt,
        "internal_missing_cnt": internal_missing_cnt,
        "qty_diff_cnt": qty_diff_cnt,
        "unexplained_amount": str(unexplained_amt),
        "unclassified_cnt": unclassified_cnt,
        "replay_idempotent": replay_idempotent,
        "baseline_verified": baseline_verified,
        "balance_ok": balance_ok,
        "reasons": reasons,
    }
