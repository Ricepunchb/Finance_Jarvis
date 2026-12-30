"""Opt-in monthly domestic ETF allocation for the ISA profile only."""
import json
import logging
import time
from datetime import datetime, timedelta

from core import db, kis_domestic, profit_protection
from core.config import settings
from core.isa_growth import LEGACY, etf_mix, monthly_targets
from core.kis_common import KisApiError
from core.ledger import service as ledger
from core.order_safety import guarded_send
from core.utils.krx_calendar import KST, add_krx_trading_days, is_krx_market_open_now, last_krx_trading_day


logger = logging.getLogger(__name__)
MODE = "isa_monthly_etf_v1"
TARGET = etf_mix(35)
CASH = .15
COST = .00065


async def enabled(conn):
    return settings.PROFILE_NAME == "isa" and await db.get_state(conn, MODE) == "1"


def first_session(day):
    return add_krx_trading_days(day.replace(day=1), 0)


async def ready(conn):
    if (settings.PROFILE_NAME != "isa" or settings.BROKER != "kis" or not settings.DOMESTIC_ONLY
            or not settings.ORDER_LEDGER_ENABLED or settings.MAX_POSITION_PCT < max(TARGET.values())
            or await db.get_active_cash_reserve_plan(conn) or await db.get_unresolved_intents(conn)):
        return False
    status = await ledger.report(conn)
    return (status["health"] == "ok" and not any(status[k] for k in
            ("manual_open", "holds", "balance_gaps", "mismatches", "reentry_review")))


async def activate(conn):
    """Single transaction on a stopped ISA. No broker orders or position changes."""
    await conn.execute("BEGIN IMMEDIATE")
    try:
        if (await db.get_state(conn, "engine_running") != "0" or await enabled(conn)
                or await db.get_state(conn, "kill_switch_active") == "1"
                or await db.get_state(conn, "manual_resume_required") == "1"
                or await db.get_active_target_weights(conn) != LEGACY
                or await db.get_pending_weight_proposals(conn) or not await ready(conn)):
            raise RuntimeError("ISA state changed or ledger not ready")
        for symbol, weight in {**dict.fromkeys(LEGACY, 0.), **TARGET}.items():
            if weight:
                await db.add_portfolio_symbol(conn, symbol, commit=False)
            proposal = await db.propose_target_weight(
                conn, symbol, weight, MODE, "ISA 월간 ETF 35/50/15, 기존 보유분 추가 매수 중단",
                commit=False)
            await db.decide_target_weight(conn, proposal, True, commit=False)
        for key in ("ai_rebalance_scheduler_enabled", "ai_rebalance_auto_apply"):
            await db.set_state(conn, key, "0", commit=False)
        await db.set_state(conn, MODE, "1", commit=False)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


def free_cash(summary, holdings):
    # Exclude unsettled receivables, credit and money already used for purchases.
    nav = int(summary["nass_amt"])
    value = sum(int(h["evlu_amt"]) for h in holdings.values() if int(h["hldg_qty"]) > 0)
    if nav <= 0 or value != int(summary["scts_evlu_amt"]):
        raise ValueError("ISA holdings do not match broker totals")
    return max(0, min(nav - value, int(summary["dnca_tot_amt"]), int(summary["prvs_rcdl_excc_amt"])))


async def monthly_plan(conn, client, day, cash, holdings):
    month = day.strftime("%Y-%m")
    prior = await db.get_state(conn, "isa_etf_plan")
    if prior and (plan := json.loads(prior))["month"] == month:
        if plan["weights"] != TARGET or set(plan["targets"]) != set(TARGET):
            raise ValueError("Monthly allocation changed")
        return plan
    previous = last_krx_trading_day(day.replace(day=1) - timedelta(days=1)).strftime("%Y%m%d")
    quantities = {s: int(h["hldg_qty"]) for s, h in holdings.items() if int(h["hldg_qty"]) > 0}
    closes = {}
    for s in sorted(set(TARGET) | quantities.keys()):
        rows = await kis_domestic.get_daily_chart(client, s, previous, previous)
        closes[s] = next(int(r["stck_clpr"]) for r in rows if r.get("stck_bsop_date") == previous)
        if closes[s] <= 0:
            raise ValueError("Invalid month-end close")
    locked = sum(q * closes[s] for s, q in quantities.items() if s not in TARGET)
    available = max(0., cash - locked * CASH / (1 - CASH))
    targets = monthly_targets(TARGET, closes, quantities, available, COST, cap=.30)
    plan = dict(month=month, initial=quantities, targets=targets, prices=closes, weights=TARGET,
                reserve=CASH * (cash + sum(q * closes[s] for s, q in quantities.items())))
    await db.set_state(conn, "isa_etf_plan", json.dumps(plan))
    return plan


async def run_month(engine, cycle, balance, holdings, ws_ok):
    """Freeze one plan per month. Recheck cash and settle one ticker per cycle."""
    conn, client, risk = engine.conn, engine.client, engine.risk
    now = datetime.now(KST)
    day = now.date()
    if (day != first_session(day) or not is_krx_market_open_now(now)
            or (day.month == 1 and now.hour < 10) or now.hour >= 15
            or not ws_ok or engine._stop_event.is_set()
            or not await enabled(conn) or not await ready(conn)):
        return
    active = await db.get_active_target_weights(conn)
    if {s: w for s, w in active.items() if w} != TARGET:
        logger.error("ISA ETF 목표 불일치, 월간 주문 보류")
        return
    summary = balance["summary"]
    nav = int(summary["nass_amt"])
    cash = free_cash(summary, holdings)
    if cash <= CASH * nav and not any(int(holdings.get(s, {}).get("hldg_qty", 0)) for s in TARGET):
        return
    if (await risk.is_kill_switch_active() or await risk.is_daily_loss_limit_hit(nav)
            or await kis_domestic.get_cancelable_orders(client, strict=True)):
        return
    plan = await monthly_plan(conn, client, day, cash, holdings)
    delta = {s: n - plan["initial"].get(s, 0) for s, n in plan["targets"].items()}
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    attempted = {r[0] for r in await conn.execute_fetchall(
        "SELECT symbol FROM order_intents WHERE created_at>=? AND reason=?", (start, MODE))}
    for s in sorted(TARGET, key=lambda k: delta[k] * plan["prices"][k]):
        h = holdings.get(s, {})
        held = int(h.get("hldg_qty", 0))
        if not delta[s] or s in attempted or held != plan["initial"].get(s, 0):
            continue
        if await risk.is_cooldown_active(s) or await kis_domestic.get_vi_status(client, s):
            continue
        quote = await kis_domestic.get_price(client, s)
        if int(quote.get("acml_vol") or 0) <= 0 or quote.get("temp_stop_yn") == "Y":
            continue
        book = await kis_domestic.get_asking_price(client, s)
        stamp = time.time()
        stamp_local = datetime.fromtimestamp(stamp, KST)
        book_time = datetime.strptime(book.get("aspr_acpt_hour") or "", "%H%M%S").time()
        age = (stamp_local - datetime.combine(stamp_local.date(), book_time, KST)).total_seconds()
        if not -2 <= age <= 15:
            continue
        bid, ask = int(book.get("bidp1") or 0), int(book.get("askp1") or 0)
        if bid <= 0 or not bid <= ask <= 1.005 * bid:
            continue
        buy = delta[s] > 0
        side, price = ("buy", ask) if buy else ("sell", bid)
        qty = int(risk.clamp_qty_to_notional(abs(delta[s]), price, s, "domestic"))
        if buy:
            if (await db.check_buy_blocked_by_override_policy(conn, s, market="domestic")
                    or await profit_protection.buy_block(conn, s, False, time.time())):
                continue
            available = max(0, cash - max(plan["reserve"], CASH * nav))
            check = await kis_domestic.get_buyable_cash(client, s, price, order_dvsn="00")
            qty = min(qty, int(check.get("nrcvb_buy_qty") or 0),
                      int(available / (price * (1 + COST))),
                      int(risk.clamp_buy_qty_to_position_cap(qty, price, held * price, nav)),
                      int(.30 * nav / price) - held)
        else:
            policy = await db.get_symbol_override_policy(conn, s)
            if policy and policy.get("disposal_owner") == "MANUAL":
                continue
            check = await kis_domestic.get_sellable_qty(client, s)
            qty = min(qty, held, int(check.get("ord_psbl_qty") or 0))
        if qty <= 0 or time.time() - stamp > 5:
            continue
        if (engine._stop_event.is_set() or not await enabled(conn) or not await ready(conn)
                or await risk.is_kill_switch_active()):
            return
        iid = await db.create_order_intent(
            conn, cycle, s, side, qty, "limit", price, MODE, expected_target=TARGET[s],
            sell_basis=float(h.get("pchs_avg_pric") or 0), partial_exit=not buy and qty < held,
            decision_quote_ts=stamp, execution_style="monthly_limit")
        try:
            result = await guarded_send(conn, iid, kis_domestic.order_cash, client, s, side, qty, price)
        except KisApiError:
            await db.update_order_intent(conn, iid, status="REJECTED")
            await risk.record_order_rejection()
            raise
        no = result.get("ODNO") or result.get("odno")
        await db.update_order_intent(conn, iid, status="SUBMITTED", kis_order_no=no)
        engine._orders_submitted_in_cycle += 1
        await db.record_execution_telemetry(conn, iid, ack_price=price, ack_ts=time.time(), exchange_code="KRX")
        current = held * price / nav
        await db.log_decision(conn, cycle, s, current, TARGET[s], current - TARGET[s],
                              "N/A", "N/A", side.upper(), qty, MODE, iid, context=plan)
        return
