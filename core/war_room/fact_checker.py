# core/war_room/fact_checker.py
"""출처 신뢰도 4계층 & 선동 판독기 (Anti-Hype Fact Checker).

절대 원칙:
- Tier 3(유튜브·여론) 또는 자극적 헤드라인은 절대 Tier 0(공식 통계·시장 가격 반응)을 덮어쓸 수 없다.
- 정치인 발언·지정학 속보는 관련 자산(유가·국채·환율·신용·VIX)의 실제 변동성(Z-Score)이 동반될 때만
  실질적 구조 쇼크로 격상하고, 시장이 무반응이면 '수사적 블러핑'으로 감점 처리한다.
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple
import re

from core.war_room.youtube_review import review_reason
from core.war_room.models import RegimeAssessment, ShockEventItem

# 일반 행정 공지·호재성 공식 발표를 STRUCTURAL_SHOCK으로 오분류하는 것을 막기 위한 제외 패턴
_BENIGN_OR_POSITIVE_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"approval of application|approves application|former employee of", re.IGNORECASE),
    re.compile(r"modernize the regulatory|maintain the strength of the banking", re.IGNORECASE),
    re.compile(r"requires immediate patching|security update|patch tuesday", re.IGNORECASE),
    re.compile(r"하도급대금|수출입인증|혜택|업무협약|표창|시상|세미나|설명회|토론회|간담회|포럼|모집|공모"),
    re.compile(r"개점|출점|신규\s*매장|체납자|입·출항|일원화\s*추진"),
    re.compile(r"수출.{0,24}(늘어|증가|급증|호조|최대|↑)|무역수지.{0,15}흑자"),
)

# 실제 STRUCTURAL_SHOCK 승격을 위해 최소 1개 이상 포함되어야 하는 실질적 위기/악재 키워드
_ADVERSE_CRISIS_KEYWORDS: Tuple[str, ...] = (
    # 영문 거시·지정학·금융·공급망·사이버 충격
    "blockade", "war", "invasion", "missile", "airstrike", "strike", "attack", "conflict",
    "tariff", "sanction", "embargo", "export control", "export ban", "import ban", "blacklist",
    "default", "bankruptcy", "insolvency", "bank run", "liquidity crisis", "credit crunch",
    "contagion", "collapse", "crash", "selloff", "panic", "emergency rate", "emergency hike",
    "shock", "outage", "ransomware", "data breach", "shutdown", "halt", "earthquake", "typhoon",
    # 한국어 실질적 위기·악재
    "봉쇄", "전쟁", "침공", "미사일", "공습", "무력", "교전",
    "관세", "수출통제", "수출규제", "수출금지", "수입금지", "금수", "블랙리스트",
    "파산", "디폴트", "부도", "뱅크런", "신용경색", "유동성 위기", "금융위기", "긴급 인상",
    "급락", "폭락", "쇼크", "충격", "가동 중단", "전면 중단", "마비", "랜섬웨어", "대규모 해킹", "강진",
)


def _is_benign_or_positive_notice(title: str, summary: str) -> bool:
    """일반 행정 공지(개별 은행 승인·전 직원 징계·하도급·인증 혜택) 또는 호재성 속보인지 판별한다."""
    text = f"{title} {summary}".strip()
    if not text:
        return False
    return any(p.search(text) for p in _BENIGN_OR_POSITIVE_PATTERNS)


_AMBIGUOUS_CRISIS_REGEX: Dict[str, re.Pattern[str]] = {
    "관세": re.compile(r"관세(?!청)"),
    "부도": re.compile(r"(?:^|[\s,.'\"(\[·])부도(?=$|[\s,.'\")\]·위기설발생처리직면는은이가의를로에])"),
    "war": re.compile(r"\bwar\b", re.IGNORECASE),
    "strike": re.compile(r"\bstrike\b", re.IGNORECASE),
    "attack": re.compile(r"\battack\b", re.IGNORECASE),
    "halt": re.compile(r"\bhalt\b", re.IGNORECASE),
}


def _has_adverse_crisis_signal(title: str, summary: str) -> bool:
    """제목/요약에 실질적 거시·시스템·공급망 악재/충격 키워드가 존재하는지 판별한다."""
    text = f"{title} {summary}".lower()
    for kw in _ADVERSE_CRISIS_KEYWORDS:
        pat = _AMBIGUOUS_CRISIS_REGEX.get(kw)
        if pat is not None:
            if pat.search(text):
                return True
        elif kw in text:
            return True
    return False

# 7대 쇼크 도메인별 교차검증 대상 Tier 0 시장 자산 및 위험(Risk-Off) 방향 (+1: 상승이 위험, -1: 하락이 위험)
DOMAIN_VERIFY_SERIES: Dict[str, Tuple[Tuple[str, int], ...]] = {
    "GEOPOLITICS": (("YF_WTI", +1), ("YF_GOLD", +1), ("YF_VIX", +1), ("YF_USDKRW", +1), ("GPR_DAILY_ACT", +1)),
    "SANCTIONS_TRADE": (("YF_SOX", -1), ("YF_USDKRW", +1), ("YF_DXY", +1), ("YF_COPPER", -1), ("NYFED_GSCPI", +1)),
    "POLITICS_POLICY": (("YF_US10Y", +1), ("YF_DXY", +1), ("YF_VIX", +1), ("YF_USDKRW", +1), ("FRED_USEPUINDXD", +1)),
    "CYBER_OUTAGE": (("YF_QQQ", -1), ("YF_VIX", +1), ("YF_SPY", -1)),
    "CORPORATE_SCANDAL": (("YF_SPY", -1), ("YF_KOSPI", -1), ("YF_VIX", +1)),
    "SYSTEMIC_CREDIT": (
        ("YF_HYG_IEF_RATIO", -1), ("YF_VIX", +1), ("YF_VIX_TERM_RATIO", +1),
        ("YF_MOVE", +1), ("YF_USDJPY", -1), ("FRED_SOFR_IORB_SPREAD", +1),
        ("YF_KRE_XLF_RATIO", -1), ("ECOS_KR_PF_CP_SPREAD", +1),
    ),
    "FORCE_MAJEURE": (("YF_WTI", +1), ("YF_SOX", -1), ("YF_COPPER", -1), ("YF_VIX", +1), ("NYFED_GSCPI", +1)),
}


def _metrics_lookup(metrics: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(m["series_id"]): m for m in metrics if m.get("series_id")}


def _max_stress_z_for_series(
    m_map: Dict[str, Dict[str, Any]],
    specs: Tuple[Tuple[str, int], ...],
    *,
    require_acute_move: bool = False,
) -> Tuple[float, List[str]]:
    """각 자산의 '위험(Risk-Off) 방향' 스트레스 Z-Score 최대값만 산출한다.

    예: 원/달러 환율 하락(원화 강세, z=-1.8)은 위험이 아니므로 0으로 처리하고,
    환율 급등(z=+1.8) 또는 엔/달러 급락(엔캐리 청산, z=-1.8)만 스트레스 반응으로 인정한다.
    `require_acute_move=True`(Tier 1 일반 뉴스 등)이고 당일 변동률(`change_pct`)이 존재하면,
    장기 레벨 고착(예: DXY 60일 Z=+2.2 유지)만으로 구조적 쇼크로 승격되지 않도록 당일 위험 방향 변동을 함께 본다.
    """
    max_stress_z = 0.0
    notes: List[str] = []
    for k, risk_dir in specs:
        item = m_map.get(k)
        if not item:
            continue
        z = item.get("z_score")
        val = item.get("value")
        unit = item.get("unit", "")
        if z is not None:
            zf = float(z)
            stress_z = zf * risk_dir  # 위험 방향과 일치할 때만 양수
            if require_acute_move and item.get("change_pct") is not None and stress_z < 2.8:
                chg = float(item["change_pct"]) * risk_dir
                if chg < 0.35:
                    continue
            if stress_z > max_stress_z:
                max_stress_z = stress_z
            if stress_z >= 1.0:
                notes.append(f"{item['name']} {val}{unit} (Z={zf:+.2f})")
    return round(max_stress_z, 2), notes


def verify_shock_events(
    events: List[ShockEventItem],
    metrics: List[Dict[str, Any]],
    regime: RegimeAssessment,
) -> List[ShockEventItem]:
    """글로벌 7대 쇼크 이벤트를 Tier 0 시장 가격 반응(위험 방향 Z-Score)과 교차 검증해 판정을 부여한다."""
    m_map = _metrics_lookup(metrics)
    verified: List[ShockEventItem] = []

    for ev in events:
        watch_specs = DOMAIN_VERIFY_SERIES.get(ev.domain, (("YF_VIX", +1), ("YF_SPY", -1)))
        market_z, z_notes = _max_stress_z_for_series(
            m_map, watch_specs, require_acute_move=(ev.source_tier >= 1)
        )
        ev.market_z_score = market_z

        is_benign = _is_benign_or_positive_notice(ev.title, ev.summary)
        has_crisis = _has_adverse_crisis_signal(ev.title, ev.summary)

        if is_benign:
            ev.verdict = "FACT_ALIGNED" if ev.source_tier <= 1 else "UNVERIFIED"
            ev.severity_score = min(ev.severity_score, 45)
            ev.verdict_reason = "일반 행정 공지 또는 호재성 보도 — 구조적 쇼크(Veto) 대상 제외"
        elif ev.source_tier == 0 and ev.severity_score >= 70:
            ev.verdict = "STRUCTURAL_SHOCK" if (market_z >= 1.8 and has_crisis) else "FACT_ALIGNED"
            ev.verdict_reason = (
                f"Tier 0 공식 출처 확인 ({', '.join(z_notes) or '시장 스트레스 반응 미미'})"
                if has_crisis
                else "Tier 0 공식 보도 확인 (실질적 시스템 악재 키워드 미확인 — 구조 쇼크 제외)"
            )
        elif market_z >= 2.0 and ev.severity_score >= 65 and has_crisis:
            ev.verdict = "STRUCTURAL_SHOCK"
            ev.verdict_reason = f"실제 시장 위험 방향 이상 반응 동반 (스트레스 Z={market_z:.2f}: {', '.join(z_notes[:2])})"
            ev.severity_score = min(98, ev.severity_score + 12)
        elif ev.domain in ("POLITICS_POLICY", "SANCTIONS_TRADE") and market_z < 1.2:
            ev.verdict = "RHETORIC_NOISE"
            ev.verdict_reason = (
                f"관련 자산 위험 방향 반응 미미(스트레스 Z={market_z:.2f} < 1.2) — 협상용 수사/구두 엄포 가능성 높음"
            )
            ev.severity_score = max(20, ev.severity_score - 15)
        elif ev.source_tier >= 2 and market_z < 1.2 and regime.hard_data_health >= 55.0:
            ev.verdict = "FALSE_PANIC"
            ev.verdict_reason = (
                f"하드 데이터 건전({regime.hard_data_health:.0f}/100) 및 시장 스트레스 미미(Z={market_z:.2f}) — 단기 소음 판정"
            )
            ev.severity_score = max(20, ev.severity_score - 12)
        else:
            ev.verdict = "FACT_ALIGNED" if ev.source_tier <= 1 else "UNVERIFIED"
            ev.verdict_reason = (
                f"Tier {ev.source_tier} 보도 관측 (연관 자산 스트레스 Z={market_z:.2f})"
            )

        verified.append(ev)

    verified.sort(
        key=lambda e: (e.verdict == "STRUCTURAL_SHOCK", e.severity_score, e.published_at),
        reverse=True,
    )
    return verified


def verify_youtube_claims(
    claims: List[Dict[str, Any]],
    metrics: List[Dict[str, Any]],
    regime: RegimeAssessment,
) -> Tuple[List[Dict[str, Any]], float, str]:
    """유튜브 화이트리스트 주장을 하드 데이터와 교차 검증하고 여론 온도계·괴리 판정을 산출한다."""
    m_map = _metrics_lookup(metrics)
    counter_snapshot: Dict[str, Any] = {}
    for k in (
        "YF_VIX", "YF_VIX_TERM_RATIO", "FRED_HY_OAS", "YF_HYG_IEF_RATIO",
        "FRED_US_CPI_YOY", "FRED_DFII10", "FRED_US_ICSA", "YF_USDKRW",
        "CNN_FEAR_GREED", "KALSHI_US_RECESSION_PROB", "ECOS_KR_PF_CP_SPREAD",
    ):
        if k in m_map:
            counter_snapshot[m_map[k]["name"]] = f"{m_map[k]['value']}{m_map[k].get('unit', '')}"

    checked: List[Dict[str, Any]] = []
    channels: Dict[str, List[float]] = {}

    for c in claims:
        stance = str(c.get("crowd_stance") or "NEUTRAL").upper()
        hype = int(c.get("hype_score") or 50)
        role = str(c.get("channel_role") or "narrative")
        cited = c.get("cited_metrics") or []

        channel = str(c.get("channel_key") or c.get("channel_name") or "unknown")
        stance_temps = channels.setdefault(channel, [])
        # 여론 온도 환산 (0=극단 공포, 50=중립, 100=극단 탐욕)
        if stance == "FEAR":
            stance_temps.append(max(5.0, 45.0 - hype * 0.42))
        elif stance == "GREED":
            stance_temps.append(min(95.0, 55.0 + hype * 0.42))
        else:
            stance_temps.append(50.0)

        if stance == "FEAR" and regime.hard_data_health >= 56.0 and regime.credit_stress_score < 48.0:
            verdict = "FALSE_PANIC"
            reason = (
                f"공포 조장 성향(Hype {hype})이나 하드 데이터 건전성 {regime.hard_data_health:.0f}/100, "
                f"신용 스트레스 {regime.credit_stress_score:.0f}/100로 실물·신용 이상 징후 미확인"
            )
        elif stance == "GREED" and (regime.hard_data_health < 45.0 or regime.leading_score < -15.0):
            verdict = "HYPE_WARNING"
            reason = (
                f"낙관 과열(Hype {hype})이나 선행지표({regime.leading_score:+.0f}) 및 "
                f"하드 데이터 건전성({regime.hard_data_health:.0f}/100)은 둔화 경고 중"
            )
        elif role != "primary" and hype >= 72 and not cited:
            verdict = "HYPE_WARNING"
            reason = f"구체적 거시 지표 인용 없이 자극적 표현 집중(Hype {hype}) — 여론 선동 주의"
        else:
            # 방향 일치나 채널 등급만으로 개별 발언의 사실 여부를 확정할 수 없다.
            verdict = "UNVERIFIED"
            reason = review_reason(c)

        checked.append(
            {
                **c,
                "verdict": verdict,
                "verdict_reason": reason,
                "counter_data": counter_snapshot,
            }
        )

    means = [sum(values) / len(values) for values in channels.values()]
    crowd_temp = round(sum(means) / len(means), 1) if means else 50.0

    # 종합 선동 판독기 상태 (여론 온도 vs 하드 데이터 건전성 괴리)
    if crowd_temp <= 35.0 and regime.hard_data_health >= 56.0:
        div_label = "FALSE_PANIC"
    elif crowd_temp >= 68.0 and (regime.hard_data_health <= 46.0 or regime.leading_score <= -15.0):
        div_label = "HYPE_WARNING"
    else:
        div_label = "FACT_ALIGNED"

    return checked, crowd_temp, div_label
