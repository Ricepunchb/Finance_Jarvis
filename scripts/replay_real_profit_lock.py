"""Read-only, first additional profit lock per holding episode. Run from repo root."""
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from core.config import settings
from core.exit_guard import evaluate_exit

KST = timezone(timedelta(hours=9))
END = "2026-12-22 15:03"
SQL = """
WITH trades AS (
 SELECT intent_id,sum(qty) units,sum(qty*price)/sum(qty) px
 FROM priced_fills GROUP BY intent_id
)
SELECT d.symbol,d.ts,d.context_json,o.reason,o.side,t.units,t.px
FROM decision_log d LEFT JOIN order_intents o USING(intent_id)
LEFT JOIN trades t USING(intent_id)
WHERE d.ts < ? ORDER BY d.ts,d.id
"""


def load(db):
    episodes, active, sales = [], {}, []
    end = datetime.fromisoformat(END).replace(tzinfo=KST).timestamp()
    for sym, ts, raw, reason, side, units, px in db.execute(SQL, (end,)):
        c = json.loads(raw or "{}")
        dt = datetime.fromtimestamp(ts, KST).strftime("%Y-%m-%d %H:%M")
        x = c.get("exit_check") or {}
        n = c.get("qty_before")
        if n == 0:
            active.pop(sym, None)
        if not n or not x.get("avg_price") or not c.get("price"):
            continue
        if sym not in active:
            active[sym] = []
            episodes.append(active[sym])
        avg = x["avg_price"]
        r = dict(s=sym, dt=dt, p=c["price"], n=n, a=avg,
                 peak=(x.get("peak_price") or avg)/avg-1,
                 x=x, up=x.get("is_uptrend"), side=side if units else None,
                 units=units or 0, px=px, reason=reason)
        active[sym].append(r)
        if r["side"] == "sell":
            sales.append(r)
            if units >= n:
                active.pop(sym)
    return episodes, sales


def replay(episodes, arm, keep, delay=0, trend=False, baseline=False):
    # Match units to subsequent fills in chronological order. Leave buys fixed.
    for ep in episodes:
        for i, r in enumerate(ep):
            x = r["x"]
            v = evaluate_exit(r["a"], x.get("peak_price"), r["p"], x.get("atr_pct"),
                              bool(r["up"]), is_downtrend=x.get("is_downtrend", False),
                              partial_tp_taken=x.get("partial_tp_taken", False))
            current = v and v.reason == "TRAILING_TAKE_PROFIT"
            extra = (not baseline and not v and not r["side"] and r["dt"] >= "2026-10-29"
                     and r["peak"] >= arm and (not trend or r["up"] is False)
                     and 0 < r["p"]/r["a"]-1 <= keep*r["peak"])
            if not (current or extra):
                continue
            if delay and r["side"] == "sell":
                # The actual sale already took place, so keep its proceeds.
                qty = min(r["units"], max(1, int(r["n"]//2)))
                yield r, qty, r["px"]*qty, r["px"]*qty
                break
            if i+delay >= len(ep):
                break
            start = ep[i+delay]
            qty = max(1, int(r["n"]//2))
            left, cash = qty, 0
            for t in ep[i+delay:]:
                if t["side"] == "sell":
                    u = min(left, t["units"])
                    cash += u*t["px"]
                    left -= u
                    if left == 0:
                        break
            if not left:
                yield r, qty, start["p"]*qty, cash
            else:
                yield r, qty, None, None
            break


def study_rebuys(db, episodes):
    days = sorted({t["dt"][:10] for ep in episodes for t in ep})
    for window in (0, 1):
        for horizon in (1, 3, 5):
            stats = defaultdict(list)
            for ep in episodes:
                last = None
                for t in ep:
                    if t["side"] == "sell" and t["px"] > t["a"]:
                        last = t
                    if not last or t["side"] != "buy":
                        continue
                    day = days.index(t["dt"][:10])
                    if day - days.index(last["dt"][:10]) > window:
                        continue
                    if day+horizon >= len(days):
                        continue
                    row = db.execute("SELECT close FROM daily_bars WHERE market='domestic' "
                                     "AND symbol=? AND date=?", (t["s"],days[day+horizon])).fetchone()
                    if row and row[0] > 0:
                        stats[t["s"]].append((row[0]-t["px"])*t["units"])
            print("rebuy window, horizon, count, gross by symbol",window,horizon,
                  sum(map(len,stats.values())), {k:round(sum(v)) for k,v in stats.items()},
                  round(sum(sum(v) for v in stats.values())))


def main():
    if settings.PROFILE_NAME != "real":
        raise SystemExit("Run with JARVIS_PROFILE=real")
    db = sqlite3.connect("file:data/jarvis_real.db?mode=ro", uri=True)
    db.execute("BEGIN")
    episodes, sales = load(db)
    print("episodes, sales, snapshots", len(episodes), len(sales), sum(map(len, episodes)))
    groups = defaultdict(list)
    for r in sales:
        groups[r["reason"]].append(r)
    for key, rows in groups.items():
        print(key, len(rows), sum(t["px"]>t["a"] for t in rows),
              round(sum((t["px"]-t["a"])*t["units"] for t in rows)))
    for r in sales:
        if r["peak"] >= .04:
            print(r["s"],r["dt"],r["reason"],round(100*r["peak"],2),
                  round(100*(r["px"]/r["a"]-1),2))
    study_rebuys(db, episodes)
    for ep in episodes:
        for i, r in enumerate(ep):
            if r["reason"] != "TRAILING_TAKE_PROFIT" or r["side"] != "sell":
                continue
            closes = db.execute("SELECT date,close FROM daily_bars WHERE symbol=? AND market='domestic' "
                                "AND date>? AND date<=? ORDER BY date LIMIT 5",
                                (r["s"],r["dt"][:10],END[:10])).fetchall()
            print("after", r["s"], closes)
            for t in ep[i+1:]:
                if t["side"] == "buy":
                    print("rebuy",t["s"],t["reason"],t["dt"],t["units"],t["px"],ep[-1]["px"],
                          (ep[-1]["px"]-t["px"])*t["units"] if ep[-1]["side"]=="sell" else None)
                    break
    refs = []
    for delay in (0,1):
        ref = list(replay(episodes,0,0,delay,baseline=True))
        refs.append([(r,a,b) for r,q,a,b in ref if a])
        print("current",delay,[(r["s"],r["dt"],q,r["p"],round(a*.998-b) if a else None) for r,q,a,b in ref])
    print("non_uptrend arm keep signals matched wins_vs_fills delta_vs_current delayed cost50bp before_dec symbols")
    for trend in (False,True):
        for arm in (.03,.04,.05,.06,.08):
            for keep in (.35,.5,.65):
                out = list(replay(episodes,arm,keep,trend=trend))
                done = [(r,a,b) for r,q,a,b in out if a]
                def delta(rows, cost=.002):
                    return round(sum(a*(1-cost)-b for r,a,b in rows))
                later = [(r,a,b) for r,q,a,b in replay(episodes,arm,keep,1,trend) if a]
                print(trend,arm,keep,len(out),len(done),sum(a*.998>b for _,a,b in done),
                      delta(done)-delta(refs[0]),delta(later)-delta(refs[1]),delta(done,.005)-delta(refs[0],.005),
                      delta([v for v in done if v[0]["dt"]<"2026-12"])-delta([v for v in refs[0] if v[0]["dt"]<"2026-12"]),
                      " ".join(r["s"] for r,a,b in done))
    for r,q,a,b in replay(episodes,.03,.35,trend=True):
        print(r["s"],r["dt"],r["side"],r["up"],q,r["p"],round(100*r["peak"],2),
              round(100*(r["p"]/r["a"]-1),2),round(a*.998-b) if a else "open")
    db.close()


if __name__ == "__main__":
    main()
