import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from core import db, kis_domestic, portfolio_agent, reconciliation
from core.config import settings
from core.portfolio_scheduler import PortfolioScheduler


@pytest.fixture(autouse=True)
def broker(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "IS_MOCK", False)
    monkeypatch.setattr(kis_domestic, "get_cancelable_orders", AsyncMock(return_value=[]))
    monkeypatch.setattr(kis_domestic, "get_balance", AsyncMock(return_value={"holdings": []}))
    monkeypatch.setattr("core.us_market.notifier.notify_rebalance_event", AsyncMock())


@asynccontextmanager
async def proposal():
    async with aiosqlite.connect(":memory:") as conn:
        conn.row_factory = aiosqlite.Row
        await conn.executescript(db.SCHEMA)
        await db._migrate_add_missing_columns(conn)
        await db.add_portfolio_symbol(conn, "010140")
        wid = await db.propose_target_weight(conn, "010140", .1, "manual")
        await db.decide_target_weight(conn, wid, True)
        prior = {"weights": {"010140": .1}}
        eid = await db.create_rebalance_event(conn, "SCHEDULED", "autonomous", json.dumps(prior))
        weights = {"010140": 0, "001040": .1}
        for sym, w in weights.items():
            await db.propose_target_weight(conn, sym, w, "llm", rebalance_event_id=eid)
        await db.finish_rebalance_event(
            conn, eid, "PROPOSED", proposed_snapshot_json=json.dumps({"weights": weights}),
            context_json=json.dumps({"input": {"current_positions": [{"symbol": "010140", "qty": 0}]}}),
            symbols_removed_json='[{"symbol":"010140","exit_type":"ROTATION"}]',
            symbols_added_json='[{"symbol":"001040","rationale":"교체"}]',
        )
        yield conn, eid


@pytest.mark.parametrize("status", ["PENDING", "SUBMITTED", "PARTIALLY_FILLED", "UNKNOWN", "FILLED"])
def test_pending_or_late_fill_blocks_entire_swap(status):
    async def run():
        async with proposal() as (conn, eid):
            iid = await db.create_order_intent(conn, 1, "010140", "buy", 5, "limit", 15650, "onboarding_tranche")
            await db.update_order_intent(conn, iid, status)
            with pytest.raises(db.RebalanceConflict, match="010140"):
                await db.apply_rebalance_event(conn, eid, True, "human", client=object())
            assert await db.get_active_target_weights(conn) == {"010140": .1}
            assert await db.get_symbol_thesis(conn, "001040") is None
            assert not await db.get_pending_weight_proposals(conn)
            assert (await db.get_rebalance_event(conn, eid))["status"] == "BLOCKED"
            assert "001040" not in await db.get_portfolio_symbol_info(conn)
    asyncio.run(run())


@pytest.mark.parametrize("cause", ["quantity", "external_sell", "error", "race", "mock"])
def test_approval_rechecks_broker_and_local_write_race(cause, monkeypatch):
    async def run():
        async with proposal() as (conn, eid):
            if cause == "quantity":
                kis_domestic.get_balance.return_value = {
                    "holdings": [{"pdno": "010140", "hldg_qty": "5", "pchs_avg_pric": "15650"}]}
            elif cause == "external_sell":
                kis_domestic.get_cancelable_orders.return_value = [{"pdno": "010140", "psbl_qty": "5"}]
            elif cause == "error":
                kis_domestic.get_balance.side_effect = TimeoutError
            elif cause == "mock":
                monkeypatch.setattr(settings, "IS_MOCK", True)
                monkeypatch.setattr(kis_domestic, "get_daily_ccld", AsyncMock(
                    return_value=[{"pdno": "010140", "rmn_qty": "1"}]))
            else:
                async def during_read(*args, **kwargs):
                    await db.create_order_intent(conn, 1, "010140", "sell", 1, "limit", 123, "swing_signal")
                    return {"holdings": []}
                kis_domestic.get_balance.side_effect = during_read
            await db.set_state(conn, "engine_running", "1")
            await db.set_state(conn, "ai_rebalance_auto_apply", "1")
            await PortfolioScheduler(object())._maybe_auto_apply(conn, {"status": "PROPOSED", "event_id": eid})
            assert await db.get_state(conn, "ai_rebalance_recheck")
            assert (await db.get_rebalance_event(conn, eid))["status"] == "BLOCKED"
            assert await db.get_active_target_weights(conn) == {"010140": .1}
    asyncio.run(run())


def test_no_individual_approval_or_old_cycle_buy():
    async def run():
        async with proposal() as (conn, eid):
            item = (await db.get_pending_weight_proposals(conn))[0]
            with pytest.raises(ValueError):
                await db.decide_target_weight(conn, item["id"], True)
            await db.apply_rebalance_event(conn, eid, True, "human", client=object())
            assert await db.get_active_target_weights(conn) == {"010140": 0, "001040": .1}
            assert (await db.get_symbol_thesis(conn, "001040"))["source_event_id"] == eid
            with pytest.raises(db.RebalanceConflict):
                await db.apply_rebalance_event(conn, eid, False, "human")
            with pytest.raises(db.StaleTargetError):
                await db.create_order_intent(conn, 1, "010140", "buy", 5, "limit", 15650,
                                             "onboarding_tranche", expected_target=.1)
            assert not await db.get_unresolved_intents(conn)
            await db.create_order_intent(conn, 2, "010140", "sell", 5, "limit", 15570,
                                         "excluded_liquidation", expected_target=0)
    asyncio.run(run())


def test_failed_batch_is_atomic_and_rejection_works_offline(monkeypatch):
    async def run():
        async with proposal() as (conn, eid):
            monkeypatch.setattr(db, "_activate_weights", AsyncMock(side_effect=RuntimeError))
            with pytest.raises(RuntimeError):
                await db.apply_rebalance_event(conn, eid, True, "human", client=object())
            assert len(await db.get_pending_weight_proposals(conn)) == 2
            assert await db.get_symbol_thesis(conn, "001040") is None
            assert "001040" not in await db.get_portfolio_symbol_info(conn)
            await db.apply_rebalance_event(conn, eid, False, "human")
            assert (await db.get_rebalance_event(conn, eid))["status"] == "REJECTED"
            assert await db.get_active_target_weights(conn) == {"010140": .1}
    asyncio.run(run())


def test_uses_live_holdings_for_ai_without_mutating_position_tracking():
    async def run():
        async with proposal() as (conn, _):
            kis_domestic.get_balance.return_value = {
                "holdings": [{"pdno": "010140", "hldg_qty": "5", "pchs_avg_pric": "15650"}],
                "summary": {"nass_amt": 1000000},
            }
            positions = {}
            assert await portfolio_agent._resolve_total_equity(conn, object(), False, positions) == 1000000
            assert positions["010140"] == {"qty": 5, "avg_price": 15650}
            assert not await db.get_positions(conn)
    asyncio.run(run())


def test_partial_fill_cancel_is_terminal():
    assert reconciliation._resolve_status({"ord_qty": "5", "tot_ccld_qty": "2", "cncl_yn": "Y"}) == "CANCELLED"


def test_rotation_reaches_shadow_without_changing_the_live_order(monkeypatch):
    import pandas as pd
    from core import flow_signals, intraday, indicators
    from core.engine import TradingEngine
    from core.risk import RiskManager
    from core.war_room import policy

    async def run():
        async with proposal() as (conn, eid):
            await db.apply_rebalance_event(conn, eid, True, "human", client=object())
            engine = TradingEngine()
            engine.conn, engine.risk = conn, RiskManager(conn)
            monkeypatch.setattr(settings, "IS_MOCK", True)
            monkeypatch.setattr(settings, "KR_SELL_SHADOW_ENABLED", True)
            monkeypatch.setattr(settings, "ENABLE_FUNDAMENTAL_VALUATION", False)
            monkeypatch.setattr(engine, "_load_daily_df", AsyncMock(return_value=pd.DataFrame()))
            monkeypatch.setattr(kis_domestic, "get_vi_status", AsyncMock(return_value=[]))
            monkeypatch.setattr(kis_domestic, "get_price", AsyncMock(return_value={"stck_prpr": "15570"}))
            monkeypatch.setattr(kis_domestic, "order_cash", AsyncMock(return_value={"ODNO": "test"}))
            sig = {"direction": "HOLD", "strength": 0}
            monkeypatch.setattr(indicators, "compute_atr_pct", lambda *args: None)
            monkeypatch.setattr(indicators, "compute_technical_signal", lambda df: sig)
            monkeypatch.setattr(intraday, "get_intraday_signal_domestic", AsyncMock(return_value=sig))
            monkeypatch.setattr(flow_signals, "get_domestic_flow_signal", AsyncMock(return_value=sig))
            monkeypatch.setattr(policy, "load_active_war_room_policy", AsyncMock(return_value=policy.WarRoomTradingPolicy()))
            await db.upsert_position(conn, "010140", 5, 15650)
            await engine._process_symbol(1, "010140", 0, {"hldg_qty": "5", "pchs_avg_pric": "15650"},
                                         2460000, True)
            kis_domestic.order_cash.assert_awaited_once_with(engine.client, "010140", "sell", 5, 15570)
            row = (await db.get_recent_decisions(conn, 1))[0]
            assert row["reason"] == "excluded_liquidation"
            shadow = json.loads(row["context_json"])["kr_sell_shadow"]
            assert shadow["qty"] == 0 and shadow["days"] == 1 and shadow["candidates"] == ["001040"]
    asyncio.run(run())


def test_shadow_history_populated_after_close_only(monkeypatch):
    from datetime import datetime
    from core.utils.krx_calendar import KST

    async def run():
        async with proposal() as (conn, _):
            await db.set_state(conn, "engine_running", "1")
            monkeypatch.setattr(settings, "META_LABELING_MODE", "shadow")
            monkeypatch.setattr(settings, "MARKET_REGIME_DOMESTIC_BENCHMARK", "010140")
            rows = [{"stck_bsop_date": "20261217", "stck_oprc": "10", "stck_hgpr": "12",
                     "stck_lwpr": "9", "stck_clpr": "11", "acml_vol": "100"}]
            get = AsyncMock(return_value=rows)
            monkeypatch.setattr(kis_domestic, "get_daily_chart", get)
            scheduler = PortfolioScheduler(object())
            now = datetime(2026, 12, 17, 10, tzinfo=KST)
            await scheduler._warm_shadow_cache(conn, now)
            get.assert_not_called()
            await scheduler._warm_shadow_cache(conn, now.replace(hour=17))
            await scheduler._warm_shadow_cache(conn, now.replace(hour=18))
            get.assert_awaited_once()
            bars = await db.get_backtest_bars(conn, "010140", "domestic", "2026-12-01", "2026-12-17")
            assert len(bars) == 1 and bars[0]["close"] == 11
    asyncio.run(run())


@pytest.mark.parametrize("change", ["reapproved", "pending", "unchanged"])
def test_cleanup_requires_current_zero_target_and_no_pending_orders(change):
    import time

    async def run():
        async with proposal() as (conn, eid):
            await db.apply_rebalance_event(conn, eid, True, "human", client=object())
            snapshot = time.time()
            if change == "reapproved":
                wid = await db.propose_target_weight(conn, "010140", .08, "manual")
                await db.decide_target_weight(conn, wid, True)
            elif change == "pending":
                await db.create_order_intent(conn, 1, "010140", "buy", 5, "limit", 15650, "onboarding_tranche")
            removed = await db.finish_symbol_removal(conn, "010140", zero_since=snapshot)
            assert removed == (change == "unchanged")
            weights = await db.get_active_target_weights(conn)
            assert weights.get("010140") == {"reapproved": .08, "pending": 0, "unchanged": None}[change]
            assert ("010140" in await db.get_portfolio_symbol_info(conn)) == (not removed)
    asyncio.run(run())


def test_rest_average_and_late_websocket_do_not_double_count():
    from core.engine import TradingEngine

    async def run():
        async with proposal() as (conn, _):
            engine = TradingEngine()
            engine.conn = conn
            iid = await db.create_order_intent(conn, 1, "010140", "sell", 5, "limit", 100, "swing_signal")
            await db.update_order_intent(conn, iid, "PARTIALLY_FILLED", kis_order_no="123")
            await db.record_rest_fill(conn, iid, 2, 100)
            assert await db.record_rest_fill(conn, iid, 5, 106) == 3
            await engine._on_fill({"ODER_NO": "123", "CNTG_YN": "2", "CNTG_QTY": "3", "CNTG_UNPR": "110"})
            cur = await conn.execute("SELECT qty, price FROM fills WHERE intent_id=? ORDER BY fill_id", (iid,))
            assert [tuple(row) for row in await cur.fetchall()] == [(2, 100), (3, 110)]
    asyncio.run(run())
