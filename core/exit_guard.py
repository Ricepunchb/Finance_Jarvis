# core/exit_guard.py
"""개별 포지션 손절/트레일링익절 판단. 순수 함수 — I/O 없음, 주문 생성도 안 한다
(core/rebalancer.py와 동일한 설계: "결정"과 "주문으로 변환"을 분리).

signal_engine.decide()와는 별개의, 의도적으로 우회하는 경로다 — 밴드/시그널/쿨다운과
협상하지 않는다. 손절은 손실을 줄이는 강제청산이므로 신규 재량매매를 막기 위한
쿨다운/일일손실한도 게이트보다 먼저(그리고 무관하게) 평가되어야 한다.
"""
from dataclasses import dataclass
from typing import Optional

from core.config import settings


@dataclass
class ExitDecision:
    reason: str  # "STOP_LOSS" | "TRAILING_TAKE_PROFIT"
    sell_ratio: float = 1.0  # 1.0: 전량 매도, 0.5: 50% 분할 매도 (상승 추세 시 랠리 완주용)


def trailing_params(
    atr_pct: Optional[float],
    is_uptrend: bool = False,
    *,
    atr_mult: Optional[float] = None,
    arm_atr_mult: Optional[float] = None,
    min_pct: Optional[float] = None,
    max_pct: Optional[float] = None,
    min_arm_pct: Optional[float] = None,
    uptrend_mult: float = 1.5,
) -> tuple[float, float]:
    """(트레일링 폭, 무장 기준 수익률). ATR%가 있으면 종목 변동성에 비례하고, 없으면 고정값 폴백.
    
    상승 추세(is_uptrend=True)에서는 일간 노이즈에 조기 청산되지 않도록 폭과 무장 기준을 여유 있게 확장합니다.
    기본 호출은 국내장 파라미터(`settings.TRAILING_*`, 1.5배)를 사용하며,
    미국장 3-Sleeve 코어는 전용 오버라이드 인자(`US_CORE_TRAILING_*`)를 명시적으로 전달해 완전 격리합니다.
    """
    eff_atr_mult = settings.TRAILING_ATR_MULT if atr_mult is None else atr_mult
    eff_arm_mult = settings.TRAILING_ARM_ATR_MULT if arm_atr_mult is None else arm_atr_mult
    eff_min_pct = settings.TRAILING_MIN_PCT if min_pct is None else min_pct
    eff_max_pct = settings.TRAILING_MAX_PCT if max_pct is None else max_pct
    eff_fallback_arm = settings.TRAILING_ARM_FALLBACK_PCT if min_arm_pct is None else min_arm_pct
    eff_fallback_trail = settings.TRAILING_TAKE_PROFIT_PCT if min_pct is None else min_pct

    if atr_pct is None or atr_pct <= 0:
        base_trail, base_arm = eff_fallback_trail, eff_fallback_arm
    else:
        base_trail = min(max(eff_atr_mult * atr_pct, eff_min_pct), eff_max_pct)
        base_arm = eff_arm_mult * atr_pct
        if min_arm_pct is not None:
            base_arm = max(base_arm, min_arm_pct)

    if is_uptrend:
        up_trail = max(base_trail * uptrend_mult, 0.06)
        if max_pct is not None:
            up_trail = min(up_trail, eff_max_pct)
        up_arm = max(base_arm * uptrend_mult, 0.08)
        return up_trail, up_arm
    return base_trail, base_arm


def evaluate_exit(
    avg_price: float,
    peak_price: Optional[float],
    current_price: float,
    atr_pct: Optional[float] = None,
    is_uptrend: bool = False,
    accumulation_mode: bool = False,
    *,
    atr_mult: Optional[float] = None,
    arm_atr_mult: Optional[float] = None,
    min_pct: Optional[float] = None,
    max_pct: Optional[float] = None,
    min_arm_pct: Optional[float] = None,
    uptrend_mult: float = 1.5,
    uptrend_sell_ratio: float = 0.5,
) -> Optional[ExitDecision]:
    if avg_price <= 0 or current_price <= 0:
        return None

    # 1. 손절: 평단 대비 -6%~-8% (STOP_LOSS_PCT) 도달 시 전량(100%) 강제 청산.
    # 단, 적립식/자산배분 모드(accumulation_mode=True)에서는 우량 코어 자산의 바닥 투매 방지를 위해
    # 기계적 손절 강제 청산을 배제한다 (필요 시 알림만 제공).
    if not accumulation_mode and (current_price - avg_price) / avg_price <= -settings.STOP_LOSS_PCT:
        return ExitDecision(reason="STOP_LOSS", sell_ratio=1.0)

    # 2. 트레일링 익절: 고점이 평단 대비 무장 기준 이상 오른 뒤 고점 대비 트레일링 폭만큼 하락 시 발동.
    # 상승 추세에서는 전량 청산이 아닌 분할 익절(국장 50%, 미장 3-Sleeve 코어 15%)을 실행하여 추세를 유지합니다.
    trail_pct, arm_pct = trailing_params(
        atr_pct,
        is_uptrend=is_uptrend,
        atr_mult=atr_mult,
        arm_atr_mult=arm_atr_mult,
        min_pct=min_pct,
        max_pct=max_pct,
        min_arm_pct=min_arm_pct,
        uptrend_mult=uptrend_mult,
    )
    peak = max(peak_price or avg_price, avg_price)
    if (peak - avg_price) / avg_price >= arm_pct and (current_price - peak) / peak <= -trail_pct:
        sell_ratio = uptrend_sell_ratio if is_uptrend else 1.0
        return ExitDecision(reason="TRAILING_TAKE_PROFIT", sell_ratio=sell_ratio)

    return None
