# core/war_room/models.py
"""미래전략실(Strategic War Room) 공통 데이터 모델 및 상수 정의."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional

# 4계절 거시 국면 코드
RegimeQuadrant = Literal["GOLDILOCKS", "REFLATION", "STAGFLATION", "DEFLATION"]

# 지표 시간축 분류 (선행 / 동행 / 후행)
HorizonType = Literal["LEADING", "COINCIDENT", "LAGGING"]

# 출처 신뢰도 4계층 (Tier 0이 절대 기준점)
SourceTier = Literal[0, 1, 2, 3]

# 글로벌 7대 쇼크 도메인
SHOCK_DOMAINS: Dict[str, str] = {
    "GEOPOLITICS": "전쟁·지정학 분쟁",
    "SANCTIONS_TRADE": "경제 제재·관세·수출통제",
    "POLITICS_POLICY": "정치·정책·규제 이벤트",
    "CYBER_OUTAGE": "사이버보안·인프라 마비",
    "CORPORATE_SCANDAL": "기업인 사고·거버넌스 스캔들",
    "SYSTEMIC_CREDIT": "금융 시스템·유동성 발작",
    "FORCE_MAJEURE": "자연재해·물리적 공급망 쇼크",
}

REGIME_LABELS_KO: Dict[str, str] = {
    "GOLDILOCKS": "골디락스 (확장 · 물가 안정)",
    "REFLATION": "리플레이션 (성장 · 물가 상승/과열)",
    "STAGFLATION": "스태그플레이션 (둔화 · 물가 고착)",
    "DEFLATION": "경기침체 / 디플레이션 (둔화 · 물가 하락)",
}

DEFCON_LABELS_KO: Dict[int, str] = {
    5: "DEFCON 5 · 순항 (안정 확장)",
    4: "DEFCON 4 · 평시 관측 (일상 노이즈)",
    3: "DEFCON 3 · 변곡점 주의",
    2: "DEFCON 2 · 경계 (구조적 악화/쇼크)",
    1: "DEFCON 1 · 비상 (시스템 위기/블랙스완)",
}

VERDICT_LABELS_KO: Dict[str, str] = {
    "FACT_ALIGNED": "팩트 일치",
    "FALSE_PANIC": "가짜 패닉 (과민반응)",
    "HYPE_WARNING": "과장·선동 주의",
    "RHETORIC_NOISE": "수사적 블러핑",
    "STRUCTURAL_SHOCK": "실질적 구조 쇼크",
    "UNVERIFIED": "근거 미확인",
}


@dataclass
class MacroMetricPoint:
    series_id: str
    name: str
    region: str                   # "US" | "KR" | "GLOBAL"
    category: str                 # "GROWTH" | "INFLATION" | "LIQUIDITY" | "CREDIT" | "PLUMBING" | "LABOR" | "INTERNALS" | "SENTIMENT" | "MARKET" | "EARNINGS"
    horizon: HorizonType          # "LEADING" | "COINCIDENT" | "LAGGING"
    source: str                   # "yfinance" | "fred_csv" | "fred_api" | "bok_ecos" | "customs" | "fiscal_data" | "cftc" | "kalshi" | "cnn" | "defillama" | "nyfed" | "gpr" | "naver" | "dart" | "sec"
    source_tier: int = 0
    value: float = 0.0
    prev_value: Optional[float] = None
    change_pct: Optional[float] = None
    z_score: Optional[float] = None
    unit: str = ""
    as_of_date: str = ""
    signal: str = "NEUTRAL"       # "POSITIVE" | "NEUTRAL" | "WARNING" | "DANGER"
    note: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "series_id": self.series_id,
            "name": self.name,
            "region": self.region,
            "category": self.category,
            "horizon": self.horizon,
            "source": self.source,
            "source_tier": self.source_tier,
            "value": self.value,
            "prev_value": self.prev_value,
            "change_pct": self.change_pct,
            "z_score": self.z_score,
            "unit": self.unit,
            "as_of_date": self.as_of_date,
            "signal": self.signal,
            "note": self.note,
            "extra": self.extra,
        }


@dataclass
class RegimeAssessment:
    current_regime: RegimeQuadrant
    predicted_regime: RegimeQuadrant
    transition_probability: float          # 0.0 ~ 1.0
    growth_score: float                    # -100 ~ +100
    inflation_score: float                 # -100 ~ +100
    liquidity_score: float                 # -100 ~ +100
    credit_stress_score: float             # 0 ~ 100 (높을수록 신용 경색/공포)
    leading_score: float                   # -100 ~ +100 (향후 1~2분기 방향성)
    coincident_score: float                # -100 ~ +100 (현재 실물 체감)
    lagging_score: float                   # -100 ~ +100 (후행 확인 지표)
    hard_data_health: float                # 0 ~ 100 (높을수록 펀더멘털 견조)
    defcon_base: int                       # 하드 데이터 기반 기본 DEFCON (5~1)
    summary_ko: str = ""
    key_drivers: List[str] = field(default_factory=list)
    metrics_snapshot: Dict[str, Any] = field(default_factory=dict)
    internals_score: float = 0.0           # -100 ~ +100 (시장 내부 브레드스·크로스에셋 체력)
    positioning_score: float = 0.0         # -100 ~ +100 (포지셔닝·심리·불확실성, 양수=탐욕/쏠림, 음수=공포/위축)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "current_regime": self.current_regime,
            "current_regime_ko": REGIME_LABELS_KO.get(self.current_regime, self.current_regime),
            "predicted_regime": self.predicted_regime,
            "predicted_regime_ko": REGIME_LABELS_KO.get(self.predicted_regime, self.predicted_regime),
            "transition_probability": round(self.transition_probability, 3),
            "growth_score": round(self.growth_score, 1),
            "inflation_score": round(self.inflation_score, 1),
            "liquidity_score": round(self.liquidity_score, 1),
            "credit_stress_score": round(self.credit_stress_score, 1),
            "leading_score": round(self.leading_score, 1),
            "coincident_score": round(self.coincident_score, 1),
            "lagging_score": round(self.lagging_score, 1),
            "hard_data_health": round(self.hard_data_health, 1),
            "defcon_base": self.defcon_base,
            "internals_score": round(self.internals_score, 1),
            "positioning_score": round(self.positioning_score, 1),
            "summary_ko": self.summary_ko,
            "key_drivers": self.key_drivers,
            "metrics_snapshot": self.metrics_snapshot,
        }


@dataclass
class ShockEventItem:
    event_id: str
    domain: str                            # SHOCK_DOMAINS 키
    title: str
    summary: str
    source: str
    source_tier: int
    url: str
    published_at: float
    severity_score: int = 50               # 0~100
    market_z_score: float = 0.0            # 동반 자산 반응 강도
    verdict: str = "UNVERIFIED"            # VERDICT_LABELS_KO 키
    verdict_reason: str = ""
    butterfly_chain: List[str] = field(default_factory=list)
    affected_sectors: List[str] = field(default_factory=list)
    affected_symbols: List[str] = field(default_factory=list)
    raw_json: Dict[str, Any] = field(default_factory=dict)
