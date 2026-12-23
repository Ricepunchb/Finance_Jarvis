import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import aiosqlite
import pandas as pd
import pytest

from core import db, engine as e, profit_protection as pp
from core.config import settings
from core.us_market import strategy
from core.war_room import policy


def bar(end, high):
    korea = end.astimezone(pp.KST)
    return dict(kymd=korea.strftime("%Y%m%d"), khms=korea.strftime("%H%M%S"), high=high)


@pytest.mark.parametrize("month", [7, 12])
def test_us_high_only_completed_regular_bars_after_fill(month):
    opening = datetime(2026, month, 22, 9, 30, tzinfo=pp.NY)
    now = opening + timedelta(hours=2)
    bars = [bar(opening, 200), bar(opening + timedelta(minutes=1), 199),
            bar(now - timedelta(days=1), 210), bar(now, "bad"), bar(now, 108),
            bar(now + timedelta(minutes=1), 220)]
    assert pp.us_bar_high(bars, opening + timedelta(seconds=10), now) == 108
    close = datetime(2026, 12, 24, 13, tzinfo=pp.NY)
    assert pp.us_bar_high([bar(close, 100), bar(close + timedelta(minutes=1), 200)],
                          close - timedelta(hours=2), close + timedelta(hours=1)) == 100


def test_session_high_falls_back_to_post_entry_minutes(monkeypatch):
    now = datetime(2026, 12, 22, 10, 10, tzinfo=pp.NY)
    df = pd.DataFrame([{"date":pd.Timestamp("2026-12-22"), "high":150}])
    minutes = AsyncMock(return_value=[bar(now - timedelta(minutes=35), 150), bar(now, 106)])
    monkeypatch.setattr(e.meritz_overseas, "get_minute_chart", minutes)

    async def run():
        async def get(start):
            return await pp.us_session_high(None, "NYSE", "A", start.timestamp(), now, df, 104)
        before = now - timedelta(days=1)
        assert await get(before) == 150
        minutes.assert_not_awaited()
        assert await get(now - timedelta(minutes=30)) == 106
        df.loc[0, "date"] = pd.Timestamp("2026-12-21")
        df.loc[0, "high"] = 199
        assert await get(before) == 150
        assert minutes.await_count == 2
    asyncio.run(run())


def test_partial_trim_and_total_return_peak():
    entry = datetime(2026, 12, 18, 11, tzinfo=pp.NY).timestamp()
    trim = datetime(2026, 12, 22, 10, tzinfo=pp.NY).timestamp()

    async def run():
        async with aiosqlite.connect(":memory:") as c:
            c.row_factory = aiosqlite.Row
            await c.executescript(db.SCHEMA)
            await db._migrate_add_missing_columns(c)
            cycle = await db.new_cycle(c)
            iid = await db.create_order_intent(c, cycle, "WMT", "sell", 4, "limit", 120,
                                               "US_CORE_CAP", market="overseas", partial_exit=True)
            pos = dict(entry_opened_at=entry, partial_tp_taken=True)
            assert await pp.us_segment_start(c, "WMT", pos) is None
            await c.execute("INSERT INTO fills(intent_id,qty,price,filled_at,source) VALUES(?,4,122,?,'WS')",
                            (iid, trim))
            assert await pp.us_segment_start(c, "WMT", pos) == trim
    asyncio.run(run())
    df = pd.DataFrame(dict(date=pd.to_datetime(["2026-12-18", "2026-12-21", "2026-12-22"]),
                           close=[100, 140, 99], adj_close=[98, 140, 99]))
    snap = strategy.compute_income_tr_prices(100, 99, 105, df, entry_opened_at=entry,
                                             segment_start=trim, session_high=105)
    assert snap["peak_tr_price"] == pytest.approx(105 / .98)
    assert snap["current_tr_price"] == pytest.approx(99 / .98)


def test_us_limit_protects_total_return_after_fees():
    assert pp.us_profit_limit(110, 107.8, 100, 1, .00015) == 107.8
    assert pp.us_profit_limit(100.5, 98.49, 100, 1, .00015) == 100.04
    assert pp.us_profit_limit(100.02, 98, 100, 1, .00015) is None
    assert pp.us_profit_limit(98, 96, 100, 1.03, .00015) == 97.12
    assert pp.us_profit_limit(.95, .931, .94, 1, .00015) == .9403


def test_meritz_fast_scan_core_exit_and_safety(monkeypatch):
    for name, value in dict(BROKER="meritz", US_THREE_SLEEVE_ENABLED=True, DOMESTIC_ONLY=False,
                            US_MANAGED_ALLOCATION=True, PROFIT_FAST_SCAN=True, SHADOW_MODE=False,
                            EXECUTION_MODE="off", ORDER_LEDGER_ENABLED=True).items():
        monkeypatch.setattr(settings, name, value)
    engine = e.TradingEngine()
    engine.risk = AsyncMock()
    engine.risk.is_kill_switch_active.return_value = False
    engine.llm_provider = AsyncMock()
    engine._fetch_overseas_daily_df = AsyncMock()
    monkeypatch.setattr(e, "_is_us_market_open_now", lambda: True)
    monkeypatch.setattr(e, "get_effective_domestic_only", AsyncMock(return_value=False))
    monkeypatch.setattr(pp, "us_session_high", AsyncMock(return_value=130))
    monkeypatch.setattr(e.indicators, "compute_technical_signal", lambda _: {"is_uptrend":False})
    monkeypatch.setattr(e.indicators, "compute_atr_pct", lambda *_: .02)
    monkeypatch.setattr(strategy, "evaluate_us_live_symbol_signal", lambda *a, **kw: {})
    monkeypatch.setattr(policy, "load_active_war_room_policy", AsyncMock(return_value=policy.WarRoomTradingPolicy()))
    monkeypatch.setattr(e.meritz_overseas, "get_price", AsyncMock(return_value={"last":110}))
    monkeypatch.setattr(e.meritz_overseas, "sellable_qty", AsyncMock(return_value=20))
    holdings = [dict(pdno=s, ovrs_excg_cd="NASD", avg_unpr3="100", cblc_qty13="20")
                for s in ("AAPL", "SGOV")]
    balance = dict(holdings=holdings, totals={"tot_asst_amt":10000})
    monkeypatch.setattr(e.meritz_overseas, "get_present_balance_krw", AsyncMock(return_value=balance))
    sender = AsyncMock(return_value={"ODNO":"1"})
    monkeypatch.setattr(e, "guarded_send", sender)

    async def run():
        async with aiosqlite.connect(":memory:") as c:
            c.row_factory = aiosqlite.Row
            await c.executescript(db.SCHEMA)
            await db._migrate_add_missing_columns(c)
            engine.conn = c
            for h in holdings:
                await c.execute("INSERT INTO positions(symbol,qty,avg_price,currency,last_synced_at,"
                                "entry_opened_at,peak_price_since_entry) VALUES(?,20,100,'USD',1,1,110)",
                                (h["pdno"],))
            await c.execute("INSERT INTO active_target_weights VALUES('AAPL',.2,1,1)")
            await c.execute("INSERT INTO ledger_holds VALUES('overseas','AAPL','POSITION','test',1)")
            await engine._scan_profits()
            sender.assert_not_awaited()
            await c.execute("DELETE FROM ledger_holds")
            await engine._scan_profits()
            await engine._scan_profits()
            sender.assert_awaited_once()
            assert sender.await_args.args[-4:] == ("AAPL","sell",3,107.8)
            assert (await db.get_position(c, "AAPL"))["peak_price_since_entry"] == 130
            assert not engine.llm_provider.mock_calls
            assert (await c.execute_fetchall("SELECT reason FROM order_intents"))[0][0] == pp.TP
    asyncio.run(run())
