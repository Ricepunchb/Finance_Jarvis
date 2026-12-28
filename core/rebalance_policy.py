# core/rebalance_policy.py
"""리밸런싱 비대칭 2-트랙(DEFENSE vs OPPORTUNITY) 트리거 정책 순수 도메인 모듈.

설계 원칙 (Clean Architecture & SRP):
- I/O 없음, DB/네트워크/전역 시계(`time.time()`) 의존성 없음.
- 고주파 방어 경보(WAR_ROOM_SHIFT / NEWS_EVENT / DRIFT)와 저주파 기회 탐색(SCHEDULED / DISCOVERY)을
  명확히 분리해, 만석 계좌에서 단기 발굴 후보 때문에 보유 종목을 강제 퇴출하는 불균형을 차단한다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Optional

TriggerKind = Literal[
    "WAR_ROOM_SHIFT",
    "NEWS_EVENT",
    "DRIFT",
    "SCHEDULED",
    "DISCOVERY",
    "MANUAL",
    "RECHECK",
]
TriggerTrack = Literal["DEFENSE", "OPPORTUNITY"]

DEFENSE_TRIGGERS: frozenset[str] = frozenset({"WAR_ROOM_SHIFT", "NEWS_EVENT", "DRIFT"})
OPPORTUNITY_TRIGGERS: frozenset[str] = frozenset({"SCHEDULED", "DISCOVERY", "MANUAL", "RECHECK"})


@dataclass(frozen=True)
class PortfolioCapacity:
    active_symbol_count: int
    max_symbols: int
    cash_ratio: float
    min_slot_weight: float

    @property
    def has_open_slot(self) -> bool:
        return self.active_symbol_count < self.max_symbols

    @property
    def has_deployable_cash(self) -> bool:
        return self.cash_ratio >= self.min_slot_weight

    @property
    def can_add_without_eviction(self) -> bool:
        """기존 보유 종목을 퇴출하지 않고도 신규 편입 가능한 상태."""
        return self.has_open_slot and self.has_deployable_cash


@dataclass(frozen=True)
class TriggerGateResult:
    allowed: bool
    track: TriggerTrack
    reason: str


def classify_trigger(kind: str) -> TriggerTrack:
    """트리거 유형을 방어(DEFENSE) vs 기회(OPPORTUNITY) 트랙으로 분류한다."""
    if str(kind or "").strip().upper() in DEFENSE_TRIGGERS:
        return "DEFENSE"
    return "OPPORTUNITY"


def is_in_pre_market_window(
    dt: datetime,
    *,
    trading_day: bool,
    last_consolidated_day: Optional[str],
) -> bool:
    """KRX 거래일 장 시작 전(08:00~08:55 KST) 단일 실행 윈도우 여부."""
    if not trading_day:
        return False
    if not (dt.hour == 8 and 0 <= dt.minute <= 55):
        return False
    return last_consolidated_day != dt.strftime("%Y-%m-%d")


def is_periodic_due(
    *,
    now_ts: float,
    last_scheduled_ts: Optional[float],
    interval_days: int,
    margin_days: float = 0.5,
) -> bool:
    """정기 리밸런싱 주기 도래 여부. 장 전 윈도우 실행 시각 편차(분 단위)를 흡수할 수 있게 margin을 지원한다."""
    if last_scheduled_ts is None:
        return True
    effective_days = max(0.5, float(interval_days) - max(0.0, float(margin_days)))
    return (float(now_ts) - float(last_scheduled_ts)) >= effective_days * 86400.0


def evaluate_trigger_gate(
    *,
    kind: str,
    consolidation_mode: str,
    capacity: Optional[PortfolioCapacity] = None,
    require_open_slot_for_discovery: bool = True,
    has_matured_candidate: bool = True,
) -> TriggerGateResult:
    """비대칭 2-트랙 정책에 따라 트리거의 실행 허가 여부를 순수 판정한다."""
    normalized_kind = str(kind or "").strip().upper()
    mode = str(consolidation_mode or "immediate").strip().lower()
    track = classify_trigger(normalized_kind)

    if track == "DEFENSE":
        return TriggerGateResult(True, "DEFENSE", "방어 트랙 즉시 허용")

    if normalized_kind == "SCHEDULED":
        return TriggerGateResult(True, "OPPORTUNITY", "정기 리밸런싱 허용")

    if normalized_kind == "DISCOVERY":
        if not has_matured_candidate:
            return TriggerGateResult(
                False,
                "OPPORTUNITY",
                "숙성 기준(is_matured) 충족 발굴 후보 없음 — 정기 리밸런싱 이관",
            )
        if (
            require_open_slot_for_discovery
            and mode in ("pre_market_single", "weekly_pre_market")
        ):
            if capacity is None:
                return TriggerGateResult(
                    False,
                    "OPPORTUNITY",
                    "계좌 수용력 조회 불가 — 보수적 폴백으로 DISCOVERY 즉시 트리거 보류",
                )
            if not capacity.can_add_without_eviction:
                return TriggerGateResult(
                    False,
                    "OPPORTUNITY",
                    f"만석/여유현금 부족(슬롯 {capacity.active_symbol_count}/{capacity.max_symbols}, "
                    f"현금 {capacity.cash_ratio:.1%}) — DISCOVERY 즉시 트리거 보류, 정기 리밸런싱 이관",
                )
        return TriggerGateResult(True, "OPPORTUNITY", "여유 슬롯·숙성 후보 충족으로 DISCOVERY 허용")

    return TriggerGateResult(True, track, f"{normalized_kind or 'UNKNOWN'} 허용")


def should_expose_discovery_candidates(
    trigger_type: str,
    *,
    hide_on_defense: bool = True,
) -> bool:
    """보수적 B안: DEFENSE 트랙 검토 시 신규 발굴 후보 노출을 차단한다."""
    if hide_on_defense and classify_trigger(trigger_type) == "DEFENSE":
        return False
    return True
