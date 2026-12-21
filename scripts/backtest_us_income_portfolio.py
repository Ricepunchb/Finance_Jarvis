"""Offline research. Run python -m scripts.backtest_us_income_portfolio.
Inputs and output are isolated from trading, in docs/us_income_portfolio.
"""
from pathlib import Path
from collections import defaultdict
from math import floor

import numpy as np
import pandas as pd

from core.us_market.strategy import compute_dual_sortino_matrices

D = Path("docs/us_income_portfolio")
FIRST, LAST = "2023-12-18", "2026-12-17"
FEE, SLIP = .00015, .0005
BASE = 100000
WEIGHTS = {"stock": 0., "mix": .30, "etf": 1.}


class Market:
    def __init__(self):
        raw = pd.read_csv(D / "market.csv", keep_default_na=False)
        u = pd.read_csv(D / "universe.csv", keep_default_na=False)
        self.etfs = {r.stock: tuple(e for e in (r.YM, r.RH) if e) for r in u.itertuples()}
        self.family = {e: f for f in ("YM", "RH") for e in u[f] if e}
        self.source = {e: s for s, es in self.etfs.items() for e in es}
        self.dates = raw.loc[(raw.symbol == "NVDA") & (raw.date >= FIRST), "date"].tolist()
        self.bars = defaultdict(dict)
        price = {}
        for symbol, g in raw.groupby("symbol"):
            g = g.sort_values("date").set_index("date")
            assert g.index.is_unique and g.index.is_monotonic_increasing
            assert (g.open > 0).all() and (g.close > 0).all()
            assert all(p > t for t, p in g.pay.items() if p)
            for r in g.itertuples():
                # Current units, including the actual ex-date number of shares.
                self.bars[r.Index][symbol] = (r.open*r.factor, r.close*r.factor,
                                               r.amount*r.factor, r.pay, r.factor)
            if symbol in self.etfs:
                g["adj_close"] = ((g.close + g.amount)/g.close.shift()).fillna(1).cumprod()
                # SPCX is an equity here, despite the legacy classification in the live engine.
                price["EQ_"+symbol] = g
        assert set(self.source) | set(self.etfs) == set(raw.symbol)
        a = compute_dual_sortino_matrices(list(price), price).score_a
        a.index = a.index.strftime("%Y-%m-%d")
        a.columns = a.columns.str[3:]
        for s in a.columns:
            a.loc[a.index < price["EQ_"+s].index[30], s] = np.nan
        a = a.shift(1).loc[FIRST:LAST]
        self.rank = {t: row[row>0].sort_values(ascending=False).index.tolist()
                     for t, row in a.iterrows()}
        a.to_csv(D/"scores.csv", index_label="execution_date")
        self.first = raw.groupby("symbol").date.min().to_dict()

    def plan(self, day, pool, top, family="both"):
        chosen = []
        for s in self.rank[day]:
            options = [e for e in self.etfs[s] if e in self.bars[day]
                       and (family == "both" or self.family[e] == family)]
            if pool == "matched" and not options:
                continue
            chosen.append((s, options))
            if len(chosen) == top:
                break
        return chosen


def simulate(m, pool, frac, *, start=FIRST, end=LAST, top=5, interval=10,
             phase=0, tax=.15, family="both", slip=SLIP, detail=False, withdraw=False):
    days = [d for d in m.dates if start <= d <= end]
    cash, trade, paid, external, costs = BASE, 0., 0., 0., 0.
    holdings, basis, pending, prev = {}, {}, defaultdict(float), {}
    nav, weights, ledger, checks = [], [], [], []
    orders = 0
    for i, day in enumerate(days):
        quotes = m.bars[day]

        def log(s, action, qty, price, amount, due=""):
            if detail:
                ledger.append((day, m.source.get(s,s), s, action, qty, price, amount, due))

        def execute(s, change, close=False):
            nonlocal cash, costs, trade, orders
            if change == 0:
                return
            px = quotes[s][int(close)]
            delta = -change * px * ((1+slip)*(1+FEE) if change>0 else (1-slip)*(1-FEE))
            costs += abs(-change*px-delta)
            if change < 0:
                used = basis[s] * (-change / holdings[s])
                trade += delta - used
                basis[s] -= used
            else:
                basis[s] = basis.get(s,0.) - delta
            cash += delta
            holdings[s] = holdings.get(s,0) + change
            if holdings[s] == 0:
                del holdings[s], basis[s]
            orders += 1
            log(s, "BUY" if change>0 else ("CLOSE" if close else "SELL"), abs(change), px, delta)

        for s in list(holdings):
            op, cl, div, pay, factor = quotes[s]
            q = round(holdings[s] * prev[s][4] / factor, 8)
            holdings[s] = q
            if div:
                amount = q * div * (1-tax)
                pending[(pay,s)] += amount
                log(s, "EX", q, div, amount, pay)
            if q - floor(q) > 1e-7:
                execute(s, -(q-floor(q)))  # cash in lieu at split-day open
        if i % interval == phase:
            selected = m.plan(day, pool, top, family)
            target = {}
            # Equal weights at open with a 20% per-name cap for Top 5.
            unit = 1 / (top if top < 31 else max(5, len(selected)))
            for s, options in selected:
                share = frac if options or pool == "strict" else 0.
                if share < 1:
                    target[s] = unit * (1-share)
                if options and share:
                    for e in options:
                        target[e] = unit * share/len(options)
            if detail:
                checks.append((day, " ".join(s for s,_ in selected),
                               " ".join(s for s,v in selected if v),
                               " ".join(f"{e}={v:.4f}" for e,v in target.items())))
            wealth = cash + sum(q*quotes[s][0] for s,q in holdings.items())
            desired = {s:floor(wealth*w/quotes[s][0]) for s,w in target.items()}
            for s in sorted(holdings):
                execute(s, min(0, desired.get(s,0)-holdings[s]))
            for s in target:
                affordable = floor(max(0,cash)/(quotes[s][0]*(1+slip)*(1+FEE)))
                execute(s, min(affordable, desired[s]-holdings.get(s,0)))
        assert cash >= -1e-6
        equity = sum(q*quotes[s][1] for s,q in holdings.items() if s in m.etfs)
        income = sum(q*quotes[s][1] for s,q in holdings.items() if s in m.source)
        weights.append((equity/(equity+income+cash),income/(equity+income+cash)))
        for s in list(holdings):
            if day == days[-1] or (s=="COSW" and day=="2026-12-16"):
                execute(s, -holdings[s], close=True)
        for due,s in list(pending):
            if due <= day:
                amount = pending.pop((due,s))
                paid += amount
                if withdraw:
                    external += amount
                else:
                    cash += amount
                log(s, "PAY", 0, 0, amount, due)
        value = cash + external + sum(q*quotes[s][1] for s,q in holdings.items())
        due_net = sum(pending.values())
        nav.append((day, value+due_net, cash, trade, paid, due_net, *weights[-1]))
        prev = quotes
    assert not holdings and abs(cash + external - BASE - trade - paid) < .00001
    path = np.array([BASE]+[a[1] for a in nav])
    ret = path[1:]/path[:-1]-1
    w = np.mean(weights, axis=0)
    result = dict(trade=trade, paid=paid, realized=trade+paid, final=cash+external,
                  pct=(trade+paid)/BASE, due=due_net, economic=path[-1]/BASE-1,
                  mdd=(path/np.maximum.accumulate(path)-1).min(),
                  sharpe=ret.mean()/ret.std()*np.sqrt(252) if ret.std() else 0.,
                  stock_w=w[0], etf_w=w[1], cash_w=1-w.sum(), orders=orders, costs=costs)
    return result,nav,ledger,checks


def main():
    m = Market()
    summaries, paths, trades, picks, sensitivity = [], [], [], [], []
    for pool in ("matched","strict","fallback"):
        for name, frac in WEIGHTS.items():
            ident = (pool,name)
            r,n,l,c = simulate(m,pool,frac,detail=True)
            summaries.append(dict(pool=pool,strategy=name,**r))
            for target, rows in [(paths,n),(trades,l),(picks,c)]:
                target.extend([(*ident,*row) for row in rows])
            r,n,l,c = simulate(m,pool,frac,top=31,detail=True)
            full = (pool+"_all",name)
            summaries.append(dict(pool=full[0],strategy=name,**r))
            for target, rows in [(paths,n),(trades,l),(picks,c)]:
                target.extend([(*full,*row) for row in rows])
            cases = {"baseline": {}, "all":dict(top=31), "top10":dict(top=10),
                     "weekly":dict(start="2025-10-15"), "gross":dict(tax=0),
                     "withdraw":dict(withdraw=True), "spread":dict(slip=.0025),
                     "early":dict(end="2025-06-17"),"late":dict(start="2025-06-18"),
                     "YM":dict(family="YM"), "RH":dict(family="RH",start="2025-02-19")}
            for tag, kw in cases.items():
                s = simulate(m,pool,frac,**kw)[0]
                sensitivity.append(dict(pool=pool,strategy=name,scenario=tag,phase=0,**s))
                if tag not in ("all","top10"):
                    s = simulate(m,pool,frac,top=31,**kw)[0]
                    sensitivity.append(dict(pool=full[0],strategy=name,scenario=tag,phase=0,**s))
            for gap in (5,10,20):
                for phase in range(gap):
                    s = simulate(m,pool,frac,interval=gap,phase=phase)[0]
                    sensitivity.append(dict(pool=pool,strategy=name,scenario=f"gap{gap}",phase=phase,**s))
                    s = simulate(m,pool,frac,top=31,interval=gap,phase=phase)[0]
                    sensitivity.append(dict(pool=full[0],strategy=name,scenario=f"gap{gap}",phase=phase,**s))
        for ratio in (.1,.2,.5,.7,.9):
            for size in (5,31):
                s = simulate(m,pool,ratio,top=size)[0]
                sensitivity.append(dict(pool=pool+("_all" if size==31 else ""),strategy=f"{ratio:.0%}",scenario="weight",phase=0,**s))
    for filename, rows, cols in [
            ("daily",paths,"date nav cash trade paid due stock_w etf_w"),
            ("ledger",trades,"date underlying symbol event shares price amount due_date"),
            ("signals",picks,"date selected covered targets")]:
        pd.DataFrame(rows,columns=("pool strategy "+cols).split()).to_csv(D/(filename+".csv"),index=False)
    results = pd.DataFrame(summaries)
    results.to_csv(D/"summary.csv",index=False)
    pd.DataFrame(sensitivity).to_csv(D/"sensitivity.csv",index=False)
    print(results.round(4).to_string(index=False))


if __name__ == "__main__":
    main()
