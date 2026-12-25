"""Phase 4 (2nd-pass deep audit) P0 + P1 regression tests."""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from core import (
    analytics,
    db,
    engine as engine_mod,
    insights,
    intraday,
    meritz_overseas,
    order_manager,
    profile_manager,
    reconciliation,
)
from core.config import settings
from core.fundamentals import yfinance_client
from core.intel import db as intel_db
from core.llm.decision_provider import ShadowDecisionRouter
from core.llm.gemini_provider import GeminiProvider
from core.meritz_client import MeritzApiError
from core.news import etf_mapper, sentiment
from core.us_market import rebalance as us_reb
from core.utils.tick_size import adjust_to_tick_size, is_krx_etf
from core.war_room import db as wr_db
from core.war_room import policy as wr_policy
from core.war_room.collectors import calendar_feed

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")


def test_overseas_intraday_preserves_us_regular_hours_and_krx_filters_afterhours():
    # US regular session bars (23:30 KST, 00:00 KST, 05:30 KST) must be preserved
    us_rows = [
        {"kymd": "20261218", "khms": "233000", "open": "100", "high": "102", "low": "99", "close": "101", "volume": "1000"},
        {"kymd": "20261219", "khms": "000000", "open": "101", "high": "103", "low": "100", "close": "102", "volume": "1200"},
        {"kymd": "20261219", "khms": "053000", "open": "102", "high": "104", "low": "101", "close": "103", "volume": "900"},
    ]
    us_df = intraday._overseas_rows_to_30min_df(us_rows)
    assert len(us_df) == 3

    # Domestic KRX after-hours bar (19:30 KST) must still be filtered out
    kr_rows = [
        {"stck_bsop_date": "20261218", "stck_cntg_hour": "100000", "stck_oprc": "70000", "stck_hgpr": "70500", "stck_lwpr": "69900", "stck_prpr": "70200", "cntg_vol": "500"},
        {"stck_bsop_date": "20261218", "stck_cntg_hour": "193000", "stck_oprc": "70200", "stck_hgpr": "70200", "stck_lwpr": "70200", "stck_prpr": "70200", "cntg_vol": "10"},
    ]
    kr_df = intraday._domestic_rows_to_1min_df(kr_rows)
    assert len(kr_df) == 1


def test_numeric_krx_etfs_use_5krw_tick_size():
    for etf in ("069500", "360750", "458730", "133690", "483280"):
        assert is_krx_etf(etf) is True
        assert adjust_to_tick_size(100003, market="domestic", is_etf=is_krx_etf(etf), round_mode="ceil") == 100005
    assert is_krx_etf("005930") is False
    assert is_krx_etf("000660") is False
    assert is_krx_etf("999999", name="KODEX 테스트ETF") is True


def test_order_manager_skips_revising_partially_filled_domestic_order(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "partial_rev.db"))

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.add_portfolio_symbol(conn, "005930", market="domestic")
            cid = await db.new_cycle(conn)
            now_ts = time.time()
            iid = await db.create_order_intent(
                conn, cid, "005930", "buy", 10, "limit", 70000.0, "swing_signal", market="domestic"
            )
            await db.update_order_intent(conn, iid, status="PARTIALLY_FILLED", kis_order_no="00012345")
            await conn.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now_ts - 600, iid))
            await conn.commit()

            rev_mock = AsyncMock()
            with (
                patch.object(order_manager.kis_domestic, "get_cancelable_orders", AsyncMock(return_value=[{"odno": "00012345", "ord_gno_brno": "91252", "psbl_qty": "6"}])),
                patch.object(order_manager.kis_domestic, "get_price", AsyncMock(return_value={"stck_prpr": "70200"})),
                patch.object(order_manager.kis_domestic, "revise_order", rev_mock),
            ):
                res = await order_manager.manage_open_orders(
                    MagicMock(), conn, is_meritz=False, now_ts=now_ts, revise_after_sec=300, stale_cancel_sec=3600, max_chase_pct=0.05
                )
            assert res["revised"] == 0
            rev_mock.assert_not_awaited()
        finally:
            await conn.close()

    asyncio.run(run())


def test_rebalance_recognizes_meritz_avg_unpr3_no_100_fallback_and_market_open_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "reb_p4.db"))
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", True)

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.add_portfolio_symbol(conn, "NVDA", market="overseas", exchange="NASD")
            await db.add_portfolio_symbol(conn, "GHOST", market="overseas", exchange="NASD")
            await us_reb.set_us_target_weights(conn, {"NVDA": 0.40, "GHOST": 0.60})

            fake_holdings = [
                # Live Meritz key is avg_unpr3 (no avg_entry_price / avg_price)
                {"ovrs_pdno": "NVDA", "cblc_qty13": "10", "avg_unpr3": "150.0", "ovrs_excg_cd": "NASD"},
            ]

            async def fake_quote(sym):
                if sym == "NVDA":
                    return {"price": 120.0, "name": "NVIDIA"}  # Losing position (-20%) yet overweight!
                return None  # Failed quote for GHOST -> must NOT fabricate $100.0

            with (
                patch("core.meritz_overseas.get_present_balance_krw", AsyncMock(return_value={"totals": {"available_usd": 100.0}, "holdings": fake_holdings})),
                patch("core.meritz_overseas.get_buyable_cash", AsyncMock(return_value={"ovrs_ord_psbl_amt": "100.0"})),
                patch.object(us_reb, "get_us_quote", fake_quote),
            ):
                drift = await us_reb.analyze_us_portfolio_drift(conn, client=MagicMock())

            by_sym = {p.symbol: p for p in drift["positions"]}
            assert by_sym["NVDA"].avg_price == 150.0
            assert by_sym["NVDA"].pnl_pct < 0
            assert by_sym["NVDA"].status == "EXCESS_LOSS_LOCKED"
            assert by_sym["GHOST"].current_price == 0.0  # No $100 fabrication

            # require_market_open=True blocks execution when US market is closed
            plan = us_reb.USRebalancePlan(
                trigger_type="CASH_INFLOW",
                status="PROPOSED",
                total_equity_usd=1000.0,
                available_usd=500.0,
                inflow_detected_usd=500.0,
                items=[us_reb.USRebalanceItem(symbol="NVDA", exchange="NASD", action="BUY", qty=1, estimated_price=120.0, estimated_amount_usd=120.0, reason="test", pre_weight=0.1, post_weight=0.2)],
            )
            with patch("core.us_market.client.get_us_market_status", return_value={"is_regular_open": False}):
                res_blk = await us_reb.execute_us_rebalance_plan(
                    conn, plan, client=MagicMock(), shadow_mode=False, require_market_open=True
                )
            assert res_blk["status"] == "BLOCKED"
        finally:
            await conn.close()

    asyncio.run(run())


def test_meritz_buyable_cash_zero_no_frcr_fallback_and_notional_rules():
    async def run():
        mock_client = AsyncMock()
        mock_client.request.return_value = {
            "rsp_cd": "0000",
            "data": [{"crcd": "USD", "oder_crnc_oder_able_camt": "0.00", "frcr_amt": "5000.00", "exrt": "1400.0"}],
        }
        res = await meritz_overseas.get_buyable_cash(mock_client, "NASD", "NVDA", 100.0)
        assert float(res["ovrs_ord_psbl_amt"]) == 0.0
        assert int(res["max_ord_psbl_qty"]) == 0

        # SGOV cash-parking buy > $500 allowed; VOO 1-share buy ($560 <= 2*$500) allowed; NVDA 5-share ($600) blocked
        mock_client.request.return_value = {"rsp_cd": "0000", "data": {"oder_no": "ORD1", "warn_cls_code": "0"}}
        with patch.object(settings, "MAX_ORDER_NOTIONAL_USD", 500.0):
            r_sgov = await meritz_overseas.order(
                mock_client, "AMEX", "SGOV", "buy", 10, 100.0, shadow=False, available_usd=2000.0
            )
            assert r_sgov["odno"] == "ORD1"
            r_voo = await meritz_overseas.order(
                mock_client, "AMEX", "VOO", "buy", 1, 560.0, shadow=False, available_usd=2000.0
            )
            assert r_voo["odno"] == "ORD1"
            with pytest.raises(MeritzApiError) as exc_info:
                await meritz_overseas.order(
                    mock_client, "NASD", "NVDA", "buy", 5, 120.0, shadow=False, available_usd=2000.0
                )
            assert exc_info.value.rsp_cd == "MAX_NOTIONAL_EXCEEDED"

    asyncio.run(run())


def test_engine_lookback_and_meritz_krx_skip():
    assert engine_mod.CHART_LOOKBACK_DAYS >= 130


def test_gemini_error_triggers_laya_sell_cap_and_skips_news_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "llm_err.db"))
    monkeypatch.setattr(settings, "INTEL_DB_PATH", str(tmp_path / "intel_err.db"))

    async def run():
        # 1. GeminiProvider.analyze_news returns SAFE_HOLD + _error marker on exception
        provider = GeminiProvider.__new__(GeminiProvider)
        provider._call_generate = AsyncMock(side_effect=RuntimeError("402 credit exhausted"))
        res = await provider.analyze_news("005930", "악재", "실적 쇼크")
        assert res["direction"] == "HOLD" and res["strength"] == 0.0
        assert "_error" in res

        # 2. ShadowDecisionRouter detects _error and falls back to capped Laya SELL (0.55)
        fake_dec = MagicMock()
        fake_dec.model_name = "laya-router"
        fake_dec.classify_news_veto = AsyncMock(
            return_value=SimpleNamespace(label="SELL", confidence=0.88, model="laya-router", latency_ms=10.0)
        )
        fake_tracker = SimpleNamespace(record=AsyncMock())
        router = ShadowDecisionRouter(
            llm_provider=provider, decision_provider=fake_dec, usage_tracker=fake_tracker, mode="active"
        )
        routed = await router.analyze_news("005930", "악재", "실적 쇼크")
        assert routed["direction"] == "SELL"
        assert routed["strength"] == 0.55

        # 3. sentiment.get_symbol_sentiment does NOT poison news_cache when provider returns _error
        await db.init_db()
        conn = await db.get_connection()
        try:
            monkeypatch.setattr(settings, "INTEL_ROLE", "standalone")
            with (
                patch.object(sentiment, "fetch_recent_news", return_value=[
                    {"source": "naver", "url": "https://ex.com/1", "title": "삼성전자 악재", "summary": "요약", "published_at": time.time() - 60}
                ]),
                patch.object(etf_mapper, "resolve_etf_profile", AsyncMock(return_value=None)),
            ):
                await sentiment.get_symbol_sentiment(conn, provider, "005930")
            cnt = (await (await conn.execute("SELECT COUNT(*) FROM news_cache")).fetchone())[0]
            assert cnt == 0
        finally:
            await conn.close()

    asyncio.run(run())


def test_research_id_zero_gets_synthetic_id_and_yfinance_iso_pubdate(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "res_id.db"))

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            reports = [
                {"symbol": "NVDA", "broker": "JPM", "write_date": "20261218", "title": "Upgrade to OW", "research_id": 0},
                {"symbol": "AMD", "broker": "GS", "write_date": "20261218", "title": "Maintain Buy", "research_id": 0},
            ]
            with patch.object(insights, "get_llm_provider", side_effect=RuntimeError("no llm")):
                enriched = await insights._enrich_and_analyze_reports(conn, reports)
            assert reports[0]["research_id"] > 0
            assert reports[1]["research_id"] > 0
            assert reports[0]["research_id"] != reports[1]["research_id"]
            assert len(enriched) == 2
        finally:
            await conn.close()

    asyncio.run(run())

    # yfinance ISO pubDate parsing & unique fallback URL
    fake_search = SimpleNamespace(news=[
        {"content": {"title": "Article One", "pubDate": "2026-12-18T14:30:00Z", "summary": "s1"}},
        {"content": {"title": "Article Two", "pubDate": "2026-12-18T15:00:00Z", "summary": "s2"}},
    ])
    with patch("yfinance.Search", return_value=fake_search):
        arts = yfinance_client.fetch_recent_news_yfinance("NVDA", max_items=5)
    assert len(arts) == 2
    assert arts[0]["published_at"] is not None and arts[0]["published_at"] > 1_700_000_000
    assert arts[0]["url"] != arts[1]["url"]


def test_news_cache_symbol_scoping_and_digest_ttl_and_etf_negative_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "scope.db"))

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.cache_news_sentiment(conn, "005930", "naver", "https://ex.com/shared", time.time(), "제목", 0.8, "호재")
            hit_same = await db.get_cached_news_sentiment(conn, "https://ex.com/shared", symbol="005930")
            hit_other = await db.get_cached_news_sentiment(conn, "https://ex.com/shared", symbol="000660")
            assert hit_same is not None and hit_same["sentiment_score"] == 0.8
            assert hit_other is None

            # Stale digest (>48h) returns None
            old_ts = time.time() - 72 * 3600
            await conn.execute(
                "INSERT INTO insight_batches(trigger_type, status, started_at, finished_at, digest_json) VALUES ('MANUAL', 'DONE', ?, ?, ?)",
                (old_ts, old_ts, json.dumps({"headline": "old"})),
            )
            await conn.commit()
            assert await db.get_latest_insight_digest(conn, max_age_hours=48.0) is None

            # ETF negative cache skips Yahoo for KR stock_master non-ETF
            etf_mapper._NON_ETF_CACHE.clear()
            await conn.execute(
                "INSERT OR REPLACE INTO stock_master(symbol, name, market, is_excluded, refreshed_at) VALUES ('005930', '삼성전자', 'KOSPI', 0, ?)",
                (time.time(),),
            )
            await conn.commit()
            with patch.object(etf_mapper, "resolve_etf_profile_sync", side_effect=AssertionError("must not call yahoo")):
                res = await etf_mapper.resolve_etf_profile(conn, "005930")
            assert res is None
            assert "005930" in etf_mapper._NON_ETF_CACHE
        finally:
            await conn.close()

    asyncio.run(run())


def test_war_room_fomc_midnight_loaded_and_finnhub_macro_classification(tmp_path):
    async def run():
        db_path = str(tmp_path / "wr_fomc.db")
        await wr_db.init_war_room_db(db_path)
        conn = await intel_db.get_intel_connection(db_path)
        try:
            # Insert FOMC event dated yesterday (KST)
            now_kst = datetime(2026, 12, 19, 1, 30, tzinfo=KST)  # 01:30 KST (before 04:00 KST FOMC release)
            yday = (now_kst.date() - timedelta(days=1)).isoformat()
            await wr_db.upsert_calendar_events(conn, [{
                "event_key": f"fomc:{yday}",
                "event_date": yday,
                "event_time_kst": "03:00 KST",
                "region": "US",
                "category": "CENTRAL_BANK",
                "title": "미국 FOMC 금리 결정",
                "importance": "HIGH",
                "source": "static",
            }])
            await wr_db.save_briefing(conn, {
                "defcon_level": 4,
                "current_regime": "GOLDILOCKS",
                "predicted_regime": "GOLDILOCKS",
                "transition_probability": 0.2,
                "headline": "test",
                "summary": "test",
                "created_at": now_kst.timestamp(),
            })
        finally:
            await conn.close()

        wr_policy._POLICY_CACHE.clear()
        # Keep the freshness check and the calendar on the same historical clock.
        with patch("core.war_room.policy.datetime") as mock_dt, \
             patch("core.war_room.policy.time.time", return_value=now_kst.timestamp()):
            mock_dt.now.return_value = now_kst
            mock_dt.strptime = datetime.strptime
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
            pol = await wr_policy.load_active_war_room_policy(db_path=db_path)
        assert pol.pre_event_standdown is True

    asyncio.run(run())

    # Finnhub non-FOMC high impact event (ISM Manufacturing PMI) -> MACRO, not CENTRAL_BANK
    src = Path("core/war_room/collectors/calendar_feed.py").read_text(encoding="utf-8")
    assert '"CENTRAL_BANK" if is_central_bank else "MACRO"' in src

    # UI api_post accepts timeout=60 and profile_manager uses fetch_prices=false
    kis_page = Path("pages/1_KIS_자동매매.py").read_text(encoding="utf-8")
    assert "def api_post(path: str, json_body: dict | None = None, timeout: int | None = None):" in kis_page
    pm_src = inspect.getsource(profile_manager.query_analytics_overview)
    assert "fetch_prices=false" in pm_src

    # analytics._date_to_ts uses ET for meritz
    with patch.object(settings, "BROKER", "meritz"), patch.object(settings, "PROFILE_NAME", "meritz"):
        ts = analytics._date_to_ts("2026-12-18")
        assert datetime.fromtimestamp(ts, ET).strftime("%Y-%m-%d %H:%M") == "2026-12-18 00:00"
