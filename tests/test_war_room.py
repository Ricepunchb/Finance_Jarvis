# tests/test_war_room.py
"""미래전략실(Strategic War Room) 단위 및 통합 테스트."""
from __future__ import annotations

import asyncio
import time
from datetime import date, timedelta

import pytest

from core.intel import db as intel_db
from core.war_room import db as wr_db
from core.war_room.api_keys import get_api_integration_status
from core.war_room.collectors.calendar_feed import build_recurring_macro_calendar
from core.war_room.collectors.global_events import classify_shock_domain, deduplicate_shock_events
from core.war_room.collectors.youtube_monitor import extract_claim_signals, parse_youtube_input
from core.war_room.fact_checker import verify_shock_events, verify_youtube_claims
from core.war_room.models import ShockEventItem
from core.war_room.regime_engine import evaluate_macro_regime
from core.war_room.scorecard import (
    evaluate_due_forecasts,
    maybe_record_forecast_snapshots,
    score_single_forecast,
    summarize_scorecard,
)
from core.war_room.service import format_war_room_telegram_briefing, get_latest_strategic_context
from core.war_room.strategist import (
    compute_briefing_fingerprint,
    compute_final_defcon,
    enrich_shock_butterfly_effects,
    generate_strategic_briefing,
)


def _goldilocks_metrics():
    return [
        {"series_id": "YF_VIX", "name": "VIX", "horizon": "COINCIDENT", "value": 13.5, "z_score": -0.5, "signal": "POSITIVE", "unit": "pt"},
        {"series_id": "YF_MOVE", "name": "MOVE", "horizon": "LEADING", "value": 88.0, "z_score": -0.4, "signal": "POSITIVE", "unit": "pt"},
        {"series_id": "YF_US10Y", "name": "US10Y", "horizon": "LEADING", "value": 3.8, "z_score": -0.3, "signal": "POSITIVE", "unit": "%"},
        {"series_id": "YF_USDKRW", "name": "USD/KRW", "horizon": "LEADING", "value": 1310.0, "z_score": -0.4, "signal": "POSITIVE", "unit": "원"},
        {"series_id": "YF_HYG_IEF_RATIO", "name": "HYG/IEF", "horizon": "LEADING", "value": 0.85, "z_score": 1.1, "signal": "POSITIVE", "unit": "ratio"},
        {"series_id": "YF_XLY_XLP_RATIO", "name": "XLY/XLP", "horizon": "LEADING", "value": 2.4, "z_score": 1.2, "signal": "POSITIVE", "unit": "ratio"},
        {"series_id": "YF_COPPER", "name": "Copper", "horizon": "LEADING", "value": 4.6, "z_score": 1.0, "signal": "POSITIVE", "unit": "$"},
        {"series_id": "YF_SOX", "name": "SOX", "horizon": "LEADING", "value": 5200.0, "z_score": 1.3, "signal": "POSITIVE", "unit": "pt"},
        {"series_id": "YF_WTI", "name": "WTI", "horizon": "LEADING", "value": 68.0, "z_score": -0.5, "signal": "NEUTRAL", "unit": "$"},
        {"series_id": "YF_SPY", "name": "SPY", "horizon": "COINCIDENT", "value": 580.0, "z_score": 0.8, "signal": "POSITIVE", "unit": "$"},
        {"series_id": "YF_KOSPI", "name": "KOSPI", "horizon": "COINCIDENT", "value": 2800.0, "z_score": 0.5, "signal": "POSITIVE", "unit": "pt"},
        {"series_id": "FRED_US_CPI_YOY", "name": "US CPI", "horizon": "LAGGING", "value": 2.1, "signal": "POSITIVE", "unit": "%"},
        {"series_id": "FRED_US_CORE_PCE_YOY", "name": "Core PCE", "horizon": "LAGGING", "value": 2.0, "signal": "POSITIVE", "unit": "%"},
        {"series_id": "FRED_US_GDP_YOY", "name": "US GDP", "horizon": "LAGGING", "value": 2.8, "signal": "POSITIVE", "unit": "%"},
        {"series_id": "FRED_US_ICSA", "name": "ICSA", "horizon": "LEADING", "value": 205.0, "signal": "POSITIVE", "unit": "천건"},
        {"series_id": "FRED_HY_OAS", "name": "HY OAS", "horizon": "LEADING", "value": 2.9, "signal": "POSITIVE", "unit": "%p"},
        {"series_id": "FRED_NET_LIQUIDITY", "name": "Net Liq", "horizon": "LEADING", "value": 6.2, "change_pct": 2.5, "signal": "POSITIVE", "unit": "조$"},
        {"series_id": "YF_US_EARNINGS_BREADTH", "name": "Earnings Beat", "horizon": "COINCIDENT", "value": 82.0, "signal": "POSITIVE", "unit": "%"},
    ]


def _stagflation_metrics():
    return [
        {"series_id": "YF_VIX", "name": "VIX", "horizon": "COINCIDENT", "value": 32.0, "z_score": 2.6, "signal": "DANGER", "unit": "pt"},
        {"series_id": "YF_MOVE", "name": "MOVE", "horizon": "LEADING", "value": 135.0, "z_score": 2.1, "signal": "DANGER", "unit": "pt"},
        {"series_id": "YF_US10Y", "name": "US10Y", "horizon": "LEADING", "value": 5.1, "z_score": 2.0, "signal": "DANGER", "unit": "%"},
        {"series_id": "YF_USDKRW", "name": "USD/KRW", "horizon": "LEADING", "value": 1465.0, "z_score": 2.2, "signal": "DANGER", "unit": "원"},
        {"series_id": "YF_HYG_IEF_RATIO", "name": "HYG/IEF", "horizon": "LEADING", "value": 0.72, "z_score": -2.3, "signal": "DANGER", "unit": "ratio"},
        {"series_id": "YF_XLY_XLP_RATIO", "name": "XLY/XLP", "horizon": "LEADING", "value": 1.7, "z_score": -1.9, "signal": "DANGER", "unit": "ratio"},
        {"series_id": "YF_COPPER", "name": "Copper", "horizon": "LEADING", "value": 3.5, "z_score": -1.8, "signal": "DANGER", "unit": "$"},
        {"series_id": "YF_WTI", "name": "WTI", "horizon": "LEADING", "value": 102.0, "z_score": 2.5, "signal": "DANGER", "unit": "$"},
        {"series_id": "YF_TIP_IEF_RATIO", "name": "TIP/IEF", "horizon": "LEADING", "value": 1.18, "z_score": 2.0, "signal": "WARNING", "unit": "ratio"},
        {"series_id": "FRED_US_CPI_YOY", "name": "US CPI", "horizon": "LAGGING", "value": 4.4, "signal": "DANGER", "unit": "%"},
        {"series_id": "FRED_US_CORE_PCE_YOY", "name": "Core PCE", "horizon": "LAGGING", "value": 4.1, "signal": "DANGER", "unit": "%"},
        {"series_id": "FRED_US_GDP_YOY", "name": "US GDP", "horizon": "LAGGING", "value": 0.4, "signal": "DANGER", "unit": "%"},
        {"series_id": "FRED_US_ICSA", "name": "ICSA", "horizon": "LEADING", "value": 295.0, "signal": "DANGER", "unit": "천건"},
        {"series_id": "FRED_HY_OAS", "name": "HY OAS", "horizon": "LEADING", "value": 5.6, "signal": "DANGER", "unit": "%p"},
        {"series_id": "FRED_NET_LIQUIDITY", "name": "Net Liq", "horizon": "LEADING", "value": 5.5, "change_pct": -4.2, "signal": "WARNING", "unit": "조$"},
    ]


def test_db_init_seeds_default_youtube_presets_and_custom_crud(tmp_path):
    db_file = str(tmp_path / "intel_test.db")

    async def _run():
        await wr_db.init_war_room_db(db_file)
        conn = await intel_db.get_intel_connection(db_file)
        try:
            channels = await wr_db.list_youtube_channels(conn)
            names = {c["name"] for c in channels}
            assert "Bloomberg Television" in names
            assert "CNBC Television" in names
            assert "한국경제TV" in names
            assert "매일경제TV" in names
            assert len(channels) >= 4

            # 프리셋은 삭제 불가 보호
            preset_id = channels[0]["id"]
            assert await wr_db.delete_youtube_channel(conn, preset_id) is False

            # 사용자 커스텀 채널 추가 -> 토글 -> 삭제
            ch_key, cid, handle = parse_youtube_input("https://www.youtube.com/@3protv")
            assert ch_key == "@3protv"
            assert handle == "@3protv"
            new_pk = await wr_db.add_youtube_channel(
                conn, channel_key=ch_key, name="삼프로TV", channel_id=cid, handle=handle, region="KR", role="narrative"
            )
            assert new_pk > 0
            await wr_db.toggle_youtube_channel(conn, new_pk, False)
            enabled_only = await wr_db.list_youtube_channels(conn, only_enabled=True)
            assert all(c["id"] != new_pk for c in enabled_only)
            assert await wr_db.delete_youtube_channel(conn, new_pk) is True
        finally:
            await conn.close()

    asyncio.run(_run())


def test_regime_engine_goldilocks_vs_stagflation():
    gold = evaluate_macro_regime(_goldilocks_metrics())
    assert gold.current_regime == "GOLDILOCKS"
    assert gold.predicted_regime == "GOLDILOCKS"
    assert gold.hard_data_health >= 65.0
    assert gold.defcon_base == 5

    stag = evaluate_macro_regime(_stagflation_metrics())
    assert stag.current_regime == "STAGFLATION"
    assert stag.credit_stress_score >= 65.0
    assert stag.defcon_base <= 2


def test_fact_checker_separates_rhetoric_false_panic_and_structural_shock():
    gold_metrics = _goldilocks_metrics()
    gold_regime = evaluate_macro_regime(gold_metrics)

    # 1. 정치인 엄포 (시장 |Z| < 1.0) -> 수사적 블러핑 (DEFCON 유지)
    rhetoric_ev = ShockEventItem(
        event_id="ev1",
        domain="POLITICS_POLICY",
        title="Politician threatens sweeping tariff rhetoric",
        summary="Verbal threat without executive order",
        source="News Wire",
        source_tier=2,
        url="https://example.com/1",
        published_at=time.time(),
        severity_score=65,
    )
    checked_gold = verify_shock_events([rhetoric_ev], gold_metrics, gold_regime)
    assert checked_gold[0].verdict == "RHETORIC_NOISE"
    defcon_gold, _ = compute_final_defcon(gold_regime, checked_gold)
    assert defcon_gold == 5

    # 2. 실제 전쟁 + 유가/VIX Z-Score 급등 -> 실질적 구조 쇼크 (DEFCON 격상)
    stag_metrics = _stagflation_metrics()
    stag_regime = evaluate_macro_regime(stag_metrics)
    war_ev = ShockEventItem(
        event_id="ev2",
        domain="GEOPOLITICS",
        title="Hormuz strait blockade triggers oil supply shock",
        summary="Oil surges above 100",
        source="Reuters",
        source_tier=1,
        url="https://example.com/2",
        published_at=time.time(),
        severity_score=82,
    )
    checked_war = verify_shock_events([war_ev], stag_metrics, stag_regime)
    assert checked_war[0].verdict == "STRUCTURAL_SHOCK"
    assert checked_war[0].market_z_score >= 2.0

    # 2-b. 방향성 검증: 원화 강세(USDKRW z=-2.5)는 위험 방향이 아니므로 구조 쇼크로 오판하지 않아야 함
    krw_strong_metrics = [
        {**m, "z_score": -2.5} if m["series_id"] == "YF_USDKRW" else m for m in gold_metrics
    ]
    checked_non_shock = verify_shock_events(
        [
            ShockEventItem(
                event_id="ev2b",
                domain="GEOPOLITICS",
                title="Minor regional tension headline",
                summary="Markets calm",
                source="Blog",
                source_tier=2,
                url="https://example.com/2b",
                published_at=time.time(),
                severity_score=66,
            )
        ],
        krw_strong_metrics,
        gold_regime,
    )
    assert checked_non_shock[0].verdict != "STRUCTURAL_SHOCK"
    assert checked_non_shock[0].market_z_score == 0.0

    # 3. 유튜브 선동 검증: 골디락스 장세에서 폭락 선동 -> 가짜 패닉 (FALSE_PANIC)
    sig = extract_claim_signals("긴급!! 내일 증시 대폭락 붕괴 시작 무조건 팔고 도망가라!", "침체 확정 리먼 사태")
    assert sig["crowd_stance"] == "FEAR"
    assert sig["hype_score"] >= 70
    yt_checked, crowd_temp, hype_div = verify_youtube_claims(
        [{"video_id": "v1", "channel_key": "@test", "channel_name": "선동채널", "channel_role": "narrative", "title": "대폭락!", "url": "https://youtu.be/v1", **sig}],
        gold_metrics,
        gold_regime,
    )
    assert yt_checked[0]["verdict"] == "FALSE_PANIC"
    assert crowd_temp < 35.0
    assert hype_div == "FALSE_PANIC"


def test_butterfly_briefing_scorecard_and_strategic_context(tmp_path):
    db_file = str(tmp_path / "intel_sc.db")
    gold_metrics = _goldilocks_metrics()
    gold_regime = evaluate_macro_regime(gold_metrics)

    ev = ShockEventItem(
        event_id="ev_semi",
        domain="SANCTIONS_TRADE",
        title="US export control review on AI chips affecting NVDA",
        summary="Semiconductor export rules",
        source="CNBC",
        source_tier=1,
        url="https://example.com/semi",
        published_at=time.time(),
        severity_score=70,
        verdict="FACT_ALIGNED",
    )
    enrich_shock_butterfly_effects([ev], portfolio_symbols=(["NVDA", "SGOV"], ["005930"]))
    assert "NVDA" in ev.affected_symbols
    assert "005930" in ev.affected_symbols
    assert len(ev.butterfly_chain) >= 3

    async def _run():
        await wr_db.init_war_room_db(db_file)
        briefing = await generate_strategic_briefing(
            gold_regime, [ev], crowd_temp=30.0, hype_div="FALSE_PANIC", use_llm=False
        )
        assert briefing["integration_mode"] in ("advisory", "shadow", "context", "guarded")
        assert briefing["model_used"] == "rule_based"
        tg_msg = format_war_room_telegram_briefing(briefing)
        assert "미래전략실 전략 브리핑" in tg_msg
        expected_label = {
            "advisory": "모드 1",
            "shadow": "Shadow",
            "context": "모드 2 활성",
            "guarded": "모드 2+3 전면 활성",
        }
        assert expected_label[briefing["integration_mode"]] in tg_msg

        conn = await intel_db.get_intel_connection(db_file)
        try:
            bid = await wr_db.save_briefing(conn, briefing)
            fids = await maybe_record_forecast_snapshots(conn, bid, briefing)
            assert len(fids) == 2  # 30일 + 90일

            # 30일 이상 지난 시점으로 강제 평가 테스트
            future_date = (date.today() + timedelta(days=35)).isoformat()
            evaluated = await evaluate_due_forecasts(conn, gold_regime, as_of_date=future_date)
            assert evaluated == 1  # 30일 예측만 만기 도래

            all_fc = await wr_db.list_forecasts(conn)
            summary = summarize_scorecard(all_fc)
            assert summary["evaluated"] == 1
            assert summary["pending"] == 1
        finally:
            await conn.close()

        ctx = await get_latest_strategic_context(db_file)
        assert ctx is not None
        assert ctx["current_regime"] == "GOLDILOCKS"
        assert "guidance" in ctx

    asyncio.run(_run())


def test_score_single_forecast_and_calendar_and_domains():
    res = score_single_forecast(
        {
            "predicted_regime": "GOLDILOCKS",
            "predicted_direction": "RISK_ON",
            "baseline_spy": 500.0,
            "baseline_kospi": 2500.0,
        },
        current_spy=530.0,
        current_kospi=2650.0,
        actual_regime="GOLDILOCKS",
    )
    assert res["hit_score"] == 1.0
    assert res["actual_spy_return_pct"] == 6.0

    cal = build_recurring_macro_calendar(anchor_date=date(2026, 12, 1), months_ahead=2)
    assert any(e["category"] == "CENTRAL_BANK" and e["region"] == "US" for e in cal)
    assert any(e["category"] == "INFLATION" for e in cal)
    assert any(e["category"] == "LABOR" for e in cal)

    assert classify_shock_domain("Major ransomware cyberattack hits bank cloud outage") == "CYBER_OUTAGE"
    assert classify_shock_domain("엔캐리 트레이드 청산 우려로 엔화 급등 및 신용경색") == "SYSTEMIC_CREDIT"

    api_status = get_api_integration_status()
    env_keys = {r["env_key"] for r in api_status}
    assert {"BOK_ECOS_API_KEY", "CUSTOMS_API_KEY", "DART_API_KEY", "FINNHUB_API_KEY", "FRED_API_KEY"} <= env_keys


def test_shock_two_stage_dedup_and_llm_fingerprint_cache():
    now = time.time()
    e1 = ShockEventItem(
        event_id="shock:1",
        domain="GEOPOLITICS",
        title="Oil prices surge on Middle East strait blockade fears",
        summary="",
        source="GoogleNews",
        source_tier=2,
        url="https://ex/1",
        published_at=now,
        severity_score=70,
    )
    e2 = ShockEventItem(
        event_id="shock:2",
        domain="GEOPOLITICS",
        title="Oil prices surge amid Middle East strait blockade fears",
        summary="",
        source="CNBC Top News",
        source_tier=1,
        url="https://ex/2",
        published_at=now - 600,
        severity_score=72,
    )
    deduped = deduplicate_shock_events([e1, e2])
    assert len(deduped) == 1
    assert deduped[0].source_tier == 1  # 신뢰도 높은 Tier 1 기사 우선 유지

    gold_regime = evaluate_macro_regime(_goldilocks_metrics())
    fp = compute_briefing_fingerprint(gold_regime, 5, [], "FACT_ALIGNED")
    prev_llm_briefing = {
        "defcon_level": 5,
        "current_regime": "GOLDILOCKS",
        "predicted_regime": "GOLDILOCKS",
        "headline": "기존 LLM 캐시 헤드라인",
        "executive_summary": "기존 요약",
        "outlook_summary": "기존 전망",
        "butterfly_impacts": ["기존 나비효과"],
        "model_used": "gemini-3.5-flash-lite",
    }

    async def _run():
        reused = await generate_strategic_briefing(
            gold_regime,
            [],
            crowd_temp=50.0,
            hype_div="FACT_ALIGNED",
            use_llm=True,
            prev_briefing=prev_llm_briefing,
            last_llm_fingerprint=fp,
            last_llm_at=now,
        )
        assert reused["_llm_called"] is False
        assert reused["model_used"].startswith("cached:")
        assert reused["headline"] == "기존 LLM 캐시 헤드라인"

    asyncio.run(_run())


def test_customs_10d_xml_parser_and_fallback_chain_and_authoritative_lineage():
    from core.war_room.collectors.kr_macro import parse_customs_10d_export_xml
    from core.war_room.collectors.resilient import (
        PermanentAPIError,
        ProviderSpec,
        TransientAPIError,
        execute_fallback_chain,
    )

    sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <response>
      <header><resultCode>00</resultCode><resultMsg>정상서비스.</resultMsg></header>
      <body>
        <items>
          <item>
            <itemUsdAmt00> 10,000,000</itemUsdAmt00>
            <itemUsdAmt01>  2,500,000</itemUsdAmt01>
            <itemUsdAmt02>  2,000,000</itemUsdAmt02>
            <itemUsdAmt07>    500,000</itemUsdAmt07>
            <priodDt>01~10</priodDt>
            <priodMon>202511</priodMon>
            <priodYear>2025</priodYear>
          </item>
          <item>
            <itemUsdAmt00> 12,000,000</itemUsdAmt00>
            <itemUsdAmt01>  2,750,000</itemUsdAmt01>
            <itemUsdAmt02>  2,500,000</itemUsdAmt02>
            <itemUsdAmt07>    700,000</itemUsdAmt07>
            <priodDt>01~10</priodDt>
            <priodMon>202611</priodMon>
            <priodYear>2026</priodYear>
          </item>
        </items>
        <totalCount>2</totalCount>
      </body>
    </response>"""

    pts = parse_customs_10d_export_xml(sample_xml)
    by_id = {p.series_id: p for p in pts}
    assert by_id["CUSTOMS_KR_EXPORT_10D_YOY"].value == 20.0
    assert by_id["CUSTOMS_KR_EXPORT_US_YOY"].value == 25.0
    assert by_id["CUSTOMS_KR_EXPORT_CN_YOY"].value == 10.0
    assert by_id["CUSTOMS_KR_EXPORT_TW_YOY"].value == 40.0

    # Fallback Chain 검증: 1순위 영구오류 -> 2순위 일시오류 -> 3순위 yfinance 폴백 성공
    async def _fail_perm():
        raise PermanentAPIError("auth failed")

    async def _fail_trans():
        raise TransientAPIError("timeout")

    async def _ok_fallback():
        return ["yf_proxy_item"]

    async def _run_chain():
        res = await execute_fallback_chain(
            "TEST_DOMAIN",
            [
                ProviderSpec("1순위 공식", "customs", False, _fail_perm),
                ProviderSpec("2순위 공식", "bok_ecos", False, _fail_trans),
                ProviderSpec("최후 폴백", "yfinance", True, _ok_fallback),
            ],
        )
        assert res.items == ["yf_proxy_item"]
        assert res.active_source_code == "yfinance"
        assert res.used_fallback is True
        assert len(res.errors) == 2

    asyncio.run(_run_chain())

    # Authoritative-First Data Lineage 검증 (공식 지표 존재 시 공식 채택, 미존재 시 yfinance 폴백)
    full_metrics = _goldilocks_metrics() + [p.to_dict() for p in pts] + [
        {"series_id": "ECOS_KR_CLI", "name": "KR CLI", "horizon": "LEADING", "value": 102.0, "signal": "POSITIVE", "unit": "pt"}
    ]
    r_official = evaluate_macro_regime(full_metrics)
    lin_off = r_official.metrics_snapshot["data_lineage"]
    assert "관세청 10일 잠정치" in lin_off["한국 수출 선행"]
    assert "FRED" in lin_off["신용 스프레드"]
    assert "ECOS" in lin_off["한국 경기선행"]

    yf_only = [m for m in _goldilocks_metrics() if m["series_id"].startswith("YF_")]
    r_fb = evaluate_macro_regime(yf_only)
    lin_fb = r_fb.metrics_snapshot["data_lineage"]
    assert "Fallback" in lin_fb["한국 수출 선행"]
    assert "Fallback" in lin_fb["신용 스프레드"]
    assert "Fallback" in lin_fb["미국 성장·고용"]
