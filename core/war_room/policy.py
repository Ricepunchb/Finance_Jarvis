# core/war_room/policy.py
"""미래전략실 모드 2·모드 3 통합 매매 정책 결정기 (Single Source of Truth).

실전 엔진(`engine.py`, `portfolio_agent.py`, `us_market/rebalance.py`)과
백테스트 시뮬레이터(`core/backtest/*`)가 모두 이 순수 정책 계산기를 공유한다.

연동 모드:
- "advisory" : 모드 1 (순수 자문·브리핑 전용 — 매매 정책 미적용)
- "shadow"   : 모드 2·3 섀도 검증 (실주문은 기존 그대로 집행, 가상 개입만 `war_room_shadow_log` 기록)
- "context"  : 모드 2 실전 활성 (AI 리밸런싱 컨텍스트·총노출 상한·발굴 섹터 틸트·국면전환 트리거)
- "guarded"  : 모드 2 + 모드 3 전면 활성 (선동 역발상 밸브·미국장 3-Sleeve 선제 SGOV·쇼크 Veto·이벤트 스탠드다운)
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from core.config import settings
from core.intel import db as intel_db
from core.war_room import db as wr_db
from core.war_room.models import DEFCON_LABELS_KO, REGIME_LABELS_KO, SHOCK_DOMAINS, VERDICT_LABELS_KO

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")

# 4계절 국면별 동적 종목 발굴(discovery) 섹터/테마 순풍·역풍 키워드 테이블
REGIME_SECTOR_TILTS: Dict[str, Dict[str, float]] = {
    "GOLDILOCKS": {
        "반도체": +0.05, "AI": +0.05, "전력": +0.04, "소프트웨어": +0.04, "성장": +0.03, "로봇": +0.03,
        "방산": +0.01, "인버스": -0.08,
    },
    "REFLATION": {
        "에너지": +0.05, "정유": +0.05, "조선": +0.05, "금융": +0.04, "은행": +0.04, "산업재": +0.04,
        "원자재": +0.04, "방산": +0.04, "반도체": +0.02, "바이오": -0.04, "적자": -0.06,
    },
    "STAGFLATION": {
        "금": +0.06, "채권": +0.05, "단기채": +0.06, "방산": +0.05, "필수소비재": +0.05, "통신": +0.04,
        "에너지": +0.04, "배당": +0.04, "바이오": -0.07, "게임": -0.06, "소프트웨어": -0.05, "2차전지": -0.06,
    },
    "DEFLATION": {
        "국고채": +0.07, "미국채": +0.07, "채권": +0.06, "배당": +0.05, "필수소비재": +0.04, "유틸리티": +0.04,
        "통신": +0.04, "금": +0.04, "경기민감": -0.06, "항공": -0.06, "화학": -0.05, "철강": -0.05,
    },
}

# 한국어 섹터/종목명과 나비효과 blocked_sectors 매칭용 키워드
_SECTOR_MATCH_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "고밸류 성장주": ("바이오", "소프트웨어", "게임", "테마", "2차전지", "AI"),
    "고PER 테마": ("바이오", "게임", "로봇", "우주", "테마"),
    "고베타 기술주": ("반도체", "AI", "소프트웨어", "테크", "나스닥", "NVDA", "TSLA", "PLTR"),
    "금융/리츠": ("은행", "증권", "금융", "리츠", "보험"),
    "피해 기업": (),
}

# 프로세스 내 경량 메모리 캐시 (30분 엔진 사이클에서 종목마다 DB를 반복 조회하지 않도록 5분 TTL)
_POLICY_CACHE: Dict[str, Tuple[float, "WarRoomTradingPolicy"]] = {}
_POLICY_CACHE_TTL_SEC = 300.0

MODE2 = ("macro_context", "gross_cap", "discovery_tilt", "regime_shift")
VETO_FEATURES = ("freeze", "shock_veto", "sector_veto", "event", "earnings")
MODE3 = ("sizing", "panic_accel", *VETO_FEATURES, "kr_exit", "us_exit", "income_parking")
LIVE_PROMOTABLE_FEATURES = ("event", "sizing")
_VETO_RULE_TO_FEATURE: Dict[str, str] = {
    "DEFCON1_FREEZE": "freeze",
    "VIX_PANIC_FREEZE": "freeze",
    "SHOCK_VETO": "shock_veto",
    "BLOCKED_SECTOR_VETO": "sector_veto",
    "PRE_EVENT_STANDDOWN": "event",
    "EARNINGS_STANDDOWN": "earnings",
}


def feature_modes(mode: str, *, allow_live_overrides: bool = True) -> dict[str, str]:
    """Resolve effective feature states; WAR_ROOM_FEATURE_MODES alone cannot enable live trading."""
    live_overrides = (
        set(getattr(settings, "WAR_ROOM_LIVE_FEATURES", []) or []) & set(LIVE_PROMOTABLE_FEATURES)
        if allow_live_overrides
        else set()
    )
    modes = {}
    for feature in (*MODE2, *MODE3):
        value = "off"
        if mode == "shadow":
            if feature in live_overrides:
                value = "live"
            else:
                value = settings.WAR_ROOM_FEATURE_MODES.get(feature, "shadow")
        elif mode == "guarded" or (mode == "context" and feature in MODE2):
            value = "live"
        modes[feature] = value
    return modes


@dataclass(frozen=True)
class SignalPolicyOverlay:
    """실시간 시그널 엔진(`signal_engine.decide`)에 전달할 순수 정책 오버레이."""

    swing_buy_threshold: float = 0.50
    buy_size_mult: float = 1.0
    onboarding_budget_mult: float = 1.0
    onboarding_days_mult: float = 1.0
    buy_vetoed: bool = False
    veto_rule: str = ""
    veto_reason: str = ""
    active_features: Tuple[str, ...] = ()

    def onboarding_days_override(self, base_days: int) -> Optional[int]:
        if self.onboarding_days_mult == 1.0:
            return None
        return max(1, int(round(base_days * self.onboarding_days_mult)))

    def same_decision_params(self, other: "SignalPolicyOverlay") -> bool:
        return (
            self.swing_buy_threshold == other.swing_buy_threshold
            and self.buy_size_mult == other.buy_size_mult
            and self.onboarding_budget_mult == other.onboarding_budget_mult
            and self.onboarding_days_mult == other.onboarding_days_mult
            and self.buy_vetoed == other.buy_vetoed
        )


@dataclass
class WarRoomTradingPolicy:
    """미래전략실 보고서에서 도출된 계좌 맞춤형 모드 2·3 실행 정책."""

    integration_mode: str = "advisory"       # advisory | shadow | context | guarded
    is_active_mode2: bool = False
    is_active_mode3: bool = False
    is_shadow: bool = False
    is_stale: bool = True
    modes: dict[str, str] = field(default_factory=dict)

    briefing_id: Optional[int] = None
    briefing_age_hours: float = 999.0
    defcon_level: int = 4
    current_regime: str = "GOLDILOCKS"
    predicted_regime: str = "GOLDILOCKS"
    transition_probability: float = 0.5
    hype_divergence_label: str = "FACT_ALIGNED"
    hard_data_health: float = 50.0
    credit_stress_score: float = 25.0
    vix_value: Optional[float] = None
    hy_oas_value: Optional[float] = None
    hyg_ief_z: Optional[float] = None
    usdjpy_5d_chg: Optional[float] = None
    usdkrw_5d_chg: Optional[float] = None
    vix_panic_freeze: bool = False

    # --- 모드 2 (AI 포트폴리오 & 종목 발굴) ---
    macro_context_text: str = ""
    gross_equity_cap: float = 1.0            # 공격형(비방어) 주식 총합 상한
    discovery_sector_tilts: Dict[str, float] = field(default_factory=dict)
    rebalance_shift_recommended: bool = False
    rebalance_shift_reason: str = ""

    # --- 모드 3 (실시간 매매 엔진 4대 가드레일 + Dense Sizing) ---
    # 3-1. 선동 판독기 역발상 밸브
    swing_buy_threshold: float = 0.50        # 평시 0.50 -> 과열/경계 시 상향
    buy_size_mult: float = 1.0               # 신규 스윙 매수 크기 배수 (1.0 -> 0.75 -> 0.50 -> 0.0)
    onboarding_budget_mult: float = 1.0      # 가짜 패닉 시 ISA 적립 가속 (1.4x)
    onboarding_days_mult: float = 1.0        # 과열 경보 시 분할 진입 기간 연장 (2.0x)
    uptrend_sell_ratio_kr: float = 0.50      # 국내 상승추세 트레일링 분할 익절 비율
    core_trailing_sell_ratio_us: float = 0.15  # 미국장 코어 분할 익절 비율

    # 3-2. 미국장 3-Sleeve 인컴 슬리브 선제 SGOV 대피
    us_income_budget_scale: float = 1.0      # 1.0(평시) | 0.5(주의/절반 대피) | 0.0(전량 SGOV 대피)
    us_force_defensive_income: bool = False  # True 시 브레드스 무너지기 전이라도 인컴 전량 SGOV 파킹
    us_evac_reason: str = ""

    # 3-3. 검증된 STRUCTURAL_SHOCK 나비효과 매수 Veto
    shock_veto_symbols: Set[str] = field(default_factory=set)
    shock_veto_reasons: Dict[str, str] = field(default_factory=dict)
    blocked_sectors: List[str] = field(default_factory=list)

    # 3-4. 이벤트 캘린더 D-Day 폭풍 전야 스탠드다운
    pre_event_standdown: bool = False
    standdown_reason: str = ""
    standdown_symbols: Set[str] = field(default_factory=set)  # 개별 실적 발표 직전 종목

    def is_symbol_buy_vetoed(
        self, symbol: str, symbol_name: str = "", *, is_defensive: bool = False, is_accumulation: bool = False,
        features: tuple[str, ...] = VETO_FEATURES,
    ) -> Tuple[bool, str, str]:
        """단일 종목의 신규 매수 차단 여부와 (rule_name, reason)을 반환한다.

        방어 자산(국고채·금·SGOV 등)은 위기 시 오히려 매수해야 하므로 절대 차단하지 않는다.
        """
        if self.is_stale or is_defensive:
            return False, "", ""

        if self.is_shadow:
            features = tuple(k for k in features if self.modes.get(k) != "off")
        sym = (symbol or "").strip().upper()

        # 1. DEFCON 1 비상 또는 극단 공포 VIX>=35 (적립식 ISA 제외 공격적 신규 스윙 매수 전면 동결)
        if "freeze" in features and self.defcon_level <= 1 and not is_accumulation:
            return True, "DEFCON1_FREEZE", "DEFCON 1 시스템 위기 — 공격적 신규 매수 일시 동결"
        if "freeze" in features and self.vix_panic_freeze and not is_accumulation:
            vix_txt = f"{self.vix_value:.1f}" if self.vix_value is not None else "극단"
            return True, "VIX_PANIC_FREEZE", f"극단 변동성(VIX {vix_txt}) — 공격적 신규 스윙 매수 일시 동결"

        # 2. 구조적 쇼크 직접/나비효과 피해 종목 매수 Veto (48시간)
        if "shock_veto" in features and sym in self.shock_veto_symbols:
            return True, "SHOCK_VETO", self.shock_veto_reasons.get(sym, f"{sym} 구조적 쇼크 나비효과 매수 Veto")

        # 3. 피해 섹터 키워드 매칭 (DEFCON <= 2일 때만 보수적 차단)
        if "sector_veto" in features and self.defcon_level <= 2 and self.blocked_sectors and symbol_name and not is_accumulation:
            haystack = f"{sym} {symbol_name}".upper()
            for sec in self.blocked_sectors:
                for sec_key, kws in _SECTOR_MATCH_KEYWORDS.items():
                    if sec_key in sec and any(kw.upper() in haystack for kw in kws):
                        return True, "BLOCKED_SECTOR_VETO", f"DEFCON {self.defcon_level} 경계 섹터({sec}) 신규 매수 차단"

        # 4. 폭풍 전야 이벤트 스탠드다운 (FOMC·CPI·NFP 직전 12시간 — 적립식 ISA는 장기 적립 유지)
        if "event" in features and self.pre_event_standdown and not is_accumulation:
            return True, "PRE_EVENT_STANDDOWN", self.standdown_reason

        # 5. 개별 기업 대형 실적 발표 직전 스탠드다운
        if "earnings" in features and sym in self.standdown_symbols and not is_accumulation:
            return True, "EARNINGS_STANDDOWN", f"{sym} 분기 실적 발표 직전 — 결과 확인 후 진입 대기"

        return False, "", ""

    def is_feature_live(self, feature: str) -> bool:
        return (not self.is_stale) and (self.modes.get(feature) == "live")

    def _sizing_feature_key(self) -> Optional[str]:
        if self.swing_buy_threshold < 0.50 or self.onboarding_budget_mult > 1.0:
            return "panic_accel"
        if (
            self.swing_buy_threshold > 0.50
            or self.buy_size_mult < 1.0
            or self.onboarding_budget_mult < 1.0
            or self.onboarding_days_mult > 1.0
        ):
            return "sizing"
        return None

    def _build_signal_overlay(
        self,
        symbol: str,
        symbol_name: str = "",
        *,
        allowed_states: Tuple[str, ...],
        is_defensive: bool = False,
        is_accumulation: bool = False,
    ) -> SignalPolicyOverlay:
        if self.is_stale:
            return SignalPolicyOverlay()
        veto_feats = tuple(f for f in VETO_FEATURES if self.modes.get(f) in allowed_states)
        if veto_feats:
            vetoed, veto_rule, veto_reason = self.is_symbol_buy_vetoed(
                symbol,
                symbol_name,
                is_defensive=is_defensive,
                is_accumulation=is_accumulation,
                features=veto_feats,
            )
        else:
            vetoed, veto_rule, veto_reason = False, "", ""
        sizing_key = self._sizing_feature_key()
        apply_sizing = bool(sizing_key and self.modes.get(sizing_key) in allowed_states)
        active: List[str] = []
        if vetoed:
            active.append(_VETO_RULE_TO_FEATURE.get(veto_rule, veto_rule))
        if apply_sizing and sizing_key:
            active.append(sizing_key)
        return SignalPolicyOverlay(
            swing_buy_threshold=self.swing_buy_threshold if apply_sizing else 0.50,
            buy_size_mult=self.buy_size_mult if apply_sizing else 1.0,
            onboarding_budget_mult=self.onboarding_budget_mult if apply_sizing else 1.0,
            onboarding_days_mult=self.onboarding_days_mult if apply_sizing else 1.0,
            buy_vetoed=vetoed,
            veto_rule=veto_rule,
            veto_reason=veto_reason,
            active_features=tuple(active),
        )

    def live_signal_overlay(
        self,
        symbol: str,
        symbol_name: str = "",
        *,
        is_defensive: bool = False,
        is_accumulation: bool = False,
    ) -> SignalPolicyOverlay:
        return self._build_signal_overlay(
            symbol,
            symbol_name,
            allowed_states=("live",),
            is_defensive=is_defensive,
            is_accumulation=is_accumulation,
        )

    def shadow_signal_overlay(
        self,
        symbol: str,
        symbol_name: str = "",
        *,
        is_defensive: bool = False,
        is_accumulation: bool = False,
    ) -> SignalPolicyOverlay:
        return self._build_signal_overlay(
            symbol,
            symbol_name,
            allowed_states=("live", "shadow"),
            is_defensive=is_defensive,
            is_accumulation=is_accumulation,
        )


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int) -> int:
    f = _safe_float(val, None)
    return int(round(f)) if f is not None else default


def _resolve_integration_mode(override: Optional[str] = None) -> str:
    mode = (override or getattr(settings, "WAR_ROOM_INTEGRATION_MODE", "shadow") or "advisory").strip().lower()
    if mode not in ("advisory", "shadow", "context", "guarded"):
        return "advisory"
    return mode


def _check_pre_event_standdown(
    calendar_events: List[Dict[str, Any]],
    *,
    standdown_hours: float = 12.0,
    now_dt: Optional[datetime] = None,
) -> Tuple[bool, str, Set[str]]:
    """HIGH 중요도 거시 이벤트(FOMC/CPI/NFP/금통위) 및 대형 실적 발표 직전 윈도우를 감지한다."""
    now_kst = now_dt or datetime.now(tz=KST)
    today = now_kst.date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    is_us_dst = now_kst.astimezone(ZoneInfo("America/New_York")).dst() != timedelta(0)

    macro_standdown = False
    macro_reason = ""
    earnings_syms: Set[str] = set()

    for ev in calendar_events:
        if str(ev.get("importance") or "").upper() != "HIGH":
            continue
        ev_date_str = str(ev.get("event_date") or "")[:10]
        if not ev_date_str:
            continue
        try:
            ev_d = datetime.strptime(ev_date_str, "%Y-%m-%d").date()
        except ValueError:
            continue

        cat = str(ev.get("category") or "").upper()
        title = str(ev.get("title") or "")

        if cat == "EARNINGS":
            if ev_d in (today, tomorrow):
                # event_key: "earn:NVDA:2026-12-10"
                parts = str(ev.get("event_key") or "").split(":")
                if len(parts) >= 2 and parts[1]:
                    sym = parts[1].upper().replace(".KS", "").replace(".KQ", "")
                    earnings_syms.add(sym)
            continue

        # 거시 핵심 이벤트 (FOMC·CPI·PCE·NFP·금통위): 발표 직전만 차단(발표 후/익일 새벽 누락 방지)
        if not macro_standdown and cat in ("CENTRAL_BANK", "INFLATION", "LABOR"):
            region = str(ev.get("region") or "US").upper()
            if region == "US":
                if cat == "CENTRAL_BANK":
                    # FOMC는 익일 03:00~04:00 KST 발표 -> 당일 오후 ~ 익일 03:59 KST까지 유지
                    start_h = max(9, 24 - int(standdown_hours))
                    if (ev_d == today and now_kst.hour >= start_h) or (ev_d == yesterday and now_kst.hour < 4):
                        macro_standdown = True
                        macro_reason = f"폭풍 전야 스탠드다운: 미국 FOMC({title}) 발표 직전"
                else:
                    # 미국 CPI/PCE/NFP: 서머타임 21:30 KST, 동절기 22:30 KST 발표 -> 발표 직후 즉시 해제
                    release_h = 21 if is_us_dst else 22
                    start_h = max(9, release_h - int(standdown_hours))
                    if ev_d == today and start_h <= now_kst.hour <= release_h and not (now_kst.hour == release_h and now_kst.minute >= 30):
                        macro_standdown = True
                        macro_reason = f"폭풍 전야 스탠드다운: 금일 미국 핵심 이벤트({title}) 발표 직전"
            elif region == "KR":
                # 한국 금통위는 10:00 KST 발표 -> 전일 14시 이후 또는 당일 10시 이전
                if (ev_d == today and now_kst.hour < 11) or (ev_d == tomorrow and now_kst.hour >= 14):
                    macro_standdown = True
                    macro_reason = f"폭풍 전야 스탠드다운: 한국 핵심 이벤트({title}) 발표 직전"

    return macro_standdown, macro_reason, earnings_syms


def compute_war_room_policy(
    briefing: Optional[Dict[str, Any]],
    *,
    metrics: Optional[List[Dict[str, Any]]] = None,
    recent_shocks: Optional[List[Dict[str, Any]]] = None,
    calendar_events: Optional[List[Dict[str, Any]]] = None,
    integration_mode: Optional[str] = None,
    profile_type: str = "kr_swing",  # "isa_accumulation" | "kr_swing" | "us_3sleeve"
    now_ts: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    review_only: bool = False,
) -> WarRoomTradingPolicy:
    """미래전략실 스냅샷으로부터 결정론적 모드 2·3 매매 정책을 산출하는 순수 함수."""
    mode = "shadow" if review_only else _resolve_integration_mode(integration_mode)
    ts_now = now_ts if now_ts is not None else time.time()

    policy = WarRoomTradingPolicy(
        integration_mode=mode,
        modes=feature_modes(mode, allow_live_overrides=not review_only),
        is_active_mode2=mode in ("context", "guarded"),
        is_active_mode3=(mode == "guarded"),
        is_shadow=(mode == "shadow"),
    )
    if mode == "advisory" or not briefing:
        return policy

    created_at = _safe_float(briefing.get("created_at"), 0.0) or 0.0
    age_hours = (ts_now - created_at) / 3600.0 if created_at > 0 else 999.0
    max_stale_h = _safe_float(getattr(settings, "WAR_ROOM_STALE_MAX_HOURS", 48.0), 48.0) or 48.0
    policy.briefing_id = briefing.get("id")
    policy.briefing_age_hours = round(age_hours, 2)
    if age_hours > max_stale_h or age_hours < -24.0:
        policy.is_stale = True
        return policy

    policy.is_stale = False
    defcon = max(1, min(5, _safe_int(briefing.get("defcon_level"), 4)))
    cur_reg = str(briefing.get("current_regime") or "GOLDILOCKS")
    pred_reg = str(briefing.get("predicted_regime") or cur_reg)
    prob = max(0.0, min(1.0, _safe_float(briefing.get("transition_probability"), 0.5) or 0.5))
    hype_div = str(briefing.get("hype_divergence_label") or "FACT_ALIGNED")
    hard_health = max(0.0, min(100.0, _safe_float(briefing.get("hard_data_health"), 50.0) or 50.0))
    credit_stress = max(0.0, min(100.0, _safe_float(briefing.get("credit_stress_score"), 25.0) or 25.0))

    policy.defcon_level = defcon
    policy.current_regime = cur_reg
    policy.predicted_regime = pred_reg
    policy.transition_probability = prob
    policy.hype_divergence_label = hype_div
    policy.hard_data_health = hard_health
    policy.credit_stress_score = credit_stress

    # 핵심 시장 스트레스 수치 추출 (metrics 우선, 없으면 briefing snapshot — NaN/Inf/비정상 타입 안전 차단)
    m_map = {str(m["series_id"]): m for m in (metrics or []) if isinstance(m, dict) and m.get("series_id")}
    raw_detail = briefing.get("regime_detail")
    snap = (raw_detail.get("metrics_snapshot") if isinstance(raw_detail, dict) else None) or {}
    vix = _safe_float(m_map["YF_VIX"].get("value")) if "YF_VIX" in m_map else _safe_float(snap.get("vix"))
    if vix is not None and vix < 0:
        vix = None
    hy_oas = _safe_float(m_map["FRED_HY_OAS"].get("value")) if "FRED_HY_OAS" in m_map else _safe_float(snap.get("hy_oas"))
    if hy_oas is not None and hy_oas < 0:
        hy_oas = None
    hyg_ief_z = _safe_float(m_map["YF_HYG_IEF_RATIO"].get("z_score")) if "YF_HYG_IEF_RATIO" in m_map else _safe_float(snap.get("hyg_ief_z"))
    usdjpy_chg = _safe_float(m_map["YF_USDJPY"].get("change_pct")) if "YF_USDJPY" in m_map else None
    usdkrw_chg = _safe_float(m_map["YF_USDKRW"].get("change_pct")) if "YF_USDKRW" in m_map else None
    policy.vix_value = vix
    policy.hy_oas_value = hy_oas
    policy.hyg_ief_z = hyg_ief_z
    policy.usdjpy_5d_chg = usdjpy_chg
    policy.usdkrw_5d_chg = usdkrw_chg

    # === [모드 2] 리밸런싱 컨텍스트 · 총노출 상한 · 발굴 섹터 틸트 · 국면전환 트리거 ===
    cap_d3 = float(getattr(settings, "WAR_ROOM_GROSS_CAP_DEFCON3", 0.85))
    cap_d2 = float(getattr(settings, "WAR_ROOM_GROSS_CAP_DEFCON2", 0.65))
    cap_d1 = float(getattr(settings, "WAR_ROOM_GROSS_CAP_DEFCON1", 0.50))
    if defcon <= 1:
        policy.gross_equity_cap = cap_d1
    elif defcon == 2:
        policy.gross_equity_cap = cap_d2
    elif defcon == 3:
        policy.gross_equity_cap = cap_d3
    else:
        policy.gross_equity_cap = 1.0

    # 발굴 섹터 틸트: 예상 국면(60%) + 현재 국면(40%) 혼합 + 관세청 대만/대미 수출 모멘텀 보정
    tilts: Dict[str, float] = {}
    for reg, w in ((cur_reg, 0.4), (pred_reg, 0.6)):
        for kw, delta in REGIME_SECTOR_TILTS.get(reg, {}).items():
            tilts[kw] = round(tilts.get(kw, 0.0) + delta * w, 4)
    tw_exp = m_map.get("CUSTOMS_KR_EXPORT_TW_YOY")
    tw_exp_val = _safe_float(tw_exp.get("value")) if tw_exp else None
    if tw_exp_val is not None and tw_exp_val >= 20.0:
        tilts["반도체"] = round(min(0.08, tilts.get("반도체", 0.0) + 0.03), 4)
        tilts["전력"] = round(min(0.08, tilts.get("전력", 0.0) + 0.02), 4)
    policy.discovery_sector_tilts = tilts

    # 국면 전환 트리거 판단
    if defcon <= 2:
        policy.rebalance_shift_recommended = True
        policy.rebalance_shift_reason = f"미래전략실 {DEFCON_LABELS_KO.get(defcon, f'DEFCON {defcon}')} 경계 발령 — 방어 비중 재검토"
    elif cur_reg != pred_reg and prob >= 0.60 and pred_reg in ("STAGFLATION", "DEFLATION"):
        policy.rebalance_shift_recommended = True
        policy.rebalance_shift_reason = (
            f"미래전략실 국면 악화 전환 예고 ({REGIME_LABELS_KO.get(cur_reg, cur_reg)} -> "
            f"{REGIME_LABELS_KO.get(pred_reg, pred_reg)}, 확률 {prob:.0%})"
        )

    # 리밸런싱 LLM용 고밀도 전략 컨텍스트 포맷
    export_line = ""
    if "CUSTOMS_KR_EXPORT_10D_YOY" in m_map:
        c_exp = m_map["CUSTOMS_KR_EXPORT_10D_YOY"]
        c_val = _safe_float(c_exp.get("value"))
        if c_val is not None:
            export_line = f"\n- 관세청 10일 수출 잠정치: YoY {c_val:+.1f}% ({c_exp.get('note', '')})"
    elif "ECOS_KR_EXPORT_YOY" in m_map:
        e_exp = m_map["ECOS_KR_EXPORT_YOY"]
        e_val = _safe_float(e_exp.get("value"))
        if e_val is not None:
            export_line = f"\n- 한은 ECOS 월간 수출: YoY {e_val:+.1f}%"

    butterflies = briefing.get("butterfly_impacts") or []
    bf_text = "\n".join(f"  · {b}" for b in butterflies[:3]) if butterflies else "  · 특이 구조 쇼크 없음"
    policy.macro_context_text = (
        f"[미래전략실 공식 거시 진단 (DEFCON {defcon})]\n"
        f"- 현재 국면: {REGIME_LABELS_KO.get(cur_reg, cur_reg)} | 1~2분기 예상: {REGIME_LABELS_KO.get(pred_reg, pred_reg)} (확률 {prob:.0%})\n"
        f"- 하드 데이터 건전성: {hard_health:.0f}/100 | 신용 스트레스: {credit_stress:.0f}/100 | 여론 판독: {VERDICT_LABELS_KO.get(hype_div, hype_div)}\n"
        f"- 권장 공격형 주식 총량 상한: {policy.gross_equity_cap:.0%} (나머지는 현금 또는 방어 자산 권장){export_line}\n"
        f"- 핵심 진단: {briefing.get('executive_summary', '')}\n"
        f"- 예상 나비효과:\n{bf_text}"
    )

    # === [모드 3-1] 선동 판독기 역발상 밸브 + DEFCON 기반 동적 파라미터 (3Y IS/OOS 최적화 반영) ===
    base_sell_ratio = float(getattr(settings, "WAR_ROOM_BASE_UPTREND_SELL_RATIO", 0.40))
    stress_th = float(getattr(settings, "WAR_ROOM_STRESS_BUY_THRESHOLD", 0.62))
    stress_sell_ratio = float(getattr(settings, "WAR_ROOM_STRESS_UPTREND_SELL_RATIO", 0.70))
    stress_size_mult = float(getattr(settings, "WAR_ROOM_STRESS_BUY_SIZE_MULT", 0.50))
    stress_us_core_sell = float(getattr(settings, "WAR_ROOM_US_STRESS_CORE_SELL_RATIO", 0.20))
    fp_mult = float(getattr(settings, "WAR_ROOM_FALSE_PANIC_ONBOARDING_MULT", 1.4))
    hype_days_mult = float(getattr(settings, "WAR_ROOM_HYPE_ONBOARDING_DAYS_MULT", 2.0))
    vix_th_us = float(getattr(settings, "WAR_ROOM_US_MACRO_VIX_DEFENSIVE", 28.0))
    vix_th_kr = float(getattr(settings, "WAR_ROOM_KR_MACRO_VIX_STRESS", 28.0))
    vix_freeze_th = float(getattr(settings, "WAR_ROOM_VIX_PANIC_FREEZE", 35.0))
    hy_th = float(getattr(settings, "WAR_ROOM_US_MACRO_HY_OAS_DEFENSIVE", 4.5))
    us_hy_z_th = float(getattr(settings, "WAR_ROOM_US_MACRO_HY_Z_DEFENSIVE", -2.2))
    kr_hy_z_th = float(getattr(settings, "WAR_ROOM_KR_MACRO_HY_Z_STRESS", -2.0))
    kr_fx_th = float(getattr(settings, "WAR_ROOM_KR_MACRO_USDKRW_5D_STRESS", 2.5))
    stress_inc_scale = float(getattr(settings, "WAR_ROOM_US_STRESS_INCOME_SCALE", 0.50))

    is_us_profile = profile_type in ("us_3sleeve", "us_core_sgov")
    policy.uptrend_sell_ratio_kr = base_sell_ratio
    policy.vix_panic_freeze = bool(policy.vix_value is not None and policy.vix_value >= vix_freeze_th)
    macro_vix_stress_us = bool(policy.vix_value is not None and policy.vix_value >= vix_th_us)
    macro_vix_stress_kr = bool(policy.vix_value is not None and policy.vix_value >= vix_th_kr)
    macro_vix_stress = macro_vix_stress_us if is_us_profile else macro_vix_stress_kr
    macro_hy_stress = bool(
        (policy.hy_oas_value is not None and policy.hy_oas_value >= hy_th)
        or (policy.hyg_ief_z is not None and policy.hyg_ief_z <= (us_hy_z_th if is_us_profile else kr_hy_z_th))
    )
    macro_jpy_stress = bool(policy.usdjpy_5d_chg is not None and policy.usdjpy_5d_chg <= -3.5)
    macro_krw_stress = bool((not is_us_profile) and policy.usdkrw_5d_chg is not None and policy.usdkrw_5d_chg >= kr_fx_th)
    any_profile_macro_stress = (
        (macro_vix_stress_us or macro_hy_stress or macro_jpy_stress)
        if is_us_profile
        else (macro_vix_stress_kr or macro_hy_stress or macro_krw_stress)
    )

    if hype_div == "FALSE_PANIC" and defcon >= 4 and not any_profile_macro_stress:
        # 여론만 공포, 하드 데이터 견조 -> 적립식 분할 매집 가속
        policy.onboarding_budget_mult = fp_mult if profile_type == "isa_accumulation" else 1.15
        policy.swing_buy_threshold = 0.48
        policy.buy_size_mult = 1.0
    elif hype_div == "HYPE_WARNING" or defcon <= 2 or any_profile_macro_stress:
        # 여론 과열 또는 시장별 VIX / 신용 / 환율 스트레스 / DEFCON<=2 -> 문턱 0.62, 국장 익절 70%, 미장 코어 익절 20%, 크기 50%
        policy.swing_buy_threshold = stress_th
        policy.onboarding_days_mult = hype_days_mult
        policy.onboarding_budget_mult = 0.65
        policy.uptrend_sell_ratio_kr = stress_sell_ratio
        policy.core_trailing_sell_ratio_us = stress_us_core_sell
        policy.buy_size_mult = stress_size_mult if (defcon <= 2 or any_profile_macro_stress) else 0.75
    elif defcon == 3:
        policy.swing_buy_threshold = round((0.50 + stress_th) / 2.0, 2)
        policy.buy_size_mult = 0.80
        policy.uptrend_sell_ratio_kr = round((base_sell_ratio + stress_sell_ratio) / 2.0, 2)

    # === [모드 3-2] 미국장 3-Sleeve 인컴 슬리브 선제 SGOV 대피 (3Y IS/OOS 계단식 최적화) ===
    us_hy_stress = bool(
        (policy.hy_oas_value is not None and policy.hy_oas_value >= hy_th)
        or (policy.hyg_ief_z is not None and policy.hyg_ief_z <= us_hy_z_th)
    )
    if profile_type == "us_core_sgov":
        policy.us_income_budget_scale = 1.0  # No Income allocation to evacuate.
    elif defcon <= 2:
        policy.us_income_budget_scale = 0.0
        policy.us_force_defensive_income = True
        policy.us_evac_reason = f"미래전략실 DEFCON {defcon} 선제 전량 SGOV 대피 (코어 65% 보존)"
    elif macro_vix_stress_us or us_hy_stress or macro_jpy_stress or (defcon == 3 and (hype_div == "HYPE_WARNING" or credit_stress >= 48.0)):
        policy.us_income_budget_scale = stress_inc_scale
        reasons = []
        if macro_vix_stress_us and policy.vix_value is not None:
            reasons.append(f"VIX {policy.vix_value:.1f}>={vix_th_us:.0f}")
        if policy.hy_oas_value is not None and policy.hy_oas_value >= hy_th:
            reasons.append(f"HY OAS {policy.hy_oas_value:.2f}%p>={hy_th:.1f}")
        elif policy.hyg_ief_z is not None and policy.hyg_ief_z <= us_hy_z_th:
            reasons.append(f"HYG/IEF Z {policy.hyg_ief_z:.2f}<={us_hy_z_th:.1f}")
        if macro_jpy_stress and policy.usdjpy_5d_chg is not None:
            reasons.append(f"엔캐리 급변({policy.usdjpy_5d_chg:+.1f}%)")
        if not reasons:
            reasons.append(f"DEFCON {defcon} / {hype_div}")
        policy.us_evac_reason = f"미래전략실 선제 인컴 {stress_inc_scale:.0%} 축소·SGOV 파킹 ({', '.join(reasons)})"

    # === [모드 3-3] 검증된 STRUCTURAL_SHOCK 나비효과 피해 종목 매수 Veto ===
    veto_cutoff = ts_now - float(getattr(settings, "WAR_ROOM_SHOCK_VETO_HOURS", 48.0)) * 3600.0
    policy.blocked_sectors = list(briefing.get("blocked_sectors") or [])
    for ev in (recent_shocks or []):
        if not isinstance(ev, dict) or str(ev.get("verdict") or "") != "STRUCTURAL_SHOCK":
            continue
        pub = _safe_float(ev.get("published_at"), 0.0) or 0.0
        if pub < veto_cutoff or (review_only and pub > ts_now):
            continue
        dom_ko = SHOCK_DOMAINS.get(str(ev.get("domain") or ""), str(ev.get("domain") or ""))
        for sym in (ev.get("affected_symbols") or []):
            clean = str(sym).strip().upper()
            if clean:
                policy.shock_veto_symbols.add(clean)
                policy.shock_veto_reasons[clean] = f"[{dom_ko}] 구조적 쇼크 Veto: {str(ev.get('title') or '')[:60]}"

    # === [모드 3-4] 이벤트 캘린더 D-Day 폭풍 전야 스탠드다운 ===
    sd_hours = float(getattr(settings, "WAR_ROOM_PRE_EVENT_STANDDOWN_HOURS", 12.0))
    pre_sd, sd_reason, earn_syms = _check_pre_event_standdown(
        calendar_events or [], standdown_hours=sd_hours, now_dt=now_dt
    )
    policy.pre_event_standdown = pre_sd
    policy.standdown_reason = sd_reason
    policy.standdown_symbols = earn_syms

    if policy.is_shadow and not review_only:
        # Only remove disabled simulations. Do not modify live policy parameters.
        disabled = {key for key, value in policy.modes.items() if value == "off"}
        if "macro_context" in disabled:
            policy.macro_context_text = ""
        if "gross_cap" in disabled:
            policy.gross_equity_cap = 1.0
        if "discovery_tilt" in disabled:
            policy.discovery_sector_tilts = {}
        if "regime_shift" in disabled:
            policy.rebalance_shift_recommended = False
        if "income_parking" in disabled:
            policy.us_income_budget_scale = 1.0
            policy.us_force_defensive_income = False
        sizing = "panic_accel" if policy.swing_buy_threshold < 0.50 else "sizing"
        if sizing in disabled:
            policy.swing_buy_threshold = 0.50
            policy.buy_size_mult = policy.onboarding_budget_mult = policy.onboarding_days_mult = 1.0
    return policy


async def load_active_war_room_policy(
    *,
    profile_type: str = "kr_swing",
    db_path: Optional[str] = None,
    integration_mode: Optional[str] = None,
    use_cache: bool = True,
) -> WarRoomTradingPolicy:
    """공유 intel DB에서 최신 미래전략실 브리핑·쇼크·캘린더를 읽어 정책 객체를 반환한다 (5분 메모리 캐시)."""
    mode = _resolve_integration_mode(integration_mode)
    if not getattr(settings, "WAR_ROOM_ENABLED", True) or mode == "advisory":
        return WarRoomTradingPolicy(integration_mode=mode)

    cache_key = f"{db_path or 'default'}:{profile_type}:{mode}:{feature_modes(mode)}"
    if use_cache and cache_key in _POLICY_CACHE:
        cached_at, cached_pol = _POLICY_CACHE[cache_key]
        if (time.time() - cached_at) < _POLICY_CACHE_TTL_SEC:
            return cached_pol

    try:
        await wr_db.init_war_room_db(db_path)
        conn = await intel_db.get_intel_connection(db_path)
        try:
            briefing = await wr_db.get_latest_briefing(conn)
            metrics = await wr_db.get_latest_macro_metrics(conn)
            shocks = await wr_db.list_shock_events(conn, limit=25, lookback_days=3)
            cal = await wr_db.list_calendar_events(
                conn,
                start_date=(datetime.now(tz=KST).date() - timedelta(days=1)).isoformat(),
                limit=25,
            )
        finally:
            await conn.close()
        pol = compute_war_room_policy(
            briefing,
            metrics=metrics,
            recent_shocks=shocks,
            calendar_events=cal,
            integration_mode=mode,
            profile_type=profile_type,
        )
    except Exception as e:
        logger.debug(f"[war_room][policy] 정책 로드 실패(중립 폴백): {e}")
        pol = WarRoomTradingPolicy(integration_mode=mode)

    if use_cache:
        _POLICY_CACHE[cache_key] = (time.time(), pol)
    return pol


def clear_policy_cache() -> None:
    _POLICY_CACHE.clear()


async def log_war_room_shadow_event(
    *,
    profile: str,
    integration_mode: str,
    stage: str,
    rule_name: str,
    symbol: str,
    market: str,
    baseline_action: str,
    war_room_action: str,
    ref_price: Optional[float] = None,
    defcon_level: Optional[int] = None,
    regime: str = "",
    reason: str = "",
    db_path: Optional[str] = None,
) -> Optional[int]:
    """실거래 엔진 핫루프에서 예외를 절대 전파하지 않는 안전한 Shadow 감사 로거."""
    if integration_mode == "shadow" and stage == "MODE3_EXIT":
        if settings.WAR_ROOM_FEATURE_MODES.get("us_exit" if market == "US" else "kr_exit") == "off":
            return None
    try:
        await wr_db.init_war_room_db(db_path)
        conn = await intel_db.get_intel_connection(db_path)
        try:
            return await wr_db.record_shadow_event(
                conn,
                {
                    "profile": profile,
                    "integration_mode": integration_mode,
                    "stage": stage,
                    "rule_name": rule_name,
                    "symbol": symbol,
                    "market": market,
                    "baseline_action": baseline_action,
                    "war_room_action": war_room_action,
                    "ref_price": ref_price,
                    "defcon_level": defcon_level,
                    "regime": regime,
                    "reason": reason,
                },
            )
        finally:
            await conn.close()
    except Exception as e:
        logger.debug(f"[war_room][shadow] 감사 로그 기록 실패(무시): {e}")
        return None


def apply_war_room_discovery_tilt(
    entries: List[Dict[str, Any]],
    policy: WarRoomTradingPolicy,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """모드 2: 동적 종목 발굴 후보 점수에 미래전략실 탑다운 국면 섹터 순풍/역풍을 반영한다.

    Returns:
        (조정된 후보 목록 복사본, 변경된 항목 요약 리스트)
    """
    if policy.is_stale or not policy.discovery_sector_tilts or not entries:
        return list(entries), []

    adjusted: List[Dict[str, Any]] = []
    changes: List[Dict[str, Any]] = []

    for e in entries:
        item = dict(e)
        haystack = f"{item.get('symbol', '')} {item.get('name', '')} {item.get('theme', '')} {item.get('angle_label', '')}".upper()
        tilt_sum = 0.0
        matched_kws: List[str] = []
        for kw, delta in policy.discovery_sector_tilts.items():
            if kw.upper() in haystack:
                tilt_sum += delta
                matched_kws.append(f"{kw}({delta:+.2f})")
        # 과도한 편향 방지 클램프 [-0.08, +0.08]
        tilt_sum = max(-0.08, min(0.08, round(tilt_sum, 4)))

        if abs(tilt_sum) >= 0.01:
            old_score = float(item.get("score") or 0.0)
            new_score = round(max(0.0, min(1.0, old_score + tilt_sum)), 4)
            item["score"] = new_score
            item["war_room_tilt"] = tilt_sum
            thesis = list(item.get("thesis") or [])
            thesis.append(f"미래전략실 국면 보정 {tilt_sum:+.2f} ({', '.join(matched_kws[:2])})")
            item["thesis"] = thesis
            changes.append(
                {
                    "symbol": item.get("symbol", ""),
                    "name": item.get("name", ""),
                    "old_score": old_score,
                    "new_score": new_score,
                    "tilt": tilt_sum,
                    "matched": matched_kws[:2],
                }
            )
        adjusted.append(item)

    adjusted.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    return adjusted, changes


def summarize_shadow_audit(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Shadow 원장 이벤트들의 1주일 검증 성과 요약 KPI를 산출한다."""
    total = len(events)
    by_rule: Dict[str, int] = {}
    for e in events:
        rn = str(e.get("rule_name") or "OTHER")
        by_rule[rn] = by_rule.get(rn, 0) + 1

    evaluated = [e for e in events if e.get("eval_status") == "EVALUATED"]
    pending = [e for e in events if e.get("eval_status") == "PENDING"]
    info_only = [e for e in events if e.get("eval_status") == "INFO_ONLY"]
    hits = [e for e in evaluated if str(e.get("value_add_label") or "") in ("DEFENSE_HIT", "ACCEL_HIT")]
    misses = [e for e in evaluated if str(e.get("value_add_label") or "") == "OPPORTUNITY_MISS"]
    avg_blocked_ret = None
    blocked_rets = [
        float(e["forward_return_pct"])
        for e in evaluated
        if _safe_float(e.get("forward_return_pct")) is not None
        and any(k in str(e.get("rule_name") or "") for k in ("BLOCK", "VETO", "STANDDOWN", "FREEZE", "THRESHOLD"))
    ]
    if blocked_rets:
        avg_blocked_ret = round(sum(blocked_rets) / len(blocked_rets), 2)

    hit_rate = round(len(hits) / len(evaluated) * 100.0, 1) if evaluated else None
    return {
        "total_events": total,
        "evaluated": len(evaluated),
        "pending": len(pending),
        "info_only": len(info_only),
        "hits": len(hits),
        "misses": len(misses),
        "hit_rate_pct": hit_rate,
        "avg_blocked_forward_ret_pct": avg_blocked_ret,
        "by_rule": by_rule,
    }
