# core/war_room/regime_engine.py
"""4계절 거시 국면 정량 판정 엔진 (100% Python 수식 · LLM 비용 $0).

성장(Growth) x 물가(Inflation) x 유동성(Liquidity) x 신용 스트레스(Credit Stress)를
선행(Leading) / 동행(Coincident) / 후행(Lagging) 시간축으로 분리해 산출하고,
현재 시황과 향후 1~2분기 예상 국면 전환 확률을 계산한다.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from core.war_room.collectors.resilient import resolve_preferred_metric
from core.war_room.models import REGIME_LABELS_KO, RegimeAssessment, RegimeQuadrant


def _clamp(v: float, lo: float, hi: float) -> float:
    if not math.isfinite(v):
        return 0.0
    return max(lo, min(hi, v))


def _avg(values: List[float], default: float = 0.0) -> float:
    finite = [v for v in values if math.isfinite(v)]
    return sum(finite) / len(finite) if finite else default


def _to_map(metrics: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(m["series_id"]): m for m in metrics if m.get("series_id")}


def _safe_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    try:
        v = float(raw)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _val(m_map: Dict[str, Dict[str, Any]], key: str) -> Optional[float]:
    item = m_map.get(key)
    return _safe_float(item.get("value")) if item else None


def _z(m_map: Dict[str, Dict[str, Any]], key: str) -> Optional[float]:
    item = m_map.get(key)
    return _safe_float(item.get("z_score")) if item else None


def _chg(m_map: Dict[str, Dict[str, Any]], key: str) -> Optional[float]:
    item = m_map.get(key)
    return _safe_float(item.get("change_pct")) if item else None


def _quadrant(growth: float, inflation: float) -> RegimeQuadrant:
    if growth >= 0 and inflation <= 10:
        return "GOLDILOCKS"
    if growth >= 0 and inflation > 10:
        return "REFLATION"
    if growth < 0 and inflation > 10:
        return "STAGFLATION"
    return "DEFLATION"


def evaluate_macro_regime(metrics: List[Dict[str, Any]]) -> RegimeAssessment:
    """수집된 지표로부터 4계절 거시 국면 및 선행 전환 벡터를 산출한다.

    소프트웨어 공학 출처 우선순위 원칙 (Authoritative-First):
    - 관세청 10일 잠정치 / FRED 공식 / 한국은행 ECOS 전문 통계를 1순위로 사용한다.
    - yfinance 시장 프록시는 공식 전문 API가 장애·미설정으로 누락됐을 때만 최후 폴백으로 투입한다.
    - 각 축에서 어떤 출처가 채택되었는지 `metrics_snapshot["data_lineage"]`에 투명하게 기록한다.
    """
    m = _to_map(metrics)
    drivers: List[str] = []
    lineage: Dict[str, str] = {}

    # 1. 성장 축 (Growth Score: -100 ~ +100) — 전문 통계 우선, 부재 시 yfinance 폴백
    growth_parts: List[float] = []

    # 1-a. 한국 수출 선행 (관세청 10일 잠정치 -> 한은 ECOS 월간 수출 -> 최후 yfinance SOX/구리)
    kr_exp_item, kr_exp_src = resolve_preferred_metric(
        m,
        (
            ("CUSTOMS_KR_EXPORT_10D_YOY", "관세청 10일 잠정치 (공식 1순위)"),
            ("ECOS_KR_EXPORT_YOY", "한국은행 ECOS 월간 수출 (공식 2순위)"),
            ("YF_SOX", "yfinance 반도체 프록시 (Fallback)"),
        ),
    )
    lineage["한국 수출 선행"] = kr_exp_src
    if kr_exp_item is not None:
        sid = kr_exp_item["series_id"]
        if sid in ("CUSTOMS_KR_EXPORT_10D_YOY", "ECOS_KR_EXPORT_YOY"):
            exp_val = float(kr_exp_item["value"])
            growth_parts.append(_clamp(exp_val * 3.5, -80, 80))
            tag = "관세청 10일 수출" if sid == "CUSTOMS_KR_EXPORT_10D_YOY" else "ECOS 월간 수출"
            drivers.append(f"{tag} YoY {exp_val:+.1f}%")
        elif (z_sox := _z(m, "YF_SOX")) is not None:
            growth_parts.append(_clamp(z_sox * 30.0, -85, 85))

    # 1-b. 한국 경기선행지수 (한은 ECOS 우선 -> 부재 시 yfinance 구리)
    kr_cli_item, kr_cli_src = resolve_preferred_metric(
        m,
        (
            ("ECOS_KR_CLI", "한국은행 ECOS 경기선행지수 (공식 1순위)"),
            ("YF_COPPER", "yfinance 구리 프록시 (Fallback)"),
        ),
    )
    lineage["한국 경기선행"] = kr_cli_src
    if kr_cli_item is not None:
        if kr_cli_item["series_id"] == "ECOS_KR_CLI":
            kr_cli = float(kr_cli_item["value"])
            growth_parts.append(_clamp((kr_cli - 100.0) * 40.0, -80, 80))
            drivers.append(f"한국 경기선행지수 순환변동치 {kr_cli:.1f}")
        elif (z_cu := _z(m, "YF_COPPER")) is not None:
            growth_parts.append(_clamp(z_cu * 28.0, -80, 80))

    # 1-c. 미국 성장·고용 (FRED 공식 GDP/NFP/소매/실업수당 우선 -> 부재 시 yfinance XLY/XLP & 구리 폴백)
    us_official_growth_found = False
    if (gdp := _val(m, "FRED_US_GDP_YOY")) is not None:
        growth_parts.append(_clamp((gdp - 1.5) * 35.0, -80, 80))
        drivers.append(f"미국 실질 GDP YoY {gdp:.2f}%")
        us_official_growth_found = True
    if (nfp := _val(m, "FRED_US_NFP_MOM")) is not None:
        growth_parts.append(_clamp((nfp - 120.0) * 0.45, -80, 80))
        us_official_growth_found = True
    if (ret := _val(m, "FRED_US_RETAIL_YOY")) is not None:
        growth_parts.append(_clamp((ret - 2.0) * 20.0, -70, 70))
        us_official_growth_found = True
    if (icsa := _val(m, "FRED_US_ICSA")) is not None:
        growth_parts.append(_clamp((235.0 - icsa) * 1.1, -85, 60))
        us_official_growth_found = True

    if us_official_growth_found:
        lineage["미국 성장·고용"] = "미국 연준 FRED (공식 1순위)"
    else:
        lineage["미국 성장·고용"] = "yfinance XLY/XLP·구리 프록시 (Fallback)"
        if (z_cyc := _z(m, "YF_XLY_XLP_RATIO")) is not None:
            growth_parts.append(_clamp(z_cyc * 32.0, -85, 85))
        if (z_cu := _z(m, "YF_COPPER")) is not None:
            growth_parts.append(_clamp(z_cu * 28.0, -80, 80))

    # 어닝 브레드스는 기업 실적 고유 지표이므로 상시 반영
    if (beat := _val(m, "YF_US_EARNINGS_BREADTH")) is not None:
        growth_parts.append(_clamp((beat - 65.0) * 2.5, -75, 75))
        drivers.append(f"미국 대표주 어닝 Beat 비율 {beat:.1f}%")

    growth_score = _clamp(_avg(growth_parts, 0.0), -100.0, 100.0)

    # 2. 물가 축 (Inflation Score: -100 ~ +100) — FRED/ECOS 공식 물가 우선 -> 부재 시 yfinance TIP/IEF 폴백
    infl_parts: List[float] = []
    official_infl_found = False
    if (cpi := _val(m, "FRED_US_CPI_YOY")) is not None:
        infl_parts.append(_clamp((cpi - 2.4) * 42.0, -85, 95))
        drivers.append(f"미국 CPI YoY {cpi:.2f}%")
        official_infl_found = True
    if (pce := _val(m, "FRED_US_CORE_PCE_YOY")) is not None:
        infl_parts.append(_clamp((pce - 2.3) * 48.0, -85, 95))
        drivers.append(f"미국 근원 PCE YoY {pce:.2f}%")
        official_infl_found = True
    if (kr_cpi := _val(m, "ECOS_KR_CPI_YOY")) is not None:
        infl_parts.append(_clamp((kr_cpi - 2.2) * 35.0, -70, 80))
        official_infl_found = True

    if official_infl_found:
        lineage["한·미 물가"] = "FRED + 한국은행 ECOS (공식 1순위)"
    else:
        lineage["한·미 물가"] = "yfinance TIP/IEF·WTI 프록시 (Fallback)"
        if (z_tip := _z(m, "YF_TIP_IEF_RATIO")) is not None:
            infl_parts.append(_clamp(z_tip * 28.0, -75, 75))
        if (wti := _val(m, "YF_WTI")) is not None:
            infl_parts.append(_clamp((wti - 72.0) * 2.4, -65, 85))

    inflation_score = _clamp(_avg(infl_parts, 0.0), -100.0, 100.0)

    # 3. 유동성 축 (Liquidity Score: -100 ~ +100) — FRED 연준 순유동성 우선 + 실시간 금리·환율 보완
    liq_parts: List[float] = []
    if (net_chg := _chg(m, "FRED_NET_LIQUIDITY")) is not None:
        liq_parts.append(_clamp(net_chg * 14.0, -85, 85))
        drivers.append(f"연준 순유동성 1개월 변화 {net_chg:+.2f}%")
        lineage["글로벌 유동성"] = "FRED 연준 순유동성 + 시장 금리·환율 (공식 1순위)"
    else:
        lineage["글로벌 유동성"] = "yfinance 금리·DXY·환율 프록시 (Fallback)"

    if (us10y := _val(m, "YF_US10Y")) is not None:
        liq_parts.append(_clamp((4.3 - us10y) * 32.0, -75, 75))
        drivers.append(f"미국 10년물 국채금리 {us10y:.2f}%")
    if (z_dxy := _z(m, "YF_DXY")) is not None:
        liq_parts.append(_clamp(-z_dxy * 25.0, -70, 70))
    if (usdkrw := _val(m, "YF_USDKRW")) is not None:
        liq_parts.append(_clamp((1360.0 - usdkrw) * 0.45, -75, 65))
    if (jpy_chg := _chg(m, "YF_USDJPY")) is not None and jpy_chg <= -2.0:
        liq_parts.append(_clamp(jpy_chg * 22.0, -90, 0))
        drivers.append(f"엔캐리 경보: USD/JPY 5일 {jpy_chg:+.2f}% 급변")

    liquidity_score = _clamp(_avg(liq_parts, 0.0), -100.0, 100.0)

    # 4. 신용 스트레스 축 (Credit Stress: 0 ~ 100) — FRED HY OAS / 10Y-2Y 우선, 실패 시 yfinance 폴백
    stress_parts: List[float] = []
    if (vix := _val(m, "YF_VIX")) is not None:
        stress_parts.append(_clamp((vix - 13.0) * 3.8, 0, 100))
        drivers.append(f"VIX {vix:.1f}")
    if (move := _val(m, "YF_MOVE")) is not None:
        stress_parts.append(_clamp((move - 80.0) * 1.4, 0, 100))

    credit_item, credit_src = resolve_preferred_metric(
        m,
        (
            ("FRED_HY_OAS", "FRED 하이일드 스프레드 HY OAS (공식 1순위)"),
            ("YF_HYG_IEF_RATIO", "yfinance HYG/IEF 프록시 (Fallback)"),
        ),
    )
    lineage["신용 스프레드"] = credit_src
    if credit_item is not None:
        if credit_item["series_id"] == "FRED_HY_OAS":
            hy_oas = float(credit_item["value"])
            stress_parts.append(_clamp((hy_oas - 2.8) * 26.0, 0, 100))
            drivers.append(f"하이일드 스프레드(HY OAS) {hy_oas:.2f}%p")
        elif (z_hyg := _z(m, "YF_HYG_IEF_RATIO")) is not None:
            stress_parts.append(_clamp(35.0 - z_hyg * 22.0, 0, 100))

    yc_item, yc_src = resolve_preferred_metric(
        m,
        (
            ("FRED_T10Y2Y", "FRED 장단기 금리차 10Y-2Y (공식 1순위)"),
            ("YF_SPREAD_10Y3M", "yfinance 장단기 금리차 10Y-3M (Fallback)"),
        ),
    )
    lineage["장단기 금리차"] = yc_src
    if yc_item is not None:
        sp = float(yc_item["value"])
        if sp < 0:
            stress_parts.append(_clamp(45.0 + abs(sp) * 35.0, 0, 85))

    credit_stress_score = _clamp(_avg(stress_parts, 25.0), 0.0, 100.0)

    # 5. 시간축 분리 점수 (Leading / Coincident / Lagging)
    sig_to_num = {"POSITIVE": 55.0, "NEUTRAL": 5.0, "WARNING": -45.0, "DANGER": -85.0}
    horizon_buckets: Dict[str, List[float]] = {"LEADING": [], "COINCIDENT": [], "LAGGING": []}
    for item in metrics:
        h = str(item.get("horizon") or "COINCIDENT").upper()
        if h in horizon_buckets:
            horizon_buckets[h].append(sig_to_num.get(str(item.get("signal") or "NEUTRAL"), 0.0))

    leading_score = _clamp(_avg(horizon_buckets["LEADING"], growth_score * 0.5 + liquidity_score * 0.5), -100.0, 100.0)
    coincident_score = _clamp(_avg(horizon_buckets["COINCIDENT"], growth_score), -100.0, 100.0)
    lagging_score = _clamp(_avg(horizon_buckets["LAGGING"], -inflation_score * 0.5), -100.0, 100.0)

    # 6. 현재 국면 vs 선행 지표 기반 1~2분기 예상 국면 도출
    current_regime = _quadrant(growth_score, inflation_score)

    # 선행 성장 투영: 현재 성장 + 선행지표·유동성·신용 모멘텀 반영
    projected_growth = _clamp(
        growth_score * 0.45 + leading_score * 0.35 + liquidity_score * 0.20 - max(0.0, credit_stress_score - 50.0) * 0.6,
        -100.0,
        100.0,
    )
    # 선행 물가 투영: 시장 기대인플레(TIP/IEF)와 유가 방향성을 선행 가중
    lead_infl_parts = [inflation_score * 0.55]
    if (z_tip := _z(m, "YF_TIP_IEF_RATIO")) is not None:
        lead_infl_parts.append(_clamp(z_tip * 35.0, -80, 80))
    if (z_wti := _z(m, "YF_WTI")) is not None:
        lead_infl_parts.append(_clamp(z_wti * 30.0, -70, 80))
    projected_inflation = _clamp(_avg(lead_infl_parts, inflation_score), -100.0, 100.0)

    predicted_regime = _quadrant(projected_growth, projected_inflation)

    # 전환 확률 (선행과 현재의 거리 기반)
    if predicted_regime == current_regime:
        # 현재 국면 지속 확률 (신호 일관성이 높을수록 높음)
        consistency = 1.0 - min(0.45, abs(leading_score - coincident_score) / 220.0)
        transition_prob = round(_clamp(consistency, 0.50, 0.88), 3)
    else:
        divergence = (abs(projected_growth - growth_score) + abs(projected_inflation - inflation_score)) / 180.0
        transition_prob = round(_clamp(0.42 + divergence * 0.38, 0.42, 0.85), 3)

    # 7. 하드 데이터 종합 건전성 (0~100) 및 기본 DEFCON (5~1)
    hard_data_health = _clamp(
        52.0
        + growth_score * 0.22
        + liquidity_score * 0.16
        + leading_score * 0.14
        - (credit_stress_score - 30.0) * 0.42
        - max(0.0, inflation_score - 20.0) * 0.18,
        0.0,
        100.0,
    )

    if credit_stress_score >= 78.0 or hard_data_health <= 22.0:
        defcon_base = 1
    elif credit_stress_score >= 62.0 or current_regime == "STAGFLATION" or hard_data_health <= 36.0:
        defcon_base = 2
    elif credit_stress_score >= 46.0 or predicted_regime in ("STAGFLATION", "DEFLATION") or hard_data_health <= 48.0:
        defcon_base = 3
    elif hard_data_health >= 65.0 and current_regime == "GOLDILOCKS":
        defcon_base = 5
    else:
        defcon_base = 4

    summary = (
        f"현 시황은 '{REGIME_LABELS_KO[current_regime]}' 구간(하드 데이터 건전성 {hard_data_health:.0f}/100, "
        f"신용 스트레스 {credit_stress_score:.0f}/100)이며, 선행지표({leading_score:+.0f}) 기준 향후 1~2분기는 "
        f"'{REGIME_LABELS_KO[predicted_regime]}' 국면(확률 {transition_prob:.0%})이 유력합니다."
    )

    snapshot = {
        "projected_growth": round(projected_growth, 1),
        "projected_inflation": round(projected_inflation, 1),
        "spy": _val(m, "YF_SPY"),
        "kospi": _val(m, "YF_KOSPI"),
        "us10y": _val(m, "YF_US10Y"),
        "vix": _val(m, "YF_VIX"),
        "usdkrw": _val(m, "YF_USDKRW"),
        "hy_oas": _val(m, "FRED_HY_OAS"),
        "data_lineage": lineage,
    }

    return RegimeAssessment(
        current_regime=current_regime,
        predicted_regime=predicted_regime,
        transition_probability=transition_prob,
        growth_score=growth_score,
        inflation_score=inflation_score,
        liquidity_score=liquidity_score,
        credit_stress_score=credit_stress_score,
        leading_score=leading_score,
        coincident_score=coincident_score,
        lagging_score=lagging_score,
        hard_data_health=hard_data_health,
        defcon_base=defcon_base,
        summary_ko=summary,
        key_drivers=drivers[:6],
        metrics_snapshot=snapshot,
    )
