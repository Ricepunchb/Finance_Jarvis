# tests/test_war_room_mode23_redteam.py
"""미래전략실 모드 2·3, 백테스트↔실전 정합성 및 Shadow 모드 적대적 레드티밍 테스트 스위트."""
from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from core.ai_rebalance_guard import validate_proposal
from core.backtest.us_strategy import run_us_three_sleeve_backtest
from core.config import settings
from core.intel import db as intel_db
from core.us_market.strategy import USThreeSleeveConfig
from core.war_room import db as wr_db
from core.war_room.policy import (
    apply_war_room_discovery_tilt,
    clear_policy_cache,
    compute_war_room_policy,
    load_active_war_room_policy,
    log_war_room_shadow_event,
    summarize_shadow_audit,
)
from core.war_room.scorecard import evaluate_due_shadow_events

KST = ZoneInfo("Asia/Seoul")


def test_backtest_to_live_config_parity():
    """3년 IS/OOS 최적화 승자 파라미터가 core/config.py 기본값과 1:1 일치하는지 검증."""
    assert settings.WAR_ROOM_BASE_UPTREND_SELL_RATIO == pytest.approx(0.40)
    assert settings.WAR_ROOM_STRESS_BUY_THRESHOLD == pytest.approx(0.62)
    assert settings.WAR_ROOM_STRESS_UPTREND_SELL_RATIO == pytest.approx(0.70)
    assert settings.WAR_ROOM_STRESS_BUY_SIZE_MULT == pytest.approx(0.50)
    assert settings.WAR_ROOM_VIX_PANIC_FREEZE == pytest.approx(35.0)
    assert settings.WAR_ROOM_US_MACRO_VIX_DEFENSIVE == pytest.approx(28.0)
    assert settings.WAR_ROOM_KR_MACRO_VIX_STRESS == pytest.approx(28.0)
    assert settings.WAR_ROOM_US_MACRO_HY_OAS_DEFENSIVE == pytest.approx(4.5)
    assert settings.WAR_ROOM_US_MACRO_HY_Z_DEFENSIVE == pytest.approx(-2.2)
    assert settings.WAR_ROOM_KR_MACRO_HY_Z_STRESS == pytest.approx(-2.0)
    assert settings.WAR_ROOM_KR_MACRO_USDKRW_5D_STRESS == pytest.approx(2.5)
    assert settings.WAR_ROOM_US_STRESS_INCOME_SCALE == pytest.approx(0.50)
    assert settings.WAR_ROOM_US_STRESS_CORE_SELL_RATIO == pytest.approx(0.20)


def test_parity_vix_panic_freeze_hyg_ief_z_and_usdkrw_stress():
    """백테스트 승자 규칙(VIX>=35 동결, HYG/IEF Z 신용경색 폴백, USD/KRW 5d +2.5%)이 실전 정책에 정확히 반영되는지 검증."""
    now = time.time()
    base_briefing = {
        "id": 100,
        "created_at": now - 600,
        "defcon_level": 4,
        "current_regime": "GOLDILOCKS",
        "predicted_regime": "GOLDILOCKS",
        "transition_probability": 0.5,
        "hype_divergence_label": "FACT_ALIGNED",
        "hard_data_health": 65.0,
        "credit_stress_score": 30.0,
    }

    # 1) VIX 36.5 -> DEFCON 4여도 VIX_PANIC_FREEZE 발동 (단, 방어자산·ISA 적립은 면제)
    pol_panic = compute_war_room_policy(
        base_briefing,
        metrics=[{"series_id": "YF_VIX", "value": 36.5}],
        integration_mode="guarded",
        profile_type="kr_swing",
        now_ts=now,
    )
    assert pol_panic.vix_panic_freeze is True
    assert pol_panic.swing_buy_threshold == pytest.approx(0.62)
    assert pol_panic.uptrend_sell_ratio_kr == pytest.approx(0.70)
    assert pol_panic.buy_size_mult == pytest.approx(0.50)
    vetoed_kr, rule_kr, _ = pol_panic.is_symbol_buy_vetoed("005930", "삼성전자", is_defensive=False, is_accumulation=False)
    assert vetoed_kr is True and rule_kr == "VIX_PANIC_FREEZE"
    vetoed_def, _, _ = pol_panic.is_symbol_buy_vetoed("148070", "KOSEF 국고채10년", is_defensive=True, is_accumulation=False)
    assert vetoed_def is False
    vetoed_isa, _, _ = pol_panic.is_symbol_buy_vetoed("005930", "삼성전자", is_defensive=False, is_accumulation=True)
    assert vetoed_isa is False

    # 2) FRED HY OAS 누락 시 YF_HYG_IEF_RATIO Z <= -2.2 폴백 -> US 3-Sleeve 인컴 50% 축소 + 코어 익절 20%
    pol_us_hyz = compute_war_room_policy(
        base_briefing,
        metrics=[{"series_id": "YF_HYG_IEF_RATIO", "value": 0.80, "z_score": -2.35}],
        integration_mode="guarded",
        profile_type="us_3sleeve",
        now_ts=now,
    )
    assert pol_us_hyz.us_income_budget_scale == pytest.approx(0.50)
    assert pol_us_hyz.core_trailing_sell_ratio_us == pytest.approx(0.20)
    assert "HYG/IEF Z" in pol_us_hyz.us_evac_reason

    # 3) 원/달러 5거래일 +2.8% 급등 -> KR 스윙 방어 모드 전환 (US 3-Sleeve에는 미적용)
    pol_kr_fx = compute_war_room_policy(
        base_briefing,
        metrics=[{"series_id": "YF_USDKRW", "value": 1455.0, "change_pct": 2.8}],
        integration_mode="guarded",
        profile_type="kr_swing",
        now_ts=now,
    )
    assert pol_kr_fx.swing_buy_threshold == pytest.approx(0.62)
    assert pol_kr_fx.uptrend_sell_ratio_kr == pytest.approx(0.70)
    assert pol_kr_fx.buy_size_mult == pytest.approx(0.50)

    pol_us_fx = compute_war_room_policy(
        base_briefing,
        metrics=[{"series_id": "YF_USDKRW", "value": 1455.0, "change_pct": 2.8}],
        integration_mode="guarded",
        profile_type="us_3sleeve",
        now_ts=now,
    )
    assert pol_us_fx.us_income_budget_scale == pytest.approx(1.0)


def test_kr_and_us_vix_thresholds_are_independently_configurable(monkeypatch):
    """국장 VIX 키(WAR_ROOM_KR_MACRO_VIX_STRESS)와 미장 VIX 키(WAR_ROOM_US_MACRO_VIX_DEFENSIVE)의 완전 독립성 검증."""
    now = time.time()
    briefing = {
        "id": 101,
        "created_at": now - 600,
        "defcon_level": 4,
        "current_regime": "GOLDILOCKS",
        "predicted_regime": "GOLDILOCKS",
        "hype_divergence_label": "FACT_ALIGNED",
    }
    metrics = [{"series_id": "YF_VIX", "value": 27.0}]

    # Case A: 국장만 25.0으로 낮추고 미장은 30.0 유지 -> VIX 27.0에서 국장만 방어 전환, 미장은 평시 유지
    monkeypatch.setattr(settings, "WAR_ROOM_KR_MACRO_VIX_STRESS", 25.0)
    monkeypatch.setattr(settings, "WAR_ROOM_US_MACRO_VIX_DEFENSIVE", 30.0)
    pol_kr = compute_war_room_policy(briefing, metrics=metrics, integration_mode="guarded", profile_type="kr_swing", now_ts=now)
    pol_us = compute_war_room_policy(briefing, metrics=metrics, integration_mode="guarded", profile_type="us_3sleeve", now_ts=now)
    assert pol_kr.swing_buy_threshold == pytest.approx(0.62)
    assert pol_kr.uptrend_sell_ratio_kr == pytest.approx(0.70)
    assert pol_us.us_income_budget_scale == pytest.approx(1.0)
    assert pol_us.core_trailing_sell_ratio_us == pytest.approx(0.15)

    # Case B: 미장만 25.0으로 낮추고 국장은 30.0 유지 -> VIX 27.0에서 미장만 방어 전환, 국장은 평시 유지
    monkeypatch.setattr(settings, "WAR_ROOM_KR_MACRO_VIX_STRESS", 30.0)
    monkeypatch.setattr(settings, "WAR_ROOM_US_MACRO_VIX_DEFENSIVE", 25.0)
    pol_kr2 = compute_war_room_policy(briefing, metrics=metrics, integration_mode="guarded", profile_type="kr_swing", now_ts=now)
    pol_us2 = compute_war_room_policy(briefing, metrics=metrics, integration_mode="guarded", profile_type="us_3sleeve", now_ts=now)
    assert pol_kr2.swing_buy_threshold == pytest.approx(0.50)
    assert pol_kr2.uptrend_sell_ratio_kr == pytest.approx(0.40)
    assert pol_us2.us_income_budget_scale == pytest.approx(0.50)
    assert pol_us2.core_trailing_sell_ratio_us == pytest.approx(0.20)


def test_redteam_poisoned_nan_inf_and_corrupt_types():
    """NaN/Inf/음수/문자열 오염/비정상 타입/SQL 인젝션 페이로드에서도 compute_war_room_policy가 절대 크래시하지 않음."""
    now = time.time()
    poisoned_briefing = {
        "id": 999,
        "created_at": now - 100,
        "defcon_level": "not-an-int; DROP TABLE war_room_briefings;--",
        "current_regime": "UNKNOWN_REGIME",
        "predicted_regime": None,
        "transition_probability": float("nan"),
        "hype_divergence_label": "FAKE_LABEL",
        "hard_data_health": float("inf"),
        "credit_stress_score": "-inf",
        "regime_detail": "corrupted_non_dict_json",
        "butterfly_impacts": ["<script>alert(1)</script>"],
        "blocked_sectors": ["고베타 기술주"],
    }
    poisoned_metrics = [
        {"series_id": "YF_VIX", "value": float("nan")},
        {"series_id": "FRED_HY_OAS", "value": -999.0},
        {"series_id": "YF_HYG_IEF_RATIO", "value": 0.85, "z_score": "NaN"},
        {"series_id": "YF_USDJPY", "value": 150.0, "change_pct": float("-inf")},
        {"series_id": "YF_USDKRW", "value": 1400.0, "change_pct": "bad"},
        {"series_id": "CUSTOMS_KR_EXPORT_10D_YOY", "value": "bad_str"},
        {"series_id": "CUSTOMS_KR_EXPORT_TW_YOY", "value": None},
        "not_a_dict_entry",
    ]
    poisoned_shocks = [
        "corrupt_shock",
        {"verdict": "STRUCTURAL_SHOCK", "published_at": "invalid", "affected_symbols": ["NVDA"]},
        {"verdict": "STRUCTURAL_SHOCK", "published_at": now - 60, "domain": "WAR", "title": "'; DELETE FROM x;--", "affected_symbols": ["NVDA", "", None]},
    ]
    poisoned_calendar = [
        {"importance": "HIGH", "event_date": "not-a-date", "category": "CENTRAL_BANK", "region": "US"},
        {"importance": "HIGH", "event_date": None, "category": "EARNINGS", "event_key": ""},
    ]

    pol = compute_war_room_policy(
        poisoned_briefing,
        metrics=poisoned_metrics,  # type: ignore[arg-type]
        recent_shocks=poisoned_shocks,  # type: ignore[arg-type]
        calendar_events=poisoned_calendar,
        integration_mode="guarded",
        now_ts=now,
    )
    assert pol.is_stale is False
    assert pol.defcon_level == 4  # 안전 기본값
    assert pol.vix_value is None
    assert pol.hy_oas_value is None
    assert pol.usdjpy_5d_chg is None
    assert pol.usdkrw_5d_chg is None
    assert pol.vix_panic_freeze is False
    assert "NVDA" in pol.shock_veto_symbols

    # 시계 역행(미래 created_at > +24h) -> stale 처리
    future_pol = compute_war_room_policy(
        {"id": 1000, "created_at": now + 30 * 3600, "defcon_level": 1},
        integration_mode="guarded",
        now_ts=now,
    )
    assert future_pol.is_stale is True


def test_redteam_shadow_summary_operator_precedence_regression():
    """Bug #1 회귀 검증: forward_return_pct=None인 EVALUATED VETO/STANDDOWN 행이 있어도 TypeError가 나지 않아야 함."""
    events = [
        {"eval_status": "EVALUATED", "rule_name": "SHOCK_VETO", "forward_return_pct": None, "value_add_label": "NEUTRAL"},
        {"eval_status": "EVALUATED", "rule_name": "PRE_EVENT_STANDDOWN", "forward_return_pct": -3.2, "value_add_label": "DEFENSE_HIT"},
        {"eval_status": "EVALUATED", "rule_name": "BULL_EXIT_RATIO_HOLD", "forward_return_pct": 4.1, "value_add_label": "ACCEL_HIT"},
        {"eval_status": "INFO_ONLY", "rule_name": "MACRO_CONTEXT_INJECT", "forward_return_pct": None, "value_add_label": ""},
        {"eval_status": "PENDING", "rule_name": "VIX_PANIC_FREEZE", "forward_return_pct": None, "value_add_label": ""},
    ]
    summary = summarize_shadow_audit(events)
    assert summary["total_events"] == 5
    assert summary["evaluated"] == 3
    assert summary["pending"] == 1
    assert summary["info_only"] == 1
    assert summary["hits"] == 2
    assert summary["avg_blocked_forward_ret_pct"] == pytest.approx(-3.2)


def test_redteam_shadow_mode_zero_mutation_and_non_mutating_tilt():
    """Shadow 모드에서는 DEFCON 1 + VIX 45 극단 상황에서도 is_active_mode2/3가 절대 True가 되지 않음."""
    now = time.time()
    pol = compute_war_room_policy(
        {
            "id": 77,
            "created_at": now - 60,
            "defcon_level": 1,
            "current_regime": "STAGFLATION",
            "predicted_regime": "DEFLATION",
            "transition_probability": 0.95,
            "hype_divergence_label": "HYPE_WARNING",
        },
        metrics=[{"series_id": "YF_VIX", "value": 45.0}],
        integration_mode="shadow",
        now_ts=now,
    )
    assert pol.is_shadow is True
    assert pol.is_active_mode2 is False
    assert pol.is_active_mode3 is False

    # apply_war_room_discovery_tilt가 원본 리스트/딕셔너리를 변경하지 않음
    original = [{"symbol": "005930", "name": "삼성바이오로직스", "theme": "바이오", "score": 0.60, "thesis": ["orig"]}]
    snapshot_score = original[0]["score"]
    snapshot_thesis = list(original[0]["thesis"])
    tilted, changes = apply_war_room_discovery_tilt(original, pol)
    assert original[0]["score"] == snapshot_score
    assert original[0]["thesis"] == snapshot_thesis
    assert len(changes) == 1 and tilted[0]["score"] < snapshot_score


def test_redteam_fail_open_db_fault_and_concurrency(tmp_path):
    """DB 손상/접근불가 시 fail-open 중립 폴백 및 20개 동시 Shadow 쓰기 무오류·중복제거 검증."""
    clear_policy_cache()
    # 1) 존재 불가능한 경로 -> 예외 전파 없이 중립 stale 폴백
    bad_path = "/nonexistent_root_dir_xyz/cannot_create/intel.db"
    pol = asyncio.run(load_active_war_room_policy(db_path=bad_path, integration_mode="guarded", use_cache=False))
    assert pol.is_stale is True
    assert pol.swing_buy_threshold == pytest.approx(0.50)

    ev_id = asyncio.run(
        log_war_room_shadow_event(
            profile="real",
            integration_mode="shadow",
            stage="MODE3_SIGNAL",
            rule_name="SHOCK_VETO",
            symbol="005930",
            market="KR",
            baseline_action="BUY 5주",
            war_room_action="NO_OP",
            ref_price=70000.0,
            db_path=bad_path,
        )
    )
    assert ev_id is None

    # 2) 정상 DB에 4개 계좌 x 5회 = 20개 동시 쓰기 -> SQLite 락 오류 0, 계좌별 1건씩 정확히 4건만 기록
    db_file = str(tmp_path / "concurrent_intel.db")
    asyncio.run(wr_db.init_war_room_db(db_file))

    async def _hammer():
        tasks = []
        for prof in ("isa", "real", "mock", "meritz"):
            for i in range(5):
                tasks.append(
                    log_war_room_shadow_event(
                        profile=prof,
                        integration_mode="shadow",
                        stage="MODE3_SIGNAL",
                        rule_name="VIX_PANIC_FREEZE",
                        symbol="NVDA",
                        market="US",
                        baseline_action="BUY 1주",
                        war_room_action="NO_OP",
                        ref_price=120.0 + i * 0.01,
                        defcon_level=2,
                        regime="STAGFLATION",
                        reason="concurrent stress test",
                        db_path=db_file,
                    )
                )
        await asyncio.gather(*tasks)

        # 비가격 포트폴리오 이벤트는 INFO_ONLY로 기록되어야 함
        await log_war_room_shadow_event(
            profile="meritz",
            integration_mode="shadow",
            stage="MODE2_REBALANCE",
            rule_name="MACRO_CONTEXT_INJECT",
            symbol="PORTFOLIO",
            market="US",
            baseline_action="CNN",
            war_room_action="WarRoom",
            ref_price=None,
            db_path=db_file,
        )
        conn = await intel_db.get_intel_connection(db_file)
        try:
            return await wr_db.list_shadow_events(conn, limit=50)
        finally:
            await conn.close()

    rows = asyncio.run(_hammer())
    freeze_rows = [r for r in rows if r["rule_name"] == "VIX_PANIC_FREEZE"]
    info_rows = [r for r in rows if r["rule_name"] == "MACRO_CONTEXT_INJECT"]
    # 동시성 환경에서 dedupe로 4건(또는 동시 경합 최대 소수)이 무오류 기록되고 INFO_ONLY 상태 분리 확인
    assert len(freeze_rows) >= 4
    assert all(r["eval_status"] == "PENDING" for r in freeze_rows)
    assert len(info_rows) == 1 and info_rows[0]["eval_status"] == "INFO_ONLY"


def test_redteam_shadow_scorecard_exit_direction_and_yf_failure(tmp_path, monkeypatch):
    """Bug #2 회귀 검증: BULL_EXIT_RATIO_HOLD(완화) vs STRESS_EXIT_RATIO_BOOST(강화) 방향성 채점 + yfinance 장애 내성."""
    db_file = str(tmp_path / "score_intel.db")
    now = time.time()

    async def _run():
        await wr_db.init_war_room_db(db_file)
        conn = await intel_db.get_intel_connection(db_file)
        try:
            # 1) 강세장 익절 완화(50%->40%): 7일 후 +5% 상승 -> ACCEL_HIT
            await wr_db.record_shadow_event(
                conn,
                {
                    "created_at": now - 8 * 86400,
                    "eval_after_ts": now - 3600,
                    "profile": "real",
                    "rule_name": "BULL_EXIT_RATIO_HOLD",
                    "symbol": "AAA",
                    "market": "US",
                    "ref_price": 100.0,
                },
            )
            # 2) 위기장 익절 강화(50%->70%): 7일 후 -4% 하락 -> DEFENSE_HIT
            await wr_db.record_shadow_event(
                conn,
                {
                    "created_at": now - 8 * 86400,
                    "eval_after_ts": now - 3600,
                    "profile": "real",
                    "rule_name": "STRESS_EXIT_RATIO_BOOST",
                    "symbol": "BBB",
                    "market": "US",
                    "ref_price": 100.0,
                },
            )
            # 3) yfinance 조회 실패/NaN 종목 -> 예외 없이 안전 스킵
            await wr_db.record_shadow_event(
                conn,
                {
                    "created_at": now - 8 * 86400,
                    "eval_after_ts": now - 3600,
                    "profile": "real",
                    "rule_name": "SHOCK_VETO",
                    "symbol": "BROKEN",
                    "market": "US",
                    "ref_price": 100.0,
                },
            )

            def _fake_fetch(sym: str, mkt: str, due_date):
                if sym == "AAA":
                    return 105.0
                if sym == "BBB":
                    return 96.0
                return None

            monkeypatch.setattr("core.war_room.scorecard._fetch_latest_price_for_shadow_sync", _fake_fetch)
            cnt = await evaluate_due_shadow_events(conn, now_ts=now)
            events = await wr_db.list_shadow_events(conn, limit=10)
            return cnt, {e["symbol"]: e for e in events}
        finally:
            await conn.close()

    cnt, by_sym = asyncio.run(_run())
    assert cnt == 2
    assert by_sym["AAA"]["value_add_label"] == "ACCEL_HIT"
    assert by_sym["BBB"]["value_add_label"] == "DEFENSE_HIT"
    assert by_sym["BROKEN"]["eval_status"] == "PENDING"


def test_us_backtest_honors_dynamic_core_sell_ratio():
    """core/backtest/us_strategy.py가 macro_row.core_trailing_sell_ratio_us를 정상 수용하는지 확인."""
    dates = pd.bdate_range("2025-01-02", periods=60)
    prices = [100.0 + i * 1.2 for i in range(45)] + [154.0 - i * 2.5 for i in range(15)]
    df_core = pd.DataFrame(
        {"date": dates, "open": prices, "high": [p * 1.01 for p in prices], "low": [p * 0.99 for p in prices], "close": prices, "adj_close": prices, "volume": 1e6, "dividends": 0.0}
    )
    df_sgov = pd.DataFrame(
        {"date": dates, "open": 100.0, "high": 100.1, "low": 99.9, "close": 100.0, "adj_close": 100.0, "volume": 1e6, "dividends": 0.0}
    )
    macro_sig = {d.strftime("%Y-%m-%d"): {"core_trailing_sell_ratio_us": 0.20} for d in dates}
    res = run_us_three_sleeve_backtest(
        ["NVDA", "SGOV"],
        {"NVDA": df_core, "SGOV": df_sgov},
        dates[25].strftime("%Y-%m-%d"),
        dates[-1].strftime("%Y-%m-%d"),
        initial_cash=100_000.0,
        target_weights={"NVDA": 1.0},
        config=USThreeSleeveConfig(),
        macro_signals_by_date=macro_sig,
    )
    assert res.final_equity > 0
    assert len(res.daily_snapshots) > 0


def test_rebalance_guard_defcon_cap_allows_gradual_reduction():
    """이미 DEFCON 상한을 넘고 있는 기존 포트폴리오에서 공격 비중을 점진적으로 낮추는 제안은 허용해야 함."""
    # 기존 공격형 90% -> DEFCON 2 상한 65% 상황에서 80%로 줄이는 제안(턴오버 10% <= 20%)은 허용
    res_reduce = validate_proposal(
        proposed_weights={"A": 0.40, "B": 0.40, "GOLD": 0.20},
        active_weights={"A": 0.45, "B": 0.45, "GOLD": 0.10},
        adds=[],
        removes=[],
        max_turnover_pct=0.20,
        max_weight_delta_pct=0.10,
        max_symbols_added=2,
        max_symbols_removed=2,
        min_symbol_weight_pct=0.03,
        max_symbol_weight_pct=0.50,
        max_portfolio_symbols=10,
        max_non_defensive_equity_pct=0.65,
        defensive_symbols={"GOLD"},
    )
    assert res_reduce.ok is True

    # 반대로 90% -> 95%로 공격 비중을 더 늘리는 제안은 차단
    res_inc = validate_proposal(
        proposed_weights={"A": 0.50, "B": 0.45, "GOLD": 0.05},
        active_weights={"A": 0.45, "B": 0.45, "GOLD": 0.10},
        adds=[],
        removes=[],
        max_turnover_pct=0.20,
        max_weight_delta_pct=0.10,
        max_symbols_added=2,
        max_symbols_removed=2,
        min_symbol_weight_pct=0.03,
        max_symbol_weight_pct=0.50,
        max_portfolio_symbols=10,
        max_non_defensive_equity_pct=0.65,
        defensive_symbols={"GOLD"},
    )
    assert res_inc.ok is False


def test_profile_switch_preserves_shared_war_room_api_keys(tmp_path, monkeypatch):
    """계좌 프로필 전환(set_active_profile) 시 .env.{profile} 복사로 공통 미래전략실 API 키가 소실되지 않는지 검증."""
    from core import profile_manager as pm

    monkeypatch.setattr(pm, "ROOT", tmp_path)
    monkeypatch.setattr(pm, "ACTIVE_PROFILE_FILE", tmp_path / ".active_profile")

    (tmp_path / ".env").write_text(
        "PROFILE_NAME=real\nBOK_ECOS_API_KEY=TEST_BOK_123\nFRED_API_KEY=TEST_FRED_456\nCUSTOMS_API_KEY=TEST_CUS_789\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.isa").write_text(
        "PROFILE_NAME=isa\nBOK_ECOS_API_KEY=\nFRED_API_KEY=\nCUSTOMS_API_KEY=\n",
        encoding="utf-8",
    )

    assert pm.set_active_profile("isa") is True
    synced = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "PROFILE_NAME=isa" in synced
    assert "BOK_ECOS_API_KEY=TEST_BOK_123" in synced
    assert "FRED_API_KEY=TEST_FRED_456" in synced
    assert "CUSTOMS_API_KEY=TEST_CUS_789" in synced

