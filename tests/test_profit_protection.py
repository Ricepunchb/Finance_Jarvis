import asyncio
from datetime import date, datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import aiosqlite
import pytest

from core import db, profit_protection as pp
from core.config import settings
from core.exit_guard import ExitDecision
from core.us_market.strategy import get_active_us_three_sleeve_config


@pytest.mark.parametrize("us", [False,True])
def test_actual_fill_only_and_local_holiday(monkeypatch,us):
    monkeypatch.setattr(settings,"PROFIT_REBUY_PAUSE",True)
    day = datetime(2026,12,24,11,tzinfo=ZoneInfo("America/New_York" if us else "Asia/Seoul"))
    assert pp.blocked_through(day.date(),us) == date(2026,12,28)

    async def run():
        async with aiosqlite.connect(":memory:") as c:
            await c.executescript("""
                CREATE TABLE order_intents(intent_id,market,symbol,side,reason);
                CREATE TABLE fills(intent_id,filled_at,qty);
            """)
            await c.execute("INSERT INTO order_intents VALUES(1,?,'A','sell',?)",
                            ("overseas" if us else "domestic",pp.INCOME_TP if us else pp.TP))
            assert not await pp.buy_block(c,"A",us,day.timestamp())
            await c.execute("INSERT INTO fills VALUES(1,?,1)",(day.timestamp(),))
            assert await pp.buy_block(c,"A",us,day.replace(day=28).timestamp())
            assert not await pp.buy_block(c,"B",us,day.timestamp())
            assert not await pp.buy_block(c,"A",us,day.replace(day=29).timestamp())
    asyncio.run(run())


def test_persisted_floor_resets_after_fill_or_reentry(monkeypatch):
    monkeypatch.setattr(settings,"PROFIT_RATCHET",True)
    monkeypatch.setattr(settings,"PROFIT_TREND_LOCK",False)

    async def run():
        async with aiosqlite.connect(":memory:") as c:
            c.row_factory = aiosqlite.Row
            await c.executescript(db.SCHEMA)
            pos = {"entry_opened_at":1}
            async def check(p,up):
                return await pp.apply(c,"A",pos,None,100,111,p,.05,up,.5)
            assert not await check(111,False)
            assert (await check(104,True)).reason == pp.TP
            monkeypatch.setattr(pp,"last_profit_fill",AsyncMock(return_value=5.))
            assert not await check(104,True)
            assert not await check(111,False)
            pos["entry_opened_at"] = 6
            assert not await check(104,True)
    asyncio.run(run())


def test_trend_only_and_stop_priority():
    for up in (True,None):
        assert pp.protect(None,100,104,101,.06,up,.5,tighten=True)[0] is None
    assert pp.protect(None,100,104,101,.06,False,.5,tighten=True)[0].sell_ratio == .5
    stop = ExitDecision("STOP_LOSS")
    assert pp.protect(stop,100,110,93,.05,False,.5,tighten=True)[0] is stop
    assert pp.protect(None,100,104,101,.06,False,.5) == (None,0.)


def test_us_core_and_income_preserve_special_rules():
    cfg = get_active_us_three_sleeve_config()
    assert not pp.protect(None,100,115,103,.03,False,.15,core=cfg,tighten=True)[0]
    assert not pp.protect(None,100,135,104,.03,False,.15,core=cfg,tighten=True)[0]
    dec,_ = pp.protect(None,100,135,110,.03,False,.15,core=cfg,tighten=True)
    assert dec.sell_ratio == .15
    dec,_ = pp.protect(None,100,107,102,None,False,1,income=cfg,tighten=True)
    assert dec.reason == pp.INCOME_TP and dec.sell_ratio == 1
    nav = ExitDecision("INCOME_NAV_BREAK")
    assert pp.protect(nav,100,107,102,None,False,1,income=cfg,tighten=True)[0] is nav


@pytest.mark.parametrize("us", [False,True])
def test_extra_scan_only_evaluates_holdings(monkeypatch,us):
    from core import engine as e
    monkeypatch.setattr(settings,"BROKER","meritz" if us else "kis")
    engine = e.TradingEngine()
    engine.conn = object()
    engine.risk = AsyncMock()
    engine.risk.is_kill_switch_active.return_value = False
    for name in ("_is_krx_open_now","_is_us_market_open_now","_is_market_open"):
        monkeypatch.setattr(e,name,lambda *args:True)
    monkeypatch.setattr(e,"get_effective_domestic_only",AsyncMock(return_value=False))
    for name,value in [("get_active_target_weights",{"A":.1}),("get_position",{"qty":1}),
                       ("get_portfolio_symbol_info",{}),("new_cycle",7)]:
        monkeypatch.setattr(db,name,AsyncMock(return_value=value))
    bal = {"summary":{"nass_amt":1000},"totals":{"tot_asst_amt":1000},
           "holdings":[{"pdno":"A","hldg_qty":1,"cblc_qty13":1,"ovrs_excg_cd":"NASD"},{"pdno":"B"}]}
    monkeypatch.setattr(e.kis_domestic,"get_balance",AsyncMock(return_value=bal))
    monkeypatch.setattr(e.meritz_overseas,"get_present_balance_krw",AsyncMock(return_value=bal))
    handler = AsyncMock()
    monkeypatch.setattr(engine,"_process_overseas_symbol" if us else "_process_symbol",handler)
    asyncio.run(engine._scan_profits())
    assert handler.await_count == 1 and handler.await_args.kwargs["profit_only"]
    engine.risk.is_kill_switch_active.return_value = True
    asyncio.run(engine._scan_profits())
    assert handler.await_count == 1
