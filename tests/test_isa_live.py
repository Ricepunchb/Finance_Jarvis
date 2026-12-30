import asyncio
import time
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import db, isa_live as live
from core.config import settings
from core.isa_growth import GRID, LEGACY, etf_mix
from core.risk import RiskManager
from scripts import isa_walk_forward as wf


def test_grid_and_frozen_selection(monkeypatch):
    for us in GRID:
        w = etf_mix(us)
        assert sum(w.values()) == pytest.approx(.85)
        assert w["360750"] + w["379800"] == pytest.approx(us / 140)
        assert max(w.values()) <= .30
    assert live.TARGET == etf_mix(35)
    assert live.first_session(date(2027, 1, 1)) == date(2027, 1, 4)

    def fit(history, weights, end, **kw):
        assert end == "2025-12" and history == [("2025-12-30", {})]
        return {"cagr": weights["379810"], "mdd": -10}, [], []

    monkeypatch.setattr(wf, "simulate", fit)
    best, _ = wf.rank([("2025-12-30", {}), ("2026-01-02", {})], 2026)
    assert best == 80


def test_cash_is_conservative():
    summary = dict(nass_amt="529190", scts_evlu_amt="529060", dnca_tot_amt="27580",
                   prvs_rcdl_excc_amt="130")
    assert live.free_cash(summary, {"s": dict(hldg_qty="1", evlu_amt="529060")}) == 130
    with pytest.raises(ValueError):
        live.free_cash(summary, {})


@pytest.fixture
def run(tmp_path, monkeypatch):
    for key, val in dict(DB_PATH=str(tmp_path / "isa.db"), PROFILE_NAME="isa", BROKER="kis",
                         DOMESTIC_ONLY=True, MAX_POSITION_PCT=.30, ORDER_LEDGER_ENABLED=True).items():
        monkeypatch.setattr(settings, key, val)

    async def setup(test):
        await db.init_db()
        conn = await db.get_connection()
        try:
            for s, w in LEGACY.items():
                proposal = await db.propose_target_weight(conn, s, w, "seed")
                await db.decide_target_weight(conn, proposal, True)
            for k, v in dict(engine_running="0", ledger_health="ok", ledger_heartbeat=str(time.time()),
                             ai_rebalance_auto_apply="1", ai_rebalance_scheduler_enabled="1").items():
                await db.set_state(conn, k, v)
            await test(conn)
        finally:
            await conn.close()

    return lambda case: asyncio.run(setup(case))


def test_activation_interlocks_and_isolation(run, monkeypatch):
    async def case(c):
        await db.set_state(c, "engine_running", "1")
        with pytest.raises(RuntimeError):
            await live.activate(c)
        assert await db.get_active_target_weights(c) == LEGACY
        await db.set_state(c, "engine_running", "0")
        await live.activate(c)
        assert await live.enabled(c)
        assert await db.get_state(c, "ai_rebalance_auto_apply") == "0"
        assert await db.get_state(c, "ai_rebalance_scheduler_enabled") == "0"
        assert await db.get_active_target_weights(c) == {**dict.fromkeys(LEGACY, 0.), **live.TARGET}
        assert not await db.get_unresolved_intents(c)
        monkeypatch.setattr(settings, "PROFILE_NAME", "real")
        assert not await live.enabled(c)
    run(case)


def test_first_day_guarded_limit_and_no_duplicate(run, monkeypatch):
    async def case(c):
        await live.activate(c)
        engine = SimpleNamespace(conn=c, risk=RiskManager(c), client=None, _stop_event=asyncio.Event(),
                                 _orders_submitted_in_cycle=0)
        cycle = await db.new_cycle(c)
        when = datetime(2027, 1, 4, 10, 15, tzinfo=live.KST)
        clock = SimpleNamespace(now=lambda tz: when, fromtimestamp=lambda *_: when,
                                combine=datetime.combine, strptime=datetime.strptime)
        monkeypatch.setattr(live, "datetime", clock)
        for key, val in dict(get_daily_chart=[dict(stck_bsop_date="20261230", stck_clpr="20000")],
                             get_cancelable_orders=[], get_vi_status=[],
                             get_price=dict(acml_vol="30000", temp_stop_yn="N"),
                             get_asking_price=dict(bidp1="19995", askp1="20000", aspr_acpt_hour="101500"),
                             get_buyable_cash=dict(nrcvb_buy_qty="10")).items():
            monkeypatch.setattr(live.kis_domestic, key, AsyncMock(return_value=val))
        send = AsyncMock(return_value={"ODNO": "101"})
        monkeypatch.setattr(live, "guarded_send", send)
        b = dict(summary=dict(nass_amt=526900, scts_evlu_amt=0, dnca_tot_amt=526900,
                              prvs_rcdl_excc_amt=526900))
        await live.run_month(engine, cycle, b, {}, False)
        assert not send.called
        await db.set_state(c, "kill_switch_active", "1")
        await live.run_month(engine, cycle, b, {}, True)
        assert not send.called
        await db.set_state(c, "kill_switch_active", "0")
        await live.run_month(engine, cycle, b, {}, True)
        await live.run_month(engine, cycle, b, {}, True)
        send.assert_awaited_once()
        row, = await db.get_unresolved_intents(c)
        assert row["order_type"] == "limit" and row["price"] == 20000
        assert row["symbol"] in live.TARGET and 0 < row["qty"] <= 7
        assert row["status"] == "SUBMITTED" and row["side"] == "buy"
    run(case)


def test_no_legacy_sell_or_credit_for_empty_cash(run, monkeypatch):
    async def case(c):
        await live.activate(c)
        engine = SimpleNamespace(conn=c, risk=RiskManager(c), client=None, _stop_event=asyncio.Event())
        monkeypatch.setattr(live, "datetime", SimpleNamespace(
            now=lambda tz: datetime(2027, 1, 4, 10, 15, tzinfo=tz)))
        b = dict(summary=dict(nass_amt=529190, scts_evlu_amt=529060, dnca_tot_amt=27580,
                              prvs_rcdl_excc_amt=130))
        h = {"088980": dict(hldg_qty=21, evlu_amt=529060)}
        await live.run_month(engine, await db.new_cycle(c), b, h, True)
        assert not await db.get_unresolved_intents(c)
    run(case)
