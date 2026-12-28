"""Phase 3 (P2) stability & timezone/parity regression tests."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from core import analytics, daily_prices, db, order_manager, pnl
from core.config import settings
from core.fundamentals import valuation
from core.intel import db as intel_db
from core.llm import gemini_provider
from core.lock import InstanceLock
from core.meritz_websocket import TR_CD_OVERSEAS_NOTICE, MeritzWebSocketClient
from core.risk import RiskManager
from core.us_market import rebalance as us_reb
from core.us_market import surprise
from core.us_market.discovery_news import discovery_alerts, news_points

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")


def test_risk_uses_et_trading_day_for_meritz_and_overseas(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "risk_et.db"))
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "PROFILE_NAME", "meritz")

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            risk = RiskManager(conn)
            # 2026-12-19 02:00 KST == 2026-12-18 12:00 ET
            fake_now_et = datetime(2026, 12, 18, 12, 0, tzinfo=ET)
            # An order placed at 2026-12-18 23:00 KST == 2026-12-18 09:00 ET (same ET day, previous KST day)
            order_ts = datetime(2026, 12, 18, 9, 0, tzinfo=ET).timestamp()
            await db.add_portfolio_symbol(conn, "AAPL", market="overseas", exchange="NASD")
            cid = await db.new_cycle(conn)
            iid = await db.create_order_intent(
                conn, cid, "AAPL", "buy", 2, "limit", 150.0, "onboarding_tranche", market="overseas"
            )
            await conn.execute(
                "UPDATE order_intents SET status='FILLED', created_at=? WHERE intent_id=?",
                (order_ts, iid),
            )
            await conn.commit()

            with patch("core.risk.datetime") as mock_dt:
                mock_dt.now.return_value = fake_now_et
                assert risk._today_key() == "20261218"
                notional = await risk.onboarding_notional_today("AAPL")
                assert notional == 300.0
        finally:
            await conn.close()

    asyncio.run(run())


def test_overseas_cancel_uses_remaining_qty_and_created_oder_date(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "ord_cancel.db"))
    monkeypatch.setattr(settings, "SHADOW_MODE", False)

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.add_portfolio_symbol(conn, "NVDA", market="overseas", exchange="NASD")
            cid = await db.new_cycle(conn)
            created_ts = datetime(2026, 12, 18, 0, 30, tzinfo=KST).timestamp()
            now_ts = created_ts + 3600  # KST 18일에도 미국 거래일은 17일
            iid = await db.create_order_intent(
                conn, cid, "NVDA", "buy", 5, "limit", 120.0, "swing_signal", market="overseas"
            )
            await db.update_order_intent(conn, iid, status="PARTIALLY_FILLED", kis_order_no="778899")
            await conn.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (created_ts, iid))
            await conn.execute(
                "INSERT INTO fills(intent_id, qty, price, filled_at, source) VALUES (?, ?, ?, ?, 'ws')",
                (iid, 2.0, 120.0, created_ts + 10),
            )
            await conn.commit()

            cancel_mock = AsyncMock(return_value={"ODNO": "999"})
            history = AsyncMock(return_value=[{
                "pdno": "NVDA", "odno": "778899", "ord_dt": "20261217", "nccs_qty": "3",
            }])
            with (
                patch.object(order_manager.meritz_overseas, "get_ccnl", history),
                patch.object(order_manager.meritz_overseas, "cancel_order", cancel_mock),
            ):
                res = await order_manager.manage_open_orders(
                    MagicMock(), conn, is_meritz=True, now_ts=now_ts, stale_cancel_sec=1200
                )
            assert res["cancelled"] == 1
            cancel_mock.assert_awaited_once()
            args, kwargs = cancel_mock.call_args
            assert history.await_args.kwargs == dict(start_date="20261217", end_date="20261217", strict=True)
            assert args[4] == 3  # remaining qty: 5 - 2
            assert kwargs["oder_date"] == "20261217"
            assert kwargs["shadow"] is False
        finally:
            await conn.close()

    asyncio.run(run())


def test_pnl_equity_by_day_overseas_and_eval_avg_price():
    # Fri 2026-12-18 16:00 ET == Sat 2026-12-19 06:00 KST
    fri_et_ts = datetime(2026, 12, 18, 16, 0, tzinfo=ET).timestamp()
    assert pnl.equity_by_day([(fri_et_ts, 5000.0)], market="overseas") == [
        {"date": "2026-12-18", "equity_krw": 5000.0}
    ]
    assert pnl.equity_by_day([(fri_et_ts, 5000.0)]) == [
        {"date": "2026-12-19", "equity_krw": 5000.0}
    ]

    intents = [{
        "intent_id": "s1",
        "symbol": "AAPL",
        "market": "overseas",
        "side": "sell",
        "qty": 2,
        "price": 200.0,
        "status": "FILLED",
        "created_at": fri_et_ts,
        "reason": "TAKE_PROFIT",
    }]
    ctx_by_intent = {"s1": {"exit_check": {"eval_avg_price": 150.0}}}
    trades, _ = pnl.build_trades(intents, [], ctx_by_intent, lambda _ts: 1400.0)
    assert len(trades) == 1
    assert trades[0]["basis_hint_local"] == 150.0
    assert trades[0]["basis_hint_krw"] == 150.0 * 1400.0


def test_analytics_overview_includes_dividends_krw_and_usd(tmp_path, monkeypatch):
    today_kst = datetime.now(KST).strftime("%Y-%m-%d")
    yesterday_kst = (datetime.now(KST) - timedelta(days=1)).strftime("%Y-%m-%d")
    today_et = datetime.now(ET).strftime("%Y-%m-%d")
    yesterday_et = (datetime.now(ET) - timedelta(days=1)).strftime("%Y-%m-%d")

    async def run_case(broker: str, sym: str, market: str, currency: str, net_amt: float, fx: float, d1: str, d2: str):
        db_file = tmp_path / f"analytics_{broker}.db"
        monkeypatch.setattr(settings, "DB_PATH", str(db_file))
        monkeypatch.setattr(settings, "BROKER", broker)
        monkeypatch.setattr(settings, "PROFILE_NAME", "meritz" if broker == "meritz" else "isa")
        monkeypatch.setattr(settings, "DOMESTIC_ONLY", broker != "meritz")
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.add_portfolio_symbol(conn, sym, market=market, exchange="NASD" if market == "overseas" else None)
            await conn.execute(
                "INSERT INTO positions(symbol, qty, avg_price, last_synced_at, currency) VALUES (?, 10, 100, ?, ?)",
                (sym, time.time() - 86400, currency),
            )
            await db.save_daily_bars(conn, sym, market, [{"date": d1, "close": 100.0}, {"date": d2, "close": 105.0}])
            await db.add_dividend(conn, {
                "symbol": sym,
                "market": market,
                "payment_date": d2,
                "net_amount": net_amt,
                "currency": currency,
                "fx_rate": fx,
                "net_amount_krw": net_amt * fx,
            })
            await conn.commit()
            ov = await analytics.build_overview(conn, client=None, days=7, fetch_prices=False)
            assert ov["kpis"]["dividend_krw"] == net_amt * (1.0 if broker == "meritz" else fx)
            expected_total = ov["kpis"]["realized_krw"] + ov["kpis"]["unrealized_krw"] + ov["kpis"]["dividend_krw"]
            assert ov["kpis"]["total_pnl_krw"] == expected_total
            assert ov["symbols"][0]["dividend_krw"] == ov["kpis"]["dividend_krw"]
        finally:
            await conn.close()

    asyncio.run(run_case("kis", "483280", "domestic", "KRW", 15000.0, 1.0, yesterday_kst, today_kst))
    asyncio.run(run_case("meritz", "SCHD", "overseas", "USD", 25.0, 1400.0, yesterday_et, today_et))


def test_surprise_cluster_id_uses_et_date():
    # Both on 2026-12-18 ET, but straddle midnight KST (2026-12-18 23:30 KST vs 2026-12-19 00:30 KST)
    t1 = datetime(2026, 12, 18, 9, 30, tzinfo=ET).timestamp()
    t2 = datetime(2026, 12, 18, 10, 30, tzinfo=ET).timestamp()
    a1 = surprise.NewsArticle(symbol="NVDA", title="NVIDIA beats earnings probe", summary="s", source="R1", published_at=t1, url="u1")
    a2 = surprise.NewsArticle(symbol="NVDA", title="NVIDIA beats earnings probe", summary="s", source="R2", published_at=t2, url="u2")
    c1 = surprise.cluster_news_articles([a1])
    c2 = surprise.cluster_news_articles([a2])
    assert c1[0].cluster_id == c2[0].cluster_id


def test_daily_prices_refetches_when_since_expands_within_ttl(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "daily_lookback.db"))
    daily_prices._last_fetch.clear()
    daily_prices._last_fetch_since.clear()

    today = datetime.now(KST).date()
    d_5 = (today - timedelta(days=5)).strftime("%Y-%m-%d")
    d_30 = (today - timedelta(days=30)).strftime("%Y-%m-%d")
    d_7 = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    d_90 = (today - timedelta(days=90)).strftime("%Y-%m-%d")

    calls = []

    async def fake_fetch_domestic(_client, _sym, fetch_since):
        calls.append(fetch_since)
        return [{"date": d_5, "close": 100.0}] if fetch_since == d_7 else [
            {"date": d_30, "close": 90.0}, {"date": d_5, "close": 100.0}
        ]

    monkeypatch.setattr(daily_prices, "_fetch_domestic", fake_fetch_domestic)

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            infos = {"005930": {"market": "domestic", "exchange": None}}
            st1 = await daily_prices.ensure_daily_bars(conn, object(), infos, d_7)
            assert st1["005930"] == "fetched"
            # Within TTL, same since -> cached
            st2 = await daily_prices.ensure_daily_bars(conn, object(), infos, d_7)
            assert st2["005930"] == "cached"
            # Within TTL, expanded lookback since=90d -> MUST refetch
            st3 = await daily_prices.ensure_daily_bars(conn, object(), infos, d_90)
            assert st3["005930"] == "fetched"
            assert calls == [d_7, d_90]
        finally:
            await conn.close()

    asyncio.run(run())


def test_valuation_cache_parity_and_empty_ratio_guards():
    # Domestic cache applies quality gate multiplier (roe < -10 -> 0.5x on positive score)
    good_row = {"per_percentile": 0.5, "target_gap_pct": 0.5, "w52_position_pct": 0.5, "roe": 10.0, "debt_ratio": 50.0}
    bad_row = {**good_row, "roe": -15.0}
    sig_good = valuation._cached_row_to_signal(good_row, is_overseas=False)
    sig_bad = valuation._cached_row_to_signal(bad_row, is_overseas=False)
    assert sig_good["strength"] == 0.5
    assert sig_bad["strength"] == 0.25

    # Overseas cache uses (0.60, 0.40) weights and ignores per_percentile
    ov_row = {"per_percentile": -1.0, "target_gap_pct": 1.0, "w52_position_pct": 0.0}
    sig_ov = valuation._cached_row_to_signal(ov_row, is_overseas=True)
    assert abs(sig_ov["strength"] - 0.60) < 1e-9
    assert sig_ov["direction"] == "BUY"

    # Empty string ratios do not crash; stac_yymm sorting picks latest period
    rows_unsorted = [
        {"stac_yymm": "202412", "roe_val": "-25.0", "lblt_rate": ""},
        {"stac_yymm": "202512", "roe_val": "", "lblt_rate": "80.0"},
    ]
    assert valuation._quality_gate_multiplier(rows_unsorted) == 1.0
    rows_bad_latest = [
        {"stac_yymm": "202412", "roe_val": "10.0", "lblt_rate": "50.0"},
        {"stac_yymm": "202512", "roe_val": "-20.0", "lblt_rate": ""},
    ]
    assert valuation._quality_gate_multiplier(rows_bad_latest) == 0.5


def test_discovery_news_allows_60_to_74_bad_news_and_blocks_weak_good_news(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "disc_acc.db"))
    monkeypatch.setattr(settings, "INTEL_DB_PATH", str(tmp_path / "disc_intel.db"))
    monkeypatch.setattr(settings, "NEWS_LOOKBACK_HOURS", 24)

    async def run():
        await db.init_db()
        await intel_db.init_intel_db()
        account = await db.get_connection()
        shared = await intel_db.get_intel_connection()
        now = time.time()
        try:
            for key in ["last_us_scan_at", "last_discovery_scan_at"]:
                await intel_db.set_daemon_state(shared, key, str(now - 10))
            for nid, sym, score, impact in [
                ("bad65", "NVDA", 65, "악재"),
                ("good70", "AMD", 70, "호재"),
            ]:
                await shared.execute(
                    "INSERT INTO news_event_nodes(node_id, symbol, market, canonical_title, tokens_json, "
                    "surprise_score, impact_type, created_at, updated_at) VALUES (?, ?, 'US', ?, '[]', ?, ?, ?, ?)",
                    (nid, sym, nid, score, impact, now - 5, now - 5),
                )
                await intel_db.bind_alias_to_node(shared, alias_key=nid, node_id=nid, symbol=sym, published_at=now - 20)
            await shared.commit()
            alerts, _ = await discovery_alerts(account, now)
            assert "NVDA" in alerts and news_points(alerts["NVDA"]) == 5.0
            assert "AMD" not in alerts
        finally:
            await account.close()
            await shared.close()

    asyncio.run(run())


def test_rebalance_plan_caps_gap_usd_notional_and_merges_sgov(monkeypatch):
    monkeypatch.setattr(settings, "MAX_ORDER_NOTIONAL_USD", 500.0)
    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", True)
    monkeypatch.setattr(settings, "US_PARK_IDLE_CASH_IN_SGOV", True)

    pos_wmt = us_reb.USPositionStatus(
        symbol="WMT", qty=1, avg_price=100.0, current_price=100.0, eval_value_usd=100.0,
        pnl_pct=0.0, current_weight=0.02, target_weight=0.10, drift_pct=-0.08, status="DEFICIT",
    )  # gap_usd = 400 (total_equity=5000)
    pos_msft = us_reb.USPositionStatus(
        symbol="MSFT", qty=1, avg_price=200.0, current_price=200.0, eval_value_usd=200.0,
        pnl_pct=0.0, current_weight=0.04, target_weight=0.24, drift_pct=-0.20, status="DEFICIT",
    )  # gap_usd = 1000 -> capped by MAX_ORDER_NOTIONAL_USD=500
    pos_sgov = us_reb.USPositionStatus(
        symbol="SGOV", qty=2, avg_price=100.0, current_price=100.0, eval_value_usd=200.0,
        pnl_pct=0.0, current_weight=0.04, target_weight=0.10, drift_pct=-0.06, status="DEFICIT",
    )
    plan = us_reb.build_us_rebalance_plan({
        "total_equity_usd": 5000.0,
        "available_usd": 3000.0,
        "inflow_detected_usd": 3000.0,
        "band_pct": 0.05,
        "use_3sleeve": True,
        "positions": [pos_wmt, pos_msft, pos_sgov],
        "excess_positions": [],
        "deficit_positions": [pos_wmt, pos_msft, pos_sgov],
    })
    buys = {it.symbol: it for it in plan.items if it.action == "BUY"}
    assert buys["WMT"].estimated_amount_usd <= 400.0
    assert buys["MSFT"].estimated_amount_usd <= 500.0
    assert "SGOV" in buys and buys["SGOV"].qty >= 20  # gap + residual merged into one item
    assert sum(1 for it in plan.items if it.symbol == "SGOV" and it.action == "BUY") == 1


def test_meritz_ws_invalidates_token_and_closes_on_ack_failure():
    async def run():
        mock_client = MagicMock()
        mock_client.invalidate_token = MagicMock()
        ws_client = MeritzWebSocketClient(
            client=mock_client,
            on_fill=AsyncMock(),
            on_any_message=AsyncMock(),
        )
        fake_ws = AsyncMock()
        ws_client._ws = fake_ws
        ws_client._subscribed = True

        nack = json.dumps({
            "header": {"tr_cd": TR_CD_OVERSEAS_NOTICE, "rsp_cd": "EGW00123", "rsp_msg": "Token expired"}
        })
        ok = await ws_client._handle_message(nack)
        assert ok is False
        assert ws_client._subscribed is False
        mock_client.invalidate_token.assert_called_once()
        fake_ws.close.assert_awaited_once()

        ack = json.dumps({
            "header": {"tr_cd": TR_CD_OVERSEAS_NOTICE, "rsp_cd": "00000", "rsp_msg": "OK"}
        })
        assert await ws_client._handle_message(ack) is True
        assert ws_client._subscribed is True

    asyncio.run(run())


def test_api_gemini_and_lock_hardening(tmp_path):
    # 1. api/main.py isolates save_us_telegram to the active profile file (no .env.* sweep) and clears manual_resume_required for all profiles
    api_src = Path("api/main.py").read_text(encoding="utf-8")
    assert 'root.glob(".env.*")' not in api_src
    assert "update_env_file_atomic(target_file)" in api_src
    assert 'if settings.PROFILE_NAME == "meritz":' not in api_src
    assert "if engine.is_running:\n        await engine.stop()" in api_src

    # 2. gemini_provider.py has no duplicate Pydantic schema definitions and disables AFC
    gp_src = Path("core/llm/gemini_provider.py").read_text(encoding="utf-8")
    tree = ast.parse(gp_src)
    cls_names = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
    assert len(cls_names) == len(set(cls_names))
    assert "AutomaticFunctionCallingConfig(disable=True)" in gp_src

    captured_cfg = {}

    async def fake_gen(**kwargs):
        captured_cfg["config"] = kwargs["config"]
        return SimpleNamespace(parsed={"ok": True}, usage_metadata=None)

    provider = gemini_provider.GeminiProvider.__new__(gemini_provider.GeminiProvider)
    provider._client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_gen)))
    provider._models_for_tier = lambda _t: ["fake-model"]
    provider._tracker = SimpleNamespace(assert_budget_allowed=AsyncMock())
    provider._record_usage_safe = AsyncMock()
    provider._notify_credit_alert_safe = AsyncMock()
    provider._extract_usage_tokens = lambda _r: (1, 1, 0, 2)

    out = asyncio.run(provider.generate_structured("hi", dict, temperature=0.0))
    assert out == {"ok": True}
    assert captured_cfg["config"].automatic_function_calling.disable is True

    # 3. InstanceLock truncates stale longer PID bytes
    lock_file = tmp_path / "engine.lock"
    lock_file.write_text("99999999999999\n", encoding="utf-8")
    lock = InstanceLock(str(lock_file))
    lock.acquire()
    try:
        content = lock_file.read_text(encoding="utf-8")
        assert content == f"{os.getpid()}\n"
    finally:
        lock.release()
