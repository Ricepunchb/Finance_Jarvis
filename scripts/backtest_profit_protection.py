"""Historical signal replay. Does not import a broker client or submit orders."""
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from core import exit_guard as guard, profit_protection as pp
from core.config import settings
from core.us_market.strategy import (CASH_PARKING_ETFS, classify_us_symbol_role,
    evaluate_us_income_guard, get_active_us_three_sleeve_config)

PROFILE = settings.PROFILE_NAME
US = PROFILE == "meritz"
ZONE = ZoneInfo("America/New_York" if US else "Asia/Seoul")
CFG = get_active_us_three_sleeve_config() if US else None
ROOT = Path("data/profit_lock_20261222")
END = datetime.fromisoformat("2026-12-22T15:03:00+09:00").timestamp()
QUERY = """
WITH trades AS (SELECT intent_id,sum(qty) n,sum(qty*price)/sum(qty) px
                FROM priced_fills GROUP BY intent_id)
SELECT d.symbol,d.ts,d.context_json,o.side,o.reason,t.n,t.px
FROM decision_log d LEFT JOIN order_intents o USING(intent_id)
LEFT JOIN trades t USING(intent_id)
WHERE d.ts < ? ORDER BY d.ts,d.id
"""


def prices(sym, day):
    path = ROOT / f"{sym}_{day:%Y%m%d}.csv"
    if not path.is_file():
        return []
    result = []
    for line in path.read_text().splitlines():
        h, p = line.split(",")
        minute = int(h[:2])*60 + int(h[2:4]) + (5 if US else 1)
        if minute%5 == 0 and 0 < float(p) and minute < (960 if US else 930):
            result.append((minute,float(p)))
    return sorted(result)


def events():
    con = sqlite3.connect(f"file:data/jarvis_{PROFILE}.db?mode=ro",uri=True)
    out, prior, cache = [], {}, {}
    possible = used = 0
    for sym,ts,raw,side,why,n,px in con.execute(QUERY,(END,)):
        c = json.loads(raw or "{}")
        x = c.get("exit_check") or {}
        p = c.get("price_usd" if US else "price")
        if not p or "qty_before" not in c:
            continue
        dt = datetime.fromtimestamp(ts,ZONE)
        day = dt.date()
        if dt.year != 2026 or not (pp.is_us_trading_day if US else pp.is_krx_trading_day)(day):
            continue
        if not (570 if US else 540) <= dt.hour*60+dt.minute < (960 if US else 930):
            continue
        curr = (ts,sym,day,p,c,side if n else None,why,n or 0,px,False)
        prev = prior.get(sym)
        if prev and day == prev[2] and x and prev[4].get("exit_check") and 1200 <= ts-prev[0] <= 2700:
            possible += 1
            if (sym,day) not in cache:
                cache[sym,day] = prices(sym,day)
            start = dt.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
            bars = [(start+m*60,v) for m,v in cache[sym,day] if prev[0]+240 <= start+m*60 <= ts-60]
            if bars:
                used += 1
                for stamp,v in bars:
                    out.append((stamp,sym,day,v,prev[4],None,None,0,None,True))
        prior[sym] = curr
        out.append(curr)
    con.close()
    print("interval coverage",used,possible)
    return sorted(out,key=lambda t:t[0])


@dataclass
class Position:
    qty: int = 0
    avg: float = 0
    peak: float = 0
    floor: float = 0
    last: float = 0
    factor: float = 1
    partial: bool = False
    expected: float = 0


def evaluate(pos, sym, c, price, flags):
    x = c.get("exit_check") or {}
    up, atr = x.get("is_uptrend"), x.get("atr_pct")
    target = c.get("target_weight",0)>0
    income = US and classify_us_symbol_role(sym)=="TACTICAL_HIGH_BETA"
    core = US and not income
    ratio = (CFG.core_trailing_sell_ratio_uptrend if core else .5) if up or target else 1.
    if income:
        decision = evaluate_us_income_guard(current_price=price/pos.factor,nav_sma20=x.get("nav_sma20"),
            entry_tr_price=pos.avg,peak_tr_price=pos.peak,current_tr_price=price,config=CFG)
    else:
        overrides = dict(min_current_gain_pct=.05,uptrend_sell_ratio=CFG.core_trailing_sell_ratio_uptrend,
                         **pp.core_params(CFG)) if core else {}
        decision = guard.evaluate_exit(pos.avg,pos.peak,price,atr,bool(up),PROFILE!="real",
            is_downtrend=x.get("is_downtrend",False),partial_tp_taken=pos.partial,
            has_target_weight=target,**overrides)
    decision,pos.floor = pp.protect(decision,pos.avg,pos.peak,price,atr,up,ratio,
        previous=pos.floor,ratchet="2" in flags,tighten="3" in flags,
        core=CFG if core else None,income=CFG if income else None)
    return decision


def simulate(records, flags, fee, delay=False):
    pending = {}
    positions, pause = {}, {}
    pnl = defaultdict(float)
    high = drawdown = exits = blocks = 0
    for ts,sym,day,p,c,side,reason,n,px,fast in records:
        if US and sym in CASH_PARKING_ETFS:
            continue
        if sym in pending:
            sold_at, units, stamp = pending.pop(sym)
            if ts - stamp <= 600:
                pnl[sym] += (p-sold_at)*units*(1-fee)
        x = c.get("exit_check") or {}
        qty = c["qty_before"]
        avg = x.get("avg_price") or x.get("eval_avg_price") or p
        tr = x.get("income_tr") or {}
        factor = tr.get("tr_factor") or 1.
        pos = positions.get(sym)
        # Re-anchor only on a recorded external quantity change or a fresh position.
        if not fast and (not pos or pos.expected != qty or not qty):
            pos = positions[sym] = Position(qty, avg, tr.get("peak_tr_price") or
                        x.get("peak_price") or avg, 0, p, factor, x.get("partial_tp_taken",False),qty)
        if not pos:
            continue
        # Mark every variant on the same grid, including distributions where observed.
        pnl[sym] += pos.qty*(p*factor/pos.factor-pos.last)
        pos.last,pos.factor = p,factor
        if not fast:
            pos.expected = qty + (n if side=="buy" else -n if side=="sell" else 0)
        decision = None
        if pos.qty and x and (not fast or "4" in flags):
            pos.peak = max(pos.peak,p*factor)
            decision = evaluate(pos,sym,c,p*factor,flags)
        if decision and decision.reason in pp.PROFITS:
            units = min(pos.qty,max(1,int(pos.qty*decision.sell_ratio)))
            if delay:
                pending[sym] = (p,units,ts)
            pnl[sym] -= units*p*fee
            pos.qty -= units
            pos.partial = pos.qty>0
            pos.peak,pos.floor = p*factor,0
            pause[sym] = pp.blocked_through(day,US)
            exits += 1
        elif fast:
            pass
        elif side=="buy":
            if "1" in flags and sym in pause and day <= pause[sym]:
                blocks += 1
            else:
                pnl[sym] += n*(p-px-fee*px)
                if not pos.qty:
                    pos.peak,pos.floor,pos.partial = px,0,False
                pos.avg = (pos.qty*pos.avg+n*px)/(pos.qty+n)
                pos.qty += n
        elif side=="sell" and reason not in pp.PROFITS:
            units = pos.qty if n>=qty else min(n,pos.qty)
            pnl[sym] += units*(px-p-fee*px)
            pos.qty -= units
        total = sum(pnl.values())
        high = max(high,total)
        drawdown = max(drawdown,high-total)
    return sum(pnl.values()),drawdown,exits,blocks,pnl


def main():
    assert PROFILE in ("isa","real","meritz")
    rows = events()
    print(PROFILE,len(rows),rows[0][2],rows[-1][2])
    for name, subset in (("early",[r for r in rows if r[2].month<12]),
                         ("late",[r for r in rows if r[2].month==12]),("all",rows)):
        for fee, delay in ((.002,False),(.005,False),(.002,True)):
            base = simulate(subset,"",fee,delay)
            label = "delay" if delay else fee
            print(name,label,"base pnl dd tp",*[round(v,2) for v in base[:3]])
            for mask in range(1,16):
                flags = "".join(str(i+1) for i in range(4) if mask & (1<<i))
                net,dd,tp,blocks,by_sym = simulate(subset,flags,fee,delay)
                diff = {s:round(v-base[4][s],3) for s,v in by_sym.items() if abs(v-base[4][s])>.001}
                print(name,label,flags,round(net-base[0],3),round(dd-base[1],3),tp,blocks,diff)


if __name__ == "__main__":
    main()
