"""Core/SGOV boundaries. All orders use the shadow adapter and a temporary account."""
import asyncio
from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from core import db, meritz_overseas
from core.backtest.engine import BacktestEngine
from core.config import Settings, settings
from core.us_market import allocation, rebalance, strategy


PROFILE = dict(PROFILE_NAME="meritz", BROKER="meritz", DOMESTIC_ONLY=False,
               US_CORE_SGOV_ENABLED=True, US_THREE_SLEEVE_ENABLED=False,
               US_MANAGED_ALLOCATION=True, US_INCOME_BUDGET_PCT=0., US_CORE_BUDGET_PCT=.65,
               US_SGOV_FLOOR_PCT=.35, US_CORE_POSITION_CAP=.35, MAX_POSITION_PCT=.65,
               US_REBALANCE_TRADING_DAYS=30, US_CORE_WEIGHT_MODE="user_weights")
WEIGHTS = {"WMT": .30, "AMZN": .25, "SCHD": .10, "SGOV": .35}


@pytest.fixture(autouse=True)
def core_profile(monkeypatch):
    for name, value in PROFILE.items():
        monkeypatch.setattr(settings, name, value)
    assert allocation.enabled() and settings.us_strategy_mode == "us_core_sgov"


@pytest.mark.parametrize("bad", [
    {"US_INCOME_BUDGET_PCT": .3}, {"US_SGOV_FLOOR_PCT": .05},
    {"US_THREE_SLEEVE_ENABLED": True}, {"US_MANAGED_ALLOCATION": False},
    {"PROFILE_NAME": "real"}, {"US_CORE_POSITION_CAP": .4},
])
def test_invalid_profile(bad):
    assert Settings(_env_file=None, **PROFILE).us_allocation_enabled
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **(PROFILE | bad))


def bars(symbols, rising=True):
    p = np.linspace(100., 160. if rising else 60., 100)
    return {s:pd.DataFrame(dict(date=pd.bdate_range("2025-01-02", periods=100),
                                open=p, close=p, adj_close=p, high=p+1, low=p-1))
            for s in symbols}


@pytest.mark.parametrize("rising", [True, False])
def test_live_and_backtest(rising):
    cfg = strategy.get_active_us_three_sleeve_config()
    symbols = list(WEIGHTS)
    data = bars(symbols, rising)
    result = strategy.compute_us_live_optimal_weights(
        symbols, data, user_core_weights=WEIGHTS, three_sleeve_config=cfg,
        war_room_force_defensive_income=True)
    assert result["strategy_mode"] == "us_core_sgov"
    assert result["regime"] == ("CORE_SGOV_EXPANSION" if rising else "CORE_SGOV_RISK_OFF")
    assert result["full_weights"] == WEIGHTS
    assert result["sleeve_breakdown"]["selected_income"] == []
    capped = strategy.compute_us_live_optimal_weights(
        symbols, data, user_core_weights={"WMT":1}, three_sleeve_config=cfg)
    assert capped["recommended_weights"] == {"WMT":.35, "SGOV":.65}
    for bad in [symbols[:-1], symbols + ["FBY"], symbols + ["BIL"]]:
        with pytest.raises(ValueError):
            strategy.compute_us_live_optimal_weights(bad, bars(bad), three_sleeve_config=cfg)
        with pytest.raises(ValueError):
            BacktestEngine(bad, bars(bad), initial_cash=4000,
                           strategy_mode="us_core_sgov").run("2025-02-03","2025-05-01")
    with pytest.raises(ValueError):
        strategy.compute_us_live_optimal_weights(symbols, {}, three_sleeve_config=cfg)
    replay = BacktestEngine(symbols, data, initial_cash=4000, target_weights=WEIGHTS,
                            strategy_mode="us_core_sgov").run("2025-02-03","2025-05-01")
    assert set(replay.daily_snapshots[0].positions) == set(symbols)


def test_discovery_meta_is_never_substituted():
    ranked = [dict(symbol=s, name=n, current_price=price, total_score=90) for s,n,price in [
        ("FBY","",20), ("METW","",30), ("NEWY","YieldMax Option Income",10), ("META","Meta",500)]]
    for equity, expected in [(10000, ["META"]), (4000, [])]:
        _, picks, changes = allocation.rotate(WEIGHTS, {}, ranked, set(), {}, equity, 2,
                                              10, .35, 1000, True, dict.fromkeys(WEIGHTS,100))
        assert picks == expected
        assert changes.get("META", 0) == (.08 if expected else 0)
        allocation.check_weights(WEIGHTS | changes)


def test_periodic_rebalance_keeps_winddown_at_zero(initialized_account, monkeypatch):
    from core.us_market import client, discovery

    monkeypatch.setattr(discovery, "load_us_seed_candidates",
                        lambda: [{"symbol": "WMT"}])
    prices = AsyncMock(return_value=bars(["SGOV"])["SGOV"])
    monkeypatch.setattr(client, "get_us_daily_bars", prices)

    async def run():
        conn = await db.get_connection()
        try:
            await rebalance.set_us_target_weights(conn, {"WMT": .35, "SGOV": .65})
            await rebalance.remove_us_portfolio_symbol(conn, "WMT", winddown=True)
            diag = await rebalance.propose_us_sortino_optimal_weights(conn)
            assert diag["full_weights"] == {"SGOV": 1.0, "WMT": 0.0}
            await allocation.apply_targets(conn, diag["full_weights"], diag["prior_weights"], diag["regime"])
            assert await db.get_active_target_weights(conn) == {"SGOV": 1.0, "WMT": 0.0}
            prices.assert_awaited_once_with("SGOV", period="6mo")
        finally:
            await conn.close()

    asyncio.run(run())


def test_core_sgov_api(initialized_account, monkeypatch):
    from fastapi.testclient import TestClient
    from api.main import app
    from core.us_market import discovery

    monkeypatch.setattr(discovery, "load_us_seed_candidates", lambda: [{"symbol":s} for s in WEIGHTS])
    client = TestClient(app)
    cfg = client.get("/engine/config").json()
    assert cfg["us_strategy_mode"] == "us_core_sgov"
    assert cfg["us_allocation"] == {"core":.65, "income":0, "sgov_floor":.35}
    url = "/us-market/rebalance"
    assert client.post(url + "/weights", json={"weights":WEIGHTS}).status_code == 200
    assert client.post(url + "/symbols", json={"symbol":"FBY","target_weight":.08}).status_code == 400
    assert client.post("/portfolio/weights", json={"symbol":"METW","weight":.08}).status_code == 400
    assert client.delete(url + "/symbols/SGOV").status_code == 400
    assert client.get("/portfolio/weights").json() == WEIGHTS


def test_targets_atomic_and_broker_guard(initialized_account, monkeypatch):
    from core.us_market import discovery, dynamic_universe
    monkeypatch.setattr(discovery, "load_us_seed_candidates", lambda: [{"symbol":s} for s in [*WEIGHTS, "META"]])
    monkeypatch.setattr(dynamic_universe, "_equity_details", lambda s: {"symbol":s, "quoteType":"ETF"})
    async def run():
        conn = await db.get_connection()
        try:
            await rebalance.set_us_target_weights(conn, WEIGHTS)
            with pytest.raises(ValueError, match="본주"):
                await rebalance.add_us_portfolio_symbol(conn, "NEWETF", .08)
            for sym in ["FBY","metw","NVDY","TSLW"]:
                with pytest.raises(ValueError):
                    await rebalance.add_us_portfolio_symbol(conn, sym, .08)
                proposal = await db.propose_target_weight(conn, sym, .08, "manual")
                with pytest.raises(ValueError):
                    await db.decide_target_weight(conn, proposal, True)
                assert await allocation.buy_room(conn, sym, 10, 0, 0, 4000, .08) == 0
                assert await db.check_buy_blocked_by_override_policy(conn,sym,market="overseas")
                with pytest.raises(meritz_overseas.MeritzApiError, match="Core/SGOV"):
                    await meritz_overseas.order(None,"AMEX",sym,"buy",1,10,shadow=True)
            await meritz_overseas.order(None,"AMEX","FBY","sell",1,10,shadow=True)
            assert await allocation.buy_room(conn,"WMT",100,0,0,4000,.3) > 0
            assert await allocation.buy_room(conn,"WMT",100,0,0,4000,.31) == 0
            with pytest.raises(ValueError):
                await rebalance.remove_us_portfolio_symbol(conn,"SGOV")
            with pytest.raises(ValueError):
                await rebalance.set_us_target_weights(conn, WEIGHTS | {"SGOV":.30,"META":.05})
            with monkeypatch.context() as patch:
                patch.setattr(allocation,"sync_watchlist",AsyncMock(side_effect=RuntimeError))
                with pytest.raises(RuntimeError):
                    await rebalance.add_us_portfolio_symbol(conn, "META", .08)
            assert await db.get_active_target_weights(conn) == WEIGHTS
            assert {r["symbol"] for r in await db.list_portfolio_symbols(conn)} == set(WEIGHTS)
            res = await rebalance.add_us_portfolio_symbol(conn, "META", .08)
            assert res["weights"]["SGOV"] == .35 and res["weights"]["META"] == .08
            with pytest.raises(ValueError):
                await allocation.apply_targets(conn, WEIGHTS, WEIGHTS, "CORE_SGOV_EXPANSION")
            await rebalance.remove_us_portfolio_symbol(conn,"META")
            current = await db.get_active_target_weights(conn)
            assert "META" not in current and current["SGOV"] == pytest.approx(.43)
            await allocation.apply_targets(conn, WEIGHTS, current, "CORE_SGOV_EXPANSION")
            assert await db.get_active_target_weights(conn) == WEIGHTS
            assert not await conn.execute_fetchall("PRAGMA foreign_key_check")
            assert not await conn.execute_fetchall("SELECT * FROM order_intents")
        finally:
            await conn.close()
    asyncio.run(run())
