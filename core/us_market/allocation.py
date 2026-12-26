"""Shared allocation invariants for the Meritz account."""
from datetime import datetime, timedelta
from math import floor, isfinite
from zoneinfo import ZoneInfo

from core import db
from core.config import settings
from core.us_market.strategy import core_sgov_allowed, validate_core_sgov_symbols
from core.utils.us_calendar import is_us_trading_day, regular_close

NY = ZoneInfo("America/New_York")


def enabled():
    return (settings.US_MANAGED_ALLOCATION and settings.PROFILE_NAME == "meritz"
            and settings.BROKER == "meritz" and settings.us_allocation_enabled
            and not settings.DOMESTIC_ONLY)


def core_cap():
    cap = min(settings.US_CORE_POSITION_CAP, settings.MAX_POSITION_PCT)
    if not 0 < cap <= 1:
        raise ValueError("Invalid core position cap")
    return cap


def check_weights(weights, *, enforce_policy=True):
    if (not weights or any(not isfinite(w) or not 0 <= w <= 1 for w in weights.values())
            or abs(sum(weights.values()) - 1) > .0001):
        raise ValueError("미국 목표 비중 검증 실패")
    if enforce_policy and settings.US_CORE_SGOV_ENABLED:
        validate_core_sgov_symbols([s for s, w in weights.items() if w > 0])
        if (abs(sum(weights.values()) - 1) > 1e-8
                or weights["SGOV"] < settings.US_SGOV_FLOOR_PCT - 1e-9
                or sum(w for s, w in weights.items() if s != "SGOV") > settings.US_CORE_BUDGET_PCT + 1e-9
                or any(w > core_cap() + 1e-9 for s, w in weights.items() if s != "SGOV")):
            raise ValueError("Core 65%, SGOV 최소 35%, 종목별 상한 확인 필요")


def eligible_candidate(row):
    return core_sgov_allowed(row["symbol"], row.get("name") or "", row.get("universe_tag") or "")


def loss_zone(price, avg, stop):
    return 0 < price <= avg * (1-stop)


def risk_trim(qty, price, avg, equity, cap, stop):
    # Two exposure limits. A loss does not force the sale of a small position.
    loss = loss_zone(price, avg, stop)
    return trim_units(qty, price, equity, cap/2 if loss else cap), (
        "US_CORE_LOSS_REDUCTION" if loss else "US_CORE_CAP")


def trim_units(qty, price, equity, cap):
    if not all(isfinite(v) and v > 0 for v in (qty, price, equity, cap)):
        return 0
    return max(0, int(qty) - floor(equity * cap / price))


def rebalance_due(last, now, sessions):
    """Count completed local trading sessions, including shortened sessions."""
    if not last:
        return True
    start, end = (datetime.fromtimestamp(t, NY) for t in (last, now))
    day = end.date()
    while day >= start.date():
        close = datetime.combine(day, regular_close(day), NY)
        if is_us_trading_day(day) and start < close <= end:
            sessions -= 1
            if sessions <= 0:
                return True
        day -= timedelta(days=1)
    return False


async def automatic(conn):
    override = await db.get_state(conn, "ai_rebalance_auto_apply")
    apply = settings.AI_REBALANCE_AUTO_APPLY if override is None else override == "1"
    return apply and await db.get_state(conn, "ai_rebalance_scheduler_enabled") == "1"


_PENDING = ("FROM order_intents WHERE market='overseas' AND status IN "
            "('PENDING','UNKNOWN','PARTIALLY_FILLED','SUBMITTED')")


async def pending(conn):
    return bool(await conn.execute_fetchall("SELECT 1 " + _PENDING + " LIMIT 1"))


async def ledger_blocks(conn):
    reasons = []
    health = await db.get_state(conn, "ledger_health")
    if health != "ok":
        reasons.append(f"원장 상태 {health or '확인 중'}")
    for symbol, status in await conn.execute_fetchall(
            "SELECT DISTINCT symbol,status " + _PENDING + " ORDER BY symbol,status"):
        reasons.append(f"{symbol} 미해결 주문 {status}")
    for symbol, reason in await conn.execute_fetchall(
            "SELECT symbol,reason FROM ledger_holds WHERE market='overseas' ORDER BY symbol,reason"):
        reasons.append(f"{symbol} 원장 보류 {reason}")
    return reasons


def rotate(current, scores, ranked, protected, streaks, equity, slots, max_names,
           cap, max_order, update, prices):
    """Use only observed weak scores. Never sell on a missing observation."""
    from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf, DEFENSIVE_CORE_ETFS
    if not isfinite(equity) or equity <= 0:
        raise ValueError("미국 자산 평가액 확인 필요")
    check_weights(current)
    if settings.US_CORE_SGOV_ENABLED:
        ranked = [row for row in ranked if eligible_candidate(row)]
    core = {s:w for s,w in current.items() if w > 0 and s not in protected
            and s not in CASH_PARKING_ETFS and not is_income_covered_call_etf(s)
            and s not in DEFENSIVE_CORE_ETFS}
    weak = {s:streaks.get(s, 0)+1 for s in core if s in scores and scores[s] < 55}
    losers = sorted((s for s in weak if weak[s] >= 2), key=lambda s:(scores[s], s))
    room = max(0, max_names - sum(w > 0 for w in current.values()))
    picks, removed = [], []
    # Replace only with a qualified, affordable candidate and a meaningful score gap.
    for r in ranked:
        sym, price = r["symbol"], r["current_price"]
        if len(picks) >= slots or sym in current or sym in protected or sym in picks:
            continue
        if sym in CASH_PARKING_ETFS or is_income_covered_call_etf(sym):
            continue
        if r["total_score"] < 67.5 or not isfinite(price) or not 0 < price <= max_order:
            continue
        loser = losers[len(removed)] if len(removed) < len(losers) else None
        if loser and r["total_score"] >= scores[loser] + 10:
            if core[loser] > min(.08, cap) and "SGOV" not in current:
                continue
            if price*1.01 > min(.08, cap, core[loser])*equity:
                continue
            removed.append(loser)
            picks.append(sym)
    # Fund expansion only from non-protected positions, without diluting
    # replacements or reducing a retained target below a single affordable lot.
    remaining = {s:w for s,w in core.items() if s not in removed}
    # Never dilute an existing weight below the USD cost of one share.
    floors = {s:min(w, prices.get(s, equity)*1.01/equity) for s,w in remaining.items()}
    budget = sum(remaining.values()) - sum(floors.values())
    per_slot = min(.08,cap)
    additions = []
    for r in ranked:
        sym, price = r["symbol"], r["current_price"]
        if len(picks)+len(additions) >= slots or len(additions) >= room:
            break
        if sym in current or sym in protected or sym in picks or sym in additions:
            continue
        if sym in CASH_PARKING_ETFS or is_income_covered_call_etf(sym):
            continue
        if r["total_score"] < 67.5 or not isfinite(price) or not 0 < price <= max_order:
            continue
        if price*1.01 <= per_slot*equity and (len(additions)+1)*per_slot <= min(budget, sum(remaining.values())*.45):
            additions.append(sym)
    changes = {}
    if update:
        for old, new in zip(removed,picks):
            changes[old], changes[new] = 0., min(per_slot, core[old])
            if changes[new] < core[old]:
                changes["SGOV"] = changes.get("SGOV", current["SGOV"]) + core[old]-changes[new]
        if additions:
            scale = 1 - len(additions)*per_slot/budget
            changes.update({s:floors[s]+(w-floors[s])*scale for s,w in remaining.items()})
            changes.update(dict.fromkeys(additions,per_slot))
        check_weights(current | changes)
    return weak, picks+additions, changes


async def apply_targets(conn, weights, prior, regime):
    """Publish a complete strategy snapshot or none, never overwrite newer decisions."""
    import time
    from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf
    check_weights(weights, enforce_policy=False)
    weights = dict(weights)
    overflow = 0.
    for s,w in weights.items():
        if s not in CASH_PARKING_ETFS and not is_income_covered_call_etf(s) and w > core_cap():
            overflow += w-core_cap()
            weights[s] = core_cap()
    if overflow:
        if "SGOV" not in weights:
            raise ValueError("No cash sleeve for excess weights")
        weights["SGOV"] += overflow
    check_weights(weights)
    await conn.execute("BEGIN IMMEDIATE")
    try:
        active = await db.get_active_target_weights(conn)
        universe = {r["symbol"] for r in await db.list_portfolio_symbols(conn) if r["market"]=="overseas"}
        if ({s:w for s,w in active.items() if w>0} != prior or set(weights) != universe
                or not set(active).issubset(universe) or await pending(conn)):
            raise ValueError("목표·유니버스 변경 또는 미체결 주문")
        source = "system_core_sgov" if settings.US_CORE_SGOV_ENABLED else "system_3sleeve"
        for sym,w in weights.items():
            prop = await db.propose_target_weight(conn,sym,w,source,regime,commit=False)
            await db.decide_target_weight(conn,prop,True,commit=False)
            await db.upsert_us_watchlist_item(conn,sym,target_weight=w,commit=False)
        check_weights(await db.get_active_target_weights(conn))
        await sync_watchlist(conn)
        await db.set_state(conn,"us_3sleeve_last_regime",regime,commit=False)
        await db.set_state(conn,"us_3sleeve_last_rebal_at",str(time.time()),commit=False)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return weights


async def buy_room(conn, sym, price, avg, qty, equity, target):
    """Remaining executable lots under the active target, exposure and loss limits."""
    import time
    from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf
    from core.profit_protection import buy_block
    if not all(isfinite(v) for v in (price,avg,qty,equity,target)) or min(price,equity,target)<=0:
        return 0
    if settings.US_CORE_SGOV_ENABLED:
        if not core_sgov_allowed(sym):
            return 0
        active = await db.get_active_target_weights(conn)
        try:
            check_weights(active)
        except ValueError:
            return 0
        if active.get(sym) != target:
            return 0
    if await buy_block(conn,sym,True,time.time()):
        return 0
    if sym in CASH_PARKING_ETFS:
        return max(0,floor(equity*target/price)-int(qty))
    if not is_income_covered_call_etf(sym):
        if qty and (avg <= 0 or loss_zone(price,avg,settings.STOP_LOSS_PCT)):
            return 0
        target = min(target,core_cap())
        cutoff = time.time() - settings.STOP_LOSS_COOLDOWN_DAYS*86400
        if await conn.execute_fetchall(
            "SELECT 1 FROM fills JOIN order_intents USING(intent_id) WHERE symbol=? AND "
            "reason='US_CORE_LOSS_REDUCTION' AND filled_at>=? LIMIT 1",(sym,cutoff)):
            return 0
    else:
        until = await db.get_state(conn,f"us_income_cooldown_until:{sym}")
        if until and float(until)>time.time():
            return 0
    return max(0,floor(min(equity*target-price*qty,settings.MAX_ORDER_NOTIONAL_USD)/price))


async def sync_watchlist(conn):
    await conn.execute(
        "UPDATE us_watchlist SET target_weight=COALESCE((SELECT weight FROM active_target_weights a "
        "WHERE a.symbol=us_watchlist.symbol),0) WHERE target_weight IS NOT NULL")
