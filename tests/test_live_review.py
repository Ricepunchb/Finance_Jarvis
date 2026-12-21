import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from core import db, reconciliation, order_safety, kis_domestic
from core.config import settings
from core.engine import TradingEngine
from core.ledger.model import trading_day
from core.ledger.reconcile import audit_day
from core.ledger.store import rows
from core.us_market import rebalance as rb


def test_partial_balance_and_ambiguous_order(initialized_account, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "IS_MOCK", False)
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", True)
    monkeypatch.setattr(settings, "I_UNDERSTAND_REAL_MONEY_RISK", True)
    monkeypatch.setattr("core.utils.krx_calendar.is_krx_market_open_now", lambda: True)

    async def check():
        c = await db.get_connection()
        try:
            await db.set_state(c, "engine_running", "1")
            await db.upsert_position(c, "XYZ", 10, 100)
            e = TradingEngine()
            e.client, e.conn, e.risk = AsyncMock(), c, AsyncMock()
            e.client.request.side_effect = [
                {"rt_cd": "0", "output1": [], "output2": [{}], "_resp_headers": {"tr_cont": "M"}},
                {"rt_cd": "0", "output": {"ord_psbl_qty": "0"}},
                {"rt_cd": "0", "output": {"ord_psbl_qty": "2"}},
                {"rt_cd": "1", "msg_cd": "HTTP_502", "msg1": "bad gateway", "_http_status": 502},
            ]
            await reconciliation.reconcile_positions(e.client, c)
            assert (await db.get_positions(c))["XYZ"]["qty"] == 10
            async def sell():
                return await e._submit_exit_order(await db.new_cycle(c), "XYZ", 0, .05, 3, 98, 103, "STOP_LOSS", {})
            assert not await sell()
            assert e.client.request.await_count == 2
            with pytest.raises(order_safety.TradingHalted):
                await sell()
            assert e.client.request.await_args.kwargs["data"]["ORD_QTY"] == "2"
            assert (await db.get_unresolved_intents(c))[0]["status"] == "UNKNOWN"
            await audit_day(c, "domestic", trading_day(time.time(), "domestic"), [
                dict(odno="1", pdno="XYZ", sll_buy_dvsn_cd="01", ord_qty=2, tot_ccld_qty=2, tot_ccld_amt=196)])
            assert not await rows(c, "SELECT * FROM broker_orders WHERE intent_id IS NULL")
            assert await rows(c, "SELECT 1 FROM ledger_holds")
            with pytest.raises(db.StaleTargetError):
                await db.create_order_intent(c, await db.new_cycle(c), "XYZ", "sell", 2, "market", None, "test")
        finally:
            await c.close()
    asyncio.run(check())


def test_rebalance_guards_and_verified_empty(initialized_account, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    async def check():
        c = await db.get_connection()
        try:
            await db.upsert_position(c, "XYZ", 7, 100, "USD")
            plan = rb.USRebalancePlan(trigger_type="MANUAL", total_equity_usd=100, available_usd=0, items=[
                rb.USRebalanceItem(symbol="XYZ", action="SELL", qty=1, estimated_price=100,
                    estimated_amount_usd=100, reason="test", pre_weight=1, post_weight=0)])
            with patch("core.meritz_overseas.order", new_callable=AsyncMock) as send:
                assert (await rb.execute_us_rebalance_plan(c, plan, object(), False))["status"] == "BLOCKED"
                send.assert_not_called()
            with patch("core.meritz_overseas.get_present_balance_krw", AsyncMock(return_value={"holdings": [], "totals": {}})), \
                 patch("core.meritz_overseas.get_buyable_cash", AsyncMock(return_value={"ovrs_ord_psbl_amt": 0})), \
                 patch.object(rb, "get_us_quote", AsyncMock(return_value={"price": 100})):
                d = await rb.analyze_us_portfolio_drift(c, client=object(), target_weights={"XYZ": 1.0})
                assert d["total_equity_usd"] == 0
                assert d["positions"][0].qty == 0
                assert rb.build_us_rebalance_plan(d).status == "BLOCKED"
        finally:
            await c.close()
    asyncio.run(check())


def test_paginated_balance_and_parallel_read():
    from core.ledger import service

    async def check():
        client = AsyncMock()
        client.request.side_effect = [
            {"rt_cd": "0", "output1": [{"pdno": "A", "hldg_qty": 1}],
             "ctx_area_nk100": "next", "_resp_headers": {"Tr_Cont": "F"}},
            {"rt_cd": "0", "output1": [{"pdno": "B", "hldg_qty": 2}], "output2": [{}]},
        ]
        balance = await kis_domestic.get_balance(client, strict=True)
        assert [i["pdno"] for i in balance["holdings"]] == ["A", "B"]
        assert client.request.await_args.kwargs["params"]["CTX_AREA_NK100"] == "next"
        assert client.request.await_args.kwargs["headers"]["tr_cont"] == "N"
        with patch.object(kis_domestic, "get_daily_ccld", AsyncMock(return_value=[])) as fetch:
            async def poll():
                return await service.fetch_day(client, "domestic", "20261218")
            await asyncio.gather(poll(), poll())
            fetch.assert_awaited_once()
            await poll()
            assert fetch.await_count == 2
    asyncio.run(check())


def test_manual_is_separate_and_replay_safe(initialized_account, monkeypatch):
    from core import analytics
    from core.ledger import service
    monkeypatch.setattr(settings, "BROKER", "kis")

    async def check():
        c = await db.get_connection()
        try:
            day = trading_day(time.time(), "domestic")
            await db.upsert_position(c, "005930", 3, 100)
            record = dict(odno="123", pdno="005930", sll_buy_dvsn_cd="01", ord_qty=3,
                          tot_ccld_qty=3, tot_ccld_amt=270, ord_tmd="101500")
            for _ in range(2):
                await audit_day(c, "domestic", day, [record])
                await service.snapshot(c, "domestic", {}, positions={})
                a = await analytics.build_realized(c, "2020-01-01", "2100-01-01")
                assert len(a["trades"]) == 1
                assert a["trades"][0]["reason"] == "계좌주 수동 매매"
                assert a["manual_pnl_krw"] == a["month_total_krw"] == -30
                assert a["agent_pnl_krw"] == 0
                assert not await rows(c, "SELECT * FROM positions WHERE qty>0")
                assert not await rows(c, "SELECT * FROM order_intents")
        finally:
            await c.close()
    asyncio.run(check())


@pytest.mark.parametrize("mock,amount,correct", [(True, 302, True), (False, 302, False), (True, 303, False)])
def test_truncated_legacy_avg_only_for_verified_mock(initialized_account, monkeypatch, mock, amount, correct):
    monkeypatch.setattr(settings, "IS_MOCK", mock)

    async def check():
        c = await db.get_connection()
        try:
            iid = await db.create_order_intent(c, await db.new_cycle(c), "XYZ", "buy", 3, "limit", 110, "test")
            await db.update_order_intent(c, iid, "FILLED", "012")
            await db.record_rest_fill(c, iid, 3, 100)
            rec = dict(odno="12", pdno="XYZ", sll_buy_dvsn_cd="02", ord_qty=3,
                       tot_ccld_qty=3, tot_ccld_amt=amount, avg_prvs="100")
            for _ in range(2):
                await audit_day(c, "domestic", trading_day(time.time(), "domestic"), [rec])
            assert bool(await rows(c, "SELECT * FROM ledger_holds")) != correct
            assert len(await rows(c, "SELECT * FROM ledger_amounts")) == int(correct)
            assert (await rows(c, "SELECT price FROM fills"))[0][0] == 100
            fill = (await db.list_fills_for_intents(c, [iid]))[0]
            assert fill["price"] * 3 == pytest.approx(amount if correct else 300)
        finally:
            await c.close()
    asyncio.run(check())


def test_partial_cancel_and_headline_repeat(initialized_account, monkeypatch):
    from core import insights
    from core.risk import RiskManager
    monkeypatch.setattr(settings, "INSIGHT_ENABLED", True)
    monkeypatch.setattr(settings, "INSIGHT_DIGEST_ENABLED", False)

    async def check():
        c = await db.get_connection()
        try:
            iid = await db.create_order_intent(c, await db.new_cycle(c), "005930", "buy", 5,
                                               "limit", 100, "onboarding_tranche")
            await db.update_order_intent(c, iid, "CANCELLED", "101")
            assert await RiskManager(c).onboarding_notional_today("005930") == 0
            await db.record_rest_fill(c, iid, 2, 99)
            assert await RiskManager(c).onboarding_notional_today("005930") == 198
            batch = insights.InsightCollector(headline_matches=[{"title": "A"}, {"title": "A"}])
            for _ in range(2):
                await insights.build_batch(c, batch, [], {})
            assert [r[0] for r in await rows(c, "SELECT is_new FROM insight_items ORDER BY id")] == [1, 0]
        finally:
            await c.close()
    asyncio.run(check())


def test_channel_weight_and_intel_failure_cleanup():
    from types import SimpleNamespace
    from core.war_room.fact_checker import verify_youtube_claims
    from core.intel import db as intel
    claims = [{"crowd_stance": "FEAR", "channel_key": "a"}] * 40 + [
        {"crowd_stance": "GREED", "channel_key": "b"}]
    regime = SimpleNamespace(hard_data_health=50, credit_stress_score=0, leading_score=0)
    checked, temp, _ = verify_youtube_claims(claims, [], regime)
    assert temp == 50 and all(r["verdict"] == "UNVERIFIED" for r in checked)
    conn = AsyncMock()
    conn.execute.side_effect = RuntimeError("bad pragma")
    with patch.object(intel.aiosqlite, "connect", AsyncMock(return_value=conn)), pytest.raises(RuntimeError):
        asyncio.run(intel.get_intel_connection())
    conn.close.assert_awaited_once()


def test_verified_dividends_and_validation_overlap():
    import numpy as np
    import pandas as pd
    from core.backtest.data import HistoricalDataManager
    from core import meta_labeling as meta
    data = pd.DataFrame([dict(date="2026-12-17", open=100, high=102, low=98, close=100,
                              dividends=1.0, adj_close=99)])
    manager = HistoricalDataManager(None)
    with patch("core.us_market.client.get_us_daily_bars", AsyncMock(return_value=data)):
        bars = asyncio.run(manager.total_return_bars("XYZ", "2026-12-01", "2026-12-17"))
        assert bars.iloc[0].adj_close == 99 and bars.iloc[0].dividends == 1
        data.drop(columns="dividends", inplace=True)
        with pytest.raises(ValueError):
            asyncio.run(manager.total_return_bars("XYZ", "2026-12-01", "2026-12-17"))
    x = np.zeros((80, len(meta.FEATURE_NAMES)))
    y = np.arange(80) % 2
    with patch.object(meta, "_standardize_fit", wraps=meta._standardize_fit) as fit:
        meta.fit_meta_model(x, y, intervals=[(j, j+15) for j in range(80)])
        assert len(fit.call_args_list[0].args[0]) == 50


def test_us_total_return_runner_chart_and_open_price():
    import pandas as pd
    from core.backtest.runner import BacktestConfig, BacktestRunner
    data = pd.DataFrame(dict(date=pd.bdate_range("2026-01-01", "2026-06-30"),
                             open=98.0, high=101, low=97, close=100, adj_close=99, dividends=0, volume=1000))
    config = BacktestConfig(strategy_mode="us_3sleeve", symbols=["SPY", "SGOV"], benchmark_symbol="SPY",
                            start_date="2026-05-01", end_date="2026-06-30", slippage_pct=0)
    with patch("core.us_market.client.get_us_daily_bars", AsyncMock(return_value=data)):
        result = asyncio.run(BacktestRunner(None).run(config))
        assert result["chart_data"] and result["trades"]
        assert result["trades"][0]["price"] == 98


@pytest.mark.parametrize("data", [
    [], [{"crcd": "KRW", "oder_crnc_oder_able_camt": 999999}],
    [{"crcd": "USD", "frcr_amt": 900}],
    [{"crcd": "USD", "oder_crnc_oder_able_camt": "NaN"}],
    [{"crcd": "USD", "oder_crnc_oder_able_camt": 10}] * 2,
])
def test_unknown_buying_power_cannot_become_cash(data):
    from core import meritz_overseas
    client = AsyncMock()
    client.request.return_value = {"data": data}
    with pytest.raises(ValueError):
        asyncio.run(meritz_overseas.get_buyable_cash(client, "NASD", "XYZ", 10))
    client.request.assert_awaited_once()
    assert client.request.await_args.kwargs["method"] == "GET"


def test_no_rebalance_from_cost_basis(initialized_account, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)

    async def check():
        c = await db.get_connection()
        try:
            holdings = [{"pdno": "XYZ", "cblc_qty13": 2, "avg_unpr3": 100}]
            with (
                patch("core.meritz_overseas.get_present_balance_krw", AsyncMock(return_value={"holdings": holdings})),
                patch("core.meritz_overseas.get_buyable_cash", AsyncMock(return_value={"ovrs_ord_psbl_amt": 0})),
                patch.object(rb, "get_us_quote", AsyncMock(return_value={})),
            ):
                d = await rb.analyze_us_portfolio_drift(c, client=object(), target_weights={"XYZ": 1})
                assert d["missing_quotes"] == ["XYZ"]
                assert rb.build_us_rebalance_plan(d).status == "BLOCKED"
        finally:
            await c.close()
    asyncio.run(check())


def test_reviewed_plan_consumed_once():
    from streamlit.testing.v1 import AppTest
    from ui import us_market_ui as ui
    plan = dict(created_at=time.time(), status="PROPOSED", items=[
        dict(action="BUY", symbol="XYZ", qty=1, estimated_amount_usd=100, reason="test")])
    status = {"live_verified": True, "positions": [], "order_shadow": True}
    with (
        patch.object(ui, "api_get", return_value=status),
        patch.object(ui, "api_post", side_effect=[plan, {"status": "SUCCESS"}]) as send,
    ):
        page = AppTest.from_string("from ui.us_market_ui import render_us_rebalance_section\nrender_us_rebalance_section()")
        page.run(timeout=15)
        assert not page.exception
        assert page.button(key="us_reb_btn_exec").disabled
        page.button(key="us_reb_btn_plan").click().run()
        assert not page.exception and not page.button(key="us_reb_btn_exec").disabled
        page.button(key="us_reb_btn_exec").click().run()
        assert not page.exception
        page.run()
        assert page.button(key="us_reb_btn_exec").disabled
        assert send.call_count == 2 and send.call_args.args[1]["plan"] == plan
