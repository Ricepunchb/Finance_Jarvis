# tests/test_war_room_mode23.py
"""미래전략실 모드 2(AI 리밸런싱·발굴·국면전환) · 모드 3(4대 실시간 밸브) · Shadow 원장 통합 테스트."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from core import ai_rebalance_guard, signal_engine
from core.intel import db as intel_db
from core.risk import RiskManager
from core.us_market.strategy import USThreeSleeveConfig, compute_us_live_optimal_weights
from core.war_room import db as wr_db
from core.war_room.policy import (
    apply_war_room_discovery_tilt,
    compute_war_room_policy,
    log_war_room_shadow_event,
    summarize_shadow_audit,
)

KST = ZoneInfo("Asia/Seoul")


def _sample_briefing(**overrides):
    base = {
        "id": 10,
        "created_at": time.time() - 600,
        "defcon_level": 4,
        "current_regime": "GOLDILOCKS",
        "predicted_regime": "GOLDILOCKS",
        "transition_probability": 0.75,
        "hype_divergence_label": "FACT_ALIGNED",
        "hard_data_health": 72.0,
        "credit_stress_score": 25.0,
        "executive_summary": "지표 견조",
        "butterfly_impacts": ["반도체 호조"],
        "blocked_sectors": [],
        "regime_detail": {"metrics_snapshot": {"vix": 16.0, "hy_oas": 3.1}},
    }
    base.update(overrides)
    return base


def test_mode2_gross_equity_cap_and_discovery_tilt_and_shift():
    # DEFCON 2 스태그플레이션 -> 공격형 주식 상한 65% + 국면전환 트리거 + 섹터 틸트
    pol = compute_war_room_policy(
        _sample_briefing(defcon_level=2, current_regime="STAGFLATION", predicted_regime="STAGFLATION"),
        integration_mode="context",
    )
    assert pol.is_active_mode2 is True
    assert pol.is_active_mode3 is False
    assert pol.gross_equity_cap == 0.65
    assert pol.rebalance_shift_recommended is True
    assert "미래전략실 공식 거시 진단" in pol.macro_context_text

    # ai_rebalance_guard: 비방어 주식 합 80% 제안 -> DEFCON 2 상한 65% 위반으로 차단
    res_block = ai_rebalance_guard.validate_proposal(
        {"005930": 0.40, "000660": 0.40, "SGOV": 0.20},
        {"005930": 0.30, "000660": 0.30, "SGOV": 0.40},
        adds=[],
        removes=[],
        max_turnover_pct=0.25,
        max_weight_delta_pct=0.15,
        max_symbols_added=2,
        max_symbols_removed=2,
        min_symbol_weight_pct=0.03,
        max_symbol_weight_pct=0.45,
        max_portfolio_symbols=10,
        max_non_defensive_equity_pct=pol.gross_equity_cap,
        defensive_symbols={"SGOV"},
    )
    assert res_block.ok is False
    assert "총량 상한 초과" in res_block.reason

    # 비방어 60% + 방어(SGOV) 40% 제안 -> 정상 통과
    res_ok = ai_rebalance_guard.validate_proposal(
        {"005930": 0.30, "000660": 0.30, "SGOV": 0.40},
        {"005930": 0.30, "000660": 0.30, "SGOV": 0.40},
        adds=[],
        removes=[],
        max_turnover_pct=0.25,
        max_weight_delta_pct=0.15,
        max_symbols_added=2,
        max_symbols_removed=2,
        min_symbol_weight_pct=0.03,
        max_symbol_weight_pct=0.45,
        max_portfolio_symbols=10,
        max_non_defensive_equity_pct=pol.gross_equity_cap,
        defensive_symbols={"SGOV"},
    )
    assert res_ok.ok is True

    # Discovery 섹터 틸트: 스태그플레이션에서 방산·금 가산, 바이오 감산
    entries = [
        {"symbol": "A", "name": "바이오신약", "theme": "바이오", "score": 0.55},
        {"symbol": "B", "name": "한화에어로방산", "theme": "방산", "score": 0.52},
    ]
    tilted, changes = apply_war_room_discovery_tilt(entries, pol)
    assert len(changes) == 2
    assert tilted[0]["symbol"] == "B"  # 방산이 바이오 역전


def test_mode3_four_guardrails_and_staleness_protection():
    now = time.time()

    # 3-1a. FALSE_PANIC -> ISA 적립식 온보딩 예산 가속 (1.4x)
    pol_fp = compute_war_room_policy(
        _sample_briefing(defcon_level=4, hype_divergence_label="FALSE_PANIC"),
        integration_mode="guarded",
        profile_type="isa_accumulation",
        now_ts=now,
    )
    assert pol_fp.onboarding_budget_mult == 1.4
    assert pol_fp.uptrend_sell_ratio_kr == 0.40

    # 3-1b. HYPE_WARNING -> 스윙 매수 문턱 0.62, 상승 익절 0.70, 온보딩 기간 2.0x
    pol_hype = compute_war_room_policy(
        _sample_briefing(defcon_level=4, hype_divergence_label="HYPE_WARNING"),
        integration_mode="guarded",
        profile_type="kr_swing",
        now_ts=now,
    )
    assert pol_hype.swing_buy_threshold == 0.62
    assert pol_hype.uptrend_sell_ratio_kr == 0.70
    assert pol_hype.onboarding_days_mult == 2.0

    # 3-2. VIX>=28 -> 미국 3-Sleeve 인컴 50% 축소 / DEFCON<=2 -> 전량 SGOV 대피
    pol_vix = compute_war_room_policy(
        _sample_briefing(defcon_level=3, regime_detail={"metrics_snapshot": {"vix": 29.5}}),
        integration_mode="guarded",
        profile_type="us_3sleeve",
        now_ts=now,
    )
    assert pol_vix.us_income_budget_scale == 0.50
    assert pol_vix.us_force_defensive_income is False

    pol_d2 = compute_war_room_policy(
        _sample_briefing(defcon_level=2),
        integration_mode="guarded",
        profile_type="us_3sleeve",
        now_ts=now,
    )
    assert pol_d2.us_income_budget_scale == 0.0
    assert pol_d2.us_force_defensive_income is True

    # 3-3. STRUCTURAL_SHOCK 피해 종목 매수 Veto (방어 자산은 면제)
    shocks = [
        {
            "event_id": "sh1",
            "domain": "SANCTIONS_TRADE",
            "title": "Semiconductor export ban",
            "verdict": "STRUCTURAL_SHOCK",
            "published_at": now - 3600,
            "affected_symbols": ["NVDA", "005930"],
        }
    ]
    pol_sh = compute_war_room_policy(
        _sample_briefing(), recent_shocks=shocks, integration_mode="guarded", now_ts=now
    )
    vetoed, rule, _ = pol_sh.is_symbol_buy_vetoed("NVDA", "엔비디아", is_defensive=False)
    assert vetoed is True and rule == "SHOCK_VETO"
    vetoed_def, _, _ = pol_sh.is_symbol_buy_vetoed("SGOV", "초단기국채", is_defensive=True)
    assert vetoed_def is False

    # 3-4. 이벤트 캘린더 D-Day 폭풍 전야 스탠드다운
    dt_fomc_day = datetime(2026, 12, 9, 15, 0, tzinfo=KST)
    cal = [
        {
            "event_key": "fomc:2026-12-09",
            "event_date": "2026-12-09",
            "region": "US",
            "category": "CENTRAL_BANK",
            "title": "미국 연준 FOMC",
            "importance": "HIGH",
        }
    ]
    pol_cal = compute_war_room_policy(
        _sample_briefing(), calendar_events=cal, integration_mode="guarded", now_ts=now, now_dt=dt_fomc_day
    )
    assert pol_cal.pre_event_standdown is True
    v_sd, r_sd, _ = pol_cal.is_symbol_buy_vetoed("005930", "삼성전자", is_defensive=False, is_accumulation=False)
    assert v_sd is True and r_sd == "PRE_EVENT_STANDDOWN"
    # ISA 적립식은 스탠드다운으로 장기 적립 막지 않음
    v_isa, _, _ = pol_cal.is_symbol_buy_vetoed("005930", "삼성전자", is_defensive=False, is_accumulation=True)
    assert v_isa is False

    # Stale Guard: 72시간 지난 브리핑은 자동 중립 폴백
    pol_stale = compute_war_room_policy(
        _sample_briefing(created_at=now - 72 * 3600, defcon_level=1),
        integration_mode="guarded",
        now_ts=now,
    )
    assert pol_stale.is_stale is True
    assert pol_stale.is_symbol_buy_vetoed("005930")[0] is False


def test_mode3_us_3sleeve_preemptive_sgov_evacuation():
    # 정상 상승장에서 war_room_force_defensive_income=True 시 인컴 전량 SGOV 대피, 코어 65% 유지 확인
    dates = pd.date_range("2026-08-01", periods=70, freq="B")
    mk_df = lambda start, step: pd.DataFrame(
        {
            "date": dates,
            "close": [start + i * step for i in range(len(dates))],
            "adj_close": [start + i * step for i in range(len(dates))],
        }
    )
    data = {
        "NVDA": mk_df(100.0, 0.8),
        "WMT": mk_df(80.0, 0.3),
        "NVDY": mk_df(20.0, 0.15),
        "CHPY": mk_df(30.0, 0.2),
        "SGOV": mk_df(100.0, 0.01),
    }
    cfg = USThreeSleeveConfig(core_budget=0.65, income_budget=0.30, sgov_floor=0.05)

    base = compute_us_live_optimal_weights(
        list(data.keys()), data, user_core_weights={"NVDA": 0.5, "WMT": 0.5}, three_sleeve_config=cfg
    )
    assert base["sleeve_breakdown"]["income_weight"] > 0.20

    evac = compute_us_live_optimal_weights(
        list(data.keys()),
        data,
        user_core_weights={"NVDA": 0.5, "WMT": 0.5},
        three_sleeve_config=cfg,
        war_room_income_scale=0.0,
        war_room_force_defensive_income=True,
    )
    assert evac["sleeve_breakdown"]["income_weight"] == 0.0
    assert evac["sleeve_breakdown"]["core_weight"] >= 0.64
    assert evac["sleeve_breakdown"]["sgov_weight"] >= 0.34


def test_shadow_audit_ledger_dedupe_and_summary(tmp_path):
    db_file = str(tmp_path / "shadow_test.db")

    async def _run():
        id1 = await log_war_room_shadow_event(
            profile="real",
            integration_mode="shadow",
            stage="MODE3_SIGNAL",
            rule_name="SHOCK_VETO",
            symbol="005930",
            market="KR",
            baseline_action="BUY 5주",
            war_room_action="NO_OP(차단)",
            ref_price=70000.0,
            defcon_level=2,
            regime="STAGFLATION",
            reason="반도체 수출통제 쇼크",
            db_path=db_file,
        )
        assert id1 is not None
        # 30분 내 동일 프로필·룰·종목 중복 억제
        id2 = await log_war_room_shadow_event(
            profile="real",
            integration_mode="shadow",
            stage="MODE3_SIGNAL",
            rule_name="SHOCK_VETO",
            symbol="005930",
            market="KR",
            baseline_action="BUY 5주",
            war_room_action="NO_OP(차단)",
            ref_price=70000.0,
            defcon_level=2,
            regime="STAGFLATION",
            reason="중복 스킵 테스트",
            db_path=db_file,
        )
        assert id2 is None

        conn = await intel_db.get_intel_connection(db_file)
        try:
            await wr_db.update_shadow_evaluation(conn, id1, forward_return_pct=-4.5, value_add_label="DEFENSE_HIT")
            events = await wr_db.list_shadow_events(conn)
            assert len(events) == 1
            s = summarize_shadow_audit(events)
            assert s["total_events"] == 1
            assert s["hit_rate_pct"] == 100.0
            assert s["avg_blocked_forward_ret_pct"] == -4.5
        finally:
            await conn.close()

    asyncio.run(_run())


def test_shadow_action_diff_ignores_both_noop_and_identical_actions():
    from core.engine import _format_shadow_action_diff
    from core.signal_engine import Action

    assert _format_shadow_action_diff(None, None) is None

    a1 = Action(side="buy", qty=5.0, order_type="limit", price=70000.0, reason="swing_signal")
    a2 = Action(side="buy", qty=5.0, order_type="limit", price=70000.0, reason="swing_signal")
    assert _format_shadow_action_diff(a1, a2) is None

    # 실제 차단(BUY -> None)만 정상 기록
    blocked = _format_shadow_action_diff(a1, None)
    assert blocked == ("BUY 5주 (swing_signal)", "NO_OP(차단)")

    # 실제 수량 축소(5주 -> 2주) 정상 기록
    a_small = Action(side="buy", qty=2.0, order_type="limit", price=70000.0, reason="swing_signal")
    sized = _format_shadow_action_diff(a1, a_small)
    assert sized == ("BUY 5주 (swing_signal)", "BUY 2주 (swing_signal)")


def test_structural_shock_rejects_benign_notices_and_bullish_exports_but_catches_real_crisis():
    from core.war_room.fact_checker import verify_shock_events
    from core.war_room.models import RegimeAssessment, ShockEventItem
    from core.war_room.strategist import enrich_shock_butterfly_effects

    stress_metrics = [
        {"series_id": "YF_USDKRW", "name": "원/달러", "value": 1460.0, "unit": "원", "z_score": 2.4},
        {"series_id": "YF_US10Y", "name": "미 10년물", "value": 4.9, "unit": "%", "z_score": 2.3},
        {"series_id": "YF_SOX", "name": "필라델피아 반도체", "value": 4800.0, "unit": "pt", "z_score": -2.2},
    ]
    regime = RegimeAssessment(
        current_regime="REFLATION",
        predicted_regime="GOLDILOCKS",
        transition_probability=0.58,
        growth_score=10.0,
        inflation_score=20.0,
        liquidity_score=-10.0,
        credit_stress_score=30.0,
        hard_data_health=60.0,
        leading_score=10.0,
        coincident_score=5.0,
        lagging_score=0.0,
        defcon_base=4,
    )

    now = time.time()
    false_positives = [
        ShockEventItem(
            event_id="fp1", domain="SANCTIONS_TRADE",
            title="[속보] 12월 1~10일 수출 377억달러, 83.4% 늘어…일평균 83.4%↑",
            summary="관세청 잠정치 수출 급증", source="관세청", source_tier=0, url="", published_at=now, severity_score=83,
        ),
        ShockEventItem(
            event_id="fp2", domain="SANCTIONS_TRADE",
            title="하도급대금 1억5천만원 안 준 마이스터건설, 공정위 제재",
            summary="공정거래위원회 하도급법 위반 시정명령", source="공정위", source_tier=0, url="", published_at=now, severity_score=83,
        ),
        ShockEventItem(
            event_id="fp3", domain="POLITICS_POLICY",
            title="Federal Reserve Board announces approval of application by First Bancorp",
            summary="Routine banking application approval", source="Fed", source_tier=0, url="", published_at=now, severity_score=80,
        ),
        ShockEventItem(
            event_id="fp4", domain="CYBER_OUTAGE",
            title="Critical Vulnerability Impacting ASP.NET Requires Immediate Patching",
            summary="Routine software patch advisory", source="CISA", source_tier=0, url="", published_at=now, severity_score=74,
        ),
    ]
    real_crisis = ShockEventItem(
        event_id="real1", domain="SANCTIONS_TRADE",
        title="US imposes sweeping semiconductor export ban and 60% emergency tariff",
        summary="Export control shock hits chipmakers", source="Commerce Dept", source_tier=0, url="", published_at=now, severity_score=85,
    )

    verified = verify_shock_events(false_positives + [real_crisis], stress_metrics, regime)
    enriched = enrich_shock_butterfly_effects(verified, portfolio_symbols=(["NVDA", "SGOV"], ["005930"]))
    by_id = {e.event_id: e for e in enriched}

    for fp_id in ("fp1", "fp2", "fp3", "fp4"):
        assert by_id[fp_id].verdict != "STRUCTURAL_SHOCK", f"{fp_id} must not be STRUCTURAL_SHOCK"
        assert by_id[fp_id].severity_score <= 45
        assert by_id[fp_id].affected_symbols == []

    assert by_id["real1"].verdict == "STRUCTURAL_SHOCK"
    assert "005930" in by_id["real1"].affected_symbols
    assert "NVDA" in by_id["real1"].affected_symbols
    assert "SGOV" not in by_id["real1"].affected_symbols


def test_selective_live_promotion_event_and_sizing_overlays_and_decide(monkeypatch, initialized_account):
    from core import db
    from core.config import settings

    monkeypatch.setattr(settings, "WAR_ROOM_LIVE_FEATURES", ["event", "sizing"])
    monkeypatch.setattr(settings, "ONBOARDING_ENABLED", False)
    monkeypatch.setattr(settings, "MAX_ORDER_NOTIONAL_KRW", 10_000_000)
    monkeypatch.setattr(settings, "MAX_POSITION_PCT", 0.50)
    now_dt = datetime(2026, 12, 29, 10, 30, tzinfo=KST)
    now_ts = now_dt.timestamp()
    events = [
        {
            "importance": "HIGH",
            "category": "INFLATION",
            "region": "US",
            "event_date": "2026-12-29",
            "title": "US CPI",
        }
    ]
    shocks = [
        {
            "verdict": "STRUCTURAL_SHOCK",
            "published_at": now_ts - 60,
            "domain": "SANCTIONS_TRADE",
            "affected_symbols": ["000660"],
            "title": "반도체 제재",
        }
    ]

    # 1) PRE_EVENT_STANDDOWN은 실전 차단, 방어자산/적립식(ISA) 예외, 중복 shadow 없음
    pol_ev = compute_war_room_policy(
        _sample_briefing(created_at=now_ts - 60, defcon_level=4),
        calendar_events=events,
        integration_mode="shadow",
        now_ts=now_ts,
        now_dt=now_dt,
    )
    assert pol_ev.is_shadow is True
    assert pol_ev.is_feature_live("event") is True
    assert pol_ev.is_feature_live("shock_veto") is False

    live_ev = pol_ev.live_signal_overlay("005930", "삼성전자")
    shadow_ev = pol_ev.shadow_signal_overlay("005930", "삼성전자")
    assert live_ev.buy_vetoed is True
    assert live_ev.veto_rule == "PRE_EVENT_STANDDOWN"
    assert live_ev.active_features == ("event",)
    assert live_ev.same_decision_params(shadow_ev) is True

    assert pol_ev.live_signal_overlay("005930", "삼성전자", is_defensive=True).buy_vetoed is False
    assert pol_ev.live_signal_overlay("005930", "삼성전자", is_accumulation=True).buy_vetoed is False

    # 2) HYPE_WARNING / DEFCON 3 -> sizing 실전 적용, shock_veto는 shadow에만 적용
    pol_mix = compute_war_room_policy(
        _sample_briefing(created_at=now_ts - 60, defcon_level=3, hype_divergence_label="HYPE_WARNING"),
        recent_shocks=shocks,
        integration_mode="shadow",
        now_ts=now_ts,
        now_dt=now_dt,
    )
    live_no_shock = pol_mix.live_signal_overlay("005930", "삼성전자")
    shadow_no_shock = pol_mix.shadow_signal_overlay("005930", "삼성전자")
    assert live_no_shock.swing_buy_threshold == 0.62
    assert live_no_shock.buy_size_mult == 0.75
    assert live_no_shock.active_features == ("sizing",)
    assert live_no_shock.same_decision_params(shadow_no_shock) is True

    live_shock = pol_mix.live_signal_overlay("000660", "SK하이닉스")
    shadow_shock = pol_mix.shadow_signal_overlay("000660", "SK하이닉스")
    assert live_shock.buy_vetoed is False
    assert live_shock.swing_buy_threshold == 0.62
    assert shadow_shock.buy_vetoed is True
    assert shadow_shock.veto_rule == "SHOCK_VETO"
    assert live_shock.same_decision_params(shadow_shock) is False

    # 3) FALSE_PANIC (panic_accel)는 실전에 미적용, shadow에만 적용
    pol_fp = compute_war_room_policy(
        _sample_briefing(created_at=now_ts - 60, defcon_level=4, hype_divergence_label="FALSE_PANIC"),
        integration_mode="shadow",
        profile_type="isa_accumulation",
        now_ts=now_ts,
        now_dt=now_dt,
    )
    live_fp = pol_fp.live_signal_overlay("005930", "삼성전자", is_accumulation=True)
    shadow_fp = pol_fp.shadow_signal_overlay("005930", "삼성전자", is_accumulation=True)
    assert live_fp.swing_buy_threshold == 0.50
    assert live_fp.onboarding_budget_mult == 1.0
    assert shadow_fp.swing_buy_threshold == 0.48
    assert shadow_fp.onboarding_budget_mult == 1.4
    assert live_fp.same_decision_params(shadow_fp) is False

    # 4) stale 브리핑 시 두 오버레이 모두 중립
    pol_stale = compute_war_room_policy(
        _sample_briefing(created_at=now_ts - 72 * 3600, defcon_level=2),
        calendar_events=events,
        recent_shocks=shocks,
        integration_mode="shadow",
        now_ts=now_ts,
        now_dt=now_dt,
    )
    assert pol_stale.is_stale is True
    assert pol_stale.live_signal_overlay("000660").buy_vetoed is False
    assert pol_stale.live_signal_overlay("000660").swing_buy_threshold == 0.50
    assert pol_stale.shadow_signal_overlay("000660").buy_vetoed is False

    # 5) signal_engine.decide End-to-End 검증: live veto 차단, live sizing 감량, shadow shock_veto diff
    common_kwargs = dict(
        symbol="000660",
        current_weight=0.05,
        target_weight=0.30,
        band=0.03,
        tech_signal={"direction": "BUY", "strength": 0.90, "is_uptrend": True},
        intraday_signal={"direction": "BUY", "strength": 0.90},
        sentiment_signal={"direction": "BUY", "strength": 0.80},
        valuation_signal={"direction": "HOLD", "strength": 0.0},
        flow_signal={"direction": "BUY", "strength": 0.80},
        price=100_000.0,
        current_position_qty=5.0,
        current_position_value=500_000.0,
        total_equity=10_000_000.0,
    )

    async def _run_decide():
        conn = await db.get_connection()
        try:
            risk = RiskManager(conn)
            act_base = await signal_engine.decide(**common_kwargs, risk=risk)
            act_ev_live = await signal_engine.decide(
                **common_kwargs,
                risk=risk,
                swing_signal_threshold=live_ev.swing_buy_threshold,
                buy_size_mult=live_ev.buy_size_mult,
                onboarding_budget_mult=live_ev.onboarding_budget_mult,
                onboarding_days_override=live_ev.onboarding_days_override(5),
                war_room_buy_veto=live_ev.buy_vetoed,
            )
            act_mix_live = await signal_engine.decide(
                **common_kwargs,
                risk=risk,
                swing_signal_threshold=live_shock.swing_buy_threshold,
                buy_size_mult=live_shock.buy_size_mult,
                onboarding_budget_mult=live_shock.onboarding_budget_mult,
                onboarding_days_override=live_shock.onboarding_days_override(5),
                war_room_buy_veto=live_shock.buy_vetoed,
            )
            act_mix_shadow = await signal_engine.decide(
                **common_kwargs,
                risk=risk,
                swing_signal_threshold=shadow_shock.swing_buy_threshold,
                buy_size_mult=shadow_shock.buy_size_mult,
                onboarding_budget_mult=shadow_shock.onboarding_budget_mult,
                onboarding_days_override=shadow_shock.onboarding_days_override(5),
                war_room_buy_veto=shadow_shock.buy_vetoed,
            )
            return act_base, act_ev_live, act_mix_live, act_mix_shadow
        finally:
            await conn.close()

    act_base, act_ev_live, act_mix_live, act_mix_shadow = asyncio.run(_run_decide())
    assert act_base is not None and act_base.side == "buy"
    assert act_ev_live is None
    assert act_mix_live is not None and act_mix_live.side == "buy"
    assert act_mix_live.qty < act_base.qty
    assert act_mix_shadow is None

