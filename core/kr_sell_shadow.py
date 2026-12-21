"""국내주식 매도와 재진입 대안을 decision_log에만 기록한다. 주문 객체는 변경하지 않는다."""
import json
from datetime import date, datetime, timedelta

from core import signal_engine
from core.config import settings
from core.utils.krx_calendar import KST, is_krx_trading_day


def trading_day(day: date, offset: int) -> date:
    for _ in range(abs(offset)):
        while True:
            day += timedelta(days=1 if offset > 0 else -1)
            if is_krx_trading_day(day):
                break
    return day


def _parse_json_list(raw) -> list:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


async def resolve_removal_info(conn, symbol: str) -> dict:
    """제외(target_weight=0) 종목의 실제 제거 이벤트·exit_type·교체 후보를 복원한다.

    후속 승인 리밸런싱이 active_target_weights.source_proposal_id를 덮어써도
    최근 APPROVED 이벤트 이력을 역추적해 원래 제거 사유(RISK/THESIS_BREAK/ROTATION/CAPACITY)를 보존한다.
    """
    cur = await conn.execute(
        "SELECT e.id,e.symbols_removed,e.symbols_added FROM active_target_weights a "
        "JOIN target_weights t ON t.id=a.source_proposal_id "
        "JOIN rebalance_events e ON e.id=t.rebalance_event_id "
        "WHERE a.symbol=? AND a.weight=0 AND e.status='APPROVED'", (symbol,),
    )
    row = await cur.fetchone()
    if row:
        removed = [r for r in _parse_json_list(row["symbols_removed"]) if r.get("symbol") == symbol]
        if removed:
            added = _parse_json_list(row["symbols_added"])
            return {
                "event_id": row["id"],
                "exit_type": removed[0].get("exit_type", "UNKNOWN") if len(removed) == 1 else "UNKNOWN",
                "candidates": [r["symbol"] for r in added if r.get("symbol")],
            }

    # 최신 source_proposal_id가 후속 이벤트로 덮어씌워진 경우, 최근 승인 이력에서 실제 제거 이벤트를 역추적한다.
    hist = await conn.execute(
        "SELECT id,symbols_removed,symbols_added FROM rebalance_events "
        "WHERE status='APPROVED' ORDER BY id DESC LIMIT 30"
    )
    for ev in await hist.fetchall():
        removed_list = _parse_json_list(ev["symbols_removed"])
        added_list = _parse_json_list(ev["symbols_added"])
        matched = [r for r in removed_list if r.get("symbol") == symbol]
        if matched:
            return {
                "event_id": ev["id"],
                "exit_type": matched[0].get("exit_type", "UNKNOWN") if len(matched) == 1 else "UNKNOWN",
                "candidates": [r["symbol"] for r in added_list if r.get("symbol")],
            }
        if any(a.get("symbol") == symbol for a in added_list):
            # 제거 이후 재편입된 종목이면 그 이전의 오래된 제거 이력은 사용하지 않는다.
            break

    if not row:
        return {}
    added = _parse_json_list(row["symbols_added"])
    return {
        "event_id": row["id"],
        "exit_type": "UNKNOWN",
        "candidates": [r["symbol"] for r in added if r.get("symbol")],
    }


async def _removal(conn, symbol):
    return await resolve_removal_info(conn, symbol)


async def _recent_loss(conn, symbol, cycle_id, now):
    # 최근 체결 자체가 손실 스윙 매도인 경우만 검토한다. 미체결·거절 주문은 제외한다.
    start = datetime.combine(trading_day(now.date(), -1), datetime.min.time(), KST).timestamp()
    cur = await conn.execute(
        "SELECT o.side,o.reason,o.intent_id,d.context_json,SUM(f.qty*f.price)/SUM(f.qty) AS px, SUM(f.qty) AS qty "
        "FROM order_intents o JOIN fills f USING(intent_id) LEFT JOIN decision_log d USING(intent_id) "
        "WHERE o.market='domestic' AND o.symbol=? AND o.created_at>=? AND f.filled_at<=? AND o.cycle_id<? "
        "GROUP BY o.intent_id ORDER BY MAX(f.filled_at) DESC, MAX(f.fill_id) DESC LIMIT 1",
        (symbol, start, now.timestamp(), cycle_id),
    )
    row = await cur.fetchone()
    if row and row["side"] == "sell" and row["reason"] == "swing_signal":
        avg = json.loads(row["context_json"] or "{}").get("exit_check", {}).get("avg_price", 0)
        if 0 < row["px"] < avg:
            return {"sell_intent": row["intent_id"], "sell_price": row["px"], "sell_qty": row["qty"]}
    return None


async def evaluate(conn, symbol, cycle_id, action, context, combined, now):
    """실주문과 독립적으로 같은 입력에서 비교할 가상 수량과 기간을 결정한다."""
    qty = int(action.qty)
    price = context["price"]
    avg = context.get("exit_check", {}).get("avg_price", 0)
    if action.reason in ("excluded_liquidation", "risk_excluded_liquidation"):
        removal = await _removal(conn, symbol)
        kind = removal.get("exit_type", "UNKNOWN")
        if kind not in ("ROTATION", "CAPACITY"):
            return {**removal, "rule": "IMMEDIATE", "qty": qty, "exit_type": kind}
        days = 1 if kind == "ROTATION" else 3
        return {**removal, "rule": "DEFER_EXIT", "qty": 0, "days": days,
                "due": trading_day(now.date(), days).isoformat()}

    if action.reason == "onboarding_tranche":
        prev = await _recent_loss(conn, symbol, cycle_id, now)
        if prev:
            return {**prev, "rule": "WAIT_BUY", "qty": 0, "premium_pct": round(
                (price / prev["sell_price"] - 1) * 100, 3)}
        return None

    if (action.reason != "swing_signal" or action.side != "sell" or not 0 < price < avg
            or context["current_weight"] >= context["target_weight"]):
        return None

    signals = [context.get(k) or {} for k in ("tech_signal", "intraday_signal", "flow_signal")]
    strong = (combined["strength"] >= settings.KR_SELL_STRONG_THRESHOLD
              and all(s.get("direction") == "SELL" for s in signals))
    if strong:
        return {"rule": "STRONG_SELL", "qty": qty}

    # 중간 사이클 누락, 쿨다운, 장 경과, 코어 비중 변경은 연속 신호로 세지 않는다.
    cur = await conn.execute(
        "SELECT ts,context_json FROM decision_log WHERE symbol=? AND cycle_id=? ORDER BY id DESC LIMIT 1",
        (symbol, cycle_id - 1),
    )
    prev = await cur.fetchone()
    confirmed = False
    if prev and 0 < now.timestamp() - prev["ts"] <= 3600 and datetime.fromtimestamp(
            prev["ts"], KST).date() == now.date():
        last = json.loads(prev["context_json"] or "{}")
        sig = last.get("kr_combined") or {}
        confirmed = (last.get("target_weight") == context["target_weight"]
                     and sig.get("direction") == "SELL"
                     and sig.get("strength", 0) >= signal_engine.SWING_SIGNAL_THRESHOLD)
    partial = qty // 2
    if confirmed:
        return {"rule": "CONFIRMED_SELL", "qty": qty}
    if signals[0].get("direction") == "BUY" and partial:
        return {"rule": "HALF_SELL", "qty": partial}
    return {"rule": "WAIT_SELL", "qty": 0}


async def report(conn, limit=50, now=None):
    """체결 가중평균가와 완료된 거래일의 캐시 가격을 비교한다. 누락 일자는 이월하지 않는다."""
    now = now or datetime.now(KST)
    cur = await conn.execute(
        "SELECT d.symbol,d.ts,d.cycle_id,d.context_json,o.side,o.status,o.qty AS ordered,"
        " SUM(f.qty) AS filled,SUM(f.qty*f.price)/SUM(f.qty) AS px "
        "FROM decision_log d JOIN order_intents o USING(intent_id) LEFT JOIN fills f USING(intent_id) "
        "WHERE d.intent_id IS NOT NULL AND o.market='domestic' AND json_valid(d.context_json) "
        "AND json_type(d.context_json,'$.kr_sell_shadow')='object' "
        "GROUP BY d.id ORDER BY d.id DESC LIMIT ?", (limit,),
    )
    events = await cur.fetchall()
    if not events:
        return []
    start = datetime.fromtimestamp(min(e["ts"] for e in events), KST).date()
    end = now.date() if (now.hour, now.minute) >= (15, 40) else now.date() - timedelta(days=1)
    prices = {}
    for table in ("backtest_bars", "daily_bars"):
        bars = await conn.execute(
            f"SELECT symbol,date,close FROM {table} WHERE market='domestic' AND date BETWEEN ? AND ? AND close>0",
            (start.isoformat(), end.isoformat()),
        )
        for bar in await bars.fetchall():
            prices.setdefault(bar["symbol"], {})[bar["date"]] = bar["close"]

    out = []
    for event in events:
        symbol = event["symbol"]
        ctx = json.loads(event["context_json"])
        alt = ctx["kr_sell_shadow"]
        day = datetime.fromtimestamp(event["ts"], KST).date()
        px = event["px"]
        held = max(0, (event["filled"] or 0) - alt["qty"])
        side = 1 if event["side"] == "sell" else -1
        row = {k: event[k] for k in ("symbol", "ts", "ordered", "filled", "status", "side", "px")}
        row.update(alt)
        row["held"] = held
        swing = alt["rule"] in {"WAIT_SELL", "HALF_SELL", "STRONG_SELL", "CONFIRMED_SELL"}
        if swing and px:
            # 같은 실체결을 기준으로 전량 보류와 절반 주문을 독립 비교한다.
            # 부분체결이면 가상 주문 수량을 넘긴 체결분만 미뤘다고 본다.
            half_held = max(0, event["filled"] - int(event["ordered"]) // 2)
            for horizon in (1, 3, 5):
                close = prices.get(symbol, {}).get(trading_day(day, horizon).isoformat())
                if close:
                    row[f"wait_d{horizon}"] = round((close - px) * event["filled"], 2)
                    row[f"half_d{horizon}"] = round((close - px) * half_held, 2)
        if held and px:
            # 가상 수량까지는 실체결과 같다고 가정. 차액에는 비용 및 재투자를 합산하지 않는다.
            dates = [trading_day(day, i).isoformat() for i in range(1, 6)]
            closes = prices.get(symbol, {})
            for horizon in (1, 3, 5):
                close = closes.get(dates[horizon - 1])
                if close:
                    row[f"d{horizon}"] = round(side * (close - px) * held, 2)
            if all(d in closes for d in dates):
                row["worst_5d"] = round(min(0, *(side * (closes[d] - px) * held for d in dates)), 2)
            if alt.get("days"):
                row["due_delta"] = row.get(f"d{alt['days']}")
                if row["due_delta"] is not None:
                    # 지금 또는 유예 만기 중 한 번 매도하므로 수수료는 매도금 차이에만 적용한다.
                    row["due_after_fee"] = round(
                        row["due_delta"] * (1 - settings.BACKTEST_DEFAULT_FEE_PCT), 2)
                candidates = alt["candidates"]
                # 단일 교체 후보만 같은 금액을 당일 종가에 투자한 가정으로 따로 표시한다.
                if len(candidates) == 1:
                    other = prices.get(candidates[0], {})
                    if day.isoformat() in other and alt["due"] in other:
                        row["replacement_delta"] = round(
                            px * held * (other[alt["due"]] / other[day.isoformat()] - 1), 2)
            else:
                nxt = await conn.execute(
                    "SELECT ts,context_json FROM decision_log WHERE symbol=? AND cycle_id=? AND ts>? AND ts<=? LIMIT 1",
                    (symbol, event["cycle_id"] + 1, event["ts"], now.timestamp()),
                )
                next_row = await nxt.fetchone()
                if next_row:
                    next_price = json.loads(next_row["context_json"] or "{}").get("price")
                    if next_price and next_price > 0:
                        row["next_cycle"] = round(side * (next_price - px) * held, 2)
            if alt["rule"] == "WAIT_BUY":
                row["round_trip"] = round(
                    (px - alt["sell_price"] + (px + alt["sell_price"]) * settings.BACKTEST_DEFAULT_FEE_PCT)
                    * min(held, alt["sell_qty"]), 2)
        out.append(row)
    return out
