"""Shared ranking and core allocation rules for US portfolio additions."""
from math import isfinite

from core.us_market import allocation


def select_additions(candidates, existing, k, min_score=55.0):
    """Keep every S. A and then B fill the remaining slots."""
    ranked = sorted(candidates, key=lambda item: (-item["total_score"], item["symbol"]))
    selected = []
    seen = set(existing)
    for item in ranked:
        symbol = item["symbol"]
        score = item["total_score"]
        if symbol in seen or item.get("universe_tag") == "US_CORE_ETF":
            continue
        if not isfinite(score) or score < 55:
            continue
        if score < 78 and (len(selected) >= k or score < min_score):
            continue
        selected.append(item)
        seen.add(symbol)
    return selected


def allocate_core(weights, additions, initial_weight=0.08):
    """Fund new equities proportionally inside the current equity budget."""
    if not additions:
        return weights.copy()
    budget = sum(weights.values())
    if budget <= 0:
        raise ValueError("신규 편입에 사용할 코어 비중이 없습니다.")
    allocation = min(budget * 0.45, initial_weight * len(additions))
    result = {s: w * (1 - allocation / budget) for s, w in weights.items()}
    result.update(dict.fromkeys(additions, allocation / len(additions)))
    return result


async def refresh_evolution(conn, snapshot, now, *, allow_apply=True, client=None):
    """Archive each scored universe and atomically apply due equity additions."""
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from core import db
    from core.config import settings
    from core.us_market.discovery import (
        US_DISCOVERY_CACHE_TTL_SEC,
        US_DYNAMIC_TAG,
        is_qualified_dynamic_pick,
        load_us_seed_candidates,
    )
    from core.us_market.rebalance import save_us_core_anchor_weights
    from core.us_market.strategy import CASH_PARKING_ETFS, is_income_covered_call_etf

    if settings.PROFILE_NAME != "meritz" or settings.BROKER != "meritz" or settings.DOMESTIC_ONLY:
        return
    scored_at = float(snapshot["scored_at"])
    if not 0 <= now - scored_at < US_DISCOVERY_CACHE_TTL_SEC:
        return
    key = "us_evolution"
    raw = await db.get_state(conn, key)
    if not raw:
        return
    state = json.loads(raw)
    if not state.get("enabled") or state.get("archived") == scored_at:
        return
    day = datetime.fromtimestamp(scored_at, ZoneInfo("America/New_York")).date()
    due = day.weekday() < 5 and day.toordinal() >= state.get("next_eval", 0)
    managed = allocation.enabled()
    if managed:
        allow_apply = allow_apply and await allocation.automatic(conn)
        due = due and allocation.is_us_trading_day(day)
    if due and allow_apply and (managed or state.get("evaluated")):
        # Use a fresh US trading date after the close. Holidays defer to the next session.
        from core.us_market.client import get_us_daily_bars
        due = datetime.fromtimestamp(scored_at, allocation.NY).time() >= allocation.regular_close(day)
        if due:
            spy = await get_us_daily_bars("SPY", period="1mo")
            due = not spy.empty and str(spy["date"].iloc[-1])[:10] == str(day)
    if managed and due and allow_apply:
        from core.meritz_overseas import get_present_balance_krw
        balance = await get_present_balance_krw(client)
        equity = float(balance["totals"]["tot_asst_amt"])
    await conn.execute("BEGIN IMMEDIATE")
    try:
        if raw != await db.get_state(conn, key):
            await conn.rollback()
            return
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS us_evolution_history "
            "(scored_at REAL PRIMARY KEY, snapshot TEXT NOT NULL, decision TEXT)"
        )
        state["archived"] = scored_at
        decision = {}
        if due and (not allow_apply or await db.get_state(conn, "engine_running") == "0"
                    or await db.get_state(conn, "kill_switch_active") == "1"
                    or await db.get_state(conn, "manual_resume_required") == "1"):
            decision = {"skipped": "trading_paused"}
            due = False
        if due and not snapshot.get("news_feed", {}).get("healthy"):
            decision = {"skipped": "stale_news"}
            due = False
        if managed and due and (not await allocation.automatic(conn) or await allocation.pending(conn)):
            decision = {"skipped": "paused_or_open_orders"}
            due = False
        if due:
            seeds = {r["symbol"]: r for r in load_us_seed_candidates()
                     if r["universe_tag"] != "US_CORE_ETF"}
            fixed = set(state["excluded"])
            eligible_seeds = [r for r in snapshot["candidates"]
                              if r["symbol"] in seeds and r["symbol"] not in fixed
                              and r["current_price"] > 0 and isfinite(r["total_score"])]
            if not seeds or len({r["symbol"] for r in eligible_seeds}) < len(seeds.keys() - fixed):
                await db.set_state(conn, key, json.dumps(state), commit=False)
                await conn.execute(
                    "INSERT INTO us_evolution_history VALUES (?, ?, ?)",
                    (scored_at, json.dumps(snapshot, ensure_ascii=False), '{"skipped":"incomplete"}'),
                )
                await conn.commit()
                return
            eligible_dynamic = [
                r for r in snapshot["candidates"]
                if r.get("universe_tag") == US_DYNAMIC_TAG
                and r["symbol"] not in seeds and r["symbol"] not in fixed
                and is_qualified_dynamic_pick(r)
                and isfinite(r["total_score"])
            ]
            eligible = eligible_seeds + eligible_dynamic
            cand_meta = {r["symbol"]: r for r in eligible}
            current = await db.get_active_target_weights(conn)
            if abs(sum(current.values()) - 1) > 0.0001 or any(w < 0 for w in current.values()):
                raise ValueError("미국 목표 비중 합계 확인 필요")
            blocked = await conn.execute_fetchall(
                "SELECT symbol FROM portfolio_symbols WHERE winding_down_at IS NOT NULL"
            )
            existing = {s for s, w in current.items() if w > 0}
            picks = select_additions(eligible, existing | {r[0] for r in blocked}, state["k"])
            additions = [r["symbol"] for r in picks]
            update = day.toordinal() >= state.get("next_update", 0)
            if managed:
                protected = fixed | {r[0] for r in blocked}
                # Explicit removals remain excluded until manually re-added.
                protected.update(r[0] for r in await conn.execute_fetchall(
                    "SELECT p.symbol FROM portfolio_symbols p WHERE p.enabled=0 AND "
                    "(p.disabled_at>=? OR (SELECT proposed_by FROM target_weights t "
                    "WHERE t.symbol=p.symbol AND t.status='APPROVED' ORDER BY t.id DESC LIMIT 1)"
                    " IN ('user','manual'))", (now-14*86400,)))
                protected.update(r[0] for r in await conn.execute_fetchall(
                    "SELECT symbol FROM ledger_holds WHERE market='overseas'"))
                for sym in set(cand_meta) | existing:
                    policy = await db.get_symbol_override_policy(conn, sym)
                    if ((policy and policy.get("disposal_owner") == "MANUAL")
                            or await db.check_buy_blocked_by_override_policy(conn, sym, market="overseas")):
                        protected.add(sym)
                observed = {r["symbol"]:r for r in snapshot["candidates"]
                            if r["current_price"]>0 and isfinite(r["total_score"])}
                ranked = sorted(eligible, key=lambda r:(-r["total_score"],r["symbol"]))
                weak, additions, rotation = allocation.rotate(
                    current, {s:r["total_score"] for s,r in observed.items()}, ranked, protected,
                    state.get("weak", {}), equity, state["k"], settings.AI_REBALANCE_MAX_PORTFOLIO_SYMBOLS,
                    allocation.core_cap(), settings.MAX_ORDER_NOTIONAL_USD, update,
                    {s:r["current_price"] for s,r in observed.items()})
                state["weak"] = weak
            decision = {"date": str(day), "picks": additions, "before": current}
            if managed:
                decision.update(weak=weak, equity=equity)

            state["next_eval"] = day.toordinal() + state["eval_days"]
            if update:
                core = {
                    s: current[s] for s in existing
                    if s not in fixed
                    and (s in seeds or (s not in CASH_PARKING_ETFS and not is_income_covered_call_etf(s)))
                }
                changed = rotation if managed else allocate_core(core, additions)
                if additions:
                    for symbol, weight in changed.items():
                        meta = seeds.get(symbol) or cand_meta.get(symbol) or {}
                        if symbol in additions:
                            await db.add_portfolio_symbol(
                                conn, symbol, "overseas", meta.get("exchange", "NASD"), commit=False
                            )
                        await db.upsert_us_watchlist_item(
                            conn, symbol, target_weight=weight, commit=False,
                            name=meta.get("name", symbol) if symbol in additions else None,
                            sector=meta.get("sector", "글로벌 코어") if symbol in additions else None,
                        )
                        proposal = await db.propose_target_weight(
                            conn, symbol, weight, "us_evolution", f"{day} {additions}", commit=False
                        )
                        await db.decide_target_weight(conn, proposal, True, commit=False)
                    removed = [s for s,w in changed.items() if w == 0]
                    for sym in removed:
                        await db.finish_symbol_removal(conn, sym, commit=False)
                    decision["removed"] = removed
                    if managed:
                        allocation.check_weights(await db.get_active_target_weights(conn))
                        await allocation.sync_watchlist(conn)
                    await save_us_core_anchor_weights(conn, current | changed, commit=False)
                state["next_update"] = day.toordinal() + state["update_days"]
                state["last_update"] = str(day)
                state["added"] = additions
                decision["after"] = current | changed
            state["evaluated"] = str(day)
            state["picks"] = additions
        await conn.execute(
            "INSERT INTO us_evolution_history VALUES (?, ?, ?)",
            (scored_at, json.dumps(snapshot, ensure_ascii=False), json.dumps(decision)),
        )
        await db.set_state(conn, key, json.dumps(state), commit=False)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
