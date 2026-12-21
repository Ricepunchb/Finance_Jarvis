# core/meta_labeling.py
"""Triple-Barrier Meta-Labeling(2차 확률 필터) 및 횡단면(Cross-Sectional) 알파 랭킹 순수 모듈.

설계 원칙 (Clean Architecture & Quant Rigor):
- Zero Heavy Dependencies: 외부 ML 라이브러리(scikit-learn/lightgbm) 없이 순수 NumPy/Pandas로
  L2 정규화 로지스틱 회귀(Newton-IRLS)와 정확한 ROC-AUC/Brier 검증을 구현한다.
- Zero Look-Ahead Bias (Purging + Embargo): 학습 시점 `cutoff_date`에서 수직 장벽 `H`거래일 이내의
  미확정 시그널을 엄격히 제거하고, 피처 표준화 통계량도 오직 학습 구간에서만 계산한다.
- Fail-Safe Cold-Start: 표본 부족(`< min_samples`), 클래스 불균형, 또는 내부 OOS 검증 미달
  (`val_auc < min_val_auc` 또는 `val_brier > max_val_brier`) 시 `is_valid=False`를 반환해
  호출자가 기존 검증된 규칙 엔진(`size_mult=1.0, allow_buy=True`)으로 무결점 폴백한다.
- 실전(`core/engine.py`)과 백테스트(`core/backtest/engine.py`)가 100% 동일한 수식을 공유한다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Generic, List, Optional, Sequence, Tuple, TypeVar

import numpy as np
import pandas as pd

from core import exit_guard, flow_signals, indicators, market_regime, signal_engine

T = TypeVar("T")

FEATURE_NAMES: Tuple[str, ...] = (
    "combined_strength",
    "flow_score",
    "dist_sma20_atr",
    "rsi_norm",
    "atr_pct_rank_60d",
    "rel_strength_20d",
    "regime_score",
)


@dataclass(frozen=True)
class MetaFeatureVector:
    """1차 시그널 시점의 7개 직교·유계 피처 벡터."""
    combined_strength: float
    flow_score: float
    dist_sma20_atr: float
    rsi_norm: float
    atr_pct_rank_60d: float
    rel_strength_20d: float
    regime_score: float

    def to_array(self) -> np.ndarray:
        return np.array(
            [
                self.combined_strength,
                self.flow_score,
                self.dist_sma20_atr,
                self.rsi_norm,
                self.atr_pct_rank_60d,
                self.rel_strength_20d,
                self.regime_score,
            ],
            dtype=np.float64,
        )

    def to_dict(self) -> Dict[str, float]:
        return {
            name: round(float(val), 4)
            for name, val in zip(FEATURE_NAMES, self.to_array())
        }


@dataclass(frozen=True)
class MetaModelArtifact:
    """직렬화 가능한 경량 L2 로지스틱 Meta-Labeling 모델 아티팩트."""
    weights: Tuple[float, ...]
    bias: float
    feat_mean: Tuple[float, ...]
    feat_std: Tuple[float, ...]
    is_valid: bool
    sample_count: int
    pos_count: int
    val_auc: float
    val_brier: float
    trained_cutoff_date: str = ""
    invalid_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "weights": [round(float(w), 6) for w in self.weights],
            "bias": round(float(self.bias), 6),
            "feat_mean": [round(float(m), 6) for m in self.feat_mean],
            "feat_std": [round(float(s), 6) for s in self.feat_std],
            "is_valid": self.is_valid,
            "sample_count": self.sample_count,
            "pos_count": self.pos_count,
            "val_auc": round(float(self.val_auc), 4),
            "val_brier": round(float(self.val_brier), 4),
            "trained_cutoff_date": self.trained_cutoff_date,
            "invalid_reason": self.invalid_reason,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MetaModelArtifact":
        return cls(
            weights=tuple(float(x) for x in data.get("weights", ())),
            bias=float(data.get("bias", 0.0)),
            feat_mean=tuple(float(x) for x in data.get("feat_mean", ())),
            feat_std=tuple(float(x) for x in data.get("feat_std", ())),
            is_valid=bool(data.get("is_valid", False)),
            sample_count=int(data.get("sample_count", 0)),
            pos_count=int(data.get("pos_count", 0)),
            val_auc=float(data.get("val_auc", 0.5)),
            val_brier=float(data.get("val_brier", 0.25)),
            trained_cutoff_date=str(data.get("trained_cutoff_date", "")),
            invalid_reason=str(data.get("invalid_reason", "")),
        )


@dataclass(frozen=True)
class MetaDecision:
    """Meta-Labeling 평가 결과 (2차 게이트 + 확률 기반 연속 사이징 배수)."""
    allow_buy: bool
    size_mult: float
    prob: Optional[float]
    model_valid: bool
    reason: str

    def to_audit_dict(self) -> Dict[str, Any]:
        return {
            "allow_buy": self.allow_buy,
            "size_mult": round(float(self.size_mult), 4),
            "prob": round(float(self.prob), 4) if self.prob is not None else None,
            "model_valid": self.model_valid,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BuyCandidate(Generic[T]):
    """횡단면(Cross-Sectional) 우선순위 정렬용 매수 후보 래퍼."""
    symbol: str
    combined_strength: float
    flow_score: float
    rel_strength_20d: float
    meta_prob: Optional[float]
    payload: T


def _clamp(val: float, lo: float, hi: float) -> float:
    if math.isnan(val) or math.isinf(val):
        return 0.0
    return max(lo, min(hi, val))


def _compute_rsi_14(closes: pd.Series) -> float:
    """의존성 최소화를 위한 경량 14일 RSI 계산 (pandas-ta 재호출 없이 O(n) 계산)."""
    if len(closes) < 15:
        return 50.0
    delta = closes.diff().iloc[-14:]
    gain = float(delta.clip(lower=0.0).mean())
    loss = float((-delta.clip(upper=0.0)).mean())
    if loss <= 1e-12:
        return 100.0 if gain > 0 else 50.0
    rs = gain / loss
    return 100.0 - (100.0 / (1.0 + rs))


def _compute_atr_series(df: pd.DataFrame, length: int = 14) -> pd.Series:
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low), (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(length).mean() / close.replace(0.0, np.nan)


def compute_relative_strength_20d(
    hist_df: pd.DataFrame,
    benchmark_df: Optional[pd.DataFrame] = None,
) -> float:
    """벤치마크 대비 20거래일 초과수익률(주도주 판별용). 벤치마크 부재 시 종목 절대 20일 수익률 반환."""
    if hist_df is None or len(hist_df) < 21:
        return 0.0
    closes = hist_df["close"].astype(float)
    c_now = float(closes.iloc[-1])
    c_prev = float(closes.iloc[-21])
    if c_prev <= 0:
        return 0.0
    sym_ret = (c_now / c_prev) - 1.0

    if benchmark_df is not None and len(benchmark_df) >= 21:
        b_closes = benchmark_df["close"].astype(float)
        b_now = float(b_closes.iloc[-1])
        b_prev = float(b_closes.iloc[-21])
        if b_prev > 0:
            bench_ret = (b_now / b_prev) - 1.0
            return _clamp(sym_ret - bench_ret, -0.5, 0.5)
    return _clamp(sym_ret, -0.5, 0.5)


def extract_signal_features(
    hist_df: pd.DataFrame,
    *,
    combined_strength: float,
    flow_score: float = 0.0,
    benchmark_df: Optional[pd.DataFrame] = None,
    regime_label: Optional[str] = None,
) -> MetaFeatureVector:
    """종목 과거 일봉 슬라이스(미래 데이터 미포함)에서 7개 Meta-Labeling 피처를 추출한다."""
    if hist_df is None or len(hist_df) < 20:
        return MetaFeatureVector(
            combined_strength=_clamp(combined_strength, 0.0, 1.0),
            flow_score=_clamp(flow_score, -1.0, 1.0),
            dist_sma20_atr=0.0,
            rsi_norm=0.0,
            atr_pct_rank_60d=0.5,
            rel_strength_20d=0.0,
            regime_score=0.0,
        )

    closes = hist_df["close"].astype(float)
    close_now = float(closes.iloc[-1])
    sma20 = float(closes.iloc[-20:].mean())

    atr_series = _compute_atr_series(hist_df, length=14).dropna()
    cur_atr_pct = float(atr_series.iloc[-1]) if not atr_series.empty else 0.02
    cur_atr_pct = max(cur_atr_pct, 0.005)

    # 20일선 이격도를 ATR%로 정규화 (과열 추격 여부 포착)
    dist_sma20_atr = _clamp(((close_now - sma20) / sma20) / cur_atr_pct, -4.0, 4.0) if sma20 > 0 else 0.0

    # RSI 정규화 [-1, +1]
    rsi_val = _compute_rsi_14(closes)
    rsi_norm = _clamp((rsi_val - 50.0) / 50.0, -1.0, 1.0)

    # 최근 60일 ATR% 백분위 [0, 1] (변동성 압축 vs 과열 확장)
    if len(atr_series) >= 10:
        tail_atr = atr_series.iloc[-60:]
        atr_rank = float((tail_atr <= cur_atr_pct).mean())
    else:
        atr_rank = 0.5

    rel_20d = compute_relative_strength_20d(hist_df, benchmark_df)

    # 시장 레짐 연속 점수 [-1, +1]
    if regime_label == "RISK_ON":
        reg_score = 1.0
    elif regime_label == "RISK_OFF":
        reg_score = -1.0
    elif benchmark_df is not None and len(benchmark_df) >= 20:
        b_closes = benchmark_df["close"].astype(float)
        b_sma20 = float(b_closes.iloc[-20:].mean())
        reg_score = _clamp(((float(b_closes.iloc[-1]) / b_sma20) - 1.0) / 0.03, -1.0, 1.0) if b_sma20 > 0 else 0.0
    else:
        reg_score = 0.0

    return MetaFeatureVector(
        combined_strength=_clamp(combined_strength, 0.0, 1.0),
        flow_score=_clamp(flow_score, -1.0, 1.0),
        dist_sma20_atr=dist_sma20_atr,
        rsi_norm=rsi_norm,
        atr_pct_rank_60d=_clamp(atr_rank, 0.0, 1.0),
        rel_strength_20d=rel_20d,
        regime_score=reg_score,
    )


def label_triple_barrier(
    future_df: pd.DataFrame,
    *,
    entry_price: float,
    stop_loss_pct: float,
    arm_pct: float,
    horizon_days: int = 15,
    min_vert_return: float = 0.005,
) -> int:
    """Triple-Barrier 정답 레이블 생성 (Jarvis exit_guard와 1:1 정합).

    - 상단 장벽(`+arm_pct`)이 하단 장벽(`-stop_loss_pct`)보다 먼저 터치되면 `1`.
    - 같은 봉에서 양쪽 장벽이 동시에 터치되면 보수적으로 손절 우선(`0`) 판정.
    - `horizon_days` 내 미터치 시 만기 종가 수익률이 왕복 거래비용(`min_vert_return`) 초과면 `1`, 아니면 `0`.
    """
    if entry_price <= 0 or future_df is None or future_df.empty:
        return 0

    upper = entry_price * (1.0 + max(0.01, arm_pct))
    lower = entry_price * (1.0 - max(0.01, stop_loss_pct))
    window = future_df.iloc[:horizon_days]

    for _, row in window.iterrows():
        lo = float(row["low"])
        hi = float(row["high"])
        hit_lower = lo <= lower
        hit_upper = hi >= upper
        if hit_lower:
            return 0  # 동시 터치 포함 손절 우선 (낙관 편향 방지)
        if hit_upper:
            return 1

    final_close = float(window["close"].iloc[-1])
    return 1 if ((final_close / entry_price) - 1.0) > min_vert_return else 0


def _precompute_causal_symbol_records(
    df_raw: pd.DataFrame,
    *,
    bench_df: Optional[pd.DataFrame],
    horizon_days: int,
    stop_loss_pct: float,
    flow_weight: float,
    min_strength: float,
) -> List[Tuple[pd.Timestamp, pd.Timestamp, np.ndarray, int]]:
    """종목별 인과적(Causal) 피처 및 Triple-Barrier 레코드 사전 계산.

    반환 각 튜플은 `(signal_date, label_ready_date, feature_array, label)`이며,
    호출자는 `label_ready_date <= cutoff_date` 조건으로 필터링해 미래 누수(Look-Ahead Bias)를
    0으로 보장하면서 Walk-Forward 재학습 속도를 수십 배 가속할 수 있다.
    """
    if df_raw is None or df_raw.empty:
        return []
    df = df_raw.sort_values("date").reset_index(drop=True)
    n = len(df)
    if n < indicators.MIN_BARS_REQUIRED + horizon_days + 5:
        return []

    closes = df["close"].astype(float)
    highs = df["high"].astype(float)
    lows = df["low"].astype(float)
    vols = df["volume"].astype(float)

    sma20_s = closes.rolling(20).mean()
    sma60_s = closes.rolling(60).mean()
    atr_pct_s = _compute_atr_series(df, length=14)

    # 벤치마크 날짜 인덱스 매핑 (당일 이하 최신 행 빠른 조회)
    bench_sorted = None
    bench_dates = None
    if bench_df is not None and not bench_df.empty:
        bench_sorted = bench_df.sort_values("date").reset_index(drop=True)
        bench_dates = bench_sorted["date"].to_numpy()

    # pandas-ta 일괄 인과 계산 (각 봉 i의 값은 오직 <= i 데이터에만 의존)
    work = df.copy()
    work.ta.rsi(length=14, append=True)
    work.ta.macd(fast=12, slow=26, signal=9, append=True)
    work.ta.bbands(length=20, std=2, append=True)
    rsi_col = next((c for c in work.columns if c.startswith("RSI_")), None)
    macdh_col = next((c for c in work.columns if c.startswith("MACDh_")), None)
    bbp_col = next((c for c in work.columns if c.startswith("BBP_")), None)

    out: List[Tuple[pd.Timestamp, pd.Timestamp, np.ndarray, int]] = []
    for idx in range(indicators.MIN_BARS_REQUIRED, n - horizon_days):
        close_p = float(closes.iloc[idx])
        sma20 = float(sma20_s.iloc[idx]) if pd.notna(sma20_s.iloc[idx]) else close_p
        if close_p <= 0 or close_p < sma20:
            continue

        sma60 = float(sma60_s.iloc[idx]) if (idx >= 59 and pd.notna(sma60_s.iloc[idx])) else None
        is_uptrend = bool(sma60 is not None and sma20 >= sma60 and close_p >= sma20)
        is_downtrend = bool(sma60 is not None and sma20 < sma60 and close_p < sma20)

        # indicators.compute_technical_signal과 동일한 인과적 투표 로직
        votes: List[float] = []
        if rsi_col and pd.notna(work[rsi_col].iloc[idx]):
            rsi = float(work[rsi_col].iloc[idx])
            if is_uptrend:
                v_rsi = -0.5 if rsi >= 80.0 else (0.6 if rsi >= 50.0 else (0.9 if rsi >= 40.0 else 0.2))
            elif is_downtrend:
                v_rsi = -0.2 if rsi < 30.0 else (-1.0 if rsi > 40.0 else -0.6)
            else:
                v_rsi = (50.0 - rsi) / 20.0
            votes.append(_clamp(v_rsi, -1.0, 1.0))
        if macdh_col and pd.notna(work[macdh_col].iloc[idx]):
            mh = float(work[macdh_col].iloc[idx])
            v_macd = _clamp((mh / close_p) / 0.005, -1.0, 1.0)
            if is_uptrend and v_macd < 0:
                v_macd *= 0.3
            votes.append(v_macd)
        if bbp_col and pd.notna(work[bbp_col].iloc[idx]):
            bbp = float(work[bbp_col].iloc[idx])
            if is_uptrend:
                v_bb = 0.8 if bbp >= 0.8 else (0.7 if bbp <= 0.3 else 0.4)
            elif is_downtrend:
                v_bb = -0.8 if bbp >= 0.5 else -0.3
            else:
                v_bb = _clamp(1.0 - 2.0 * bbp, -1.0, 1.0)
            votes.append(v_bb)

        if not votes:
            continue
        t_score = sum(votes) / len(votes)
        t_dir = "BUY" if t_score > 0.15 else ("SELL" if t_score < -0.15 else "HOLD")
        tech_sig = {"direction": t_dir, "strength": min(1.0, abs(t_score)), "is_uptrend": is_uptrend}

        sig_date = df["date"].iloc[idx]
        bench_hist = None
        if bench_sorted is not None and bench_dates is not None:
            b_pos = int(np.searchsorted(bench_dates, sig_date.to_datetime64(), side="right"))
            if b_pos >= 2:
                bench_hist = bench_sorted.iloc[max(0, b_pos - 65) : b_pos]

        # 최근 25봉 슬라이스만으로 Layer A OHLCV 수급 산출 (O(1) 고정 크기)
        flow_slice = df.iloc[max(0, idx - 24) : idx + 1]
        flow_sig = flow_signals.compute_ohlcv_flow_signal(flow_slice, benchmark_df=bench_hist)
        combined = signal_engine.combine_signals(
            tech_sig, None, None, None, flow=flow_sig, flow_weight=flow_weight
        )
        if combined.get("direction") != "BUY" or float(combined.get("strength", 0.0)) < min_strength:
            continue

        cur_atr = float(atr_pct_s.iloc[idx]) if pd.notna(atr_pct_s.iloc[idx]) else None
        _, arm_pct = exit_guard.trailing_params(cur_atr, is_uptrend=is_uptrend)

        future_slice = df.iloc[idx + 1 : idx + 1 + horizon_days]
        label = label_triple_barrier(
            future_slice,
            entry_price=close_p,
            stop_loss_pct=stop_loss_pct,
            arm_pct=arm_pct,
            horizon_days=horizon_days,
        )

        regime_lbl = None
        if bench_hist is not None and len(bench_hist) >= 2:
            regime_lbl = market_regime.evaluate_market_regime(bench_hist, benchmark_symbol="BENCH").regime

        feat_slice = df.iloc[max(0, idx - 64) : idx + 1]
        feat = extract_signal_features(
            feat_slice,
            combined_strength=float(combined.get("strength", 0.0)),
            flow_score=float(flow_sig.get("score", 0.0)) if flow_sig else 0.0,
            benchmark_df=bench_hist,
            regime_label=regime_lbl,
        )
        label_ready_date = df["date"].iloc[idx + horizon_days]
        out.append((sig_date, label_ready_date, feat.to_array(), label))

    return out


def precompute_universe_records(
    data_by_symbol: Dict[str, pd.DataFrame],
    *,
    benchmark_df: Optional[pd.DataFrame] = None,
    horizon_days: int = 15,
    stop_loss_pct: float = 0.06,
    flow_weight: float = 0.15,
    min_strength: float = 0.40,
) -> List[Tuple[pd.Timestamp, pd.Timestamp, np.ndarray, int]]:
    """전체 유니버스의 인과적 Triple-Barrier 레코드를 1회 사전 계산해 signal_date 순 정렬한다."""
    all_recs: List[Tuple[pd.Timestamp, pd.Timestamp, np.ndarray, int]] = []
    for df_raw in data_by_symbol.values():
        all_recs.extend(
            _precompute_causal_symbol_records(
                df_raw,
                bench_df=benchmark_df,
                horizon_days=horizon_days,
                stop_loss_pct=stop_loss_pct,
                flow_weight=flow_weight,
                min_strength=min_strength,
            )
        )
    all_recs.sort(key=lambda r: r[0])
    return all_recs


def filter_purged_records(
    precomputed: Sequence[Tuple[pd.Timestamp, pd.Timestamp, np.ndarray, int]],
    *,
    cutoff_date: str,
    max_samples: int = 1200,
    include_ready: bool = False,
) -> Tuple[np.ndarray, np.ndarray, List[str]]:
    """사전 계산 레코드에서 `label_ready_date <= cutoff_date`인 확정 표본만 추출한다 (누수 0)."""
    cutoff_ts = pd.Timestamp(cutoff_date)
    selected = [r for r in precomputed if r[1] <= cutoff_ts]
    if len(selected) > max_samples:
        selected = selected[-max_samples:]
    if not selected:
        return np.empty((0, len(FEATURE_NAMES)), dtype=np.float64), np.empty((0,), dtype=np.float64), []
    X = np.vstack([r[2] for r in selected])
    y = np.array([r[3] for r in selected], dtype=np.float64)
    dates = [r[0].strftime("%Y-%m-%d") for r in selected]
    if include_ready:
        dates = [(r[0], r[1]) for r in selected]
    return X, y, dates


def build_triple_barrier_dataset(
    data_by_symbol: Dict[str, pd.DataFrame],
    *,
    cutoff_date: str,
    benchmark_df: Optional[pd.DataFrame] = None,
    horizon_days: int = 15,
    stop_loss_pct: float = 0.06,
    flow_weight: float = 0.15,
    min_strength: float = 0.40,
    max_lookback_bars: int = 360,
    include_ready: bool = False,
) -> Tuple[np.ndarray, np.ndarray, List[str]]:
    """cutoff_date 이전 데이터만으로(Purged: 최소 H거래일 전) 1차 BUY 시그널 학습셋을 구축한다."""
    cutoff_ts = pd.Timestamp(cutoff_date)
    sliced: Dict[str, pd.DataFrame] = {}
    for sym, df_raw in data_by_symbol.items():
        if df_raw is None or df_raw.empty:
            continue
        df_c = df_raw[df_raw["date"] <= cutoff_ts].sort_values("date").reset_index(drop=True)
        if len(df_c) > max_lookback_bars + horizon_days + 65:
            df_c = df_c.iloc[-(max_lookback_bars + horizon_days + 65) :].reset_index(drop=True)
        sliced[sym] = df_c
    bench_cut = (
        benchmark_df[benchmark_df["date"] <= cutoff_ts].reset_index(drop=True)
        if (benchmark_df is not None and not benchmark_df.empty)
        else None
    )
    recs = precompute_universe_records(
        sliced,
        benchmark_df=bench_cut,
        horizon_days=horizon_days,
        stop_loss_pct=stop_loss_pct,
        flow_weight=flow_weight,
        min_strength=min_strength,
    )
    return filter_purged_records(recs, cutoff_date=cutoff_date, include_ready=include_ready)


def _sigmoid(z: np.ndarray) -> np.ndarray:
    z_clip = np.clip(z, -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-z_clip))


def _fit_ridge_logistic_irls(
    X_std: np.ndarray,
    y: np.ndarray,
    *,
    l2_reg: float = 1.5,
    max_iter: int = 40,
    tol: float = 1e-6,
) -> Tuple[np.ndarray, float]:
    """Pure NumPy Newton-IRLS L2 정규화 로지스틱 회귀 (절편은 비정규화)."""
    n, d = X_std.shape
    X_aug = np.hstack([X_std, np.ones((n, 1), dtype=np.float64)])
    theta = np.zeros(d + 1, dtype=np.float64)

    reg_diag = np.full(d + 1, l2_reg, dtype=np.float64)
    reg_diag[-1] = 1e-6  # 절편 수치 안정화용 미세 감쇠

    for _ in range(max_iter):
        p = _sigmoid(X_aug @ theta)
        w = np.clip(p * (1.0 - p), 1e-6, 0.25)
        grad = (X_aug.T @ (p - y)) + reg_diag * theta
        hess = (X_aug.T * w) @ X_aug + np.diag(reg_diag)
        try:
            step = np.linalg.solve(hess, grad)
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(hess, grad, rcond=None)[0]
        theta_next = theta - step
        if float(np.max(np.abs(step))) < tol:
            theta = theta_next
            break
        theta = theta_next

    return theta[:-1], float(theta[-1])


def _compute_roc_auc(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    """Mann-Whitney U 순위 통계량 기반 정확한 ROC-AUC (동점 평균 순위 처리)."""
    pos_mask = y_true >= 0.5
    n_pos = int(np.sum(pos_mask))
    n_neg = len(y_true) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5

    ranks = pd.Series(y_prob).rank(method="average").to_numpy(dtype=np.float64)
    sum_pos_ranks = float(np.sum(ranks[pos_mask]))
    auc = (sum_pos_ranks - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)
    return float(max(0.0, min(1.0, auc)))


def _standardize_fit(X: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    mean = np.mean(X, axis=0)
    std = np.std(X, axis=0)
    std = np.where(std < 1e-6, 1.0, std)
    return (X - mean) / std, mean, std


def fit_meta_model(
    X: np.ndarray,
    y: np.ndarray,
    *,
    l2_reg: float = 1.5,
    min_samples: int = 40,
    min_class_count: int = 10,
    min_val_auc: float = 0.52,
    max_val_brier: float = 0.25,
    embargo_samples: int = 5,
    intervals=None,
    cutoff_date: str = "",
) -> MetaModelArtifact:
    """Purged 시계열 내부 OOS 검증을 통과한 경우에만 유효(is_valid=True) 아티팩트를 반환한다."""
    n = int(len(y))
    n_pos = int(np.sum(y >= 0.5)) if n > 0 else 0
    n_neg = n - n_pos
    zeros = tuple(0.0 for _ in FEATURE_NAMES)
    ones = tuple(1.0 for _ in FEATURE_NAMES)

    if n < min_samples:
        return MetaModelArtifact(
            weights=zeros, bias=0.0, feat_mean=zeros, feat_std=ones,
            is_valid=False, sample_count=n, pos_count=n_pos,
            val_auc=0.5, val_brier=0.25, trained_cutoff_date=cutoff_date,
            invalid_reason=f"표본 부족 ({n} < {min_samples})",
        )

    if n_pos < min_class_count or n_neg < min_class_count:
        return MetaModelArtifact(
            weights=zeros, bias=0.0, feat_mean=zeros, feat_std=ones,
            is_valid=False, sample_count=n, pos_count=n_pos,
            val_auc=0.5, val_brier=0.25, trained_cutoff_date=cutoff_date,
            invalid_reason=f"클래스 불균형 (pos={n_pos}, neg={n_neg} < {min_class_count})",
        )

    # 시계열 75% 학습 / Embargo / 25% OOS 검증 (미래 누수 차단)
    split_idx = int(n * 0.75)
    val_start = min(n - 1, split_idx + embargo_samples)
    if intervals is not None:
        if len(intervals) != n:
            raise ValueError("라벨 구간과 표본 수 불일치")
        first_validation = intervals[val_start][0]
        train = [j for j in range(split_idx) if intervals[j][1] < first_validation]
        X_tr, y_tr = X[train], y[train]
    else:
        X_tr, y_tr = X[:split_idx], y[:split_idx]
    X_val, y_val = X[val_start:], y[val_start:]

    if len(y_tr) < 8 or len(np.unique(y_tr)) < 2 or len(y_val) < 8 or int(np.sum(y_val >= 0.5)) == 0 or int(np.sum(y_val < 0.5)) == 0:
        return MetaModelArtifact(
            weights=zeros, bias=0.0, feat_mean=zeros, feat_std=ones,
            is_valid=False, sample_count=n, pos_count=n_pos,
            val_auc=0.5, val_brier=0.25, trained_cutoff_date=cutoff_date,
            invalid_reason="검증 구간 표본/클래스 부족",
        )

    X_tr_std, tr_mean, tr_std = _standardize_fit(X_tr)
    w_val, b_val = _fit_ridge_logistic_irls(X_tr_std, y_tr, l2_reg=l2_reg)
    X_val_std = (X_val - tr_mean) / tr_std
    val_probs = _sigmoid(X_val_std @ w_val + b_val)

    val_auc = _compute_roc_auc(y_val, val_probs)
    val_brier = float(np.mean((val_probs - y_val) ** 2))

    if val_auc < min_val_auc or val_brier > max_val_brier:
        return MetaModelArtifact(
            weights=zeros, bias=0.0, feat_mean=zeros, feat_std=ones,
            is_valid=False, sample_count=n, pos_count=n_pos,
            val_auc=val_auc, val_brier=val_brier, trained_cutoff_date=cutoff_date,
            invalid_reason=f"OOS 품질 미달 (AUC={val_auc:.3f}, Brier={val_brier:.3f})",
        )

    # 품질 게이트 통과 시 전체 Purged 학습셋으로 최종 가중치 재적합
    X_all_std, all_mean, all_std = _standardize_fit(X)
    w_final, b_final = _fit_ridge_logistic_irls(X_all_std, y, l2_reg=l2_reg)
    return MetaModelArtifact(
        weights=tuple(float(v) for v in w_final),
        bias=float(b_final),
        feat_mean=tuple(float(v) for v in all_mean),
        feat_std=tuple(float(v) for v in all_std),
        is_valid=True,
        sample_count=n,
        pos_count=n_pos,
        val_auc=val_auc,
        val_brier=val_brier,
        trained_cutoff_date=cutoff_date,
        invalid_reason="",
    )


def predict_probability(
    model: Optional[MetaModelArtifact],
    feat: MetaFeatureVector,
) -> Optional[float]:
    """유효한 MetaModelArtifact로부터 성공 확률 p ∈ (0, 1)을 예측한다."""
    if model is None or not model.is_valid:
        return None
    x = feat.to_array()
    mean = np.array(model.feat_mean, dtype=np.float64)
    std = np.array(model.feat_std, dtype=np.float64)
    w = np.array(model.weights, dtype=np.float64)
    if len(x) != len(w) or len(mean) != len(w) or len(std) != len(w):
        return None
    z = float(np.dot((x - mean) / np.where(std < 1e-6, 1.0, std), w) + model.bias)
    return float(_sigmoid(np.array([z]))[0])


def evaluate_meta_decision(
    model: Optional[MetaModelArtifact],
    feat: MetaFeatureVector,
    *,
    min_prob: float = 0.42,
    target_prob: float = 0.70,
    min_mult: float = 0.35,
    max_mult: float = 1.35,
    is_accumulation: bool = False,
) -> MetaDecision:
    """Meta-Labeling 성공 확률을 진입 허용 여부 + 연속 사이징 배수로 변환한다."""
    prob = predict_probability(model, feat)
    if prob is None:
        reason = model.invalid_reason if model is not None else "모델 미학습"
        return MetaDecision(
            allow_buy=True,
            size_mult=1.0,
            prob=None,
            model_valid=False,
            reason=f"meta_bypass({reason})",
        )

    # 적립식(ISA/DCA) 계좌는 기계적 Veto로 매수를 막지 않고 배수만 완만하게 조정
    if prob < min_prob and not is_accumulation:
        return MetaDecision(
            allow_buy=False,
            size_mult=0.0,
            prob=prob,
            model_valid=True,
            reason=f"meta_veto(p={prob:.3f} < {min_prob:.2f})",
        )

    span = max(0.05, target_prob - min_prob)
    raw_mult = min_mult + ((prob - min_prob) / span) * (1.0 - min_mult)
    # target_prob 초과는 max_mult까지 완만히 부스트 (Half-Kelly 감쇠형)
    if prob > target_prob:
        extra = ((prob - target_prob) / max(0.05, 1.0 - target_prob)) * (max_mult - 1.0)
        raw_mult = 1.0 + extra
    mult = _clamp(raw_mult, min_mult, max_mult)

    return MetaDecision(
        allow_buy=True,
        size_mult=mult,
        prob=prob,
        model_valid=True,
        reason=f"meta_sized(p={prob:.3f}, mult={mult:.2f}x)",
    )


def rank_buy_candidates(
    candidates: Sequence[BuyCandidate[T]],
) -> List[Tuple[BuyCandidate[T], float]]:
    """사이클 내 매수 후보들을 횡단면(Cross-Sectional) 기대 엣지 점수로 내림차순 정렬한다.

    RankScore = 0.35 * meta_prob(폴백 0.5) + 0.30 * rel_strength_norm + 0.20 * strength + 0.15 * flow_norm
    """
    if not candidates:
        return []

    rel_vals = np.array([c.rel_strength_20d for c in candidates], dtype=np.float64)
    if len(candidates) >= 2:
        rel_std = float(np.std(rel_vals))
        rel_mean = float(np.mean(rel_vals))
        if rel_std > 1e-6:
            z_scores = np.clip((rel_vals - rel_mean) / rel_std, -2.0, 2.0)
            rel_norms = (z_scores + 2.0) / 4.0  # [0, 1]
        else:
            rel_norms = np.full(len(candidates), 0.5, dtype=np.float64)
    else:
        rel_norms = np.array([_clamp(0.5 + rel_vals[0] * 2.5, 0.0, 1.0)], dtype=np.float64)

    scored: List[Tuple[BuyCandidate[T], float]] = []
    for cand, rel_norm in zip(candidates, rel_norms):
        p_comp = cand.meta_prob if cand.meta_prob is not None else 0.5
        s_comp = _clamp(cand.combined_strength, 0.0, 1.0)
        f_comp = _clamp((cand.flow_score + 1.0) / 2.0, 0.0, 1.0)
        rank_score = (0.35 * p_comp) + (0.30 * float(rel_norm)) + (0.20 * s_comp) + (0.15 * f_comp)
        scored.append((cand, round(float(rank_score), 6)))

    scored.sort(key=lambda item: item[1], reverse=True)
    return scored
