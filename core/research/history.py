"""Read-only inputs and transparent mark-to-market diagnostics for incomplete periods."""

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from core.accounting import sessions
from core.ledger.model import key, zone
from core.meritz_symbols import normalize_symbol


def day_of(ts, market):
    return datetime.fromtimestamp(ts, zone(market)).date().isoformat()


def days_in(market, start, end):
    return [date.fromisoformat(d).isoformat() for d in sessions(market, start, end)]


def tables(c):
    return {
        r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def scans(c, market):
    data = {}
    if "us_evolution_history" in tables(c) and market == "overseas":
        for stamp, body in c.execute(
            "SELECT scored_at,snapshot FROM us_evolution_history"
        ):
            items = json.loads(body).get("candidates") or []
            data[stamp] = (
                "archive",
                len(items),
                {
                    e["symbol"]: e
                    for e in items
                    if (e.get("news_published_at") or 0) <= stamp
                },
            )
    if "discovery_runs" in tables(c):
        for run, stamp, n in c.execute(
            "SELECT id,decision_at,universe_size FROM discovery_runs WHERE market=?",
            (market,),
        ):
            items = c.execute(
                """SELECT symbol,features FROM candidate_observations
                WHERE run_id=? AND available_at<=? AND observed_at<=?""",
                (run, stamp, stamp),
            )
            data[stamp] = ("snapshot", n, {s: json.loads(f) for s, f in items})
    return sorted(data.items())


def prices(c, market, until, asof):
    bars = {}
    marks = {}
    for s, d, v in c.execute(
        "SELECT symbol,date,close FROM daily_bars WHERE market=? AND date<=? AND close>0",
        (market, until),
    ):
        marks[s, d] = v
    for row in c.execute(
        "SELECT * FROM backtest_bars WHERE market=? AND date<=? AND open>0 AND close>0",
        (market, until),
    ):
        pair = (row["symbol"], row["date"])
        bars[pair] = dict(row)
        marks[pair] = row["close"]
    history = []
    if "market_observations" in tables(c):
        for row in c.execute(
            "SELECT * FROM market_observations WHERE market=? AND day<=? AND observed_at<=? ORDER BY observed_at",
            (market, until, asof),
        ):
            pair = (row["symbol"], row["day"])
            history.append((row["observed_at"], pair, dict(row)))
            bars[pair] = dict(row)
            marks[pair] = row["close"]
    return bars, marks, history


def executions(c, market, adjustments, late=None):
    fills = []
    agents = set()
    exchange_days = dict(
        c.execute(
            """SELECT intent_id,min(trading_day) FROM broker_orders WHERE market=?
        AND intent_id IS NOT NULL GROUP BY intent_id HAVING count(DISTINCT trading_day)=1""",
            (market,),
        )
    )
    for row in c.execute(
        """SELECT i.intent_id,i.symbol,i.kis_order_no,i.side,i.reason,i.created_at,f.qty,f.price,f.filled_at
        FROM priced_fills f JOIN order_intents i USING(intent_id) WHERE i.market=?
        AND COALESCE(i.kis_order_no,'') NOT GLOB 'SIM_*' AND COALESCE(i.kis_order_no,'') NOT GLOB 'SHADOW_*'
        ORDER BY i.created_at,f.fill_id""",
        (market,),
    ):
        # REST/backfill timestamps can be months after the actual exchange date.
        broker_day = exchange_days.get(row["intent_id"])
        day = (
            date.fromisoformat(broker_day).isoformat()
            if broker_day
            else day_of(row["created_at"], market)
        )
        recorded = day_of(row["filled_at"], market)
        if late is not None and day != recorded:
            late.append(
                {
                    "symbol": row["symbol"],
                    "trade_day": day,
                    "recorded": recorded,
                    "basis": "broker" if broker_day else "intent",
                }
            )
        agents.add((day, key(row["kis_order_no"])))
        qty = int(row["qty"]) * (1 if row["side"] == "buy" else -1)
        fills.append(
            (day, row["symbol"], qty, Decimal(str(row["price"])), row["reason"])
        )
    for r in c.execute(
        """SELECT o.*,m.exchange_code FROM broker_orders o LEFT JOIN broker_order_meta m
        USING(market,trading_day,order_no) WHERE o.market=? AND o.executed>0 AND o.intent_id IS NULL""",
        (market,),
    ):
        day = date.fromisoformat(r["trading_day"]).isoformat()
        if (day, key(r["order_no"])) in agents:
            continue
        symbol = (
            normalize_symbol(r["symbol"], r["exchange_code"])
            if market == "overseas"
            else r["symbol"]
        )
        fills.append(
            (
                day,
                symbol,
                r["executed"] * (1 if r["side"] == "buy" else -1),
                Decimal(r["amount"]) / r["executed"],
                "manual_or_unclassified",
            )
        )
    for day, s, n, p in adjustments:
        if not any(x[:4] == (day, s, n, Decimal(str(p))) for x in fills):
            fills.append((day, s, n, Decimal(str(p)), "estimated_adjustment"))
    return sorted(fills, key=lambda x: x[0])


def opening_holdings(c, market, day, fills):
    rows = c.execute(
        """SELECT statement_date,symbol,qty FROM ledger_baseline_statements WHERE market=?
        ORDER BY abs(julianday(substr(statement_date,1,4)||'-'||substr(statement_date,5,2)||'-'||substr(statement_date,7,2))-julianday(?))""",
        (market, day),
    ).fetchall()
    if not rows:
        return None
    anchor = date.fromisoformat(rows[0][0]).isoformat()
    pos = Counter({s: int(q) for d, s, q in rows if d == rows[0][0]})
    for d, s, n, *_ in fills:
        if day < d <= anchor:
            pos[s] -= n
        if anchor < d <= day:
            pos[s] += n
    return pos


def diagnostic(c, market, start, end, marks, fills):
    day = days_in(market, str(date.fromisoformat(start) - timedelta(days=14)), start)
    day = max(d for d in day if d < start)
    pos = opening_holdings(c, market, day, fills)
    if pos is None:
        return {"status": "INSUFFICIENT", "reason": "no baseline"}
    start_pos = pos.copy()
    cash = defaultdict(Decimal)
    prices_paid = Decimal(0)
    amount = Decimal(0)
    by_reason = defaultdict(Decimal)
    pending = defaultdict(list)
    dates = days_in(market, start, end)
    for d, s, n, v, r in fills:
        if d < start or d > end:
            continue
        cash[s] -= n * v
        amount += abs(n * v)
        pos[s] += n
        if n < 0:
            pending[s].append([d, -n, v, r])
        else:
            for batch in pending[s]:
                if (
                    n
                    and batch[1]
                    and d in dates
                    and batch[0] in dates
                    and dates.index(d) - dates.index(batch[0]) <= 2
                ):
                    qty = min(batch[1], n)
                    prices_paid += qty * (v - batch[2])
                    by_reason[batch[3]] += qty * (v - batch[2])
                    batch[1] -= qty
                    n -= qty
    names = set(pos) | set(cash)
    missing = sorted(
        s
        for s in names
        if (start_pos[s] and (s, day) not in marks)
        or ((pos[s] or start_pos[s]) and (s, end) not in marks)
        or min(start_pos[s], pos[s]) < 0
    )
    if missing:
        return {"status": "INSUFFICIENT", "missing_or_inconsistent": missing}
    rows = []
    for s in sorted(names):
        a, b = (Decimal(str(marks.get((s, d), 0))) for d in (day, end))
        pnl = cash[s] + pos[s] * b - start_pos[s] * a
        hold = start_pos[s] * (b - a)
        rows.append(
            dict(symbol=s, pnl=float(pnl), hold=float(hold), delta=float(pnl - hold))
        )
    return dict(
        status="PROVISIONAL",
        basis="price_only_excludes_dividends_and_costs",
        opening=day,
        end=end,
        gross_pnl=round(sum(x["pnl"] for x in rows), 2),
        hold=round(sum(x["hold"] for x in rows), 2),
        delta=round(sum(x["delta"] for x in rows), 2),
        notional=float(amount),
        rebuy_difference=float(prices_paid),
        rebuy_by_reason={r: float(v) for r, v in by_reason.items()},
        symbols=rows,
    )
