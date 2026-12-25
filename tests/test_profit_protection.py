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


def test_domestic_add_limit_prevents_same_price_exit(monkeypatch):
    monkeypatch.setattr(settings, "PROFIT_TREND_LOCK", True)
    args = (68800, 77400, 74500, 74500, .04755513, False)
    assert pp.domestic_add_limit(1, 3, *args) == 2
    assert pp.domestic_add_limit(1, 2, *args) == 2
    assert pp.domestic_add_limit(3, 1, 72600, *args[1:]) == 0
    assert pp.domestic_add_limit(0, 3, *args) == 3
    assert pp.domestic_add_limit(1, 3, *args[:-1], True) == 3
    monkeypatch.setattr(settings, "PROFIT_TREND_LOCK", False)
    assert pp.domestic_add_limit(1, 3, *args) == 3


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


def test_peak_starts_after_entry_or_partial_fill(monkeypatch):
    now = datetime(2026, 12, 23, 11, 15, tzinfo=pp.KST)
    prev = now.replace(day=22).timestamp()
    today = now.replace(hour=11, minute=11, second=25).timestamp()
    quote = {"stck_prpr": "155800", "stck_hgpr": "161000"}
    bars = AsyncMock(return_value=[
        {"stck_bsop_date": day, "stck_cntg_hour": t, "stck_hgpr": high}
        for day, t, high in [("20261222", "140000", "160500"), ("20261223", "111100", "161000"),
                             ("20261223", "111200", "156000")]
    ])
    monkeypatch.setattr(pp.kis_domestic, "get_minute_chart_today", bars)
    monkeypatch.setattr(pp, "last_profit_fill", AsyncMock(return_value=today))

    async def run():
        pos = {"entry_opened_at": prev}
        async def high():
            return await pp.domestic_high(None, None, "010120", pos, quote, now)
        assert await high() == 161000
        bars.assert_not_awaited()
        pos["partial_tp_taken"] = True
        assert await high() == 156000
        pos.update(partial_tp_taken=False, entry_opened_at=today)
        assert await high() == 156000
    asyncio.run(run())


def test_domestic_five_minute_exit_without_llm(monkeypatch):
    from core import engine as e
    from core.war_room import policy
    for name, value in dict(BROKER="kis", PROFILE_NAME="real", PROFIT_TREND_LOCK=True,
                            PROFIT_FAST_SCAN=True, PROFIT_RATCHET=False).items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(e, "_is_krx_open_now", lambda: True)
    engine = e.TradingEngine()
    engine.risk = AsyncMock()
    engine.risk.is_kill_switch_active.return_value = False
    engine.llm_provider = AsyncMock()
    engine._load_daily_df = AsyncMock()
    engine._submit_exit_order = AsyncMock()
    monkeypatch.setattr(e.indicators, "compute_atr_pct", lambda *_: .054)
    monkeypatch.setattr(e.indicators, "compute_technical_signal", lambda _: {"is_uptrend":False})
    monkeypatch.setattr(policy, "load_active_war_room_policy", AsyncMock(return_value=policy.WarRoomTradingPolicy()))
    monkeypatch.setattr(e.kis_domestic, "get_vi_status", AsyncMock(return_value=[]))
    quote = {"stck_prpr": "155800", "stck_hgpr": "161000"}
    monkeypatch.setattr(e.kis_domestic, "get_price", AsyncMock(return_value=quote))
    llm = AsyncMock()
    monkeypatch.setattr(e.news_sentiment, "get_symbol_sentiment", llm)

    async def run():
        async with aiosqlite.connect(":memory:") as c:
            c.row_factory = aiosqlite.Row
            await c.executescript(db.SCHEMA)
            await db._migrate_add_missing_columns(c)
            engine.conn = c
            await c.execute("INSERT INTO positions(symbol,qty,avg_price,peak_price_since_entry,"
                            "entry_opened_at,currency,last_synced_at) VALUES('010120',1,154300,158600,1,'KRW',1)")
            h = {"pdno":"010120","hldg_qty":"1","pchs_avg_pric":"154300"}
            monkeypatch.setattr(e.kis_domestic, "get_balance", AsyncMock(return_value={
                "summary":{"nass_amt": 2000000}, "holdings":[h]}))
            await engine._scan_profits()
            assert engine._submit_exit_order.await_args.args[4:8] == (1,155800,154300,pp.TP)
            assert (await db.get_position(c, "010120"))["peak_price_since_entry"] == 161000
            for px in ("161000", "154300", "140000"):
                quote["stck_prpr"] = px
                await engine._scan_profits()
            engine._submit_exit_order.assert_awaited_once()
            llm.assert_not_awaited()
    asyncio.run(run())


def test_domestic_bid_net_of_costs_and_manual_override(monkeypatch):
    from core import engine as e
    monkeypatch.setattr(settings, "PROFIT_FAST_SCAN", True)
    monkeypatch.setattr(settings, "IS_MOCK", False)
    monkeypatch.setattr(e, "is_krx_etf", lambda _: False)
    engine = e.TradingEngine()
    engine._log_no_op = AsyncMock()
    engine._confirmed_exit_quantity = AsyncMock(return_value=1)
    book = AsyncMock(return_value={"bidp1":"154500"})
    policy = AsyncMock(return_value=None)
    monkeypatch.setattr(db, "get_symbol_override_policy", policy)
    monkeypatch.setattr(e.kis_domestic, "get_asking_price", book)
    monkeypatch.setattr(db, "create_order_intent", AsyncMock(return_value="id"))
    monkeypatch.setattr(db, "update_order_intent", AsyncMock())
    monkeypatch.setattr(db, "log_decision", AsyncMock())
    send = AsyncMock(return_value={"ODNO":"1"})
    monkeypatch.setattr(e, "guarded_send", send)

    async def run():
        async def submit():
            return await engine._submit_exit_order(1, "010120", .1, .1, 1, 155000, 154300, pp.TP, {})
        assert not await submit()
        book.return_value = {"bidp1":"154900"}
        policy.return_value = {"disposal_owner":"MANUAL"}
        assert not await submit()
        send.assert_not_awaited()
        policy.return_value = None
        assert await submit()
        send.assert_awaited_once()
        assert send.await_args.args[-3:] == ("sell", 1, None)
    asyncio.run(run())


def test_five_minute_cadence_includes_regular_cycle(monkeypatch):
    from types import SimpleNamespace
    from core import engine as e
    monkeypatch.setattr(settings, "PROFIT_FAST_SCAN", True)
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(e, "time", SimpleNamespace(monotonic=lambda: clock.now))
    engine = e.TradingEngine()
    events = []

    async def regular():
        events.append(("regular", clock.now))
        if clock.now == 1800:
            engine._stop_event.set()
        clock.now += 25

    async def scan():
        events.append(("scan", clock.now))
        assert engine._cycle_lock.locked()
        clock.now += 12

    async def wait_for(coro, delay):
        if engine._stop_event.is_set():
            return await coro
        coro.close()
        clock.now += delay
        assert clock.now <= 1800
        raise asyncio.TimeoutError

    monkeypatch.setattr(e, "asyncio", SimpleNamespace(wait_for=wait_for, TimeoutError=asyncio.TimeoutError))
    engine._run_one_cycle = regular
    engine._scan_profits = scan
    asyncio.run(engine._run_loop())
    assert events == [("regular", 0), *(("scan", t) for t in range(300, 1800, 300)), ("regular", 1800)]
