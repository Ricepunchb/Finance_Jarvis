"""Opt-in profit protection shared by live decisions and historical replay."""
import json
import math
from decimal import Decimal, ROUND_FLOOR
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core import db, exit_guard, kis_domestic, meritz_overseas
from core.config import settings
from core.utils.krx_calendar import is_krx_trading_day
from core.utils.us_calendar import is_us_market_open_now, is_us_trading_day

TP = "TRAILING_TAKE_PROFIT"
INCOME_TP = "INCOME_TRAILING_TP"
PROFITS = {TP, INCOME_TP}
KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")


async def us_segment_start(conn, symbol, position):
    """A partial fill resets the peak even when the sale was a portfolio trim."""
    entry = position.get("entry_opened_at")
    if not entry or not position.get("partial_tp_taken"):
        return entry
    row = await (await conn.execute(
        """SELECT MAX(f.filled_at) FROM fills f JOIN order_intents o USING(intent_id)
           JOIN sell_context s USING(intent_id)
           WHERE o.symbol=? AND o.market='overseas' AND o.side='sell'
           AND s.partial_exit=1 AND f.qty>0 AND f.filled_at>=?""", (symbol, entry),
    )).fetchone()
    return row[0]


def us_bar_high(bars, start, now, minutes=1):
    """Meritz labels candles by the end of the interval in Korean time."""
    high = 0.
    for bar in bars:
        try:
            stamp = bar["kymd"] + bar["khms"]
            if len(stamp) != 14:
                continue
            end = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=KST)
            begin = (end - timedelta(minutes=minutes)).astimezone(NY)
            price = float(bar["high"])
        except (KeyError, ValueError, TypeError):
            continue
        if (begin >= start and begin.date() == now.date() and end <= now
                and is_us_market_open_now(begin) and math.isfinite(price)):
            high = max(high, price)
    return high


async def us_session_high(client, exchange, symbol, start_ts, now, df, price):
    """Accept only matching NY daily bars, or completed post-fill minutes."""
    now = now.astimezone(NY)
    if not start_ts or not is_us_market_open_now(now):
        return price
    start = datetime.fromtimestamp(start_ts, NY)
    if (start < now.replace(hour=9, minute=30, second=0, microsecond=0)
            and df is not None and not df.empty and "high" in df and "date" in df):
        latest = df.iloc[-1]
        if latest["date"].date() == now.date():
            high = float(latest["high"])
            if math.isfinite(high) and high >= price:
                return high
    bars = await meritz_overseas.get_minute_chart(client, exchange, symbol, n_min="1")
    return max(price, us_bar_high(bars, start, now))


def us_profit_limit(price, limit, avg, tr_factor, fee):
    """Preserve positive estimated USD total return even at the limit price."""
    if (not all(math.isfinite(x) and x > 0 for x in (price, limit, avg, tr_factor))
            or tr_factor < 1 or not 0 <= fee < 1):
        return None
    avg_d, fee_d, factor = (Decimal(str(x)) for x in (avg, fee, tr_factor))
    # Dividend credit is not subject to the stock trading fee.
    breakeven = avg_d * (1 + fee_d) / (factor - fee_d)
    tick = Decimal("0.01") if breakeven >= 1 else Decimal("0.0001")
    floor = breakeven.quantize(tick, rounding=ROUND_FLOOR) + tick
    candidate = max(float(floor), round(limit, 2 if limit >= 1 else 4))
    return candidate if candidate <= price else None


async def domestic_high(conn, client, symbol, position, quote, now):
    """Only include highs after entry and after the most recent partial exit."""
    price = float(quote["stck_prpr"])
    high = float(quote.get("stck_hgpr") or 0)
    entry = position.get("entry_opened_at")
    if not entry or high <= max(price, position.get("peak_price_since_entry") or 0):
        return price
    start = entry
    if position.get("partial_tp_taken"):
        fill = await last_profit_fill(conn, symbol, False)
        if not fill or fill < entry:
            return price
        start = fill
    since = datetime.fromtimestamp(start, KST)
    if since < now.replace(hour=9, minute=0, second=0, microsecond=0):
        return high

    # KIS timestamps mark the start of each minute. The fill minute can
    # contain pre-fill trades, so use only later bars and the live quote.
    bars = await kis_domestic.get_minute_chart_today(client, symbol, now.strftime("%H%M%S"), "N")
    day = now.strftime("%Y%m%d")
    cutoff = since.strftime("%H%M%S")
    return max([price] + [
        float(b["stck_hgpr"]) for b in bars
        if b.get("stck_bsop_date") == day and b.get("stck_cntg_hour", "") > cutoff
        and b.get("stck_hgpr") and float(b["stck_hgpr"]) <= high
    ])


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


def domestic_add_limit(held, requested, avg, peak, quote, fill_price, atr, up):
    """Stop before the first partial fill that would trigger profit taking at the same quote."""
    if not settings.PROFIT_TREND_LOCK or held <= 0 or avg <= 0 or requested <= 0:
        return requested
    peak = max(peak or 0, quote, fill_price)
    for n in range(1, int(requested) + 1):
        basis = (held * avg + n * fill_price) / (held + n)
        if basis >= quote:
            continue
        decision = exit_guard.evaluate_exit(basis, peak, quote, atr, bool(up), has_target_weight=True)
        decision, _ = protect(decision, basis, peak, quote, atr, up, .5, tighten=True)
        if decision and decision.reason == TP:
            return n - 1
    return requested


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
