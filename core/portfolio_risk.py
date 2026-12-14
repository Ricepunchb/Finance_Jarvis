# core/portfolio_risk.py
"""공분산·변동성 타겟팅 및 순수 NumPy HRP(Hierarchical Risk Parity) 리스크 엔진.

설계 원칙 (Clean Architecture & Numerical Stability):
- Zero SciPy / Zero I/O: 외부 과학 라이브러리 없이 순수 NumPy/Pandas로 Ledoit-Wolf 축소 공분산,
  EWMA 변동성, 계층적 군집화(Average Linkage), Quasi-Diagonalization, Recursive Bisection을 구현한다.
- 신규 상장·결측·완전공선성(ρ=1.0) 내성:
  - 일괄 `dropna()` 대신 쌍별(Pairwise) 공통 거래일(`>= min_overlap`)로 상관계수를 산출한다.
  - Ledoit-Wolf 상수상관 타깃 축소 + 고유값 하한 클리핑(`λ >= 1e-6`)으로 항상 양정치(PD)를 보장한다.
- 수익률 훼손 방지 (Bounded Overlay):
  - 변동성 타겟팅 배수를 `[0.45, 1.40]`으로 클램프하고 변동성 하한(`0.12`)을 두어 저변동 편향을 막는다.
  - 기존 보유 주도주를 강제 매도하지 않고, 고상관 클러스터의 *신규 추가 매수*만 부드럽게 감쇠한다.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

TRADING_DAYS_PER_YEAR = 252


@dataclass(frozen=True)
class CovarianceEstimate:
    """Ledoit-Wolf 축소 공분산 및 상관계수 행렬 불변 결과."""
    symbols: Tuple[str, ...]
    cov_matrix: np.ndarray        # (N, N) 연율화 공분산 행렬
    corr_matrix: np.ndarray       # (N, N) 상관계수 행렬 [-1, 1]
    vols: Dict[str, float]        # 종목별 연율화 변동성
    shrinkage_intensity: float

    def corr_between(self, sym_a: str, sym_b: str) -> Optional[float]:
        try:
            i = self.symbols.index(sym_a)
            j = self.symbols.index(sym_b)
        except ValueError:
            return None
        return float(self.corr_matrix[i, j])


@dataclass(frozen=True)
class CorrelationThrottleResult:
    """신규 매수 후보에 대한 상관관계 클러스터 스로틀링 평가 결과."""
    multiplier: float
    weighted_avg_corr: float
    cluster_weight: float
    high_corr_peers: Tuple[Tuple[str, float], ...]
    reason: str

    def to_audit_dict(self) -> Dict[str, Any]:
        return {
            "multiplier": round(float(self.multiplier), 4),
            "weighted_avg_corr": round(float(self.weighted_avg_corr), 4),
            "cluster_weight": round(float(self.cluster_weight), 4),
            "high_corr_peers": [[s, round(float(c), 3)] for s, c in self.high_corr_peers],
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PortfolioRiskSummary:
    """포트폴리오 단위 공분산 리스크 진단 + HRP 기준 비중."""
    annualized_vol: float
    diversification_ratio: float
    effective_bets_weight: float
    effective_bets_risk: float
    high_corr_pairs: Tuple[Tuple[str, str, float], ...]
    hrp_weights: Dict[str, float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "annualized_vol_pct": round(self.annualized_vol * 100.0, 2),
            "diversification_ratio": round(self.diversification_ratio, 3),
            "effective_bets_weight": round(self.effective_bets_weight, 2),
            "effective_bets_risk": round(self.effective_bets_risk, 2),
            "high_corr_pairs": [[a, b, round(c, 3)] for a, b, c in self.high_corr_pairs],
            "hrp_weights": {k: round(v, 4) for k, v in self.hrp_weights.items()},
        }


def compute_ewma_volatility(
    close_series: pd.Series,
    *,
    span: int = 20,
    floor: float = 0.12,
    default_vol: float = 0.28,
    trading_days: int = TRADING_DAYS_PER_YEAR,
) -> float:
    """최근 변동성 급등에 민감하게 반응하는 연율화 EWMA 변동성을 산출한다."""
    if close_series is None or len(close_series) < 6:
        return default_vol
    rets = close_series.astype(float).pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    if len(rets) < 5:
        return default_vol
    ewm_std = float(rets.ewm(span=max(5, span), adjust=False).std().iloc[-1])
    if math.isnan(ewm_std) or math.isinf(ewm_std) or ewm_std <= 0:
        return default_vol
    ann_vol = ewm_std * math.sqrt(trading_days)
    return max(floor, ann_vol)


def compute_vol_target_multiplier(
    symbol_vol: float,
    *,
    target_vol: float = 0.28,
    min_mult: float = 0.45,
    max_mult: float = 1.40,
) -> float:
    """종목 연율화 변동성을 목표 변동성으로 정규화하는 유계 사이징 배수."""
    if symbol_vol <= 0 or math.isnan(symbol_vol) or math.isinf(symbol_vol):
        return 1.0
    raw = target_vol / symbol_vol
    return float(max(min_mult, min(max_mult, raw)))


def _ensure_psd_cov(cov: np.ndarray, eps: float = 1e-6) -> np.ndarray:
    """대칭화 및 고유값 하한 클리핑으로 양정치(PD) 공분산 행렬을 보장한다."""
    sym = 0.5 * (cov + cov.T)
    eigvals, eigvecs = np.linalg.eigh(sym)
    clipped = np.maximum(eigvals, eps)
    rebuilt = (eigvecs * clipped) @ eigvecs.T
    return 0.5 * (rebuilt + rebuilt.T)


def _cov_to_corr(cov: np.ndarray) -> np.ndarray:
    diag = np.sqrt(np.maximum(np.diag(cov), 1e-12))
    denom = np.outer(diag, diag)
    corr = np.divide(cov, denom, out=np.eye(len(diag)), where=denom > 0)
    corr = np.clip(0.5 * (corr + corr.T), -1.0, 1.0)
    np.fill_diagonal(corr, 1.0)
    return corr


def estimate_shrunk_covariance(
    returns_by_symbol: Dict[str, pd.Series],
    *,
    lookback: int = 60,
    min_overlap: int = 20,
    default_corr: float = 0.30,
    default_vol: float = 0.28,
    vol_floor: float = 0.10,
    trading_days: int = TRADING_DAYS_PER_YEAR,
) -> CovarianceEstimate:
    """쌍별 공통 거래일 + Ledoit-Wolf 상수상관 축소 기반 연율화 공분산/상관 행렬 추정."""
    symbols = tuple(returns_by_symbol.keys())
    n = len(symbols)
    if n == 0:
        return CovarianceEstimate(
            symbols=(),
            cov_matrix=np.empty((0, 0), dtype=np.float64),
            corr_matrix=np.empty((0, 0), dtype=np.float64),
            vols={},
            shrinkage_intensity=0.0,
        )

    cleaned: Dict[str, pd.Series] = {}
    vols: Dict[str, float] = {}
    effective_t_list: List[int] = []

    for sym in symbols:
        s = returns_by_symbol[sym]
        if s is None or len(s) == 0:
            cleaned[sym] = pd.Series(dtype=float)
            vols[sym] = default_vol
            continue
        ser = s.astype(float).replace([np.inf, -np.inf], np.nan).dropna().iloc[-lookback:]
        cleaned[sym] = ser
        if len(ser) >= 5:
            std = float(ser.std(ddof=1))
            ann = std * math.sqrt(trading_days) if (not math.isnan(std) and std > 0) else default_vol
            vols[sym] = max(vol_floor, ann)
            effective_t_list.append(len(ser))
        else:
            vols[sym] = default_vol

    if n == 1:
        v = vols[symbols[0]]
        return CovarianceEstimate(
            symbols=symbols,
            cov_matrix=np.array([[v * v]], dtype=np.float64),
            corr_matrix=np.array([[1.0]], dtype=np.float64),
            vols=vols,
            shrinkage_intensity=0.0,
        )

    raw_corr = np.full((n, n), default_corr, dtype=np.float64)
    np.fill_diagonal(raw_corr, 1.0)
    overlap_counts: List[int] = []

    for i in range(n):
        for j in range(i + 1, n):
            si = cleaned[symbols[i]]
            sj = cleaned[symbols[j]]
            if len(si) >= min_overlap and len(sj) >= min_overlap:
                aligned = pd.concat([si, sj], axis=1, join="inner").dropna()
                if len(aligned) >= min_overlap:
                    if float(aligned.iloc[:, 0].std()) > 1e-12 and float(aligned.iloc[:, 1].std()) > 1e-12:
                        c_val = float(aligned.iloc[:, 0].corr(aligned.iloc[:, 1]))
                        if not math.isnan(c_val) and not math.isinf(c_val):
                            c_clamped = max(-0.99, min(0.99, c_val))
                            raw_corr[i, j] = c_clamped
                            raw_corr[j, i] = c_clamped
                            overlap_counts.append(len(aligned))

    vol_vec = np.array([vols[s] for s in symbols], dtype=np.float64)
    sample_cov = raw_corr * np.outer(vol_vec, vol_vec)

    # Ledoit-Wolf 상수상관 타깃(Constant-Correlation Target) 축소 강도
    # 표본 기간 대비 종목 수가 많을수록(N/T 증가) 축소 강도를 자동으로 높여 조건수를 안정화한다.
    avg_t = float(np.mean(overlap_counts)) if overlap_counts else float(min_overlap)
    off_diag_mask = ~np.eye(n, dtype=bool)
    avg_corr = float(np.mean(raw_corr[off_diag_mask]))
    avg_corr = max(-0.5, min(0.90, avg_corr))

    target_corr = np.full((n, n), avg_corr, dtype=np.float64)
    np.fill_diagonal(target_corr, 1.0)
    target_cov = target_corr * np.outer(vol_vec, vol_vec)

    # Oracle-approximated shrinkage intensity: δ = clip((N + 2) / (N + 2 + T), 0.10, 0.75)
    delta = max(0.10, min(0.75, (n + 2.0) / (n + 2.0 + max(1.0, avg_t))))
    shrunk_cov = _ensure_psd_cov((1.0 - delta) * sample_cov + delta * target_cov)
    shrunk_corr = _cov_to_corr(shrunk_cov)
    final_vols = {sym: float(math.sqrt(max(shrunk_cov[i, i], 1e-12))) for i, sym in enumerate(symbols)}

    return CovarianceEstimate(
        symbols=symbols,
        cov_matrix=shrunk_cov,
        corr_matrix=shrunk_corr,
        vols=final_vols,
        shrinkage_intensity=delta,
    )


def compute_correlation_throttle(
    candidate_symbol: str,
    held_weights: Dict[str, float],
    cov_est: Optional[CovarianceEstimate],
    *,
    cluster_corr_th: float = 0.70,
    max_cluster_weight: float = 0.45,
    min_mult: float = 0.40,
    is_defensive: bool = False,
) -> CorrelationThrottleResult:
    """신규 매수 후보가 기존 보유 포지션과 고상관 클러스터를 과도하게 형성하는지 평가한다.

    - 방어자산(SGOV, 채권, 금 등)은 스로틀링 면제.
    - 기존 보유 종목을 강제 매도하지 않고, 신규 증액 매수의 크기 배수(`[min_mult, 1.0]`)만 감쇠한다.
    """
    if is_defensive:
        return CorrelationThrottleResult(1.0, 0.0, 0.0, (), "방어자산 상관 스로틀링 면제")

    if cov_est is None or candidate_symbol not in cov_est.symbols:
        return CorrelationThrottleResult(1.0, 0.0, 0.0, (), "공분산 표본 없음(중립 폴백)")

    peers = {s: float(w) for s, w in held_weights.items() if s != candidate_symbol and float(w) > 0}
    if not peers:
        return CorrelationThrottleResult(1.0, 0.0, 0.0, (), "기존 타 보유 포지션 없음")

    total_peer_w = sum(peers.values())
    weighted_pos_corr = 0.0
    cluster_w = float(held_weights.get(candidate_symbol, 0.0))
    high_peers: List[Tuple[str, float]] = []

    for peer_sym, peer_w in peers.items():
        rho = cov_est.corr_between(candidate_symbol, peer_sym)
        if rho is None:
            continue
        weighted_pos_corr += peer_w * max(0.0, rho)
        if rho >= cluster_corr_th:
            cluster_w += peer_w
            high_peers.append((peer_sym, rho))

    avg_corr = (weighted_pos_corr / total_peer_w) if total_peer_w > 0 else 0.0
    high_peers.sort(key=lambda x: x[1], reverse=True)

    mult = 1.0
    reasons: List[str] = []

    if cluster_w > max_cluster_weight and high_peers:
        excess = cluster_w - max_cluster_weight
        # 초과 25%p당 min_mult까지 선형 감쇠
        c_mult = max(min_mult, 1.0 - (excess / 0.25) * (1.0 - min_mult))
        mult = min(mult, c_mult)
        reasons.append(f"고상관 클러스터 비중 {cluster_w:.1%} > {max_cluster_weight:.1%}")

    if avg_corr > cluster_corr_th:
        corr_excess = avg_corr - cluster_corr_th
        r_mult = max(min_mult, 1.0 - (corr_excess / 0.25) * (1.0 - min_mult))
        mult = min(mult, r_mult)
        reasons.append(f"포트폴리오 가중 상관계수 {avg_corr:.2f} > {cluster_corr_th:.2f}")

    reason_text = ", ".join(reasons) if reasons else "상관 집중도 정상"
    return CorrelationThrottleResult(
        multiplier=float(max(min_mult, min(1.0, mult))),
        weighted_avg_corr=avg_corr,
        cluster_weight=cluster_w,
        high_corr_peers=tuple(high_peers[:5]),
        reason=reason_text,
    )


def _average_linkage_quasi_diag(corr_matrix: np.ndarray) -> List[int]:
    """SciPy 없이 순수 NumPy로 계층적 평균 연결 군집화(UPGMA) + Quasi-Diagonalization 수행."""
    n = corr_matrix.shape[0]
    if n <= 2:
        return list(range(n))

    dist = np.sqrt(np.clip(0.5 * (1.0 - corr_matrix), 0.0, 1.0))
    # 각 클러스터는 원본 리프 인덱스 리스트를 유지한다.
    clusters: Dict[int, List[int]] = {i: [i] for i in range(n)}
    active_ids: List[int] = list(range(n))
    next_id = n

    while len(active_ids) > 1:
        best_pair: Tuple[int, int] = (active_ids[0], active_ids[1])
        best_dist = float("inf")

        for a_idx in range(len(active_ids)):
            cid_a = active_ids[a_idx]
            leaves_a = clusters[cid_a]
            for b_idx in range(a_idx + 1, len(active_ids)):
                cid_b = active_ids[b_idx]
                leaves_b = clusters[cid_b]
                d_ab = float(np.mean(dist[np.ix_(leaves_a, leaves_b)]))
                if d_ab < best_dist:
                    best_dist = d_ab
                    best_pair = (cid_a, cid_b)

        cid_a, cid_b = best_pair
        clusters[next_id] = clusters[cid_a] + clusters[cid_b]
        active_ids.remove(cid_a)
        active_ids.remove(cid_b)
        active_ids.append(next_id)
        next_id += 1

    return clusters[active_ids[0]]


def _cluster_variance(cov: np.ndarray, indices: Sequence[int]) -> float:
    sub_cov = cov[np.ix_(indices, indices)]
    inv_diag = 1.0 / np.maximum(np.diag(sub_cov), 1e-12)
    ivp_w = inv_diag / np.sum(inv_diag)
    return float(ivp_w @ sub_cov @ ivp_w)


def _project_bounded_simplex(
    weights: np.ndarray,
    *,
    min_weight: float,
    max_weight: float,
    max_iter: int = 40,
) -> np.ndarray:
    """비중 벡터를 합=1.0, 각 원소 ∈ [min_weight, max_weight] 범위로 반복 투영한다."""
    n = len(weights)
    if n == 0:
        return weights
    lo = min(min_weight, 1.0 / n)
    hi = max(max_weight, 1.0 / n)
    w = np.maximum(weights.astype(np.float64), 0.0)
    s = float(np.sum(w))
    w = (w / s) if s > 0 else np.full(n, 1.0 / n, dtype=np.float64)

    for _ in range(max_iter):
        w = np.clip(w, lo, hi)
        diff = 1.0 - float(np.sum(w))
        if abs(diff) < 1e-9:
            break
        if diff > 0:
            free = w < (hi - 1e-9)
        else:
            free = w > (lo + 1e-9)
        if not np.any(free):
            break
        w[free] += diff / float(np.sum(free))

    w = np.clip(w, lo, hi)
    total = float(np.sum(w))
    return (w / total) if total > 0 else np.full(n, 1.0 / n, dtype=np.float64)


def compute_hrp_weights(
    cov_est: CovarianceEstimate,
    *,
    min_weight: float = 0.03,
    max_weight: float = 0.30,
) -> Dict[str, float]:
    """Lopez de Prado HRP(Hierarchical Risk Parity) 가중치 산출 (순수 NumPy)."""
    n = len(cov_est.symbols)
    if n == 0:
        return {}
    if n == 1:
        return {cov_est.symbols[0]: 1.0}

    sorted_idx = _average_linkage_quasi_diag(cov_est.corr_matrix)
    weights = np.ones(n, dtype=np.float64)
    clusters: List[List[int]] = [sorted_idx]

    while clusters:
        next_clusters: List[List[int]] = []
        for cluster in clusters:
            if len(cluster) <= 1:
                continue
            mid = len(cluster) // 2
            left = cluster[:mid]
            right = cluster[mid:]
            var_l = max(_cluster_variance(cov_est.cov_matrix, left), 1e-12)
            var_r = max(_cluster_variance(cov_est.cov_matrix, right), 1e-12)
            alpha = 1.0 - var_l / (var_l + var_r)
            weights[left] *= alpha
            weights[right] *= (1.0 - alpha)
            if len(left) > 1:
                next_clusters.append(left)
            if len(right) > 1:
                next_clusters.append(right)
        clusters = next_clusters

    bounded = _project_bounded_simplex(weights, min_weight=min_weight, max_weight=max_weight)
    return {sym: round(float(bounded[i]), 4) for i, sym in enumerate(cov_est.symbols)}


def compute_portfolio_risk_summary(
    weights: Dict[str, float],
    cov_est: CovarianceEstimate,
    *,
    high_corr_th: float = 0.70,
    min_weight: float = 0.03,
    max_weight: float = 0.30,
) -> PortfolioRiskSummary:
    """현재 포트폴리오 비중의 연율화 변동성, 분산비율, 유효 베팅 수, HRP 기준 비중을 종합한다."""
    hrp_w = compute_hrp_weights(cov_est, min_weight=min_weight, max_weight=max_weight)
    n = len(cov_est.symbols)
    if n == 0:
        return PortfolioRiskSummary(0.0, 1.0, 0.0, 0.0, (), hrp_w)

    raw_w = np.array([max(0.0, float(weights.get(s, 0.0))) for s in cov_est.symbols], dtype=np.float64)
    w_sum = float(np.sum(raw_w))
    if w_sum <= 0:
        w = np.full(n, 1.0 / n, dtype=np.float64)
    else:
        w = raw_w / w_sum

    port_var = float(w @ cov_est.cov_matrix @ w)
    port_vol = math.sqrt(max(port_var, 1e-12))

    indiv_vols = np.sqrt(np.maximum(np.diag(cov_est.cov_matrix), 1e-12))
    weighted_vol_sum = float(np.dot(w, indiv_vols))
    div_ratio = (weighted_vol_sum / port_vol) if port_vol > 0 else 1.0

    # 비중 기반 유효 베팅 수 (1 / HHI)
    hhi = float(np.sum(w ** 2))
    enb_weight = (1.0 / hhi) if hhi > 0 else 0.0

    # 리스크 기여도 기반 유효 베팅 수 (1 / sum(RC_i^2))
    marginal_risk = cov_est.cov_matrix @ w
    risk_contrib = (w * marginal_risk) / max(port_var, 1e-12)
    rc_pos = np.maximum(risk_contrib, 0.0)
    rc_sum = float(np.sum(rc_pos))
    rc_norm = (rc_pos / rc_sum) if rc_sum > 0 else np.full(n, 1.0 / n)
    rc_hhi = float(np.sum(rc_norm ** 2))
    enb_risk = (1.0 / rc_hhi) if rc_hhi > 0 else 0.0

    pairs: List[Tuple[str, str, float]] = []
    for i in range(n):
        for j in range(i + 1, n):
            rho = float(cov_est.corr_matrix[i, j])
            if rho >= high_corr_th:
                pairs.append((cov_est.symbols[i], cov_est.symbols[j], rho))
    pairs.sort(key=lambda x: x[2], reverse=True)

    return PortfolioRiskSummary(
        annualized_vol=port_vol,
        diversification_ratio=div_ratio,
        effective_bets_weight=enb_weight,
        effective_bets_risk=enb_risk,
        high_corr_pairs=tuple(pairs[:8]),
        hrp_weights=hrp_w,
    )


def format_risk_context_for_llm(
    summary: PortfolioRiskSummary,
    name_map: Optional[Dict[str, str]] = None,
) -> str:
    """AI 포트폴리오 에이전트 프롬프트에 주입할 공분산·HRP 정량 리스크 요약문."""
    names = name_map or {}
    lines = [
        "[공분산·HRP 포트폴리오 리스크 진단 (60일 Ledoit-Wolf 축소)]",
        f"- 현재 포트폴리오 연율화 변동성: {summary.annualized_vol * 100:.1f}% | "
        f"분산비율(DR): {summary.diversification_ratio:.2f} | "
        f"유효 독립 베팅 수(비중 {summary.effective_bets_weight:.1f}개 / 리스크기여 {summary.effective_bets_risk:.1f}개)",
    ]
    if summary.high_corr_pairs:
        pair_strs = [
            f"{a}({names.get(a, a)})-{b}({names.get(b, b)}) ρ={rho:.2f}"
            for a, b, rho in summary.high_corr_pairs[:5]
        ]
        lines.append("- 고상관 쏠림 경고(ρ≥0.70, 동반 손절 주의): " + ", ".join(pair_strs))
    else:
        lines.append("- 고상관 쏠림 쌍(ρ≥0.70) 없음 (양호한 분산 구조)")

    if summary.hrp_weights:
        top_hrp = sorted(summary.hrp_weights.items(), key=lambda x: x[1], reverse=True)[:10]
        hrp_str = ", ".join(f"{s}({names.get(s, s)}): {w * 100:.1f}%" for s, w in top_hrp)
        lines.append(f"- HRP 리스크 균형 참고 비중(리스크 패리티 앵커): {hrp_str}")
    return "\n".join(lines)
