"""Opt-in profit protection shared by live decisions and historical replay."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core import db, exit_guard
from core.config import settings
from core.utils.krx_calendar import is_krx_trading_day
from core.utils.us_calendar import is_us_trading_day

TP = "TRAILING_TAKE_PROFIT"
INCOME_TP = "INCOME_TRAILING_TP"
PROFITS = {TP, INCOME_TP}


def local_day(ts, us):
    return datetime.fromtimestamp(ts, ZoneInfo("America/New_York" if us else "Asia/Seoul")).date()


def blocked_through(day, us):
    trading = is_us_trading_day if us else is_krx_trading_day
    day += timedelta(days=1)
    while not trading(day):
        day += timedelta(days=1)
    return day


async def last_profit_fill(conn, symbol, us):
    row = await (await conn.execute(
        """SELECT MAX(f.filled_at) FROM fills f JOIN order_intents o USING(intent_id)
           WHERE o.symbol=? AND o.market=? AND o.side='sell' AND f.qty>0
           AND o.reason IN (?,?)""",
        (symbol, "overseas" if us else "domestic", TP, INCOME_TP),
    )).fetchone()
    return row[0]


async def buy_block(conn, symbol, us, now):
    if settings.PROFIT_REBUY_PAUSE:
        stamp = await last_profit_fill(conn, symbol, us)
        if stamp:
            end = blocked_through(local_day(stamp, us), us)
            if local_day(now, us) <= end:
                return f"추적 익절 체결 후 {end}까지 자동 재매수 보류"
    return None


def core_params(cfg):
    return dict(atr_mult=cfg.core_trailing_atr_mult,
                arm_atr_mult=cfg.core_trailing_arm_atr_mult,
                min_pct=cfg.core_trailing_min_pct, max_pct=cfg.core_trailing_max_pct,
                min_arm_pct=cfg.core_trailing_min_arm_pct,
                uptrend_mult=cfg.core_trailing_uptrend_mult)


def protect(decision, avg, peak, price, atr, up, ratio, *, previous=0.,
            ratchet=False, tighten=False, core=None, income=None):
    """Income uses total-return units. Existing stops and NAV exits always win."""
    if not (ratchet or tighten) or avg <= 0 or price <= 0:
        return decision, previous
    peak = max(peak or avg, price, avg)
    gain = (peak-avg)/avg
    if income:
        width = income.income_trail_drop_tr_pct
        arm = income.income_trail_arm_tr_pct
    else:
        width, arm = exit_guard.trailing_params(atr, bool(up), **(core_params(core) if core else {}))
    floor = previous if ratchet else 0.
    if gain >= arm:
        normal = (peak*(1-width) if core or income else
                  exit_guard.trailing_stop_price(avg, peak, width, is_uptrend=bool(up)))
        floor = max(floor, normal)
    if tighten and up is False and gain >= (arm if core or income else .03):
        floor = max(floor, avg + .35*(peak-avg))
    if decision is None and price <= floor and price > avg*(1.05 if core else 1.):
        decision = exit_guard.ExitDecision(INCOME_TP if income else TP, 1. if income else ratio)
    return decision, floor


async def apply(conn, symbol, position, decision, avg, peak, price, atr, up, ratio,
                *, us=False, core=None, income=None):
    """A filled partial exit starts a fresh trailing segment, just like the position peak."""
    if not (settings.PROFIT_RATCHET or settings.PROFIT_TREND_LOCK) or decision is not None:
        return decision
    entry = (position or {}).get("entry_opened_at")
    key = f"profit_floor_v1:{symbol}"
    previous = 0.
    if settings.PROFIT_RATCHET and entry:
        epoch = [entry, await last_profit_fill(conn, symbol, us), bool(core), bool(income)]
        state = json.loads(await db.get_state(conn, key) or "{}")
        if state.get("epoch") == epoch:
            previous = state["floor"]
    decision, floor = protect(decision, avg, peak, price, atr, up, ratio,
                              previous=previous, ratchet=settings.PROFIT_RATCHET,
                              tighten=settings.PROFIT_TREND_LOCK, core=core, income=income)
    if settings.PROFIT_RATCHET and entry and floor > previous:
        await db.set_state(conn, key, json.dumps(dict(epoch=epoch, floor=floor)))
    return decision
