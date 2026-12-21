# core/war_room/regime_engine.py
"""4계절 거시 국면 정량 판정 엔진 (100% Python 수식 · LLM 비용 $0).

성장(Growth) x 물가(Inflation) x 유동성(Liquidity) x 신용·자금시장 스트레스(Credit & Plumbing Stress)를
직교화된 서브버킷(Sub-Bucket)과 선행/동행/후행 시간축으로 분리해 산출하고,
2개 보조 엔진(Market Internals & Positioning/Sentiment) 및 레벨/모멘텀(2nd Derivative)을 결합해
현재 시황과 향후 1~2분기 예상 국면 전환 확률을 계산한다.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from core.war_room.collectors.resilient import resolve_preferred_metric
from core.war_room.models import REGIME_LABELS_KO, RegimeAssessment, RegimeQuadrant


def _clamp(v: float, lo: float, hi: float) -> float:
    if not math.isfinite(v):
        return 0.0
    return max(lo, min(hi, v))


def _avg(values: List[float], default: float = 0.0) -> float:
    finite = [v for v in values if math.isfinite(v)]
    return sum(finite) / len(finite) if finite else default


def _weighted_bucket_score(
    buckets: List[Tuple[str, float, List[float]]], default: float = 0.0
) -> Tuple[float, Dict[str, float]]:
    """비어 있지 않은 서브버킷들의 가중치를 재정규화해 직교 가중 평균과 버킷별 점수를 반환한다."""
    bucket_scores: Dict[str, float] = {}
    weighted_sum = 0.0
    total_w = 0.0
    for name, weight, vals in buckets:
        finite = [v for v in vals if math.isfinite(v)]
        if not finite or weight <= 0:
            continue
        score = sum(finite) / len(finite)
        bucket_scores[name] = round(score, 1)
        weighted_sum += score * weight
        total_w += weight
    if total_w <= 0:
        return default, bucket_scores
    return weighted_sum / total_w, bucket_scores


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


def _mom3(m_map: Dict[str, Dict[str, Any]], key: str) -> Optional[float]:
    item = m_map.get(key)
    if not item:
        return None
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    v = _safe_float(extra.get("momentum_3obs"))
    if v is not None:
        return v
    return _safe_float(item.get("change_pct"))


def _quadrant(growth: float, inflation: float) -> RegimeQuadrant:
    if growth >= 0 and inflation <= 10:
        return "GOLDILOCKS"
    if growth >= 0 and inflation > 10:
        return "REFLATION"
    if growth < 0 and inflation > 10:
        return "STAGFLATION"
    return "DEFLATION"


def evaluate_macro_regime(metrics: List[Dict[str, Any]]) -> RegimeAssessment:
    """수집된 지표로부터 4계절 거시 국면, 2개 보조 엔진(체력·포지셔닝), 선행 전환 벡터를 산출한다.

    소프트웨어 공학 출처 우선순위 원칙 (Authoritative-First):
    - 관세청 10일 잠정치 / FRED 공식 / 한국은행 ECOS 전문 통계를 1순위로 사용한다.
    - yfinance 시장 프록시는 공식 전문 API가 장애·미설정으로 누락됐을 때만 최후 폴백으로 투입한다.
    - 각 축 내부를 서브버킷(Sub-Bucket)으로 직교화해 다중공선성과 지표 수 편향을 방지한다.
    """
    m = _to_map(metrics)
    drivers: List[str] = []
    lineage: Dict[str, str] = {}

    # =========================================================================
    # 1. 성장 축 (Growth Score: -100 ~ +100) — 5개 직교 서브버킷
    # =========================================================================
    us_activity: List[float] = []
    us_official_growth_found = False
    if (gdpnow := _val(m, "FRED_US_GDPNOW")) is not None:
        us_activity.append(_clamp((gdpnow - 1.7) * 32.0, -80, 80))
        us_official_growth_found = True
    if (wei := _val(m, "FRED_US_WEI")) is not None:
        us_activity.append(_clamp((wei - 1.7) * 32.0, -80, 80))
        us_official_growth_found = True
    if (gdp := _val(m, "FRED_US_GDP_YOY")) is not None:
        us_activity.append(_clamp((gdp - 1.5) * 35.0, -80, 80))
        drivers.append(f"미국 실질 GDP YoY {gdp:.2f}%")
        us_official_growth_found = True
    if (ret := _val(m, "FRED_US_RETAIL_YOY")) is not None:
        us_activity.append(_clamp((ret - 2.0) * 20.0, -70, 70))
        us_official_growth_found = True
    if (ind := _val(m, "FRED_US_INDPRO_YOY")) is not None:
        us_activity.append(_clamp((ind - 0.5) * 22.0, -75, 75))
        us_official_growth_found = True
    if (capex := _val(m, "FRED_US_NEWORDER_YOY")) is not None:
        us_activity.append(_clamp((capex - 1.5) * 16.0, -75, 75))
        us_official_growth_found = True

    us_labor: List[float] = []
    if (nfp := _val(m, "FRED_US_NFP_MOM")) is not None:
        us_labor.append(_clamp((nfp - 120.0) * 0.45, -80, 80))
        us_official_growth_found = True
    if (icsa := _val(m, "FRED_US_ICSA")) is not None:
        us_labor.append(_clamp((235.0 - icsa) * 1.1, -85, 60))
        us_official_growth_found = True
    if (ccsa := _val(m, "FRED_US_CCSA")) is not None:
        us_labor.append(_clamp((1800.0 - ccsa) * 0.22, -80, 65))
        us_official_growth_found = True
    if (sahm := _val(m, "FRED_US_SAHM")) is not None:
        us_labor.append(_clamp((0.20 - sahm) * 140.0, -90, 50))
        if sahm >= 0.40:
            drivers.append(f"샴의 법칙 {sahm:+.2f}%p 경보")
        us_official_growth_found = True
    if (z_quits := _z(m, "FRED_US_JOLTS_QUITS")) is not None:
        us_labor.append(_clamp(z_quits * 22.0, -60, 60))
        us_official_growth_found = True

    if us_official_growth_found:
        lineage["미국 성장·고용"] = "미국 연준 FRED (공식 1순위)"
    else:
        lineage["미국 성장·고용"] = "yfinance XLY/XLP·구리 프록시 (Fallback)"
        if (z_cyc := _z(m, "YF_XLY_XLP_RATIO")) is not None:
            us_activity.append(_clamp(z_cyc * 32.0, -85, 85))
        if (z_cug := _z(m, "YF_COPPER_GOLD_RATIO")) is not None:
            us_activity.append(_clamp(z_cug * 28.0, -80, 80))
        elif (z_cu := _z(m, "YF_COPPER")) is not None:
            us_activity.append(_clamp(z_cu * 28.0, -80, 80))

    us_surveys: List[float] = []
    if (philly := _val(m, "FRED_US_PHILLY_FED")) is not None:
        us_surveys.append(_clamp(philly * 2.5, -75, 75))
    if (empire := _val(m, "FRED_US_EMPIRE_MFG")) is not None:
        us_surveys.append(_clamp(empire * 2.5, -75, 75))
    if (z_perm := _z(m, "FRED_US_PERMIT")) is not None:
        us_surveys.append(_clamp(z_perm * 25.0, -70, 70))
    if (z_sent := _z(m, "FRED_US_UMCSENT")) is not None:
        us_surveys.append(_clamp(z_sent * 20.0, -65, 65))
    if (rec_prob := _val(m, "KALSHI_US_RECESSION_PROB")) is not None:
        us_surveys.append(_clamp((25.0 - rec_prob) * 2.5, -85, 65))
        if rec_prob >= 35.0:
            drivers.append(f"예측시장 침체확률 {rec_prob:.0f}%")

    kr_cycle: List[float] = []
    # 1-a. 한국 수출 선행 (관세청 10일 잠정치 -> 한은 ECOS 월간 수출 -> 최후 yfinance SOX)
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
            kr_cycle.append(_clamp(exp_val * 3.5, -80, 80))
            tag = "관세청 10일 수출" if sid == "CUSTOMS_KR_EXPORT_10D_YOY" else "ECOS 월간 수출"
            drivers.append(f"{tag} YoY {exp_val:+.1f}%")
        elif (z_sox := _z(m, "YF_SOX")) is not None:
            kr_cycle.append(_clamp(z_sox * 30.0, -85, 85))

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
            kr_cycle.append(_clamp((kr_cli - 100.0) * 40.0, -80, 80))
            drivers.append(f"한국 경기선행지수 순환변동치 {kr_cli:.1f}")
        elif (z_cu := _z(m, "YF_COPPER")) is not None:
            kr_cycle.append(_clamp(z_cu * 28.0, -80, 80))

    if (kr_esi := _val(m, "ECOS_KR_ESI")) is not None:
        kr_cycle.append(_clamp((kr_esi - 100.0) * 6.0, -70, 70))
    if (kr_bsi := _val(m, "ECOS_KR_MFG_BSI")) is not None:
        kr_cycle.append(_clamp((kr_bsi - 78.0) * 3.5, -70, 70))
    if (kr_tot := _val(m, "ECOS_KR_TERMS_OF_TRADE_YOY")) is not None:
        kr_cycle.append(_clamp(kr_tot * 4.5, -70, 70))
    if (kr_gdp := _val(m, "ECOS_KR_GDP_YOY")) is not None:
        kr_cycle.append(_clamp((kr_gdp - 2.0) * 28.0, -75, 75))

    earnings_b: List[float] = []
    if (beat := _val(m, "YF_US_EARNINGS_BREADTH")) is not None:
        earnings_b.append(_clamp((beat - 65.0) * 2.5, -75, 75))
        drivers.append(f"미국 대표주 어닝 Beat 비율 {beat:.1f}%")

    growth_raw, g_buckets = _weighted_bucket_score(
        [
            ("us_activity", 0.25, us_activity),
            ("us_labor", 0.20, us_labor),
            ("us_surveys", 0.15, us_surveys),
            ("kr_cycle", 0.25, kr_cycle),
            ("earnings", 0.15, earnings_b),
        ],
        default=0.0,
    )
    growth_score = _clamp(growth_raw, -100.0, 100.0)

    # =========================================================================
    # 2. 물가 축 (Inflation Score: -100 ~ +100) — 4개 직교 서브버킷
    # =========================================================================
    us_realized_infl: List[float] = []
    official_infl_found = False
    if (cpi := _val(m, "FRED_US_CPI_YOY")) is not None:
        us_realized_infl.append(_clamp((cpi - 2.4) * 42.0, -85, 95))
        drivers.append(f"미국 CPI YoY {cpi:.2f}%")
        official_infl_found = True
    if (ccpi := _val(m, "FRED_US_CORE_CPI_YOY")) is not None:
        us_realized_infl.append(_clamp((ccpi - 2.4) * 44.0, -85, 95))
        official_infl_found = True
    if (pce := _val(m, "FRED_US_CORE_PCE_YOY")) is not None:
        us_realized_infl.append(_clamp((pce - 2.3) * 48.0, -85, 95))
        drivers.append(f"미국 근원 PCE YoY {pce:.2f}%")
        official_infl_found = True
    if (sticky := _val(m, "FRED_US_STICKY_CPI")) is not None:
        us_realized_infl.append(_clamp((sticky - 2.5) * 40.0, -80, 90))
        official_infl_found = True
    if (trimmed := _val(m, "FRED_US_TRIMMED_PCE")) is not None:
        us_realized_infl.append(_clamp((trimmed - 2.3) * 45.0, -80, 90))
        official_infl_found = True

    kr_infl: List[float] = []
    if (kr_cpi := _val(m, "ECOS_KR_CPI_YOY")) is not None:
        kr_infl.append(_clamp((kr_cpi - 2.2) * 35.0, -70, 80))
        official_infl_found = True
    if (kr_ccpi := _val(m, "ECOS_KR_CORE_CPI_YOY")) is not None:
        kr_infl.append(_clamp((kr_ccpi - 2.2) * 38.0, -70, 80))
        official_infl_found = True
    if (kr_ppi := _val(m, "ECOS_KR_PPI_YOY")) is not None:
        kr_infl.append(_clamp((kr_ppi - 2.0) * 18.0, -65, 80))
        official_infl_found = True
    if (kr_imp := _val(m, "ECOS_KR_IMPORT_PRICE_YOY")) is not None:
        kr_infl.append(_clamp((kr_imp - 2.5) * 14.0, -65, 80))
        official_infl_found = True

    infl_expect: List[float] = []
    if (bei := _val(m, "FRED_T10YIE")) is not None:
        infl_expect.append(_clamp((bei - 2.25) * 65.0, -80, 85))
    if (f5y5 := _val(m, "FRED_T5YIFR")) is not None:
        infl_expect.append(_clamp((f5y5 - 2.25) * 65.0, -80, 85))
    if (um1 := _val(m, "UMICH_INFLATION_1Y")) is not None:
        infl_expect.append(_clamp((um1 - 3.0) * 28.0, -65, 85))
    if (um5 := _val(m, "UMICH_INFLATION_5_10Y")) is not None:
        infl_expect.append(_clamp((um5 - 2.9) * 35.0, -65, 85))
    if not infl_expect and not official_infl_found:
        if (z_tip := _z(m, "YF_TIP_IEF_RATIO")) is not None:
            infl_expect.append(_clamp(z_tip * 28.0, -75, 75))

    cost_supply: List[float] = []
    if (ahe := _val(m, "FRED_US_AHE_YOY")) is not None:
        cost_supply.append(_clamp((ahe - 3.4) * 35.0, -70, 85))
    if (gscpi := _val(m, "NYFED_GSCPI")) is not None:
        cost_supply.append(_clamp(gscpi * 35.0, -65, 90))
    if (wti := _val(m, "YF_WTI")) is not None and (not official_infl_found or wti >= 85.0):
        cost_supply.append(_clamp((wti - 72.0) * 2.4, -65, 85))
    if (z_dba := _z(m, "YF_AGRI")) is not None and z_dba >= 1.2:
        cost_supply.append(_clamp(z_dba * 25.0, -50, 75))

    if official_infl_found:
        lineage["한·미 물가"] = "FRED + 한국은행 ECOS (공식 1순위)"
    else:
        lineage["한·미 물가"] = "yfinance TIP/IEF·WTI 프록시 (Fallback)"

    infl_raw, i_buckets = _weighted_bucket_score(
        [
            ("us_realized", 0.38, us_realized_infl),
            ("expectations", 0.24, infl_expect),
            ("cost_supply", 0.18, cost_supply),
            ("kr_inflation", 0.20, kr_infl),
        ],
        default=0.0,
    )
    inflation_score = _clamp(infl_raw, -100.0, 100.0)

    # =========================================================================
    # 3. 유동성 축 (Liquidity Score: -100 ~ +100) — 4개 직교 서브버킷
    # =========================================================================
    cb_plumbing_liq: List[float] = []
    if (net_chg := _chg(m, "FRED_NET_LIQUIDITY")) is not None:
        cb_plumbing_liq.append(_clamp(net_chg * 14.0, -85, 85))
        drivers.append(f"연준 순유동성 1개월 변화 {net_chg:+.2f}%")
        lineage["글로벌 유동성"] = "FRED 연준/G3 순유동성 + 실질금리·환율 (공식 1순위)"
    else:
        lineage["글로벌 유동성"] = "yfinance 금리·DXY·환율 프록시 (Fallback)"

    if (g3_mom := _val(m, "FRED_G3_CB_LIQUIDITY_MOM")) is not None:
        cb_plumbing_liq.append(_clamp(g3_mom * 12.0, -80, 80))
    if (tga_chg := _chg(m, "FISCAL_US_TGA_DAILY")) is not None:
        cb_plumbing_liq.append(_clamp(-tga_chg * 2.2, -70, 70))
    if (us_m2 := _val(m, "FRED_US_M2_YOY")) is not None:
        cb_plumbing_liq.append(_clamp((us_m2 - 2.0) * 14.0, -70, 70))
    if (kr_m2 := _val(m, "ECOS_KR_M2_YOY")) is not None:
        cb_plumbing_liq.append(_clamp((kr_m2 - 4.0) * 12.0, -60, 60))

    real_rates_liq: List[float] = []
    if (dfii10 := _val(m, "FRED_DFII10")) is not None:
        real_rates_liq.append(_clamp((1.8 - dfii10) * 38.0, -85, 85))
        drivers.append(f"미국 10년 실질금리 {dfii10:.2f}%")
    if (acm := _val(m, "FRED_ACM_TP10")) is not None:
        real_rates_liq.append(_clamp((0.45 - acm) * 35.0, -75, 75))
    if (us10y := _val(m, "YF_US10Y")) is not None:
        real_rates_liq.append(_clamp((4.3 - us10y) * 32.0, -75, 75))
        drivers.append(f"미국 10년물 국채금리 {us10y:.2f}%")
    cut_p = _val(m, "KALSHI_FOMC_CUT_PROB")
    hike_p = _val(m, "KALSHI_FOMC_HIKE_PROB")
    if cut_p is not None or hike_p is not None:
        real_rates_liq.append(_clamp(((cut_p or 0.0) - (hike_p or 0.0)) * 0.75, -80, 80))

    fx_carry_liq: List[float] = []
    if (z_dxy := _z(m, "YF_DXY")) is not None:
        fx_carry_liq.append(_clamp(-z_dxy * 25.0, -70, 70))
    if (usdkrw := _val(m, "YF_USDKRW")) is not None:
        fx_carry_liq.append(_clamp((1360.0 - usdkrw) * 0.45, -75, 65))
    if (jpy_chg := _chg(m, "YF_USDJPY")) is not None and jpy_chg <= -2.0:
        fx_carry_liq.append(_clamp(jpy_chg * 22.0, -90, 0))
        drivers.append(f"엔캐리 경보: USD/JPY 5일 {jpy_chg:+.2f}% 급변")
    if (z_audjpy := _z(m, "YF_AUDJPY")) is not None:
        fx_carry_liq.append(_clamp(z_audjpy * 24.0, -70, 70))

    onchain_liq: List[float] = []
    if (sc_30d := _val(m, "DEFILLAMA_STABLECOIN_MCAP_30D")) is not None:
        onchain_liq.append(_clamp(sc_30d * 10.0, -75, 75))
    if (z_btc := _z(m, "YF_BTC_USD")) is not None:
        onchain_liq.append(_clamp(z_btc * 20.0, -65, 65))

    liq_raw, l_buckets = _weighted_bucket_score(
        [
            ("cb_plumbing", 0.30, cb_plumbing_liq),
            ("real_rates", 0.30, real_rates_liq),
            ("fx_carry", 0.25, fx_carry_liq),
            ("onchain_risk", 0.15, onchain_liq),
        ],
        default=0.0,
    )
    liquidity_score = _clamp(liq_raw, -100.0, 100.0)

    # =========================================================================
    # 4. 신용·자금시장 스트레스 축 (Credit & Plumbing Stress: 0 ~ 100)
    # =========================================================================
    credit_spreads_stress: List[float] = []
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
            credit_spreads_stress.append(_clamp((hy_oas - 2.8) * 26.0, 0, 100))
            drivers.append(f"하이일드 스프레드(HY OAS) {hy_oas:.2f}%p")
        elif (z_hyg := _z(m, "YF_HYG_IEF_RATIO")) is not None:
            credit_spreads_stress.append(_clamp(35.0 - z_hyg * 22.0, 0, 100))

    if (ccc_oas := _val(m, "FRED_CCC_OAS")) is not None:
        credit_spreads_stress.append(_clamp((ccc_oas - 6.8) * 11.0, 0, 100))
    if (ig_oas := _val(m, "FRED_IG_OAS")) is not None:
        credit_spreads_stress.append(_clamp((ig_oas - 0.8) * 45.0, 0, 100))
    if (kr_aa := _val(m, "ECOS_KR_CREDIT_SPREAD_AA")) is not None:
        credit_spreads_stress.append(_clamp((kr_aa - 0.45) * 55.0, 0, 100))
    if (kr_cp := _val(m, "ECOS_KR_PF_CP_SPREAD")) is not None:
        credit_spreads_stress.append(_clamp((kr_cp - 0.20) * 85.0, 0, 100))

    funding_plumbing_stress: List[float] = []
    if (sofr_sp := _val(m, "FRED_SOFR_IORB_SPREAD")) is not None:
        funding_plumbing_stress.append(_clamp(20.0 + sofr_sp * 4.0, 0, 100))
    if (btc10 := _val(m, "FISCAL_US_10Y_BTC")) is not None:
        funding_plumbing_stress.append(_clamp((2.65 - btc10) * 120.0, 0, 95))
    if (nfci := _val(m, "FRED_NFCI")) is not None:
        funding_plumbing_stress.append(_clamp(30.0 + nfci * 55.0, 0, 100))
    if (stlfsi := _val(m, "FRED_STLFSI4")) is not None:
        funding_plumbing_stress.append(_clamp(28.0 + stlfsi * 42.0, 0, 100))
    if (sloos := _val(m, "FRED_SLOOS")) is not None:
        funding_plumbing_stress.append(_clamp(22.0 + sloos * 1.4, 0, 100))
    if (z_kre := _z(m, "YF_KRE_XLF_RATIO")) is not None:
        funding_plumbing_stress.append(_clamp(28.0 - z_kre * 24.0, 0, 100))

    vol_structure_stress: List[float] = []
    if (vix := _val(m, "YF_VIX")) is not None:
        vol_structure_stress.append(_clamp((vix - 13.0) * 3.8, 0, 100))
        drivers.append(f"VIX {vix:.1f}")
    if (vix_term := _val(m, "YF_VIX_TERM_RATIO")) is not None:
        vol_structure_stress.append(_clamp((vix_term - 0.78) * 260.0, 0, 100))
        if vix_term >= 1.0:
            drivers.append(f"VIX 백워데이션 경보 ({vix_term:.2f}x)")
    if (move := _val(m, "YF_MOVE")) is not None:
        vol_structure_stress.append(_clamp((move - 80.0) * 1.4, 0, 100))
    if (skew := _val(m, "YF_SKEW")) is not None:
        vol_structure_stress.append(_clamp((skew - 120.0) * 1.8, 0, 95))
    if (vvix := _val(m, "YF_VVIX")) is not None:
        vol_structure_stress.append(_clamp((vvix - 75.0) * 1.5, 0, 100))

    yield_curve_stress: List[float] = []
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
            yield_curve_stress.append(_clamp(45.0 + abs(sp) * 35.0, 0, 85))
        else:
            yield_curve_stress.append(_clamp(25.0 - sp * 10.0, 5, 35))

    stress_raw, c_buckets = _weighted_bucket_score(
        [
            ("credit_spreads", 0.35, credit_spreads_stress),
            ("funding_plumbing", 0.20, funding_plumbing_stress),
            ("vol_structure", 0.30, vol_structure_stress),
            ("yield_curve", 0.15, yield_curve_stress),
        ],
        default=25.0,
    )
    credit_stress_score = _clamp(stress_raw, 0.0, 100.0)

    # 엔캐리 복합 경보: CFTC 엔화 숏 극단(Z <= -1.5) + USD/JPY 5일 급락(<= -1.5%)
    cftc_jpy_z = _z(m, "CFTC_JPY_LEV_NET_PCT")
    usdjpy_chg = _chg(m, "YF_USDJPY")
    if cftc_jpy_z is not None and usdjpy_chg is not None and cftc_jpy_z <= -1.5 and usdjpy_chg <= -1.5:
        credit_stress_score = _clamp(credit_stress_score + 12.0, 0.0, 100.0)
        drivers.append(f"엔캐리 복합 청산 경보 (CFTC Z={cftc_jpy_z:+.1f} + JPY {usdjpy_chg:+.1f}%)")

    # =========================================================================
    # 5. 신규 2보조 엔진: Market Internals & Positioning/Sentiment
    # =========================================================================
    internals_parts: List[float] = []
    for sid, mult in (
        ("YF_RSP_SPY_RATIO", 35.0),
        ("YF_IWM_SPY_RATIO", 32.0),
        ("YF_SPHB_SPLV_RATIO", 32.0),
        ("YF_COPPER_GOLD_RATIO", 30.0),
        ("YF_SMH_SPY_RATIO", 25.0),
        ("YF_EEM_SPY_RATIO", 25.0),
        ("YF_XLU_SPY_RATIO", -30.0),
    ):
        if (zv := _z(m, sid)) is not None:
            internals_parts.append(_clamp(zv * mult, -90, 90))
    if (cnn_br := _val(m, "CNN_FG_BREADTH")) is not None:
        internals_parts.append(_clamp((cnn_br - 50.0) * 1.8, -90, 90))
    if (fgn := _val(m, "KR_KOSPI_FOREIGN_NET")) is not None:
        internals_parts.append(_clamp(fgn / 80.0, -75, 75))
    internals_score = _clamp(_avg(internals_parts, 0.0), -100.0, 100.0)

    pos_parts: List[float] = []
    if (cnn_fg := _val(m, "CNN_FEAR_GREED")) is not None:
        pos_parts.append(_clamp((cnn_fg - 50.0) * 1.8, -90, 90))
    if (z_sp := _z(m, "CFTC_SP500_LEV_NET_PCT")) is not None:
        pos_parts.append(_clamp(z_sp * 28.0, -85, 85))
    if (z_nq := _z(m, "CFTC_NQ100_LEV_NET_PCT")) is not None:
        pos_parts.append(_clamp(z_nq * 28.0, -85, 85))
    if (z_epu := _z(m, "FRED_USEPUINDXD")) is not None:
        pos_parts.append(_clamp(-z_epu * 28.0, -85, 85))
    if (z_gpr := _z(m, "GPR_DAILY_ACT")) is not None:
        pos_parts.append(_clamp(-z_gpr * 25.0, -85, 85))
    positioning_score = _clamp(_avg(pos_parts, 0.0), -100.0, 100.0)

    # =========================================================================
    # 6. 시간축 분리 점수 (Leading / Coincident / Lagging)
    # =========================================================================
    sig_to_num = {"POSITIVE": 55.0, "NEUTRAL": 5.0, "WARNING": -45.0, "DANGER": -85.0}
    horizon_buckets: Dict[str, List[float]] = {"LEADING": [], "COINCIDENT": [], "LAGGING": []}
    for item in metrics:
        h = str(item.get("horizon") or "COINCIDENT").upper()
        if h in horizon_buckets:
            horizon_buckets[h].append(sig_to_num.get(str(item.get("signal") or "NEUTRAL"), 0.0))

    leading_score = _clamp(_avg(horizon_buckets["LEADING"], growth_score * 0.5 + liquidity_score * 0.5), -100.0, 100.0)
    coincident_score = _clamp(_avg(horizon_buckets["COINCIDENT"], growth_score), -100.0, 100.0)
    lagging_score = _clamp(_avg(horizon_buckets["LAGGING"], -inflation_score * 0.5), -100.0, 100.0)

    # =========================================================================
    # 7. 레벨 vs 모멘텀(2nd Derivative) 분리 및 1~2분기 국면 투영
    # =========================================================================
    current_regime = _quadrant(growth_score, inflation_score)

    growth_mom_parts: List[float] = []
    for k, scale in (("FRED_US_GDPNOW", 12.0), ("FRED_US_WEI", 15.0), ("FRED_US_ICSA", -0.8), ("ECOS_KR_CLI", 25.0)):
        if (m3 := _mom3(m, k)) is not None:
            growth_mom_parts.append(_clamp(m3 * scale, -40, 40))
    growth_momentum = _avg(growth_mom_parts, 0.0)

    infl_mom_parts: List[float] = []
    for k, scale in (("FRED_US_CPI_YOY", 35.0), ("FRED_US_CORE_PCE_YOY", 38.0), ("FRED_T10YIE", 40.0), ("NYFED_GSCPI", 20.0)):
        if (m3 := _mom3(m, k)) is not None:
            infl_mom_parts.append(_clamp(m3 * scale, -40, 40))
    infl_momentum = _avg(infl_mom_parts, 0.0)

    internals_adj = internals_score * 0.12 if internals_parts else 0.0
    projected_growth = _clamp(
        growth_score * 0.44
        + leading_score * 0.34
        + liquidity_score * 0.20
        + internals_adj
        + growth_momentum * 0.12
        - max(0.0, credit_stress_score - 50.0) * 0.6,
        -100.0,
        100.0,
    )

    lead_infl_parts = [inflation_score * 0.55]
    if (z_tip := _z(m, "YF_TIP_IEF_RATIO")) is not None:
        lead_infl_parts.append(_clamp(z_tip * 35.0, -80, 80))
    if (z_wti := _z(m, "YF_WTI")) is not None:
        lead_infl_parts.append(_clamp(z_wti * 30.0, -70, 80))
    if (z_bei := _z(m, "FRED_T10YIE")) is not None:
        lead_infl_parts.append(_clamp(z_bei * 32.0, -75, 80))
    if (z_gscpi := _z(m, "NYFED_GSCPI")) is not None:
        lead_infl_parts.append(_clamp(z_gscpi * 25.0, -60, 75))
    if infl_mom_parts:
        lead_infl_parts.append(_clamp(inflation_score + infl_momentum, -80, 85))
    projected_inflation = _clamp(_avg(lead_infl_parts, inflation_score), -100.0, 100.0)

    predicted_regime = _quadrant(projected_growth, projected_inflation)

    # 전환 확률 (선행과 현재의 거리 기반)
    if predicted_regime == current_regime:
        consistency = 1.0 - min(0.45, abs(leading_score - coincident_score) / 220.0)
        transition_prob = round(_clamp(consistency, 0.50, 0.88), 3)
    else:
        divergence = (abs(projected_growth - growth_score) + abs(projected_inflation - inflation_score)) / 180.0
        transition_prob = round(_clamp(0.42 + divergence * 0.38, 0.42, 0.85), 3)

    # =========================================================================
    # 8. 하드 데이터 종합 건전성 (0~100) 및 기본 DEFCON (5~1)
    # =========================================================================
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
        f"신용·자금 스트레스 {credit_stress_score:.0f}/100, 내부체력 {internals_score:+.0f})이며, "
        f"선행지표({leading_score:+.0f}) 기준 향후 1~2분기는 '{REGIME_LABELS_KO[predicted_regime]}' 국면(확률 {transition_prob:.0%})이 유력합니다."
    )

    snapshot = {
        "projected_growth": round(projected_growth, 1),
        "projected_inflation": round(projected_inflation, 1),
        "growth_momentum": round(growth_momentum, 1),
        "inflation_momentum": round(infl_momentum, 1),
        "internals_score": round(internals_score, 1),
        "positioning_score": round(positioning_score, 1),
        "sub_buckets": {
            "growth": g_buckets,
            "inflation": i_buckets,
            "liquidity": l_buckets,
            "credit_stress": c_buckets,
        },
        "spy": _val(m, "YF_SPY"),
        "kospi": _val(m, "YF_KOSPI"),
        "us10y": _val(m, "YF_US10Y"),
        "dfii10": _val(m, "FRED_DFII10"),
        "vix": _val(m, "YF_VIX"),
        "vix_term_ratio": _val(m, "YF_VIX_TERM_RATIO"),
        "usdkrw": _val(m, "YF_USDKRW"),
        "hy_oas": _val(m, "FRED_HY_OAS"),
        "sofr_iorb_bp": _val(m, "FRED_SOFR_IORB_SPREAD"),
        "cnn_fear_greed": _val(m, "CNN_FEAR_GREED"),
        "kalshi_recession_prob": _val(m, "KALSHI_US_RECESSION_PROB"),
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
        internals_score=internals_score,
        positioning_score=positioning_score,
        summary_ko=summary,
        key_drivers=drivers[:8],
        metrics_snapshot=snapshot,
    )
