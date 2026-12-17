import asyncio
import copy
import json
from datetime import datetime
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from core import db, kr_sell_shadow as shadow
from core.signal_engine import Action
from core.utils.krx_calendar import KST


NOW = datetime(2026, 12, 24, 13, tzinfo=KST)
SELL = {"direction": "SELL", "strength": 0.52}
CTX = {
    "price": 98, "exit_check": {"avg_price": 100}, "target_weight": .11,
    "current_weight": .08, "tech_signal": SELL, "intraday_signal": SELL,
    "flow_signal": SELL, "kr_combined": SELL,
}


async def record(conn, cycle, ctx, iid=None, ts=NOW.timestamp()):
    await db.log_decision(conn, cycle, "A", .08, .11, -.03, "SELL", "", "SELL" if iid else "NO_OP",
                          5, "swing_signal", iid, context=ctx)
    await conn.execute("UPDATE decision_log SET ts=? WHERE cycle_id=?", (ts, cycle))
    await conn.commit()


@pytest.mark.parametrize("daily,qty,rule,count", [
    ("SELL", 5, "WAIT_SELL", 0), ("BUY", 5, "HALF_SELL", 2), ("BUY", 1, "WAIT_SELL", 0),
])
def test_underweight_loss_comparison_does_not_change_order(daily, qty, rule, count):
    async def run():
        async with aiosqlite.connect(":memory:") as conn:
            await conn.executescript(db.SCHEMA)
            ctx = {**CTX, "tech_signal": {"direction": daily}}
            action = Action("sell", qty, "limit", 98, "swing_signal")
            original = copy.deepcopy(action)
            assert await shadow.evaluate(conn, "A", 1, action, ctx, SELL, NOW) == {"rule": rule, "qty": count}
            assert action == original
            for skip in ({"price": 100}, {"current_weight": .11}):
                assert await shadow.evaluate(conn, "A", 1, action, {**ctx, **skip}, SELL, NOW) is None
            for reason in ("STOP_LOSS", "TRAILING_TAKE_PROFIT", "winddown_signal_sell", "band_ceiling_forced_trim"):
                action.reason = reason
                assert await shadow.evaluate(conn, "A", 1, action, ctx, SELL, NOW) is None
    asyncio.run(run())


def test_strong_or_consecutive_sell_and_freshness():
    async def run():
        async with aiosqlite.connect(":memory:") as conn:
            conn.row_factory = aiosqlite.Row
            await conn.executescript(db.SCHEMA)
            action = Action("sell", 5, "limit", 98, "swing_signal")
            assert (await shadow.evaluate(conn, "A", 2, action, CTX, {**SELL, "strength": .8}, NOW))["qty"] == 5
            await record(conn, 1, CTX, ts=NOW.timestamp() - 1800)
            assert (await shadow.evaluate(conn, "A", 2, action, CTX, SELL, NOW))["rule"] == "CONFIRMED_SELL"
            assert (await shadow.evaluate(conn, "A", 3, action, CTX, SELL, NOW))["qty"] == 0
            await record(conn, 3, CTX, ts=NOW.timestamp() - 7200)
            assert (await shadow.evaluate(conn, "A", 4, action, CTX, SELL, NOW))["qty"] == 0
    asyncio.run(run())


@pytest.mark.parametrize("kind,due", [
    ("THESIS_BREAK", None), ("RISK", None), ("UNKNOWN", None), ("ROTATION", "2026-12-28"),
    ("CAPACITY", "2026-12-30"),
])
def test_only_routine_rotation_can_wait_over_holidays(kind, due, monkeypatch):
    async def run():
        monkeypatch.setattr(shadow, "_removal", AsyncMock(return_value={"exit_type": kind, "candidates": []}))
        action = Action("sell", 5, "limit", 98, "excluded_liquidation")
        result = await shadow.evaluate(None, "A", 1, action, CTX, SELL, NOW)
        assert result.get("due") == due
        assert result["qty"] == (0 if due else 5)
    asyncio.run(run())


def test_realized_loss_reentry_and_forward_report_only_use_actual_fills():
    async def run():
        async with aiosqlite.connect(":memory:") as conn:
            conn.row_factory = aiosqlite.Row
            await conn.executescript(db.SCHEMA)
            iid = await db.create_order_intent(conn, 1, "A", "sell", 5, "limit", 98, "swing_signal")
            await conn.execute("UPDATE order_intents SET created_at=?", (NOW.timestamp() - 60,))
            await record(conn, 1, {**CTX, "kr_sell_shadow": {"rule": "WAIT_SELL", "qty": 0}}, iid)
            buy = Action("buy", 2, "limit", 103, "onboarding_tranche")
            assert await shadow.evaluate(conn, "A", 2, buy, CTX, SELL, NOW) is None
            assert (await shadow.report(conn, now=NOW))[0]["held"] == 0
            await db.record_rest_fill(conn, iid, 2, 98)
            await conn.execute("UPDATE fills SET filled_at=?", (NOW.timestamp(),))
            await record(conn, 2, {"price": 103}, ts=NOW.timestamp() + 1800)
            alt = await shadow.evaluate(conn, "A", 2, buy, {**CTX, "price": 103}, SELL, NOW)
            assert alt["rule"] == "WAIT_BUY" and alt["sell_price"] == 98
            await db.save_daily_bars(conn, "A", "domestic", [
                {"date": "2026-12-28", "close": 101}, {"date": "2027-01-04", "close": 91}])
            before = (await shadow.report(conn, now=NOW))[0]
            assert "d1" not in before and "next_cycle" not in before
            row = (await shadow.report(conn, now=datetime(2027, 1, 7, tzinfo=KST)))[0]
            assert row["held"] == 2 and row["d1"] == 6 and row["next_cycle"] == 10
            assert row["wait_d1"] == 6 and row["half_d1"] == 0
            assert "d3" not in row and "worst_5d" not in row
    asyncio.run(run())


def test_deferred_exit_and_replacement_are_priced_separately(monkeypatch):
    monkeypatch.setattr(shadow.settings, "BACKTEST_DEFAULT_FEE_PCT", .001)

    async def run():
        async with aiosqlite.connect(":memory:") as conn:
            conn.row_factory = aiosqlite.Row
            await conn.executescript(db.SCHEMA)
            iid = await db.create_order_intent(conn, 1, "A", "sell", 5, "limit", 100, "excluded_liquidation")
            alt = {"rule": "DEFER_EXIT", "qty": 0, "days": 1, "due": "2026-12-28", "candidates": ["B"]}
            await record(conn, 1, {"kr_sell_shadow": alt}, iid)
            await db.record_rest_fill(conn, iid, 5, 100)
            await db.save_daily_bars(conn, "A", "domestic", [{"date": "2026-12-28", "close": 98}])
            await db.save_daily_bars(conn, "B", "domestic", [
                {"date": "2026-12-24", "close": 200}, {"date": "2026-12-28", "close": 208}])
            row = (await shadow.report(conn, now=datetime(2026, 12, 29, tzinfo=KST)))[0]
            assert row["due_delta"] == -10 and row["due_after_fee"] == -9.99
            assert row["replacement_delta"] == 20 and "wait_d1" not in row
    asyncio.run(run())
