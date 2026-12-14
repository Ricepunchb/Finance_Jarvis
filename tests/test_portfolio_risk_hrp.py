# tests/test_portfolio_risk_hrp.py
"""Phase 3: 공분산(Ledoit-Wolf)·변동성 타겟팅·순수 NumPy HRP 리스크 엔진 테스트."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from core import portfolio_risk
from core.backtest.engine import BacktestEngine


def test_ledoit_wolf_covariance_handles_short_history_collinear_and_constant_series():
    rng = np.random.default_rng(10)
    dates = pd.bdate_range("2026-01-02", periods=80)
    base = pd.Series(rng.normal(0.0, 0.015, size=80), index=dates)
    collinear = base.copy()  # 완전 공선성 (ρ = 1.0)
    short_new = pd.Series(rng.normal(0.0, 0.02, size=8), index=dates[-8:])  # 신규 상장 8일
    flat = pd.Series(np.zeros(80), index=dates)  # 변동성 0

    est = portfolio_risk.estimate_shrunk_covariance(
        {"A": base, "B_COLLIN": collinear, "C_NEW": short_new, "D_FLAT": flat},
        lookback=60,
        min_overlap=20,
    )
    assert est.symbols == ("A", "B_COLLIN", "C_NEW", "D_FLAT")
    assert not np.isnan(est.cov_matrix).any()
    assert not np.isinf(est.cov_matrix).any()
    assert not np.isnan(est.corr_matrix).any()

    # 양정치(Positive Definite) 보장: 모든 고유값 > 0
    eigvals = np.linalg.eigvalsh(est.cov_matrix)
    assert float(np.min(eigvals)) > 0.0
    assert 0.10 <= est.shrinkage_intensity <= 0.75


def test_hrp_diversifies_correlated_cluster_and_respects_bounds():
    rng = np.random.default_rng(77)
    dates = pd.bdate_range("2025-06-01", periods=100)
    f_semi = rng.normal(0.0, 0.018, size=100)
    f_indep = rng.normal(0.0, 0.018, size=100)

    # SEMI_1, SEMI_2는 동일 섹터(높은 상관), INDEP은 독립 자산 (모두 유사한 변동성)
    r_semi1 = pd.Series(f_semi + rng.normal(0.0, 0.002, size=100), index=dates)
    r_semi2 = pd.Series(f_semi + rng.normal(0.0, 0.002, size=100), index=dates)
    r_indep = pd.Series(f_indep, index=dates)

    est = portfolio_risk.estimate_shrunk_covariance(
        {"SEMI_1": r_semi1, "SEMI_2": r_semi2, "INDEP": r_indep},
        lookback=100,
    )
    hrp_w = portfolio_risk.compute_hrp_weights(est, min_weight=0.05, max_weight=0.60)
    assert sum(hrp_w.values()) == pytest.approx(1.0, abs=1e-3)
    for w in hrp_w.values():
        assert 0.05 - 1e-4 <= w <= 0.60 + 1e-4

    # HRP 핵심 불변식: 독립 자산이 고상관 클러스터의 개별 종목보다 현저히 높은 비중을 받아야 함
    assert hrp_w["INDEP"] > hrp_w["SEMI_1"] + 0.10
    assert hrp_w["INDEP"] > hrp_w["SEMI_2"] + 0.10


def test_vol_target_multiplier_clamped_and_ewma_vol_floor():
    # 저변동 종목은 floor(0.12)와 max_mult(1.40)에 의해 과도한 레버리지 배정 차단
    flat_prices = pd.Series([10000.0] * 30)
    vol_flat = portfolio_risk.compute_ewma_volatility(flat_prices, floor=0.12)
    assert vol_flat >= 0.12
    assert portfolio_risk.compute_vol_target_multiplier(0.05, target_vol=0.28, max_mult=1.40) == 1.40

    # 고변동(80%) 급등주는 min_mult(0.45)까지 안전 축소
    assert portfolio_risk.compute_vol_target_multiplier(0.80, target_vol=0.28, min_mult=0.45) == 0.45
    assert portfolio_risk.compute_vol_target_multiplier(0.28, target_vol=0.28) == pytest.approx(1.0)


def test_correlation_throttle_dampens_correlated_cluster_but_exempts_defensive():
    rng = np.random.default_rng(5)
    dates = pd.bdate_range("2025-06-01", periods=90)
    common = rng.normal(0.0, 0.02, size=90)
    rets = {
        "SEMI_A": pd.Series(common + rng.normal(0.0, 0.002, size=90), index=dates),
        "SEMI_B": pd.Series(common + rng.normal(0.0, 0.002, size=90), index=dates),
        "SEMI_C": pd.Series(common + rng.normal(0.0, 0.002, size=90), index=dates),
        "BOND": pd.Series(rng.normal(0.0, 0.004, size=90), index=dates),
    }
    est = portfolio_risk.estimate_shrunk_covariance(rets, lookback=90)
    held = {"SEMI_A": 0.30, "SEMI_B": 0.25}  # 이미 55% 고상관 반도체 클러스터 보유

    res_semi = portfolio_risk.compute_correlation_throttle(
        "SEMI_C", held, est, cluster_corr_th=0.70, max_cluster_weight=0.45, min_mult=0.40,
    )
    assert res_semi.multiplier < 1.0
    assert res_semi.cluster_weight >= 0.55
    assert len(res_semi.high_corr_peers) >= 2

    # 방어자산은 상관 스로틀링 면제
    res_def = portfolio_risk.compute_correlation_throttle(
        "SEMI_C", held, est, is_defensive=True,
    )
    assert res_def.multiplier == 1.0


def test_portfolio_risk_summary_and_backtest_phase3_integration():
    rng = np.random.default_rng(99)
    dates = pd.bdate_range("2025-01-02", periods=140)

    def _df_from_rets(rets_arr: np.ndarray) -> pd.DataFrame:
        c = 50000.0 * np.cumprod(1.0 + rets_arr)
        return pd.DataFrame({
            "date": dates,
            "open": c * 0.998,
            "high": c * 1.01,
            "low": c * 0.99,
            "close": c,
            "volume": np.full(len(dates), 250_000.0),
        })

    f1 = rng.normal(0.002, 0.018, size=140)
    df1 = _df_from_rets(f1)
    df2 = _df_from_rets(f1 + rng.normal(0.0, 0.003, size=140))
    df3 = _df_from_rets(rng.normal(0.001, 0.010, size=140))

    rets_map = {
        "S1": df1.set_index("date")["close"].pct_change().dropna(),
        "S2": df2.set_index("date")["close"].pct_change().dropna(),
        "S3": df3.set_index("date")["close"].pct_change().dropna(),
    }
    est = portfolio_risk.estimate_shrunk_covariance(rets_map, lookback=60)
    summary = portfolio_risk.compute_portfolio_risk_summary({"S1": 0.4, "S2": 0.4, "S3": 0.2}, est)
    llm_text = portfolio_risk.format_risk_context_for_llm(summary, {"S1": "반도체A", "S2": "반도체B", "S3": "통신C"})
    assert "HRP" in llm_text
    assert "고상관" in llm_text
    assert summary.annualized_vol > 0

    bt = BacktestEngine(
        ["S1", "S2", "S3"],
        {"S1": df1, "S2": df2, "S3": df3},
        strategy_mode="kr_swing",
        use_vol_targeting=True,
        use_corr_guard=True,
    )
    res = bt.run(dates[65].strftime("%Y-%m-%d"), dates[-1].strftime("%Y-%m-%d"))
    assert res.final_equity > 0
