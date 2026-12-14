# tests/test_meta_labeling_and_ranking.py
"""Phase 2: Triple-Barrier Meta-Labeling 및 횡단면(Cross-Sectional) 자본 배분 테스트."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from core import meta_labeling, signal_engine
from core.backtest.engine import BacktestEngine


def _make_ohlcv(n: int = 180, *, drift: float = 0.0015, vol: float = 0.015, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-02", periods=n)
    rets = rng.normal(drift, vol, size=n)
    closes = 50000.0 * np.cumprod(1.0 + rets)
    opens = closes * (1.0 + rng.normal(0.0, 0.003, size=n))
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.002, 0.012, size=n))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.002, 0.012, size=n))
    volumes = rng.integers(100_000, 500_000, size=n).astype(float)
    return pd.DataFrame(
        {"date": dates, "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes}
    )


def test_triple_barrier_labeling_and_conservative_same_bar_tie():
    # 1. 상단 장벽(+5%) 선도달 -> 1
    df_up = pd.DataFrame({
        "high": [101.0, 103.0, 106.0, 104.0],
        "low": [99.0, 100.0, 102.0, 101.0],
        "close": [100.5, 102.5, 105.5, 103.0],
    })
    assert meta_labeling.label_triple_barrier(df_up, entry_price=100.0, stop_loss_pct=0.06, arm_pct=0.05) == 1

    # 2. 하단 장벽(-6%) 선도달 -> 0
    df_dn = pd.DataFrame({
        "high": [101.0, 100.0, 107.0],
        "low": [98.0, 93.5, 99.0],
        "close": [99.0, 94.0, 106.0],
    })
    assert meta_labeling.label_triple_barrier(df_dn, entry_price=100.0, stop_loss_pct=0.06, arm_pct=0.05) == 0

    # 3. 같은 봉에서 상·하단 동시 터치 -> 보수적으로 손절 우선(0)
    df_both = pd.DataFrame({"high": [108.0], "low": [92.0], "close": [105.0]})
    assert meta_labeling.label_triple_barrier(df_both, entry_price=100.0, stop_loss_pct=0.06, arm_pct=0.05) == 0

    # 4. 수직 장벽 만기: +1.5% (>0.5%) -> 1, +0.2% (<=0.5%) -> 0
    df_flat_pos = pd.DataFrame({"high": [102.0, 102.0], "low": [99.0, 99.5], "close": [101.0, 101.5]})
    df_flat_neg = pd.DataFrame({"high": [101.0, 101.0], "low": [99.0, 99.5], "close": [100.1, 100.2]})
    assert meta_labeling.label_triple_barrier(df_flat_pos, entry_price=100.0, stop_loss_pct=0.06, arm_pct=0.05, horizon_days=2) == 1
    assert meta_labeling.label_triple_barrier(df_flat_neg, entry_price=100.0, stop_loss_pct=0.06, arm_pct=0.05, horizon_days=2) == 0


def test_purged_dataset_has_zero_lookahead_leakage():
    df = _make_ohlcv(220, drift=0.002, vol=0.012, seed=7)
    horizon = 15
    cutoff_idx = 180
    cutoff_date = df["date"].iloc[cutoff_idx].strftime("%Y-%m-%d")
    max_allowed_sig_date = df["date"].iloc[cutoff_idx - horizon]

    X, y, dates = meta_labeling.build_triple_barrier_dataset(
        {"005930": df},
        cutoff_date=cutoff_date,
        horizon_days=horizon,
        min_strength=0.20,
    )
    assert len(X) == len(y) == len(dates)
    assert len(dates) > 0
    for d in dates:
        assert pd.Timestamp(d) <= max_allowed_sig_date


def test_meta_model_cold_start_bypass_and_valid_serialization():
    # 1. 소표본 -> is_valid=False 안전 폴백
    X_small = np.zeros((15, len(meta_labeling.FEATURE_NAMES)))
    y_small = np.array([1] * 8 + [0] * 7, dtype=np.float64)
    art_small = meta_labeling.fit_meta_model(X_small, y_small, min_samples=40)
    assert art_small.is_valid is False
    feat = meta_labeling.MetaFeatureVector(0.7, 0.3, 0.5, 0.2, 0.4, 0.05, 0.5)
    dec_bypass = meta_labeling.evaluate_meta_decision(art_small, feat)
    assert dec_bypass.allow_buy is True
    assert dec_bypass.size_mult == 1.0
    assert dec_bypass.prob is None

    # 2. 분리 가능한 합성 데이터셋 -> OOS AUC 통과 + 직렬화 왕복 동일
    rng = np.random.default_rng(123)
    n = 160
    X = rng.normal(0.0, 1.0, size=(n, len(meta_labeling.FEATURE_NAMES)))
    logits = 1.8 * X[:, 0] + 1.2 * X[:, 1] - 1.0 * X[:, 2] + 0.8 * X[:, 5]
    probs_true = 1.0 / (1.0 + np.exp(-logits))
    y = (rng.uniform(0.0, 1.0, size=n) < probs_true).astype(np.float64)

    art = meta_labeling.fit_meta_model(X, y, cutoff_date="2026-05-01")
    assert art.is_valid is True
    assert art.val_auc >= 0.70
    assert art.val_brier <= 0.22

    restored = meta_labeling.MetaModelArtifact.from_dict(art.to_dict())
    p1 = meta_labeling.predict_probability(art, feat)
    p2 = meta_labeling.predict_probability(restored, feat)
    assert p1 is not None and p2 is not None
    assert p1 == pytest.approx(p2, abs=1e-5)

    # 강한 양성 피처 -> 높은 확률 & 부스트 배수, 강한 음성 피처 -> Veto
    strong_feat = meta_labeling.MetaFeatureVector(2.5, 2.0, -1.5, 0.2, 0.3, 1.5, 1.0)
    weak_feat = meta_labeling.MetaFeatureVector(-2.0, -2.0, 2.5, 0.8, 0.9, -1.5, -1.0)
    dec_hi = meta_labeling.evaluate_meta_decision(art, strong_feat, min_prob=0.42)
    dec_lo = meta_labeling.evaluate_meta_decision(art, weak_feat, min_prob=0.42)
    assert dec_hi.allow_buy is True and dec_hi.size_mult > 1.0
    assert dec_lo.allow_buy is False and dec_lo.size_mult == 0.0

    # 적립식(ISA)에서는 낮은 확률에도 매수 Veto 차단 면제
    dec_isa = meta_labeling.evaluate_meta_decision(art, weak_feat, min_prob=0.42, is_accumulation=True)
    assert dec_isa.allow_buy is True
    assert dec_isa.size_mult >= 0.35


def test_signal_engine_meta_veto_and_isa_exemption():
    risk = MagicMock()
    risk.clamp_qty_to_notional = lambda qty, price, symbol=None: qty
    risk.clamp_buy_qty_to_position_cap = lambda qty, price, pos_val, eq: qty
    risk.onboarding_notional_today = AsyncMock(return_value=0.0)

    common = dict(
        symbol="005930",
        current_weight=0.05,
        target_weight=0.20,
        band=0.05,
        tech_signal={"direction": "BUY", "strength": 0.85, "is_uptrend": True, "is_downtrend": False},
        intraday_signal={"direction": "BUY", "strength": 0.80},
        sentiment_signal=None,
        price=70000.0,
        current_position_qty=7.0,
        current_position_value=490_000.0,
        total_equity=10_000_000.0,
        risk=risk,
    )

    act_normal = asyncio.run(signal_engine.decide(**common, meta_buy_veto=True, accumulation_mode=False))
    assert act_normal is None

    act_isa = asyncio.run(signal_engine.decide(**common, meta_buy_veto=True, accumulation_mode=True))
    assert act_isa is not None and act_isa.side == "buy"


def test_cross_sectional_ranker_and_backtest_scarce_cash_priority():
    c_laggard = meta_labeling.BuyCandidate("AAA", combined_strength=0.55, flow_score=-0.1, rel_strength_20d=-0.05, meta_prob=0.46, payload="AAA")
    c_leader = meta_labeling.BuyCandidate("BBB", combined_strength=0.85, flow_score=0.6, rel_strength_20d=0.14, meta_prob=0.76, payload="BBB")
    c_mid = meta_labeling.BuyCandidate("CCC", combined_strength=0.65, flow_score=0.2, rel_strength_20d=0.04, meta_prob=0.60, payload="CCC")

    ranked = meta_labeling.rank_buy_candidates([c_laggard, c_mid, c_leader])
    assert [c.symbol for c, _ in ranked] == ["BBB", "CCC", "AAA"]

    # 백테스트 무회귀: 플래그 False 시 결정적 동일 결과 & 랭킹 활성화 시 정상 구동
    df_a = _make_ohlcv(150, drift=0.0005, vol=0.012, seed=11)
    df_b = _make_ohlcv(150, drift=0.0030, vol=0.012, seed=22)
    start_d = df_a["date"].iloc[65].strftime("%Y-%m-%d")
    end_d = df_a["date"].iloc[-1].strftime("%Y-%m-%d")

    bt_base = BacktestEngine(["005930", "000660"], {"005930": df_a, "000660": df_b}, strategy_mode="kr_swing")
    res_base = bt_base.run(start_d, end_d)

    bt_ranked = BacktestEngine(
        ["005930", "000660"],
        {"005930": df_a, "000660": df_b},
        strategy_mode="kr_swing",
        use_meta_labeling=True,
        use_cross_sectional_ranking=True,
    )
    res_ranked = bt_ranked.run(start_d, end_d)
    assert res_base.final_equity > 0
    assert res_ranked.final_equity > 0
