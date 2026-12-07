# tests/test_war_room_redteam.py
"""미래전략실(Strategic War Room) 레드티밍 · 카오스 장애 주입 · 보안/동시성 스트레스 테스트."""
from __future__ import annotations

import asyncio
import math
import time
from unittest.mock import AsyncMock, patch

import pytest

from core.intel import db as intel_db
from core.intel.usage_tracker import BudgetExceededError
from core.war_room import db as wr_db
from core.war_room.collectors.kr_macro import parse_customs_10d_export_xml
from core.war_room.collectors.resilient import (
    PermanentAPIError,
    TransientAPIError,
    resolve_preferred_metric,
)
from core.war_room.collectors.youtube_monitor import parse_youtube_input
from core.war_room.regime_engine import evaluate_macro_regime
from core.war_room.service import format_war_room_telegram_briefing
from core.war_room.strategist import compute_briefing_fingerprint, generate_strategic_briefing


def test_redteam_youtube_ssrf_and_malicious_inputs_blocked():
    malicious_inputs = [
        "http://127.0.0.1:8800/stop",
        "http://localhost:8501/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/@fakechannel",
        "https://evil.example.com/channel/UCrp_UI8XtuYfpiqluWLD7Lw",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "'; DROP TABLE war_room_youtube_channels; --",
        "a" * 500,
    ]
    for bad in malicious_inputs:
        assert parse_youtube_input(bad) == ("", "", ""), f"Should block malicious input: {bad}"

    # 정상 유튜브 입력은 모두 통과
    assert parse_youtube_input("https://www.youtube.com/@3protv") == ("@3protv", "", "@3protv")
    assert parse_youtube_input("https://youtube.com/channel/UCrp_UI8XtuYfpiqluWLD7Lw") == (
        "UCrp_UI8XtuYfpiqluWLD7Lw",
        "UCrp_UI8XtuYfpiqluWLD7Lw",
        "",
    )
    assert parse_youtube_input("@hkwowtv") == ("@hkwowtv", "", "@hkwowtv")


def test_redteam_chaos_blackout_and_nan_inf_poisoning(tmp_path):
    # 1. 완전 블랙아웃 (지표 0개)
    empty_regime = evaluate_macro_regime([])
    assert empty_regime.current_regime in ("GOLDILOCKS", "REFLATION", "STAGFLATION", "DEFLATION")
    assert 1 <= empty_regime.defcon_base <= 5
    assert math.isfinite(empty_regime.hard_data_health)

    # 2. NaN / Inf / 문자열 오염 지표 주입
    poisoned = [
        {"series_id": "YF_VIX", "name": "VIX", "horizon": "COINCIDENT", "value": float("nan"), "z_score": float("inf"), "signal": "DANGER"},
        {"series_id": "FRED_US_CPI_YOY", "name": "CPI", "horizon": "LAGGING", "value": float("inf"), "signal": "DANGER"},
        {"series_id": "FRED_HY_OAS", "name": "HY", "horizon": "LEADING", "value": "corrupt", "signal": "WARNING"},
        {"series_id": "YF_SPY", "name": "SPY", "horizon": "COINCIDENT", "value": 500.0, "z_score": float("-inf"), "signal": "NEUTRAL"},
    ]
    r = evaluate_macro_regime(poisoned)
    for field_val in (
        r.growth_score,
        r.inflation_score,
        r.liquidity_score,
        r.credit_stress_score,
        r.hard_data_health,
        r.transition_probability,
    ):
        assert math.isfinite(field_val)

    # 3. DB 저장 시 NaN/Inf 필터링 검증
    db_file = str(tmp_path / "nan_test.db")

    async def _run():
        await wr_db.init_war_room_db(db_file)
        conn = await intel_db.get_intel_connection(db_file)
        try:
            saved = await wr_db.upsert_macro_metrics(conn, poisoned)
            assert saved == 1  # 유효한 YF_SPY 1건만 저장
        finally:
            await conn.close()

    asyncio.run(_run())


def test_redteam_customs_xml_error_classification_and_edge_cases():
    # 일시 장애 (code=01) -> TransientAPIError (재시도 대상)
    with pytest.raises(TransientAPIError):
        parse_customs_10d_export_xml(
            "<response><header><resultCode>01</resultCode><resultMsg>시스템 오류</resultMsg></header></response>"
        )

    # 인증 실패 (code=03) -> PermanentAPIError (즉시 폴백)
    with pytest.raises(PermanentAPIError):
        parse_customs_10d_export_xml(
            "<response><header><resultCode>03</resultCode><resultMsg>인증 실패</resultMsg></header></response>"
        )

    # 깨진 XML -> TransientAPIError
    with pytest.raises(TransientAPIError):
        parse_customs_10d_export_xml("<response><broken>")

    # 빈 items 또는 0원 데이터 -> ZeroDivisionError 없이 빈 리스트 반환
    assert parse_customs_10d_export_xml(
        "<response><header><resultCode>00</resultCode></header><body><items></items></body></response>"
    ) == []
    assert parse_customs_10d_export_xml(
        "<response><header><resultCode>00</resultCode></header><body><items>"
        "<item><itemUsdAmt00>0</itemUsdAmt00><priodDt>01~10</priodDt><priodMon>202611</priodMon></item>"
        "</items></body></response>"
    ) == []


def test_redteam_stale_primary_demoted_to_fresh_fallback():
    now = time.time()
    m_map = {
        # 1순위 관세청이 10일 전 데이터(장애로 갱신 중단 상태)
        "CUSTOMS_KR_EXPORT_10D_YOY": {
            "series_id": "CUSTOMS_KR_EXPORT_10D_YOY",
            "value": 50.0,
            "updated_at": now - 10 * 86400,
        },
        # 2순위 ECOS가 방금 갱신된 신선한 데이터
        "ECOS_KR_EXPORT_YOY": {
            "series_id": "ECOS_KR_EXPORT_YOY",
            "value": 12.5,
            "updated_at": now - 60,
        },
    }
    chosen, label = resolve_preferred_metric(
        m_map,
        (
            ("CUSTOMS_KR_EXPORT_10D_YOY", "관세청 10일 잠정치"),
            ("ECOS_KR_EXPORT_YOY", "한은 ECOS 월간 수출"),
        ),
        max_stale_sec=7 * 86400,
        now_ts=now,
    )
    assert chosen is not None
    assert chosen["series_id"] == "ECOS_KR_EXPORT_YOY"
    assert "ECOS" in label


def test_redteam_cache_prefix_idempotency_and_budget_exceeded_fallback():
    regime = evaluate_macro_regime([])
    fp = compute_briefing_fingerprint(regime, regime.defcon_base, [], "FACT_ALIGNED")

    # 이미 cached: 접두사가 붙은 이전 브리핑을 재캐시해도 cached:cached:로 중복 누적되지 않아야 함
    prev = {
        "defcon_level": regime.defcon_base,
        "current_regime": regime.current_regime,
        "predicted_regime": regime.predicted_regime,
        "headline": "캐시 헤드라인",
        "executive_summary": "캐시 요약",
        "outlook_summary": "캐시 전망",
        "butterfly_impacts": ["캐시 경로"],
        "model_used": "cached:gemini-3.5-flash-lite",
    }

    async def _run():
        reused = await generate_strategic_briefing(
            regime,
            [],
            crowd_temp=50.0,
            hype_div="FACT_ALIGNED",
            use_llm=True,
            prev_briefing=prev,
            last_llm_fingerprint=fp,
            last_llm_at=time.time(),
        )
        assert reused["model_used"] == "cached:gemini-3.5-flash-lite"
        assert reused["_llm_called"] is False

        # 예산 서킷브레이커(BudgetExceededError) 발생 시 예외 전파 없이 rule_based 폴백
        fake_provider = AsyncMock()
        fake_provider.generate_structured.side_effect = BudgetExceededError("weekly cap reached")
        with (
            patch("core.war_room.strategist.settings.GEMINI_API_KEY", "dummy-key"),
            patch("core.llm.factory.get_llm_provider", return_value=fake_provider),
        ):
            fb = await generate_strategic_briefing(
                regime, [], crowd_temp=50.0, hype_div="FACT_ALIGNED", use_llm=True
            )
            assert fb["model_used"] == "rule_based"
            assert fb["_llm_called"] is False

    asyncio.run(_run())


def test_redteam_telegram_limit_and_sqlite_wal_concurrency_and_sqli(tmp_path):
    # 1. 초대형 + 깨진 마크다운 특수문자 브리핑 -> 텔레그램 한도(3900자) 안전 준수
    huge_briefing = {
        "defcon_level": 2,
        "current_regime": "STAGFLATION",
        "predicted_regime": "DEFLATION",
        "transition_probability": 0.72,
        "hard_data_health": 32.0,
        "credit_stress_score": 68.0,
        "crowd_hype_temp": 15.0,
        "hype_divergence_label": "STRUCTURAL_SHOCK",
        "executive_summary": ("_unmatched *markdown [broken `code " * 200),
        "outlook_summary": ("전망 요약 " * 200),
        "butterfly_impacts": ["[충격_1] *테스트* " * 50],
    }
    msg = format_war_room_telegram_briefing(huge_briefing)
    assert len(msg) <= 3900
    assert "[미래전략실 전략 브리핑]" in msg

    # 2. SQLite WAL 동시 쓰기/읽기 스트레스 + SQL 인젝션 방어
    db_file = str(tmp_path / "stress_intel.db")

    async def _stress():
        await wr_db.init_war_room_db(db_file)

        async def _worker(idx: int):
            conn = await intel_db.get_intel_connection(db_file)
            try:
                await wr_db.upsert_macro_metrics(
                    conn,
                    [
                        {
                            "series_id": f"STRESS_{idx}",
                            "as_of_date": "2026-12-07",
                            "name": f"지표'; DROP TABLE war_room_briefings; -- {idx}",
                            "region": "US",
                            "category": "MARKET",
                            "horizon": "LEADING",
                            "source": "yfinance",
                            "value": float(idx) + 1.5,
                        }
                    ],
                )
                await wr_db.upsert_shock_events(
                    conn,
                    [
                        {
                            "event_id": f"shock:stress:{idx}",
                            "domain": "GEOPOLITICS",
                            "title": f"<script>alert({idx})</script> '; DELETE FROM war_room_youtube_channels; --",
                            "source": "<b>RSS</b>",
                            "published_at": time.time(),
                        }
                    ],
                )
                await wr_db.get_latest_macro_metrics(conn)
                await wr_db.list_shock_events(conn, limit=10)
            finally:
                await conn.close()

        await asyncio.gather(*(_worker(i) for i in range(6)))

        # 테이블 및 프리셋 무결성 확인 (SQLi 미발동)
        conn = await intel_db.get_intel_connection(db_file)
        try:
            channels = await wr_db.list_youtube_channels(conn)
            assert len(channels) >= 5
            metrics = await wr_db.get_latest_macro_metrics(conn)
            assert len(metrics) == 6
        finally:
            await conn.close()

    asyncio.run(_stress())
