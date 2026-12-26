import asyncio
import json
import time
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
import pandas as pd

from core import db, meritz_overseas
from core.config import settings
from core.us_market import allocation as a, evolution, rebalance as rb


@pytest.fixture
def managed(tmp_path, monkeypatch):
    for name, value in dict(PROFILE_NAME="meritz", BROKER="meritz", IS_MOCK=False,
            US_MANAGED_ALLOCATION=True, US_THREE_SLEEVE_ENABLED=True, US_CORE_SGOV_ENABLED=False,
            DOMESTIC_ONLY=False,
            US_CORE_POSITION_CAP=.35, MAX_POSITION_PCT=.65, STOP_LOSS_PCT=.08,
            MAX_ORDER_NOTIONAL_USD=1000, ORDER_LEDGER_ENABLED=True, SHADOW_MODE=False,
            DB_PATH=str(tmp_path/"demo.db")).items():
        monkeypatch.setattr(settings,name,value)

    def run(fn):
        async def case():
            await db.init_db()
            c = await db.get_connection()
            try:
                for key in ("engine_running","ai_rebalance_scheduler_enabled","ai_rebalance_auto_apply"):
                    await db.set_state(c,key,"1")
                for sym,w in {"WMT":.3,"SCHD":.2,"SGOV":.3,"ANGX":.2}.items():
                    await db.add_portfolio_symbol(c,sym,"overseas","NASD")
                    pid = await db.propose_target_weight(c,sym,w,"user")
                    await db.decide_target_weight(c,pid,True)
                await fn(c)
            finally:
                await c.close()
        asyncio.run(case())
    return run


def test_rebalance_block_reporting(managed, monkeypatch):
    from core.portfolio_scheduler import PortfolioScheduler
    notify = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr("core.us_market.notifier.notify_rebalance_event", notify)
    @managed
    async def run(c):
        await db.set_state(c, "ledger_health", "ok")
        assert not await a.ledger_blocks(c)
        iid = await db.create_order_intent(c, await db.new_cycle(c), "SGOV", "buy",
                                           1, "limit", 100, "test", "overseas")
        await db.update_order_intent(c, iid, "SUBMITTED", "999")
        await c.execute("INSERT INTO ledger_holds VALUES('overseas','WMT','POSITION','test',0)")
        reasons = await a.ledger_blocks(c)
        assert len(reasons) == 2 and "SGOV" in reasons[0] and "WMT" in reasons[1]
        scheduler = PortfolioScheduler(None)
        for _ in range(2):
            await scheduler._report_us_block(c, ", ".join(reasons))
        notify.assert_awaited_once()
        await scheduler._report_us_block(c, "")
        assert not await db.get_state(c, "us_rebalance_block")


def test_completed_session_clock():
    def stamp(s):
        return datetime.fromisoformat(s).replace(tzinfo=a.NY).timestamp()
    last = stamp("2026-12-23T17:00")
    assert not a.rebalance_due(last, stamp("2026-12-24T12:59"),1)
    assert a.rebalance_due(last, stamp("2026-12-24T13:00"),1)
    assert not a.rebalance_due(last,stamp("2026-12-27T17:00"),2)
    assert a.rebalance_due(last,stamp("2026-12-28T16:00"),2)


def test_loss_and_cap(managed):
    assert a.risk_trim(14,123.18,127.515,3682.68,.35,.08)==(4,"US_CORE_CAP")
    assert a.risk_trim(14,92,100,3500,.35,.08)==(8,"US_CORE_LOSS_REDUCTION")
    assert a.risk_trim(1,91,100,3500,.35,.08)[0]==0

    @managed
    async def run(c):
        assert await a.buy_room(c,"WMT",92,100,1,3500,.30)==0
        assert await a.buy_room(c,"WMT",100,100,10,3500,.65)==2
        assert await a.buy_room(c,"AMZN",270,0,0,3659,.0692)==0
        assert await a.buy_room(c,"SGOV",100,101,8,3659,.378)==5


def test_rotation_atomic_and_no_reentry(managed,monkeypatch):
    rows=[dict(symbol=s,exchange="NASD",universe_tag="US_BIG_TECH",total_score=v,current_price=p)
          for s,v,p in [("WMT",31,120),("HIGH",98,999),("OLD",86,12),("NEW",82,55)]]
    monkeypatch.setattr("core.us_market.discovery.load_us_seed_candidates",lambda:rows)
    monkeypatch.setattr(meritz_overseas,"get_present_balance_krw",AsyncMock(return_value={"totals":{"tot_asst_amt":3600}}))

    @managed
    async def run(c):
        await db.add_portfolio_symbol(c,"OLD","overseas","NASD")
        await db.finish_symbol_removal(c,"OLD")
        await db.set_state(c,"us_evolution",json.dumps(dict(enabled=True,eval_days=7,update_days=14,
                                                          excluded=[],next_update=0,k=1)))
        async def tick(day):
            ts=datetime(2026,12,day,17,tzinfo=a.NY).timestamp()
            monkeypatch.setattr("core.us_market.client.get_us_daily_bars",
                                AsyncMock(return_value=pd.DataFrame({"date":[f"2026-12-{day:02d}"]})))
            await evolution.refresh_evolution(c,dict(scored_at=ts,candidates=rows,news_feed={"healthy":True}),
                                              ts,client=object())
        old=await db.get_active_target_weights(c)
        state=json.loads(await db.get_state(c,"us_evolution"))
        state["next_update"]=datetime(2026,12,14).toordinal()
        await db.set_state(c,"us_evolution",json.dumps(state))
        await tick(7)
        assert await db.get_active_target_weights(c)==old
        with monkeypatch.context() as m:
            m.setattr(rb,"save_us_core_anchor_weights",AsyncMock(side_effect=ValueError("interrupt")))
            with pytest.raises(ValueError):
                await tick(14)
        assert await db.get_active_target_weights(c)==old
        assert "WMT" in await db.get_portfolio_symbol_info(c)
        await tick(14)
        await tick(14)
        weights=await db.get_active_target_weights(c)
        assert weights==pytest.approx({"NEW":.08,"SGOV":.52,"SCHD":.2,"ANGX":.2})
        assert "WMT" not in await db.get_portfolio_symbol_info(c)
        assert len(await c.execute_fetchall("SELECT * FROM us_evolution_history"))==2
        assert not await a.pending(c)


def test_stale_snapshot_cannot_replace_targets(managed):
    @managed
    async def run(c):
        prior=await db.get_active_target_weights(c)
        with pytest.raises(ValueError):
            await a.apply_targets(c,prior,{},"REGIME")
        assert await db.get_active_target_weights(c)==prior
        new=await a.apply_targets(c,dict(prior,WMT=.4,SGOV=.2),prior,"REGIME")
        assert new["WMT"]==.35 and new["SGOV"]==pytest.approx(.25)
        assert sum(new.values())==pytest.approx(1)


def test_broker_route_and_duplicate_dispatch(managed,monkeypatch):
    async def quote(client,ex,sym):
        return {"last":0 if sym=="ANGX" and ex!="NYSE" else 100}
    monkeypatch.setattr(meritz_overseas,"get_price",quote)
    monkeypatch.setattr(meritz_overseas,"get_present_balance_krw",AsyncMock(return_value={
        "totals":{"tot_asst_amt":1000},"holdings":[
            dict(pdno=s,cblc_qty13=q,avg_unpr3=100) for s,q in [("WMT",3),("SCHD",2),("SGOV",3)]]}))
    monkeypatch.setattr(meritz_overseas,"get_buyable_cash",AsyncMock(return_value={
        "ovrs_ord_psbl_amt":200,"max_ord_psbl_qty":2}))
    monkeypatch.setattr("core.order_safety.live_block_reason",AsyncMock(return_value=None))
    monkeypatch.setattr("core.us_market.notifier.notify_rebalance_event",AsyncMock())
    send=AsyncMock(return_value={"ODNO":"112233"})
    monkeypatch.setattr(meritz_overseas,"order",send)

    @managed
    async def run(c):
        drift=await rb.analyze_us_portfolio_drift(c,object())
        plan=rb.build_us_rebalance_plan(drift)
        assert [(i.symbol,i.exchange,i.qty) for i in plan.items]==[("ANGX","NYSE",2)]
        result=await rb.execute_us_rebalance_plan(c,plan,object())
        assert result["submitted_count"]==1 and result["executed_count"]==0, result
        assert (await rb.execute_us_rebalance_plan(c,plan,object()))["status"]=="BLOCKED"
        assert send.await_count==1
        assert len(await c.execute_fetchall("SELECT * FROM ledger_dispatches"))==1
        await c.execute("UPDATE order_intents SET status='FILLED'")
        await c.commit()
        assert (await rb.execute_us_rebalance_plan(c,plan,object()))["submitted_count"]==0
        assert send.await_count==1


def test_engine_concentration_and_manual_owner(managed, monkeypatch):
    from core.engine import TradingEngine
    from core.risk import RiskManager
    @managed
    async def run(c):
        eng = TradingEngine()
        eng.conn, eng.risk = c, RiskManager(c)
        eng._resolve_overseas_price_and_exchange = AsyncMock(return_value=("NASD",{},123.18))
        eng._fetch_overseas_daily_df = AsyncMock(return_value=pd.DataFrame())
        eng._submit_exit_order_overseas = AsyncMock()
        args = (await db.new_cycle(c),"WMT","NASD",.3134,
                {"avg_unpr3":127.515,"cblc_qty13":14},3682.68,True)
        await eng._process_overseas_symbol(*args)
        sent = eng._submit_exit_order_overseas
        assert sent.await_count == 1
        assert sent.await_args.args[5] == 4 and sent.await_args.args[9] == "US_CORE_CAP"
        monkeypatch.setattr(db,"get_symbol_override_policy",AsyncMock(return_value={"disposal_owner":"MANUAL"}))
        await eng._process_overseas_symbol(*args)
        assert sent.await_count == 1


def test_scheduler_regular_session_only_and_ws(managed,monkeypatch):
    from types import SimpleNamespace
    from core.portfolio_scheduler import PortfolioScheduler
    monkeypatch.setattr(settings,"ENABLE_WEBSOCKET",True)
    notify = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr("core.us_market.notifier.notify_rebalance_event", notify)
    monkeypatch.setattr("core.us_market.discovery.score_us_discovery_universe",AsyncMock(return_value={}))
    monkeypatch.setattr(evolution,"refresh_evolution",AsyncMock())
    status={"is_regular_open":False}
    monkeypatch.setattr("core.us_market.client.get_us_market_status",lambda:status)
    monkeypatch.setattr(rb,"analyze_us_portfolio_drift",AsyncMock(return_value={}))
    monkeypatch.setattr(rb,"build_us_rebalance_plan",lambda d:SimpleNamespace(
        status="READY",items=[object()],trigger_type="CASH_INFLOW"))
    send=AsyncMock(return_value={"status":"ok"})
    monkeypatch.setattr(rb,"execute_us_rebalance_plan",send)
    @managed
    async def run(c):
        await db.set_state(c,"ledger_health","ok")
        await db.set_state(c,"us_3sleeve_last_regime_check_at",str(time.time()))
        sched=PortfolioScheduler(object())
        await sched._tick()
        status["is_regular_open"]=True
        await sched._tick()
        assert send.await_count==0
        assert not await db.get_state(c,"last_rebalance_trigger_check_at")
        sched.ws_connected=lambda:True
        await c.execute("INSERT INTO ledger_holds VALUES('overseas','SGOV','POSITION','test',0)")
        await c.commit()
        await sched._tick()
        assert not send.await_count and "SGOV" in notify.await_args.kwargs["summary"]
        await c.execute("DELETE FROM ledger_holds WHERE symbol='SGOV'")
        await c.commit()
        await sched._tick()
        await sched._tick()
        assert send.await_count==1
        assert not await db.get_state(c, "us_rebalance_block")
