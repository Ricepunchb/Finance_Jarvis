# tests/test_us_3sleeve_integration.py
"""미국장 User Core 3-Sleeve 최종 파라미터 및 라이브 파이프라인(발굴→편입→리밸런싱→익절/방어) 유기적 연동 검증."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import aiosqlite
import numpy as np
import pandas as pd
import pytest

from core import db, exit_guard
from core.backtest.us_strategy import run_us_three_sleeve_backtest
from core.config import Settings, settings
from core.us_market.strategy import (
    DEFAULT_US_THREE_SLEEVE_CONFIG,
    USThreeSleeveConfig,
    classify_us_symbol_role,
    compute_us_live_optimal_weights,
    evaluate_us_income_guard,
    is_income_covered_call_etf,
)


def _make_bars(dates, start_price, daily_ret, div_every=0, div_amt=0.0):
    rows = []
    p = float(start_price)
    adj = float(start_price)
    for i, d in enumerate(dates):
        p *= 1.0 + daily_ret
        div = 0.0
        if div_every > 0 and i > 0 and i % div_every == 0:
            div = div_amt
            p = max(1.0, p - div)
        adj *= 1.0 + daily_ret
        rows.append({
            "date": pd.to_datetime(d),
            "open": p * 0.995,
            "high": p * 1.01,
            "low": p * 0.99,
            "close": p,
            "adj_close": adj,
            "volume": 100_000.0,
            "dividends": div,
        })
    return pd.DataFrame(rows)


def test_env_meritz_loads_core_sgov_params_without_affecting_kr_defaults():
    """`.env.meritz`에 확정된 User Core 최종 파라미터가 정확히 반영되고, 기본(KR) 설정은 영향받지 않음을 검증."""
    # KR 기본값 불변성 검증
    kr_default = Settings(_env_file=None)
    assert kr_default.US_THREE_SLEEVE_ENABLED is False
    assert kr_default.TRAILING_ATR_MULT == 2.5
    assert kr_default.TRAILING_ARM_FALLBACK_PCT == 0.03

    # .env.meritz 프로파일 검증 (국장 TRAILING_* 미오염 + US_CORE_TRAILING_* 및 3-Sleeve 확정값 반영)
    meritz_env = Path(".env.meritz")
    if not meritz_env.exists():
        pytest.skip(".env.meritz not present")
    ms = Settings(_env_file=str(meritz_env))
    assert ms.TRAILING_ATR_MULT == 2.5
    assert ms.TRAILING_ARM_FALLBACK_PCT == 0.03
    assert ms.US_CORE_SGOV_ENABLED and ms.us_allocation_enabled
    assert ms.US_THREE_SLEEVE_ENABLED is False
    assert ms.US_CORE_BUDGET_PCT == 0.65
    assert ms.US_INCOME_BUDGET_PCT == 0
    assert ms.US_SGOV_FLOOR_PCT == 0.35
    assert ms.US_CORE_WEIGHT_MODE == "user_weights"
    assert ms.US_BREADTH_DEFENSIVE_THRESHOLD == 0.30
    assert ms.US_REBALANCE_TRADING_DAYS == (30 if ms.US_MANAGED_ALLOCATION else 20)
    assert ms.US_INCOME_TOP_K == 2
    assert ms.US_INCOME_NAV_BREAK_PCT == 0.96
    assert ms.US_INCOME_STOP_LOSS_TR_PCT == 0.06
    assert ms.US_CORE_TRAILING_ARM_ATR_MULT == 5.5
    assert ms.US_CORE_TRAILING_ATR_MULT == 4.5
    assert ms.US_CORE_TRAILING_MIN_PCT == 0.08
    assert ms.US_CORE_TRAILING_MAX_PCT == 0.20
    assert ms.US_CORE_TRAILING_MIN_ARM_PCT == 0.25
    assert ms.US_CORE_TRAILING_UPTREND_MULT == 1.25
    assert ms.US_CORE_TRAILING_SELL_RATIO == 0.15
    assert ms.US_CORE_BAND_CEILING_PCT == 0.12
    assert ms.US_PARK_IDLE_CASH_IN_SGOV is True


def test_covered_call_role_classification_static_and_dynamic():
    """기존 커버드콜 ETF 및 향후 신규 발굴 커버드콜 ETF가 자동 인컴 슬리브로 분류되는지 검증."""
    for sym in ("AMZY", "CHPY", "NVDY", "QDTY", "SDTY", "TSLW", "YANT"):
        assert classify_us_symbol_role(sym) == "TACTICAL_HIGH_BETA"
    assert is_income_covered_call_etf("NEWY", name="YieldMax NewCo Option Income Strategy ETF")
    assert classify_us_symbol_role("NEWY", name="XYZ Covered Call ETF") == "TACTICAL_HIGH_BETA"
    assert classify_us_symbol_role("SGOV") == "CASH_PARKING"
    assert classify_us_symbol_role("WMT") == "GROWTH_MACRO_CORE"
    assert classify_us_symbol_role("SCHD") == "DEFENSIVE_CORE"


def test_income_guard_nav_break_tr_sl_and_tr_trailing():
    """인컴 슬리브 전용 NAV 붕괴(SMA20 -4% 이탈), TR 손절(-6%), TR 트레일링 익절(+6%/-5%) 검증."""
    cfg = DEFAULT_US_THREE_SLEEVE_CONFIG

    # 1. Total-Return 손절 (-6%)
    d_sl = evaluate_us_income_guard(
        current_price=19.5, nav_sma20=20.0, entry_tr_price=100.0, peak_tr_price=101.0, current_tr_price=93.5, config=cfg
    )
    assert d_sl is not None and d_sl.reason == "INCOME_STOP_LOSS" and d_sl.trigger_cooldown is True

    # 2. NAV 붕괴 (현재가 < SMA20 * 0.96, 총수익이 아직 -6% 안 돼도 원금 잠식 방어!)
    d_nav = evaluate_us_income_guard(
        current_price=18.9, nav_sma20=20.0, entry_tr_price=100.0, peak_tr_price=102.0, current_tr_price=99.0, config=cfg
    )
    assert d_nav is not None and d_nav.reason == "INCOME_NAV_BREAK" and d_nav.trigger_cooldown is True

    # 3. Total-Return 트레일링 익절 (+8% 고점 후 -5.5% 하락)
    d_tp = evaluate_us_income_guard(
        current_price=20.5, nav_sma20=20.0, entry_tr_price=100.0, peak_tr_price=108.0, current_tr_price=102.0, config=cfg
    )
    assert d_tp is not None and d_tp.reason == "INCOME_TRAILING_TP" and d_tp.trigger_cooldown is False


def test_3sleeve_optimal_weights_expansion_nav_guard_and_risk_off():
    """3-Sleeve 목표 비중이 확장 국면(NAV 통과 1종목+미충족 슬롯 SGOV 파킹)과
    Risk-Off 국면(인컴 30% 전액 SGOV 대피, 코어 65% 보존)을 정확히 계산하는지 검증."""
    dates = [(datetime(2025, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(60)]
    # 확장 국면 데이터: WMT/NVDA 강한 상승, CHPY는 NAV+TR 상승, AMZY는 NAV 하락(원금 잠식!)
    data_exp = {
        "WMT": _make_bars(dates, 100.0, 0.004),
        "NVDA": _make_bars(dates, 120.0, 0.005),
        "SCHD": _make_bars(dates, 30.0, 0.002),
        "CHPY": _make_bars(dates, 40.0, 0.005, div_every=10, div_amt=0.10),  # NAV 상승 + TR 상승
        "AMZY": _make_bars(dates, 20.0, -0.003),                              # NAV 하락 -> 차단되어야 함!
        "SGOV": _make_bars(dates, 100.0, 0.0002),
    }
    user_core = {"WMT": 0.70, "NVDA": 0.20, "SCHD": 0.10}
    res_exp = compute_us_live_optimal_weights(
        symbols=list(data_exp.keys()),
        data_by_symbol=data_exp,
        user_core_weights=user_core,
        three_sleeve_config=DEFAULT_US_THREE_SLEEVE_CONFIG,
    )
    assert res_exp["regime"] == "THREE_SLEEVE_EXPANSION"
    assert res_exp["is_defensive"] is False
    rec = res_exp["recommended_weights"]
    # 코어 합계 65% (WMT 45.5%, NVDA 13%, SCHD 6.5%)
    assert abs(res_exp["sleeve_breakdown"]["core_weight"] - 0.65) < 0.01
    # CHPY만 통과 -> 15% 배정, 미충족 인컴 슬롯 15% + 바닥 5% = SGOV 20%!
    assert abs(rec.get("CHPY", 0.0) - 0.15) < 0.01
    assert "AMZY" not in rec
    assert abs(rec.get("SGOV", 0.0) - 0.20) < 0.01
    assert abs(sum(rec.values()) - 1.0) < 0.002

    # Risk-Off 국면 데이터: 코어 성장주 하락 -> 브레드스 0.0 <= 0.30
    data_ro = {
        "WMT": _make_bars(dates, 100.0, -0.004),
        "NVDA": _make_bars(dates, 120.0, -0.005),
        "SCHD": _make_bars(dates, 30.0, -0.001),
        "CHPY": _make_bars(dates, 40.0, 0.004),
        "AMZY": _make_bars(dates, 20.0, 0.004),
        "SGOV": _make_bars(dates, 100.0, 0.0002),
    }
    res_ro = compute_us_live_optimal_weights(
        symbols=list(data_ro.keys()),
        data_by_symbol=data_ro,
        user_core_weights=user_core,
        three_sleeve_config=DEFAULT_US_THREE_SLEEVE_CONFIG,
    )
    assert res_ro["regime"] == "THREE_SLEEVE_RISK_OFF"
    assert res_ro["is_defensive"] is True
    # Risk-Off 시 인컴 0%, 코어 65% 유지, SGOV 35%로 대피!
    assert res_ro["sleeve_breakdown"]["income_weight"] == 0.0
    assert abs(res_ro["sleeve_breakdown"]["core_weight"] - 0.65) < 0.01
    assert abs(res_ro["sleeve_breakdown"]["sgov_weight"] - 0.35) < 0.01


def test_live_pipeline_onboarding_preserve_universe_and_sgov_parking(monkeypatch, tmp_path):
    """종목 편입(add) -> 코어 앵커 영속 동기화 -> 3-Sleeve Risk-Off(preserve_universe=True로 인컴 ETF 생존)
    -> 리밸런싱 계획(0% 인컴 전량 매도 + 유휴 달러 SGOV 자동 파킹)의 유기적 연동을 검증."""
    from core.us_market import rebalance as us_reb

    monkeypatch.setattr(settings, "US_MANAGED_ALLOCATION", False)  # legacy SGOV parking
    monkeypatch.setattr(settings, "US_CORE_SGOV_ENABLED", False)
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", True)
    monkeypatch.setattr(settings, "US_CORE_BUDGET_PCT", 0.65)
    monkeypatch.setattr(settings, "US_INCOME_BUDGET_PCT", 0.30)
    monkeypatch.setattr(settings, "US_SGOV_FLOOR_PCT", 0.05)
    monkeypatch.setattr(settings, "US_CORE_BAND_CEILING_PCT", 0.12)
    monkeypatch.setattr(settings, "US_INCOME_DRIFT_BAND_PCT", 0.04)
    monkeypatch.setattr(settings, "US_PARK_IDLE_CASH_IN_SGOV", True)

    db_path = tmp_path / "test_meritz_3sleeve.db"

    async def run():
        conn = await aiosqlite.connect(str(db_path))
        conn.row_factory = aiosqlite.Row
        await conn.executescript(db.SCHEMA)
        await db._migrate_add_missing_columns(conn)
        await conn.commit()
        try:
            # 1. 초기 3-Sleeve 포트폴리오 설정
            init_w = {"WMT": 0.45, "NVDA": 0.20, "CHPY": 0.15, "NVDY": 0.15, "SGOV": 0.05}
            await us_reb.set_us_target_weights(conn, init_w)
            anchor1 = await us_reb.get_us_core_anchor_weights(conn)
            assert set(anchor1.keys()) == {"WMT", "NVDA"}

            # 2. 신규 코어 종목(AMZN, 10%) 수동 편입 -> 인컴(30%)과 SGOV(5%)는 그대로 보존되고 코어(65%) 내부만 조정!
            add_res = await us_reb.add_us_portfolio_symbol(conn, "AMZN", 0.10, exchange="NASD", auto_normalize=True)
            w_after = add_res["weights"]
            assert abs(w_after["AMZN"] - 0.10) < 0.002
            assert abs(w_after["CHPY"] - 0.15) < 0.002
            assert abs(w_after["NVDY"] - 0.15) < 0.002
            assert abs(w_after["SGOV"] - 0.05) < 0.002
            assert abs((w_after["WMT"] + w_after["NVDA"] + w_after["AMZN"]) - 0.65) < 0.005

            # 코어 앵커에 AMZN이 영속 반영되었는지 검증
            anchor2 = await us_reb.get_us_core_anchor_weights(conn)
            assert "AMZN" in anchor2 and anchor2["AMZN"] > 0.14

            # 3. 3-Sleeve Risk-Off 적용 (preserve_universe=True): CHPY/NVDY 비중 0% 되어도 portfolio_symbols.enabled=1 유지!
            risk_off_w = {"WMT": w_after["WMT"], "NVDA": w_after["NVDA"], "AMZN": w_after["AMZN"], "CHPY": 0.0, "NVDY": 0.0, "SGOV": 0.35}
            await us_reb.set_us_target_weights(conn, risk_off_w, preserve_universe=True, update_core_anchor=False)
            cur = await conn.execute("SELECT symbol, enabled FROM portfolio_symbols WHERE symbol IN ('CHPY', 'NVDY')")
            rows = {r["symbol"]: r["enabled"] for r in await cur.fetchall()}
            assert rows == {"CHPY": 1, "NVDY": 1}, "Risk-Off로 일시 0%가 된 인컴 ETF가 비활성화되면 안 됩니다!"
            # 코어 앵커는 Risk-Off에 의해 훼손되지 않음
            anchor3 = await us_reb.get_us_core_anchor_weights(conn)
            assert anchor3 == anchor2

            # 3B. 일시 0% 미보유 대기 종목(CHPY, NVDY)이 analyze_us_portfolio_drift에 STANDBY로 노출되고,
            #     remove_us_portfolio_symbol로 수동 영구 삭제(enabled=0) 가능함을 검증
            async def _fake_quote(sym):
                return {"price": 50.0, "name": sym}
            monkeypatch.setattr(us_reb, "get_us_quote", _fake_quote)
            drift_live = await us_reb.analyze_us_portfolio_drift(conn, client=None)
            by_sym = {p.symbol: p for p in drift_live["positions"]}
            assert "CHPY" in by_sym and by_sym["CHPY"].status == "STANDBY" and by_sym["CHPY"].target_weight == 0.0
            assert "NVDY" in by_sym and by_sym["NVDY"].status == "STANDBY" and by_sym["NVDY"].target_weight == 0.0
            assert all(p.symbol not in ("CHPY", "NVDY") for p in drift_live["excess_positions"])
            assert all(p.symbol not in ("CHPY", "NVDY") for p in drift_live["deficit_positions"])

            await us_reb.remove_us_portfolio_symbol(conn, "NVDY", auto_normalize=True)
            cur2 = await conn.execute("SELECT enabled FROM portfolio_symbols WHERE symbol = 'NVDY'")
            assert (await cur2.fetchone())["enabled"] == 0

            # 4. 리밸런싱 계획 검증: 목표 0% 인컴(CHPY, 손실 중이어도!) 전량 매도 + 유휴 달러 SGOV 자동 파킹
            positions = [
                us_reb.USPositionStatus(
                    symbol="WMT", qty=10, avg_price=100.0, current_price=130.0, eval_value_usd=1300.0,
                    pnl_pct=30.0, current_weight=0.52, target_weight=0.45, drift_pct=0.07, status="BALANCED",
                ),
                us_reb.USPositionStatus(
                    symbol="CHPY", qty=10, avg_price=50.0, current_price=45.0, eval_value_usd=450.0,
                    pnl_pct=-10.0, current_weight=0.18, target_weight=0.0, drift_pct=0.18, status="EXCESS",
                ),
                us_reb.USPositionStatus(
                    symbol="SGOV", qty=5, avg_price=100.0, current_price=100.0, eval_value_usd=500.0,
                    pnl_pct=0.0, current_weight=0.20, target_weight=0.35, drift_pct=-0.15, status="DEFICIT",
                ),
            ]
            drift_mock = {
                "total_equity_usd": 2500.0,
                "available_usd": 250.0,
                "inflow_detected_usd": 0.0,
                "band_pct": 0.05,
                "positions": positions,
                "excess_positions": [positions[1]],
                "deficit_positions": [positions[2]],
            }
            plan = us_reb.build_us_rebalance_plan(drift_mock)
            assert plan.trigger_type == "BAND_DRIFT"
            chpy_sells = [it for it in plan.items if it.symbol == "CHPY" and it.action == "SELL"]
            sgov_buys = [it for it in plan.items if it.symbol == "SGOV" and it.action == "BUY"]
            assert len(chpy_sells) == 1 and chpy_sells[0].qty == 10
            assert len(sgov_buys) == 1 and sgov_buys[0].qty >= 6
        finally:
            await conn.close()

    asyncio.run(run())


def test_run_us_three_sleeve_backtest_smoke():
    """core/backtest/us_strategy.py의 `run_us_three_sleeve_backtest`가 배당 현금 적립과 함께 정상 완주하는지 검증."""
    dates = [(datetime(2024, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(120)]
    data = {
        "WMT": _make_bars(dates, 80.0, 0.003, div_every=60, div_amt=0.20),
        "NVDA": _make_bars(dates, 100.0, 0.004),
        "CHPY": _make_bars(dates, 40.0, 0.003, div_every=10, div_amt=0.30),
        "SGOV": _make_bars(dates, 100.0, 0.0002, div_every=21, div_amt=0.40),
    }
    res = run_us_three_sleeve_backtest(
        symbols=list(data.keys()),
        data_by_symbol=data,
        start_date="2024-02-15",
        end_date=dates[-1],
        initial_cash=50_000.0,
        target_weights={"WMT": 0.50, "NVDA": 0.15, "CHPY": 0.30, "SGOV": 0.05},
    )
    assert res.final_equity > 50_000.0
    assert res.total_return_pct > 0.0
    assert len(res.daily_snapshots) > 50


def test_us_3sleeve_sell_parity_core_scaleout_income_classification_and_band_trim(monkeypatch):
    """메리츠 미국장 3-Sleeve 백테스트-실전 매도 정합성 검증:
    1) FBY/XDTY 인컴 ETF 분류 누락 수정
    2) 코어 슬리브 트레일링 익절은 비추세(is_uptrend=False)에서도 100% 전량이 아닌 15% 분할 + >+5% 수익 조건 준수
    3) 리밸런싱 계획이 인컴(+4%p->target)과 코어(+12%p->target+6%p) 슬리브별 축소 기준을 정확히 집행
    4) 30분 시그널 스캐너(evaluate_us_exit_guard)도 3-Sleeve 코어/SGOV 규칙을 동일하게 적용
    """
    from core.us_market import rebalance as us_reb
    from core.us_market.signals import evaluate_us_exit_guard

    # 1. FBY/XDTY 인컴 ETF 분류 검증
    for sym in ("FBY", "XDTY", "RDTY", "PLTY"):
        assert is_income_covered_call_etf(sym) is True
        assert classify_us_symbol_role(sym) == "TACTICAL_HIGH_BETA"

    # 2. 3-Sleeve 코어 트레일링: 비추세여도 15% Scale-Out + 현재 수익 > +5% 필수
    ts_cfg = DEFAULT_US_THREE_SLEEVE_CONFIG
    # 평단 100 -> 고점 140(+40% >= 25% 무장) -> 현재 115(+15% > +5%, 고점 대비 -17.9% <= -13.5% for ATR 3%)
    dec_scale = exit_guard.evaluate_exit(
        avg_price=100.0,
        peak_price=140.0,
        current_price=115.0,
        atr_pct=0.03,
        is_uptrend=False,
        accumulation_mode=True,
        has_target_weight=True,
        min_current_gain_pct=0.05,
        atr_mult=ts_cfg.core_trailing_atr_mult,
        arm_atr_mult=ts_cfg.core_trailing_arm_atr_mult,
        min_pct=ts_cfg.core_trailing_min_pct,
        max_pct=ts_cfg.core_trailing_max_pct,
        min_arm_pct=ts_cfg.core_trailing_min_arm_pct,
        uptrend_mult=ts_cfg.core_trailing_uptrend_mult,
        uptrend_sell_ratio=ts_cfg.core_trailing_sell_ratio_uptrend,
    )
    assert dec_scale is not None
    assert dec_scale.reason == "TRAILING_TAKE_PROFIT"
    assert dec_scale.sell_ratio == 0.15  # 100% 전량 매도가 아닌 15% 분할 익절!

    # 현재 수익이 +3%(<= +5%)이면 코어 익절 보류 (백테스트 cur_g > 0.05와 일치)
    dec_low_gain = exit_guard.evaluate_exit(
        avg_price=100.0,
        peak_price=130.0,
        current_price=103.0,
        atr_pct=0.03,
        is_uptrend=False,
        accumulation_mode=True,
        has_target_weight=True,
        min_current_gain_pct=0.05,
        atr_mult=ts_cfg.core_trailing_atr_mult,
        arm_atr_mult=ts_cfg.core_trailing_arm_atr_mult,
        min_pct=ts_cfg.core_trailing_min_pct,
        max_pct=ts_cfg.core_trailing_max_pct,
        min_arm_pct=ts_cfg.core_trailing_min_arm_pct,
        uptrend_mult=ts_cfg.core_trailing_uptrend_mult,
        uptrend_sell_ratio=ts_cfg.core_trailing_sell_ratio_uptrend,
    )
    assert dec_low_gain is None

    # 3. 3-Sleeve 리밸런싱 슬리브별 축소 수량 검증 (REBALANCE_BAND_PCT=0.07 환경에서도 인컴 +5%p 드리프트 정상 매도)
    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", True)
    monkeypatch.setattr(settings, "US_CORE_BAND_CEILING_PCT", 0.12)
    monkeypatch.setattr(settings, "US_INCOME_DRIFT_BAND_PCT", 0.04)
    monkeypatch.setattr(settings, "ACCUMULATION_MODE", True)

    pos_inc = us_reb.USPositionStatus(
        symbol="FBY", qty=100, avg_price=10.0, current_price=10.0, eval_value_usd=1000.0,
        pnl_pct=0.0, current_weight=0.20, target_weight=0.15, drift_pct=0.05, status="EXCESS",
    )
    pos_core = us_reb.USPositionStatus(
        symbol="WMT", qty=33, avg_price=40.0, current_price=50.0, eval_value_usd=1650.0,
        pnl_pct=25.0, current_weight=0.33, target_weight=0.20, drift_pct=0.13, status="EXCESS",
    )
    plan = us_reb.build_us_rebalance_plan({
        "total_equity_usd": 5000.0,
        "available_usd": 0.0,
        "inflow_detected_usd": 0.0,
        "band_pct": 0.07,
        "use_3sleeve": True,
        "positions": [pos_inc, pos_core],
        "excess_positions": [pos_inc, pos_core],
        "deficit_positions": [],
    })
    sells_by_sym = {it.symbol: it for it in plan.items if it.action == "SELL"}
    # FBY: 20% -> 15% (5% * 5000 / 10 = 25주 매도)
    assert "FBY" in sells_by_sym and sells_by_sym["FBY"].qty == 25
    # WMT: 33% -> 20%+6%=26% (7% * 5000 / 50 = 7주 매도)
    assert "WMT" in sells_by_sym and sells_by_sym["WMT"].qty == 7

    # 4. 30분 시그널 스캐너: SGOV 면제, 3-Sleeve 코어(WMT) -10% 하락 시 적립식 손절 면제
    assert evaluate_us_exit_guard(current_price=90.0, avg_entry_price=100.0, peak_price=100.0, symbol="SGOV") is None
    assert evaluate_us_exit_guard(current_price=90.0, avg_entry_price=100.0, peak_price=100.0, symbol="WMT") is None


def test_income_tr_ex_dividend_guard_and_merge(monkeypatch):
    """배당락 당일 원시 주가 -7% 하락 시 TR 보정으로 오손절이 차단되고, NAV 붕괴는 정상 작동하는지 검증."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from core.config import settings
    from core.us_market.signals import evaluate_us_exit_guard
    from core.us_market.strategy import (
        compute_income_tr_prices,
        evaluate_us_income_guard,
        merge_total_return_columns,
    )

    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", True)

    # 1. merge_total_return_columns: 브로커 최신 당일 캔들까지 배당보정비율 정상 병합
    broker_df = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]),
        "open": [20.0, 18.6, 18.7],
        "high": [20.1, 18.8, 18.9],
        "low": [19.9, 18.5, 18.6],
        "close": [20.0, 18.6, 18.7],
        "volume": [1000, 1200, 1100],
    })
    yf_df = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-05", "2026-01-06"]),
        "close": [20.0, 18.6],
        "adj_close": [18.6, 18.6],  # 1/6 배당락 $1.40 (-7%) 반영 -> 1/5 ratio=0.93, 1/6 ratio=1.0
        "dividends": [0.0, 1.40],
    })
    merged = merge_total_return_columns(broker_df, yf_df)
    assert "adj_close" in merged.columns and "dividends" in merged.columns
    assert abs(float(merged.loc[0, "adj_close"]) - 18.6) < 1e-6
    assert abs(float(merged.loc[2, "adj_close"]) - 18.7) < 1e-6  # 당일 캔들 ffill ratio=1.0

    # 2. 1/5 $20.00 진입 -> 1/6 배당락으로 원시 주가 $18.60(-7%) 하락, 총수익(TR)은 본전(0%)
    entry_ts = datetime(2026, 1, 5, 11, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
    tr_snap = compute_income_tr_prices(
        entry_price=20.0,
        current_price=18.6,
        raw_peak_price=20.0,
        df=merged.iloc[:2],
        entry_opened_at=entry_ts,
    )
    assert abs(tr_snap["current_tr_price"] - 20.0) < 1e-4
    # NAV가 SMA20(19.0) 대비 -2.1%로 정상 범위면 TR 손절(-6%) 오발동 금지
    dec_ok = evaluate_us_income_guard(
        current_price=18.6,
        nav_sma20=19.0,
        entry_tr_price=tr_snap["entry_tr_price"],
        peak_tr_price=tr_snap["peak_tr_price"],
        current_tr_price=tr_snap["current_tr_price"],
    )
    assert dec_ok is None

    # 30분 시그널 스캐너도 동일하게 TR 보정으로 오손절 차단
    sig_ok = evaluate_us_exit_guard(
        current_price=18.6,
        avg_entry_price=20.0,
        peak_price=20.0,
        symbol="AMZY",
        nav_sma20=19.0,
        df_daily=merged.iloc[:2],
        entry_opened_at=entry_ts,
    )
    assert sig_ok is None

    # 반면 NAV가 SMA20(20.0) * 0.96(=19.2)을 하회하면 원금잠식 방어(INCOME_NAV_BREAK)는 정상 발동
    dec_nav = evaluate_us_income_guard(
        current_price=18.6,
        nav_sma20=20.0,
        entry_tr_price=tr_snap["entry_tr_price"],
        peak_tr_price=tr_snap["peak_tr_price"],
        current_tr_price=tr_snap["current_tr_price"],
    )
    assert dec_nav is not None and dec_nav.reason == "INCOME_NAV_BREAK"


def test_rebalance_plan_blocks_income_cooldown_buy(monkeypatch):
    """10일 쿨다운 활성 인컴 ETF는 현금 유입/리밸런싱 계획에서 매수 제외되는지 검증."""
    from core.config import settings
    from core.us_market import rebalance as us_reb

    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", True)
    pos_inc = us_reb.USPositionStatus(
        symbol="AMZY", qty=0, avg_price=0.0, current_price=10.0, eval_value_usd=0.0,
        pnl_pct=0.0, current_weight=0.0, target_weight=0.15, drift_pct=-0.15, status="DEFICIT",
    )
    pos_core = us_reb.USPositionStatus(
        symbol="WMT", qty=10, avg_price=100.0, current_price=100.0, eval_value_usd=1000.0,
        pnl_pct=0.0, current_weight=0.40, target_weight=0.50, drift_pct=-0.10, status="DEFICIT",
    )
    plan = us_reb.build_us_rebalance_plan({
        "total_equity_usd": 2500.0,
        "available_usd": 1000.0,
        "inflow_detected_usd": 1000.0,
        "band_pct": 0.05,
        "use_3sleeve": True,
        "income_cooldown_symbols": ["AMZY"],
        "positions": [pos_inc, pos_core],
        "excess_positions": [],
        "deficit_positions": [pos_inc, pos_core],
    })
    buy_syms = {it.symbol for it in plan.items if it.action == "BUY"}
    assert "AMZY" not in buy_syms
    assert "WMT" in buy_syms


def test_engine_blocks_income_cooldown_and_nav_fail_and_resolves_exchange(tmp_path, monkeypatch):
    """실전 엔진 30분 루프에서 (1) 인컴 10일 쿨다운 재매수 차단, (2) NAV 미달 매수 차단,
    (3) 메리츠 거래소 오기 자동 보정(NYSE->NASD) 및 DB 영속화를 통합 검증."""
    import asyncio
    import time
    from unittest.mock import AsyncMock, MagicMock, patch
    from core import db, signal_engine
    from core.config import settings
    from core.engine import TradingEngine
    from core.risk import RiskManager

    db_file = tmp_path / "meritz_3s_live_guard.db"
    monkeypatch.setattr(settings, "DB_PATH", str(db_file))
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", True)
    monkeypatch.setattr(settings, "SHADOW_MODE", True)

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await conn.execute(
                "INSERT INTO portfolio_symbols (symbol, market, exchange, added_at, enabled) VALUES ('WMT', 'overseas', 'NYSE', ?, 1)",
                (time.time(),),
            )
            await conn.execute(
                "INSERT INTO portfolio_symbols (symbol, market, exchange, added_at, enabled) VALUES ('AMZY', 'overseas', 'AMEX', ?, 1)",
                (time.time(),),
            )
            await conn.commit()

            eng = TradingEngine()
            eng.client = MagicMock()
            eng.conn = conn
            eng.risk = RiskManager(conn)
            eng.llm_provider = None

            # 1. 거래소 자동 보정: WMT가 NYSE에서 0 반환 시 NASD로 자동 보정 및 DB 갱신
            async def _fake_get_price(_client, exch, sym):
                if sym == "WMT" and exch == "NASD":
                    return {"last": "127.35"}
                if sym == "AMZY" and exch == "AMEX":
                    return {"last": "10.30"}
                return {"last": "0"}

            with patch("core.meritz_overseas.get_price", side_effect=_fake_get_price):
                res_exch, _, res_price = await eng._resolve_overseas_price_and_exchange("WMT", "NYSE", None)
            assert res_exch == "NASD"
            assert abs(res_price - 127.35) < 1e-6
            cur = await conn.execute("SELECT exchange FROM portfolio_symbols WHERE symbol='WMT' AND market='overseas'")
            row = await cur.fetchone()
            assert row["exchange"] == "NASD"

            # 2. 인컴 10일 쿨다운 활성 시 30분 매매 루프의 신규 BUY 차단 검증
            await db.set_state(conn, "us_income_cooldown_until:AMZY", str(time.time() + 86400 * 5))
            cycle_id = await db.new_cycle(conn)
            dummy_rows = [
                {"date": f"202601{d:02d}", "open": "10.5", "high": "10.6", "low": "10.2", "clos": "10.3", "tvol": "1000"}
                for d in range(1, 26)
            ]
            buy_action = signal_engine.Action(side="buy", qty=10.0, order_type="limit", price=10.30, reason="rebalance_underweight")

            with patch("core.meritz_overseas.get_price", side_effect=_fake_get_price), \
                 patch("core.meritz_overseas.get_daily_chart", new=AsyncMock(return_value=dummy_rows)), \
                 patch("core.us_market.client.get_us_daily_bars", new=AsyncMock(return_value=pd.DataFrame())), \
                 patch("core.intraday.get_intraday_signal_overseas", new=AsyncMock(return_value={"direction": "BUY", "strength": 0.5})), \
                 patch("core.fundamentals.valuation.get_valuation_signal_overseas", new=AsyncMock(return_value=None)), \
                 patch("core.signal_engine.decide", new=AsyncMock(return_value=buy_action)), \
                 patch("core.meritz_overseas.order", new=AsyncMock()) as mock_order:
                await eng._process_overseas_symbol(
                    cycle_id=cycle_id, symbol="AMZY", exchange="AMEX",
                    target_weight=0.15, holding=None, total_equity=5000.0, ws_ok=True,
                )
                mock_order.assert_not_called()

            cur = await conn.execute("SELECT action, reason FROM decision_log WHERE symbol='AMZY' ORDER BY id DESC LIMIT 1")
            log_cd = await cur.fetchone()
            assert log_cd["action"] == "NO_OP"
            assert "10일 손절/NAV 쿨다운" in log_cd["reason"]

            # 3. 쿨다운 해제 후에도 NAV 미달(현재가 < SMA20)이면 신규 BUY 차단 검증
            await db.set_state(conn, "us_income_cooldown_until:AMZY", "0")
            declining_rows = [
                {"date": f"202601{d:02d}", "open": str(12.0 - d * 0.08), "high": str(12.1 - d * 0.08),
                 "low": str(11.9 - d * 0.08), "clos": str(12.0 - d * 0.08), "tvol": "1000"}
                for d in range(1, 26)
            ]
            with patch("core.meritz_overseas.get_price", side_effect=_fake_get_price), \
                 patch("core.meritz_overseas.get_daily_chart", new=AsyncMock(return_value=declining_rows)), \
                 patch("core.us_market.client.get_us_daily_bars", new=AsyncMock(return_value=pd.DataFrame())), \
                 patch("core.intraday.get_intraday_signal_overseas", new=AsyncMock(return_value={"direction": "BUY", "strength": 0.5})), \
                 patch("core.fundamentals.valuation.get_valuation_signal_overseas", new=AsyncMock(return_value=None)), \
                 patch("core.signal_engine.decide", new=AsyncMock(return_value=buy_action)), \
                 patch("core.meritz_overseas.order", new=AsyncMock()) as mock_order2:
                await eng._process_overseas_symbol(
                    cycle_id=cycle_id, symbol="AMZY", exchange="AMEX",
                    target_weight=0.15, holding=None, total_equity=5000.0, ws_ok=True,
                )
                mock_order2.assert_not_called()

            cur = await conn.execute("SELECT action, reason FROM decision_log WHERE symbol='AMZY' ORDER BY id DESC LIMIT 1")
            log_nav = await cur.fetchone()
            assert log_nav["action"] == "NO_OP"
            assert "NAV 미달" in log_nav["reason"]
        finally:
            await conn.close()

    asyncio.run(_run())
