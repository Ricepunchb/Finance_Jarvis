# core/war_room/strategist.py
"""미래전략실 종합 브리핑·나비효과 추론·DEFCON 판정 엔진.

- 2차·3차 연쇄 파급(나비효과) 경로를 도출해 내 계좌 보유종목(KIS/메리츠)에 미치는 영향을 매핑한다.
- LLM(Gemini Tier 3/2)이 연결되어 있고 주간 예산 한도 내일 때만 전략 브리핑 문장을 고도화하며,
  키 미설정·예산 초과·장애 시에도 100% 결정론적 규칙 기반 브리핑으로 완벽하게 폴백한다.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from core.config import settings
from core.intel.daemon import discover_union_symbols
from core.war_room.fact_checker import _has_adverse_crisis_signal, _is_benign_or_positive_notice
from core.war_room.models import (
    DEFCON_LABELS_KO,
    REGIME_LABELS_KO,
    SHOCK_DOMAINS,
    VERDICT_LABELS_KO,
    RegimeAssessment,
    ShockEventItem,
)

logger = logging.getLogger(__name__)

# 도메인별 2차·3차 나비효과 기본 템플릿 (규칙 기반 폴백 + LLM 구조화 가이드)
DOMAIN_BUTTERFLY_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "GEOPOLITICS": {
        "chain": [
            "1차: 분쟁 지역 에너지·해상 물류 차질 우려 → 국제유가(WTI)·금·방산 단기 상승",
            "2차: 유가 상승이 헤드라인 CPI 재자극 → 연준 금리 인하 지연 및 미 10년물 국채금리 압박",
            "3차: 원/달러 환율 상승·외국인 수급 경계 → 방산·에너지 우호 / 항공·고PER 성장주 단기 부담",
        ],
        "sectors": ["에너지/정유", "방산", "해운", "금/안전자산", "고밸류 성장주(주의)"],
    },
    "SANCTIONS_TRADE": {
        "chain": [
            "1차: 관세·수출통제 대상 품목(반도체·배터리·자동차 등) 직접 매출/마진 불확실성 확대",
            "2차: 글로벌 공급망 재편 및 수입물가 상승 → 달러 강세·인플레 점착성 자극",
            "3차: 비제재 대체 공급처(미국 내 생산거점·비중국 밸류체인) 반사이익 vs 대중 의존 기업 할인",
        ],
        "sectors": ["반도체/AI 하드웨어", "자동차/2차전지", "미국 리쇼어링 산업재", "수출 대형주"],
    },
    "POLITICS_POLICY": {
        "chain": [
            "1차: 중앙은행 통화정책 또는 행정명령·세제 발표 → 국채금리·달러 방향성 재조정",
            "2차: 할인율 변화에 따른 성장주 vs 가치/배당주 멀티플 재평가",
            "3차: 실제 입법/집행 강도에 따라 정책 수혜 섹터로 기관 자금 이동",
        ],
        "sectors": ["미국 빅테크/성장", "금융/배당", "국채/단기채(SGOV)", "정책 수혜주"],
    },
    "CYBER_OUTAGE": {
        "chain": [
            "1차: 피해 기업·클라우드·금융 결제망 서비스 중단 및 직접 배상/평판 타격",
            "2차: 기업 IT 보안 감사 강화 → 사이버보안·백업 인프라 투자 수요 급증",
            "3차: 단일 벤더 집중 리스크 부각으로 경쟁 클라우드/보안 솔루션 반사이익",
        ],
        "sectors": ["사이버보안", "클라우드 인프라", "피해 기업/플랫폼(주의)"],
    },
    "CORPORATE_SCANDAL": {
        "chain": [
            "1차: 당사자 기업 거버넌스 할인(밸류에이션 멀티플 축소) 및 기관 수급 이탈",
            "2차: 규제 당국 조사·집단소송 확산 시 업종 전반 리스크 프리미엄 상승",
            "3차: 시장점유율 공백을 흡수하는 2위 경쟁사 반사이익 가능",
        ],
        "sectors": ["해당 개별 종목(Veto 점검)", "동종 경쟁사"],
    },
    "SYSTEMIC_CREDIT": {
        "chain": [
            "1차: 엔캐리 청산 또는 신용 스프레드(HY OAS) 급등 → 글로벌 레버리지 포지션 동반 축소",
            "2차: 현금 확보(De-leveraging) 과정에서 우량 기술주·신흥국 증시 무차별 매도 압력",
            "3차: 중앙은행 유동성 공급 시그널 확인 전까지 단기국채(SGOV)·현금·달러 최우선 방어",
        ],
        "sectors": ["단기국채(SGOV)/현금", "금/안전자산", "금융/리츠(주의)", "고베타 기술주(주의)"],
    },
    "FORCE_MAJEURE": {
        "chain": [
            "1차: 핵심 생산기지(파운드리·정유·항만) 물리적 가동 중단 및 재고 차질",
            "2차: 대체 생산처 단가 상승 및 원자재·부품 리드타임 장기화",
            "3차: 보험·유틸리티·공급망 다변화 기업 재평가",
        ],
        "sectors": ["반도체 파운드리/메모리", "정유/원자재", "전력인프라"],
    },
}

# 보유 종목 매핑 힌트 (검증된 STRUCTURAL_SHOCK 전용 — 방어자산 SGOV/GLD/TLT/SCHD는 Veto 힌트에서 제외)
_SYMBOL_EXPOSURE_HINTS: Dict[str, Tuple[str, ...]] = {
    "GEOPOLITICS": ("XOM", "CVX", "ITA", "LMT", "012450", "079550"),
    "SANCTIONS_TRADE": ("NVDA", "AMD", "AVGO", "TSM", "AMZN", "AAPL", "005930", "000660", "005380"),
    "POLITICS_POLICY": ("QQQ", "NVDA", "069500"),
    "CYBER_OUTAGE": ("MSFT", "AMZN", "GOOGL", "CRWD", "PANW"),
    "SYSTEMIC_CREDIT": ("QQQ", "NVDA", "CHPY", "NVDY", "006800"),
    "FORCE_MAJEURE": ("NVDA", "TSM", "AVGO", "005930", "000660"),
}


class _WarRoomBriefingSchema(BaseModel):
    headline: str = Field(description="현재 시황과 향후 국면을 관통하는 1줄 전략 헤드라인 (한국어)")
    executive_summary: str = Field(description="지표·데이터 기반 현재 시황 객관적 진단 (3~4문장, 여론 선동 배제)")
    outlook_summary: str = Field(description="선행지표 기반 향후 1~2분기 예상 국면 및 전략적 시사점 (2~3문장)")
    butterfly_impacts: List[str] = Field(description="핵심 2차·3차 나비효과 파급 경로 요약 (최대 4개)")


def enrich_shock_butterfly_effects(
    events: List[ShockEventItem],
    portfolio_symbols: Optional[Tuple[List[str], List[str]]] = None,
) -> List[ShockEventItem]:
    """각 쇼크 이벤트에 2차·3차 나비효과 사슬과 내 계좌 보유종목 영향 매핑을 부착한다."""
    if portfolio_symbols is None:
        try:
            us_syms, kr_syms = discover_union_symbols()
        except Exception:
            us_syms, kr_syms = [], []
    else:
        us_syms, kr_syms = portfolio_symbols
    all_held = set(us_syms) | set(kr_syms)

    for ev in events:
        tpl = DOMAIN_BUTTERFLY_TEMPLATES.get(ev.domain) or DOMAIN_BUTTERFLY_TEMPLATES["POLITICS_POLICY"]
        if not ev.butterfly_chain:
            ev.butterfly_chain = list(tpl["chain"])
        if not ev.affected_sectors:
            ev.affected_sectors = list(tpl["sectors"])

        # 제목에 직접 언급된 보유 종목 우선 매핑.
        # 도메인 일괄 힌트(_SYMBOL_EXPOSURE_HINTS)는 일반 행정 공지·호재가 아닌 실질적 악재 이벤트
        # (severity>=60 & 위기 키워드 포함)에만 부착해 무관한 뉴스의 핵심 보유주 오탐 매핑을 차단한다.
        matched_syms = set(ev.affected_symbols or [])
        upper_text = f"{ev.title} {ev.summary}".upper()
        for sym in all_held:
            if len(sym) >= 3 and sym in upper_text:
                matched_syms.add(sym)
        if (
            ev.severity_score >= 60
            and not _is_benign_or_positive_notice(ev.title, ev.summary)
            and _has_adverse_crisis_signal(ev.title, ev.summary)
        ):
            for hint_sym in _SYMBOL_EXPOSURE_HINTS.get(ev.domain, ()):
                if hint_sym in all_held:
                    matched_syms.add(hint_sym)
        ev.affected_symbols = sorted(matched_syms)[:8]
    return events


def compute_final_defcon(regime: RegimeAssessment, events: List[ShockEventItem]) -> Tuple[int, List[str]]:
    """하드 데이터 기본 DEFCON에 '검증된 구조적 쇼크'만 반영해 최종 DEFCON(5~1)을 산출한다.

    가짜 경보(Cry Wolf) 방지 원칙:
    - DEFCON 1(블랙스완/비상)은 단순 뉴스 건수가 아니라 신용 스트레스(>=58) 또는 극단적 변동성이
      실제로 동반될 때만 발령한다.
    """
    defcon = int(regime.defcon_base)
    blocked_sectors: List[str] = []

    structural_shocks = [e for e in events if e.verdict == "STRUCTURAL_SHOCK" and e.severity_score >= 75]
    high_credit_shocks = [e for e in structural_shocks if e.domain in ("SYSTEMIC_CREDIT", "GEOPOLITICS")]

    if (
        (len(high_credit_shocks) >= 2 or any(e.severity_score >= 92 for e in high_credit_shocks))
        and regime.credit_stress_score >= 58.0
    ):
        defcon = min(defcon, 1)
    elif len(structural_shocks) >= 1 and regime.credit_stress_score >= 42.0:
        defcon = min(defcon, 2)
    elif len(structural_shocks) >= 1:
        defcon = min(defcon, 3)

    for e in structural_shocks[:3]:
        for sec in e.affected_sectors:
            if "주의" in sec or "Veto" in sec:
                blocked_sectors.append(sec)

    # Future Phase (모드 3) 대비 표준화: 스태그플레이션 시 고밸류 성장주 경계 태그
    if regime.current_regime == "STAGFLATION":
        blocked_sectors.append("고PER 테마/레버리지(스태그플레이션 경계)")

    return max(1, min(5, defcon)), sorted(set(blocked_sectors))


def _build_rule_based_briefing_text(
    regime: RegimeAssessment,
    defcon: int,
    events: List[ShockEventItem],
    crowd_temp: float,
    hype_div: str,
) -> Dict[str, Any]:
    cur_ko = REGIME_LABELS_KO.get(regime.current_regime, regime.current_regime)
    pred_ko = REGIME_LABELS_KO.get(regime.predicted_regime, regime.predicted_regime)
    div_ko = VERDICT_LABELS_KO.get(hype_div, hype_div)
    structural = [e for e in events if e.verdict == "STRUCTURAL_SHOCK"]
    drivers_str = ", ".join(regime.key_drivers[:4]) if regime.key_drivers else "시장 금리·변동성 지표"

    headline = (
        f"[{DEFCON_LABELS_KO[defcon]}] 현 시황 '{cur_ko}' · 향후 '{pred_ko}'({regime.transition_probability:.0%}) · 여론 판독 '{div_ko}'"
    )
    exec_summary = (
        f"Tier 0 공식 거시·자금시장 지표 종합 결과, 현재 국면은 {cur_ko}입니다 "
        f"(성장 {regime.growth_score:+.0f} / 물가 {regime.inflation_score:+.0f} / 유동성 {regime.liquidity_score:+.0f} / "
        f"신용 스트레스 {regime.credit_stress_score:.0f} / 내부체력 {regime.internals_score:+.0f} / 포지셔닝 {regime.positioning_score:+.0f}). "
        f"주요 근거는 {drivers_str}이며, 하드 데이터 건전성은 {regime.hard_data_health:.0f}/100입니다. "
        f"현재 유튜브·여론 온도({crowd_temp:.0f}/100) 대비 데이터 괴리 판정은 '{div_ko}'로 확인되었습니다."
    )
    outlook_summary = (
        f"선행지표({regime.leading_score:+.0f})와 동행지표({regime.coincident_score:+.0f})의 시간축을 분리 평가한 결과, "
        f"향후 1~2분기는 {pred_ko} 국면(예상 확률 {regime.transition_probability:.0%})으로 전개될 가능성이 높습니다. "
    )
    if structural:
        outlook_summary += (
            f"실제 자산 가격 반응이 동반된 구조적 쇼크 {len(structural)}건({SHOCK_DOMAINS.get(structural[0].domain, structural[0].domain)})이 "
            f"관측되어 관련 섹터의 2차·3차 파급 경로를 집중 모니터링할 필요가 있습니다."
        )
    else:
        outlook_summary += "현재 시장 가격 발작을 동반한 구조적 시스템 쇼크는 관측되지 않아, 자극적 속보에 의한 과잉 대응을 경계합니다."

    butterfly: List[str] = []
    for ev in (structural or events)[:3]:
        dom_ko = SHOCK_DOMAINS.get(ev.domain, ev.domain)
        chain_tail = ev.butterfly_chain[-1] if ev.butterfly_chain else ""
        syms = f" [보유종목 점검: {', '.join(ev.affected_symbols[:4])}]" if ev.affected_symbols else ""
        butterfly.append(f"[{dom_ko}] {ev.title[:65]} -> {chain_tail}{syms}")

    if not butterfly:
        butterfly.append("현재 특이 구조적 쇼크 없음 — 거시 유동성·금리 추세 중심의 정례 모니터링 유지")

    return {
        "headline": headline,
        "executive_summary": exec_summary,
        "outlook_summary": outlook_summary,
        "butterfly_impacts": butterfly,
        "model_used": "rule_based",
    }


def compute_briefing_fingerprint(
    regime: RegimeAssessment,
    defcon: int,
    events: List[ShockEventItem],
    hype_div: str,
) -> str:
    """브리핑 입력 상태의 결정론적 지문을 산출해 동일 시황에서의 불필요한 LLM 재호출을 차단한다."""
    import hashlib

    top_ev_ids = sorted(
        e.event_id for e in events[:8] if e.verdict in ("STRUCTURAL_SHOCK", "FACT_ALIGNED")
    )
    payload = "|".join(
        [
            str(defcon),
            regime.current_regime,
            regime.predicted_regime,
            hype_div,
            # 미세 소수점 변동(±3점 이내)으로 LLM을 재호출하지 않도록 10점 단위 버킷팅
            str(int(round(regime.hard_data_health / 10.0))),
            str(int(round(regime.credit_stress_score / 10.0))),
            ",".join(top_ev_ids),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


async def generate_strategic_briefing(
    regime: RegimeAssessment,
    events: List[ShockEventItem],
    crowd_temp: float,
    hype_div: str,
    *,
    trigger_type: str = "SCHEDULED",
    use_llm: bool = True,
    prev_briefing: Optional[Dict[str, Any]] = None,
    last_llm_fingerprint: Optional[str] = None,
    last_llm_at: float = 0.0,
) -> Dict[str, Any]:
    """미래전략실 종합 브리핑 객체를 생성한다 (모드 1 자문 전용 + 모드 2/3 확장 필드 포함).

    토큰 최적화 원칙:
    - 직전 브리핑과 상태 지문(fingerprint)이 같거나, 중대한 변화(DEFCON/국면 변동, 구조적 쇼크) 없이
      쿨다운(기본 12시간) 이내이면 LLM을 재호출하지 않고 직전 LLM 브리핑을 재사용($0)한다.
    - 평시(DEFCON 4~5, 구조적 쇼크 없음)에는 저비용 FAST 티어를 사용하고,
      DEFCON <= 3 / 국면 전환 / 구조적 쇼크 시에만 SMART 티어로 격상 호출한다.
    """
    events = enrich_shock_butterfly_effects(events)
    defcon, blocked_sectors = compute_final_defcon(regime, events)
    fingerprint = compute_briefing_fingerprint(regime, defcon, events, hype_div)
    text_pack = _build_rule_based_briefing_text(regime, defcon, events, crowd_temp, hype_div)
    llm_called = False

    has_structural_shock = any(e.verdict == "STRUCTURAL_SHOCK" for e in events)
    material_shift = (
        prev_briefing is None
        or int(prev_briefing.get("defcon_level", 5)) != defcon
        or str(prev_briefing.get("current_regime", "")) != regime.current_regime
        or str(prev_briefing.get("predicted_regime", "")) != regime.predicted_regime
        or has_structural_shock
    )
    min_llm_interval = int(getattr(settings, "WAR_ROOM_LLM_MIN_INTERVAL_SEC", 43200))
    within_cooldown = (time.time() - float(last_llm_at or 0.0)) < min_llm_interval

    can_reuse_prev_llm = (
        prev_briefing is not None
        and str(prev_briefing.get("model_used") or "") not in ("", "rule_based")
        and ((last_llm_fingerprint and last_llm_fingerprint == fingerprint) or (within_cooldown and not material_shift))
    )

    if can_reuse_prev_llm:
        base_model = str(prev_briefing.get("model_used") or "llm")
        while base_model.startswith("cached:"):
            base_model = base_model[len("cached:"):]
        text_pack = {
            "headline": prev_briefing["headline"],
            "executive_summary": prev_briefing["executive_summary"],
            "outlook_summary": prev_briefing["outlook_summary"],
            "butterfly_impacts": prev_briefing.get("butterfly_impacts") or text_pack["butterfly_impacts"],
            "model_used": f"cached:{base_model or 'llm'}",
        }
    elif use_llm and getattr(settings, "GEMINI_API_KEY", ""):
        try:
            from core.llm.base import ModelTier
            from core.llm.factory import get_llm_provider

            provider = get_llm_provider()
            # 비용 최적화: 평시 정례 브리핑은 FAST 티어, 변곡점/위기(DEFCON<=3 또는 구조쇼크)만 SMART 티어
            use_smart = (defcon <= 3) or has_structural_shock or (regime.current_regime != regime.predicted_regime)
            selected_tier = ModelTier.SMART if use_smart else ModelTier.FAST
            selected_model_name = (
                getattr(settings, "GEMINI_SMART_MODEL", "gemini-smart")
                if use_smart
                else getattr(settings, "GEMINI_FAST_MODEL", "gemini-fast")
            )

            top_events_str = "\n".join(
                f"- [{SHOCK_DOMAINS.get(e.domain, e.domain)} | {VERDICT_LABELS_KO.get(e.verdict, e.verdict)} | Z={e.market_z_score}] "
                f"{e.title} (보유종목 영향: {', '.join(e.affected_symbols) or '없음'})"
                for e in events[:8]
            ) or "- 특이 쇼크 없음"

            prompt = f"""당신은 개인 퀀트 트레이딩 시스템 'Finance Jarvis'의 최고 전략 참모 부서인 「미래전략실」 실장입니다.
절대 규칙:
1. 자극적 여론이나 가짜 공포에 선동되지 말고 아래 Tier 0 정량 수치와 검증된 사건만을 근거로 냉정하고 객관적으로 작성하세요.
2. 선행지표와 후행지표의 시차를 구분해 '현재 시황'과 '향후 1~2분기 예상 국면'을 명확히 서술하세요.
3. 특정 종목 매수·매도를 강요하지 말고 전략적 시황 판단과 2차·3차 나비효과 경로만 간결하게 제시하세요.

[정량 거시 국면 데이터]
- 현재 국면: {REGIME_LABELS_KO[regime.current_regime]}
- 향후 1~2분기 예상 국면: {REGIME_LABELS_KO[regime.predicted_regime]} (확률 {regime.transition_probability:.0%})
- DEFCON 등급: {DEFCON_LABELS_KO[defcon]}
- 성장={regime.growth_score:+.1f}, 물가={regime.inflation_score:+.1f}, 유동성={regime.liquidity_score:+.1f}, 신용·자금스트레스={regime.credit_stress_score:.1f}/100
- 보조 엔진: 시장 내부체력(Internals)={regime.internals_score:+.1f}, 포지셔닝·심리={regime.positioning_score:+.1f}
- 선행={regime.leading_score:+.1f} / 동행={regime.coincident_score:+.1f} / 후행={regime.lagging_score:+.1f}
- 하드 데이터 건전성={regime.hard_data_health:.1f}/100 vs 여론/유튜브 온도={crowd_temp:.1f}/100 (판정: {VERDICT_LABELS_KO.get(hype_div, hype_div)})
- 주요 지표: {', '.join(regime.key_drivers)}

[검증된 글로벌 7대 쇼크 요약]
{top_events_str}
"""
            llm_out = await provider.generate_structured(
                prompt,
                _WarRoomBriefingSchema,
                temperature=0.2,
                tier=selected_tier,
                task_type="war_room_briefing",
            )
            llm_called = True
            text_pack = {
                "headline": llm_out.headline,
                "executive_summary": llm_out.executive_summary,
                "outlook_summary": llm_out.outlook_summary,
                "butterfly_impacts": llm_out.butterfly_impacts[:4] or text_pack["butterfly_impacts"],
                "model_used": selected_model_name,
            }
        except Exception as e:
            logger.info(f"[war_room] LLM 브리핑 생략(규칙 기반 폴백 사용): {e}")

    # Future Phase (모드 2·3) 확장 시 바로 소비 가능한 표준화 전략 지침
    recommended_posture = (
        "DEFENSIVE" if defcon <= 2 or regime.predicted_regime in ("STAGFLATION", "DEFLATION")
        else "RISK_ON" if defcon >= 4 and regime.predicted_regime == "GOLDILOCKS"
        else "NEUTRAL"
    )
    guidance = {
        "posture": recommended_posture,
        "defcon_level": defcon,
        "integration_mode": getattr(settings, "WAR_ROOM_INTEGRATION_MODE", "advisory"),
        "favored_assets": (
            ["단기국채(SGOV)", "금(GLD)", "필수소비재/방산"]
            if recommended_posture == "DEFENSIVE"
            else ["미국 성장/반도체 코어", "실적 대형주"]
            if recommended_posture == "RISK_ON"
            else ["코어/배당 균형", "현금 버퍼 유지"]
        ),
        "caution_note": (
            "여론 과민반응 구간 — 투매 주의" if hype_div == "FALSE_PANIC"
            else "여론 과열 구간 — 추격 매수 경계" if hype_div == "HYPE_WARNING"
            else "지표 추세 중심 대응"
        ),
    }

    return {
        "created_at": time.time(),
        "trigger_type": trigger_type,
        "integration_mode": getattr(settings, "WAR_ROOM_INTEGRATION_MODE", "advisory"),
        "defcon_level": defcon,
        "current_regime": regime.current_regime,
        "predicted_regime": regime.predicted_regime,
        "transition_probability": regime.transition_probability,
        "growth_score": regime.growth_score,
        "inflation_score": regime.inflation_score,
        "liquidity_score": regime.liquidity_score,
        "credit_stress_score": regime.credit_stress_score,
        "hard_data_health": regime.hard_data_health,
        "crowd_hype_temp": crowd_temp,
        "hype_divergence_label": hype_div,
        "headline": text_pack["headline"],
        "executive_summary": text_pack["executive_summary"],
        "outlook_summary": text_pack["outlook_summary"],
        "butterfly_impacts": text_pack["butterfly_impacts"],
        "blocked_sectors": blocked_sectors,
        "guidance": guidance,
        "regime_detail": regime.to_dict(),
        "model_used": text_pack["model_used"],
        "telegram_sent": False,
        "_llm_called": llm_called,
        "_fingerprint": fingerprint,
    }
