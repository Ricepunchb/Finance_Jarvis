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


# 한 번 트레일링 무장(+arm_pct 이상)에 도달한 포지션의 익절선이 본전 아래로 내려가지 않도록
# 왕복 거래비용(수수료·증권거래세 약 0.2%)을 웃도는 최소 수익 보전 하한(+0.3%)을 적용한다.
TRAILING_BREAKEVEN_FLOOR_PCT = 0.003


@dataclass
class ExitDecision:
    reason: str  # "STOP_LOSS" | "TRAILING_TAKE_PROFIT" | "TRAILING_BREAKEVEN_EXIT"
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
    max_arm_pct: Optional[float] = None,
    up_max_arm_pct: Optional[float] = None,
    uptrend_mult: float = 1.5,
) -> tuple[float, float]:
    """(트레일링 폭, 무장 기준 수익률). ATR%가 있으면 종목 변동성에 비례하고, 없으면 고정값 폴백.

    상승 추세(is_uptrend=True)에서는 일간 노이즈에 조기 청산되지 않도록 폭과 무장 기준을 여유 있게 확장하되,
    트레일링 폭 상한(eff_max_pct)과 국장 무장 상한(TRAILING_ARM_MAX_PCT / TRAILING_UPTREND_ARM_MAX_PCT)을 준수합니다.
    기본 호출은 국내장 파라미터(`settings.TRAILING_*`, 1.5배)를 사용하며,
    미국장 3-Sleeve 코어는 전용 오버라이드 인자(`US_CORE_TRAILING_*`)를 명시적으로 전달해 완전 격리합니다.
    """
    is_kr_default = (arm_atr_mult is None and min_arm_pct is None)
    eff_atr_mult = settings.TRAILING_ATR_MULT if atr_mult is None else atr_mult
    eff_arm_mult = settings.TRAILING_ARM_ATR_MULT if arm_atr_mult is None else arm_atr_mult
    eff_min_pct = settings.TRAILING_MIN_PCT if min_pct is None else min_pct
    eff_max_pct = settings.TRAILING_MAX_PCT if max_pct is None else max_pct
    eff_fallback_arm = settings.TRAILING_ARM_FALLBACK_PCT if min_arm_pct is None else min_arm_pct
    eff_fallback_trail = settings.TRAILING_TAKE_PROFIT_PCT if min_pct is None else min_pct
    eff_max_arm = (
        settings.TRAILING_ARM_MAX_PCT
        if (max_arm_pct is None and is_kr_default)
        else max_arm_pct
    )
    eff_up_max_arm = (
        settings.TRAILING_UPTREND_ARM_MAX_PCT
        if (up_max_arm_pct is None and is_kr_default)
        else up_max_arm_pct
    )

    if atr_pct is None or atr_pct <= 0:
        base_trail, base_arm = eff_fallback_trail, eff_fallback_arm
    else:
        base_trail = min(max(eff_atr_mult * atr_pct, eff_min_pct), eff_max_pct)
        base_arm = eff_arm_mult * atr_pct
        if min_arm_pct is not None:
            base_arm = max(base_arm, min_arm_pct)
        if eff_max_arm is not None:
            base_arm = min(base_arm, eff_max_arm)

    if is_uptrend:
        up_trail = min(max(base_trail * uptrend_mult, 0.06), eff_max_pct)
        up_arm = max(base_arm * uptrend_mult, 0.08)
        if eff_up_max_arm is not None:
            up_arm = min(up_arm, eff_up_max_arm)
        return up_trail, up_arm
    return base_trail, base_arm


def trailing_stop_price(
    avg_price: float,
    peak_price: Optional[float],
    trail_pct: float,
    min_profit_floor_pct: float = TRAILING_BREAKEVEN_FLOOR_PCT,
    *,
    is_uptrend: bool = False,
    enable_profit_lock: bool = True,
) -> float:
    """무장된 포지션의 유효 트레일링 익절 기준가를 계산한다.

    고점 대비 trail_pct 하락선과 최소 비용 보전선(평단 × (1 + min_profit_floor_pct)) 중
    더 높은 값을 사용하여, 변동성이 큰 종목에서 트레일링 선이 평단 아래에 놓여
    수익권 포지션이 -6% 손절까지 추락하는 역전을 방지한다.
    국장 비추세/20일선 이탈(is_uptrend=False) 구간에서는 고점 수익률에 비례한
    계단식 수익 보전선(Profit-Lock Ratchet)을 적용해 +10% 이상 수익의 본전 전액 반납을 막는다.
    """
    peak = max(peak_price or avg_price, avg_price)
    floor_pct = min_profit_floor_pct
    if enable_profit_lock and not is_uptrend and avg_price > 0:
        peak_gain = (peak - avg_price) / avg_price
        if peak_gain >= settings.TRAILING_LOCK_TIER3_GAIN:
            floor_pct = max(floor_pct, peak_gain * settings.TRAILING_LOCK_TIER3_RATIO)
        elif peak_gain >= settings.TRAILING_LOCK_TIER2_GAIN:
            floor_pct = max(floor_pct, peak_gain * settings.TRAILING_LOCK_TIER2_RATIO)
        elif peak_gain >= settings.TRAILING_LOCK_TIER1_GAIN:
            floor_pct = max(floor_pct, peak_gain * settings.TRAILING_LOCK_TIER1_RATIO)
    return max(peak * (1.0 - trail_pct), avg_price * (1.0 + floor_pct))


def evaluate_exit(
    avg_price: float,
    peak_price: Optional[float],
    current_price: float,
    atr_pct: Optional[float] = None,
    is_uptrend: bool = False,
    accumulation_mode: bool = False,
    *,
    is_downtrend: bool = False,
    partial_tp_taken: bool = False,
    has_target_weight: bool = False,
    min_current_gain_pct: Optional[float] = None,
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

    # 1.5. 2차 잔여 물량 본전 보호: 1차 분할 트레일링 익절(partial_tp_taken=True) 이후
    # 확정 하락 추세(is_downtrend=True: SMA20 < SMA60 & 종가 < SMA20)로 전환되어
    # 본전 보전선(+0.3%) 이하로 내려오면 -6% 손절까지 방치하지 않고 잔여 전량을 정리한다.
    if (
        min_current_gain_pct is None
        and not accumulation_mode
        and partial_tp_taken
        and is_downtrend
        and current_price <= avg_price * (1.0 + TRAILING_BREAKEVEN_FLOOR_PCT)
    ):
        return ExitDecision(reason="TRAILING_BREAKEVEN_EXIT", sell_ratio=1.0)

    # 2. 트레일링 익절: 고점이 평단 대비 무장 기준 이상 오른 뒤 유효 트레일링 선 이하로 하락 시 발동.
    # 익절(Take Profit)은 반드시 평단가 초과(수익 상태)에서만 실행한다 (손실 구간은 STOP_LOSS 전담).
    # 상승 추세이거나 포트폴리오 편입 유지 종목(has_target_weight=True)에서는 전량 청산이 아닌
    # 분할 익절(국장 50%, 미장 3-Sleeve 코어 15%)을 실행해 재매수 회전율을 줄이고 추세를 유지한다.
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
    if (peak - avg_price) / avg_price < arm_pct:
        return None
    if min_current_gain_pct is not None:
        # 미국장 3-Sleeve 코어 등 최소 수익률(예: +5%) 초과 시에만 고점 대비 하락 트레일링 분할 익절.
        cur_gain = (current_price - avg_price) / avg_price
        if cur_gain > min_current_gain_pct and (current_price - peak) / peak <= -trail_pct:
            sell_ratio = uptrend_sell_ratio if (is_uptrend or has_target_weight) else 1.0
            return ExitDecision(reason="TRAILING_TAKE_PROFIT", sell_ratio=sell_ratio)
        return None

    stop_price = trailing_stop_price(avg_price, peak, trail_pct, is_uptrend=is_uptrend)
    if current_price > avg_price and current_price <= stop_price:
        sell_ratio = uptrend_sell_ratio if (is_uptrend or has_target_weight) else 1.0
        return ExitDecision(reason="TRAILING_TAKE_PROFIT", sell_ratio=sell_ratio)

    return None
