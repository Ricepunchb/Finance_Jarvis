"""Phase 1 (P0) 전수감사 치명적 버그 회귀 테스트."""
import asyncio
from datetime import date, datetime
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from core import db
from core.config import settings
from core.execution import is_emergency_reason
from core.fundamentals.naver_research import fetch_research_detail
from core.fundamentals.overseas_consensus import fetch_overseas_consensus, fetch_overseas_research
from core.intel import db as intel_db
from core.llm.base import DecisionResult
from core.llm.decision_provider import ShadowDecisionRouter
from core.meritz_overseas import MeritzApiError, order as meritz_order
from core.news.sentiment import get_symbol_sentiment
from core.risk import RiskManager
from core.signal_engine import _onboarding_action
from core.us_market.client import get_us_market_status
from core.us_market.discovery import _evaluate_single_us_candidate
from core.us_market.rebalance import (
    USRebalanceItem,
    USRebalancePlan,
    analyze_us_portfolio_drift,
    execute_us_rebalance_plan,
)
from core.utils.us_calendar import is_us_market_open_now, is_us_trading_day
from core.war_room import db as wr_db
from core.war_room.collectors.calendar_feed import build_recurring_macro_calendar
from core.war_room.collectors.global_events import classify_shock_domain
from core.war_room.collectors.market_macro import _classify_market_signal
from core.war_room.collectors.plumbing import parse_fiscal_auctions_payload
from core.war_room.collectors.positioning import parse_kalshi_fomc_payload
from core.war_room.collectors.youtube_monitor import resolve_channel_id_from_handle
from core.war_room.fact_checker import verify_shock_events
from core.war_room.models import RegimeAssessment, ShockEventItem
from core.war_room.policy import _check_pre_event_standdown
from core.war_room.regime_engine import evaluate_macro_regime
from core.war_room.scorecard import evaluate_due_shadow_events

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")


def test_us_calendar_holidays_and_trading_hours():
    assert is_us_trading_day(date(2026, 11, 26)) is False  # Thanksgiving
    assert is_us_trading_day(date(2026, 12, 25)) is False  # Christmas
    assert is_us_trading_day(date(2027, 1, 1)) is False    # New Year's Day
    assert is_us_trading_day(date(2026, 4, 3)) is False    # Good Friday
    assert is_us_trading_day(date(2026, 12, 18)) is True

    thanksgiving_noon = datetime(2026, 11, 26, 12, 0, tzinfo=NY)
    assert is_us_market_open_now(thanksgiving_noon) is False
    st = get_us_market_status(thanksgiving_noon)
    assert st["is_regular_open"] is False
    assert st["is_holiday"] is True


def test_emergency_exit_reasons_include_income_etf():
    assert is_emergency_reason("INCOME_STOP_LOSS") is True
    assert is_emergency_reason("INCOME_NAV_BREAK") is True
    assert is_emergency_reason("US_INCOME_TR_STOP_LOSS") is True


def test_execute_us_rebalance_plan_unique_cycle_and_guards(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "meritz.db"))

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            plan = USRebalancePlan(
                trigger_type="BAND_DRIFT",
                total_equity_usd=2000.0,
                available_usd=1000.0,
                total_sell_usd=0.0,
                total_buy_usd=300.0,
                projected_residual_usd=700.0,
                items=[
                    USRebalanceItem(
                        symbol="WMT",
                        exchange="NASD",
                        action="BUY",
                        qty=2,
                        estimated_price=150.0,
                        estimated_amount_usd=300.0,
                        pre_weight=0.1,
                        post_weight=0.25,
                        reason="drift",
                    )
                ],
                rationale="test",
            )
            monkeypatch.setattr(settings, "SHADOW_MODE", False)
            monkeypatch.setattr(settings, "I_UNDERSTAND_REAL_MONEY_RISK", True)
            monkeypatch.setattr("core.us_market.client.get_us_market_status", lambda: {"is_regular_open": True})
            await db.set_state(conn, "engine_running", "1")
            await db.set_state(conn, "manual_resume_required", "1")
            blocked = await execute_us_rebalance_plan(conn, plan, client=object(), shadow_mode=False)
            assert blocked["status"] == "BLOCKED"

            await db.set_state(conn, "manual_resume_required", "0")
            with patch("core.meritz_overseas.get_buyable_cash", new=AsyncMock(return_value={"ovrs_ord_psbl_amt": "1000", "max_ord_psbl_qty": "10"})), \
                 patch("core.meritz_overseas.order", new=AsyncMock(side_effect=[{"ODNO": "12345"}, {"ODNO": "12346"}])) as send:
                res1 = await execute_us_rebalance_plan(conn, plan, client=object(), shadow_mode=False)
                retry = await execute_us_rebalance_plan(conn, plan, client=object(), shadow_mode=False)
                assert retry["status"] == "FAILED"
                assert send.await_count == 1

                async def settle():
                    pending = await db.get_unresolved_intents(conn)
                    assert len(pending) == 1
                    iid = pending[0]["intent_id"]
                    await db.record_rest_fill(conn, iid, 2, 150)
                    await db.update_order_intent(conn, iid, "FILLED")

                await settle()
                res2 = await execute_us_rebalance_plan(conn, plan, client=object(), shadow_mode=False)
            assert res1["status"] == res2["status"] == "SUBMITTED"
            assert res1["executed_count"] == 0 and res2["submitted_count"] == 1
            assert await db.get_state(conn, "us_last_known_available_usd") is None
            await settle()
            cur = await conn.execute("SELECT cycle_id, status FROM order_intents WHERE symbol='WMT' ORDER BY intent_id ASC")
            rows = await cur.fetchall()
            assert len(rows) == 2
            assert rows[0]["cycle_id"] != rows[1]["cycle_id"]
            assert rows[0]["cycle_id"] > 0

            await db.set_state(conn, "us_last_rebalance_executed_at", "111.0")
            res_shadow = await execute_us_rebalance_plan(conn, plan, client=None, shadow_mode=True)
            assert res_shadow["status"] == "SUCCESS"
            assert await db.get_state(conn, "us_last_rebalance_executed_at") == "111.0"
        finally:
            await conn.close()

    asyncio.run(_run())


def test_analyze_us_portfolio_drift_zero_cash_and_readonly_inflow(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "drift.db"))

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.set_state(conn, "us_last_known_available_usd", "500.0")
            with patch("core.meritz_overseas.get_balance", new=AsyncMock(return_value={"holdings": [], "summary": {}})), \
                 patch("core.meritz_overseas.get_buyable_cash", new=AsyncMock(return_value={"ovrs_ord_psbl_amt": "0.0"})), \
                 patch("core.us_market.rebalance.get_us_quote", new=AsyncMock(return_value={"price": 100.0, "name": "WMT"})):
                drift = await analyze_us_portfolio_drift(conn, client=object(), target_weights={"WMT": 1.0})
            assert drift["available_usd"] == 0.0
            assert await db.get_state(conn, "us_last_known_available_usd") == "500.0"

            with patch("core.meritz_overseas.get_balance", new=AsyncMock(return_value={"holdings": [], "summary": {}})), \
                 patch("core.meritz_overseas.get_buyable_cash", new=AsyncMock(return_value={"ovrs_ord_psbl_amt": "800.0"})), \
                 patch("core.us_market.rebalance.get_us_quote", new=AsyncMock(return_value={"price": 100.0, "name": "WMT"})):
                drift1 = await analyze_us_portfolio_drift(conn, client=object(), target_weights={"WMT": 1.0})
                drift2 = await analyze_us_portfolio_drift(conn, client=object(), target_weights={"WMT": 1.0})
            assert drift1["inflow_detected_usd"] == 300.0
            assert drift2["inflow_detected_usd"] == 300.0
        finally:
            await conn.close()

    asyncio.run(_run())


def test_meritz_order_fails_closed_on_cash_probe_error():
    async def _run():
        client = MagicMock()
        with patch("core.meritz_overseas.get_buyable_cash", new=AsyncMock(side_effect=RuntimeError("API timeout"))):
            with pytest.raises(MeritzApiError) as ei:
                await meritz_order(client, "NASD", "WMT", "buy", 1, 100.0, shadow=False)
            assert ei.value.rsp_cd == "USD_CASH_VERIFY_FAILED"

    asyncio.run(_run())


def test_onboarding_action_respects_usd_limit_on_meritz(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "MAX_ORDER_NOTIONAL_USD", 1000.0)
    monkeypatch.setattr(settings, "MAX_ORDER_NOTIONAL_KRW", 1_000_000)
    monkeypatch.setattr(settings, "ONBOARDING_DAYS", 5)
    monkeypatch.setattr(settings, "MAX_POSITION_PCT", 0.5)
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "onboard.db"))

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            risk = RiskManager(conn)
            act = await _onboarding_action(
                symbol="BKNG",
                price=2500.0,
                target_weight=0.4,
                drift=SimpleNamespace(current_weight=0.0, required_direction="BUY"),
                combined={"direction": "BUY", "strength": 0.8},
                current_position_value=0.0,
                total_equity=10000.0,
                risk=risk,
                accumulation_mode=False,
            )
            assert act is None
        finally:
            await conn.close()

    asyncio.run(_run())


def test_naver_research_reads_goal_price():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "researchContent": {
            "content": "<p>좋음</p>",
            "opinion": "매수",
            "goalPrice": "280000",
            "priceAtWriteDate": "204000",
        }
    }
    mock_resp.raise_for_status = MagicMock()
    with patch("core.fundamentals.naver_research.requests.get", return_value=mock_resp):
        detail = fetch_research_detail(98370)
    assert detail["target_price"] == 280000.0


def test_semantic_profile_handles_hyphen_dates_negative_and_intel_news(tmp_path, monkeypatch):
    intel_path = tmp_path / "intel.db"
    monkeypatch.setattr(settings, "INTEL_DB_PATH", str(intel_path))
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "acct.db"))

    async def _run():
        await intel_db.init_intel_db(str(intel_path))
        iconn = await intel_db.get_intel_connection(str(intel_path))
        try:
            await intel_db.insert_event_node(
                iconn,
                node_id="n1",
                symbol="005930",
                market="KR",
                canonical_title="삼성전자 호실적",
                tokens=["삼성전자"],
                sentiment_direction="BUY",
                sentiment_score=0.75,
                sentiment_reasoning="호실적",
            )
        finally:
            await iconn.close()

        await db.init_db()
        aconn = await db.get_connection()
        try:
            today_hyphen = datetime.now(tz=KST).strftime("%Y-%m-%d")
            await aconn.execute(
                "INSERT INTO research_reports (research_id, symbol, broker, title, write_date, opinion, target_price, price_at_write, analysis_json, fetched_at) "
                "VALUES (1001, '005930', '미래', '리포트', ?, '매도', 50000, 60000, ?, ?)",
                (today_hyphen, json.dumps({"stance": "NEGATIVE", "summary": "부진"}), 1e9),
            )
            await aconn.commit()
            prof = await db.get_symbol_semantic_profile(aconn, "005930")
            assert prof["news_count"] == 1
            assert prof["avg_news_sentiment"] == pytest.approx(0.75)
            assert prof["report_count"] == 1
            assert prof["report_stance_counts"]["CAUTION"] == 1
            assert prof["target_price"] == 50000.0
        finally:
            await aconn.close()

    asyncio.run(_run())


def test_us_sentiment_consumer_reads_intel_db_directly(tmp_path, monkeypatch):
    intel_path = tmp_path / "intel.db"
    monkeypatch.setattr(settings, "INTEL_DB_PATH", str(intel_path))
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "acct.db"))
    monkeypatch.setattr(settings, "INTEL_ROLE", "consumer")
    monkeypatch.setattr(settings, "INTEL_ALLOW_ON_DEMAND_FALLBACK", False)

    async def _run():
        await intel_db.init_intel_db(str(intel_path))
        iconn = await intel_db.get_intel_connection(str(intel_path))
        try:
            await intel_db.insert_event_node(
                iconn,
                node_id="us1",
                symbol="AMZN",
                market="US",
                canonical_title="Amazon AWS growth accelerates",
                tokens=["amazon", "aws"],
                sentiment_direction="BUY",
                sentiment_score=0.65,
                sentiment_reasoning="strong cloud",
            )
        finally:
            await iconn.close()

        await db.init_db()
        aconn = await db.get_connection()
        try:
            with patch("core.news.sentiment.fetch_recent_news") as mock_fetch:
                res = await get_symbol_sentiment(aconn, MagicMock(), "AMZN")
                mock_fetch.assert_not_called()
            assert res is not None
            assert res["direction"] == "BUY"
            assert res["source"] == "intel_db_direct"
        finally:
            await aconn.close()

    asyncio.run(_run())


def test_overseas_consensus_source_prevents_strong_sell_inversion():
    with patch("core.fundamentals.overseas_consensus.requests.get", side_effect=RuntimeError("no naver")), \
         patch("core.fundamentals.overseas_consensus.yfinance_client.fetch_analyst_targets", return_value={
             "target_price_mean": 100.0,
             "recomm_mean": 4.8,
             "last_close": 100.0,
         }), \
         patch("core.fundamentals.overseas_consensus.fetch_overseas_research", return_value=[]):
        cons = fetch_overseas_consensus("TEST", "NASD")
    assert cons["recomm_source"] == "yfinance"

    df = pd.DataFrame({
        "close": [100.0] * 30,
        "high": [101.0] * 30,
        "low": [99.0] * 30,
        "open": [100.0] * 30,
        "volume": [1e6] * 30,
    })

    async def _run():
        with patch("core.us_market.discovery.get_us_daily_bars", new=AsyncMock(return_value=df)), \
             patch("core.us_market.discovery.get_us_quote", new=AsyncMock(return_value={"price": 100.0, "change_pct": 0.0})), \
             patch("core.us_market.discovery.fetch_overseas_consensus", return_value=cons):
            return await _evaluate_single_us_candidate(
                {"symbol": "TEST", "name": "Test Inc", "sector": "Tech", "exchange": "NASD"},
                sector_map={},
                active_weights={},
                recent_alerts_by_sym={},
            )

    cand = asyncio.run(_run())
    assert cand is not None
    assert cand.recommendation_key == "strong_sell"
    assert cand.consensus_pts <= 4.0

    stale_resp = MagicMock()
    stale_resp.status_code = 200
    stale_resp.text = "[{}]"
    stale_resp.json.return_value = [
        {"title": "2022 Old Report", "analystNotePublishDate": "2022.11.17", "researchId": 1}
    ]
    with patch("core.fundamentals.overseas_consensus.requests.get", return_value=stale_resp), \
         patch("core.fundamentals.overseas_consensus.yfinance_client.fetch_upgrades_downgrades", return_value=[
             {"broker": "Morgan Stanley", "title": "Upgrade", "date": "20261215"}
         ]):
        reps = fetch_overseas_research("NVDA", "NASD")
    assert len(reps) == 1
    assert reps[0]["broker"] == "Morgan Stanley"


def test_laya_sell_escalates_to_gemini_and_caps_unverified():
    async def _run():
        dec = MagicMock()
        dec.model_name = "laya-router"
        dec.classify_news_veto = AsyncMock(return_value=DecisionResult(
            label="SELL", confidence=0.92, probabilities={"SELL": 0.92}, latency_ms=10.0, model="laya-router"
        ))
        llm = MagicMock()
        llm.analyze_news = AsyncMock(return_value={"direction": "BUY", "strength": 0.7, "reasoning": "Gemini verified"})
        tracker = MagicMock()
        tracker.record = AsyncMock()

        router = ShadowDecisionRouter(
            llm_provider=llm, decision_provider=dec, usage_tracker=tracker, mode="active"
        )
        res = await router.analyze_news("005930", "마이크론 역대급 실적 삼전닉스 기대", "")
        assert res["direction"] == "BUY"
        llm.analyze_news.assert_awaited_once()

        llm.analyze_news = AsyncMock(side_effect=RuntimeError("402"))
        res_cap = await router.analyze_news("005930", "악재 테스트", "")
        assert res_cap["direction"] == "SELL"
        assert res_cap["strength"] <= 0.55

    asyncio.run(_run())


def test_war_room_scorecard_hype_threshold_grading(tmp_path):
    async def _run():
        intel_path = str(tmp_path / "intel.db")
        await wr_db.init_war_room_db(intel_path)
        conn = await intel_db.get_intel_connection(intel_path)
        try:
            now = time.time()
            eid = await wr_db.record_shadow_event(
                conn,
                {
                    "created_at": now - 8 * 86400,
                    "eval_after_ts": now - 3600,
                    "profile": "meritz",
                    "integration_mode": "shadow",
                    "stage": "MODE3_SIGNAL",
                    "rule_name": "HYPE_THRESHOLD_OR_SIZE",
                    "symbol": "FBY",
                    "market": "US",
                    "baseline_action": "BUY 46",
                    "war_room_action": "BUY 37",
                    "ref_price": 10.0,
                    "defcon_level": 4,
                    "regime": "REFLATION",
                    "reason": "hype cut",
                },
            )
            with patch("core.war_room.scorecard._fetch_latest_price_for_shadow_sync", return_value=10.269):
                cnt = await evaluate_due_shadow_events(conn, now_ts=now)
            assert cnt == 1
            cur = await conn.execute("SELECT value_add_label FROM war_room_shadow_log WHERE id = ?", (eid,))
            row = await cur.fetchone()
            assert row["value_add_label"] == "OPPORTUNITY_MISS"
        finally:
            await conn.close()

    asyncio.run(_run())


def test_youtube_handle_prefers_canonical_over_featured():
    async def _run():
        html = (
            '<html><head>'
            '<link rel="canonical" href="https://www.youtube.com/channel/UCsJ6RuBiTVWRX156FVbeaGg">'
            '</head><body>'
            '{"channelId":"UCJo6G1u0e_-wS-JQn3T-zEw"}'
            '</body></html>'
        )
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.text = AsyncMock(return_value=html)
        mock_cm = MagicMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_cm.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.get.return_value = mock_cm

        cid = await resolve_channel_id_from_handle(session, "@syukaworld")
        assert cid == "UCsJ6RuBiTVWRX156FVbeaGg"

    asyncio.run(_run())


def test_global_events_and_fact_checker_no_false_positive_burger_or_customs():
    assert classify_shock_domain("맘스터치, 일본 11호점 개점…세이부도코로자와SC점 출점", "") is None
    assert classify_shock_domain("관세청, 가족·지인 명의로 숨긴 체납자 가상자산도 추적", "") is None

    now = datetime.now(tz=KST).timestamp()
    events = [
        ShockEventItem(
            event_id="burger", domain="SYSTEMIC_CREDIT",
            title="맘스터치, 일본 11호점 세이부도코로자와SC점 개점",
            summary="일본 매장 출점", source="연합뉴스 경제", source_tier=1, url="", published_at=now, severity_score=72,
        ),
        ShockEventItem(
            event_id="customs", domain="SANCTIONS_TRADE",
            title="관세청, 체납자 가상자산 추적",
            summary="세정 행정", source="연합뉴스 경제", source_tier=1, url="", published_at=now, severity_score=72,
        ),
    ]
    metrics = [{"series_id": "YF_DXY", "name": "DXY", "value": 106.2, "z_score": 2.3, "change_pct": 0.05, "unit": "pt"}]
    regime = RegimeAssessment(
        current_regime="REFLATION", predicted_regime="GOLDILOCKS", transition_probability=0.5,
        growth_score=40.0, inflation_score=40.0, liquidity_score=-10.0, credit_stress_score=20.0,
        leading_score=10.0, coincident_score=10.0, lagging_score=10.0, hard_data_health=60.0, defcon_base=4,
    )
    verified = verify_shock_events(events, metrics, regime)
    for ev in verified:
        assert ev.verdict != "STRUCTURAL_SHOCK"


def test_pre_event_standdown_fomc_midnight_and_calendar_holidays():
    cal = [
        {"event_key": "fomc:2026-12-09", "event_date": "2026-12-09", "region": "US", "category": "CENTRAL_BANK", "title": "FOMC", "importance": "HIGH"},
        {"event_key": "earn:NVDA:2026-12-10", "event_date": "2026-12-10", "region": "US", "category": "EARNINGS", "title": "NVDA", "importance": "HIGH"},
    ]
    sd, _, syms = _check_pre_event_standdown(cal, now_dt=datetime(2026, 12, 10, 1, 30, tzinfo=KST))
    assert sd is True
    assert "NVDA" in syms

    cal_cpi = [{"event_key": "us_cpi:2026-12", "event_date": "2026-12-16", "region": "US", "category": "INFLATION", "title": "CPI", "importance": "HIGH"}]
    sd_after, _, _ = _check_pre_event_standdown(cal_cpi, now_dt=datetime(2026, 12, 16, 23, 10, tzinfo=KST))
    assert sd_after is False

    cal_events = build_recurring_macro_calendar(anchor_date=date(2026, 12, 19), months_ahead=2)
    by_key = {e["event_key"]: e["event_date"] for e in cal_events}
    assert by_key["us_pce:2026-12"] != "2026-12-25"
    assert by_key["us_nfp:2027-01"] != "2027-01-01"


def test_phase13_collector_typos_and_sort_fixes():
    assert _classify_market_signal("YF_AGRI", 25.0, 2.1, 0.5) == "DANGER"

    pts = parse_fiscal_auctions_payload({
        "data": [{
            "record_date": "2026-10-15",
            "security_term": "9-Year 11-Month",
            "original_security_term": "10-Year",
            "inflation_index_security": "No",
            "bid_to_cover_ratio": "2.77",
            "indirect_bidder_accepted": "70",
            "total_accepted": "100",
            "high_yield": "4.20",
        }]
    })
    assert any(p.series_id == "FISCAL_US_10Y_BTC" and p.value == 2.77 for p in pts)

    kpts = parse_kalshi_fomc_payload({
        "events": [
            {"event_ticker": "KXFEDDECISION-27APR", "strike_date": "2027-04-28T18:00:00Z", "markets": [{"ticker": "KXFEDDECISION-27APR-H0", "last_price_dollars": 0.90}]},
            {"event_ticker": "KXFEDDECISION-27MAR", "strike_date": "2027-03-17T18:00:00Z", "markets": [{"ticker": "KXFEDDECISION-27MAR-H0", "last_price_dollars": 0.55}]},
        ]
    })
    hold_pt = [p for p in kpts if p.series_id == "KALSHI_FOMC_HOLD_PROB"]
    assert hold_pt and hold_pt[0].value == pytest.approx(55.0)

    reg_no_quits = evaluate_macro_regime([{"series_id": "FRED_US_ICSA", "value": 210.0, "z_score": 0.0}])
    reg_with_quits = evaluate_macro_regime([
        {"series_id": "FRED_US_ICSA", "value": 210.0, "z_score": 0.0},
        {"series_id": "FRED_US_JOLTS_QUITS", "value": 2.4, "z_score": 2.0},
    ])
    assert reg_with_quits.growth_score > reg_no_quits.growth_score


def test_is_active_weight_from_proposer(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "proposer.db"))

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            p1 = await db.propose_target_weight(conn, "CHPY", 0.0, proposed_by="system_3sleeve")
            await db.decide_target_weight(conn, p1, True)
            p2 = await db.propose_target_weight(conn, "FBY", 0.0, proposed_by="user")
            await db.decide_target_weight(conn, p2, True)

            assert await db.is_active_weight_from_proposer(conn, "CHPY", "system_3sleeve") is True
            assert await db.is_active_weight_from_proposer(conn, "FBY", "system_3sleeve") is False
            assert await db.is_active_weight_from_proposer(conn, "FBY", "user") is True
        finally:
            await conn.close()

    asyncio.run(_run())
