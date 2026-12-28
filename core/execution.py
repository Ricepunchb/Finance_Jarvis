# core/execution.py
"""호가·웹소켓 미시구조 기반 실행 알파(Execution Alpha) 순수 도메인 모듈.

설계 원칙 (Clean Architecture & SRP):
- I/O 없음, 브로커/DB 의존성 없음 — 단위 테스트·Shadow 감사·실전 엔진이 동일한 순수 함수를 공유한다.
- 불변 Value Object(`OrderBookQuote`, `ExecutionPlan`)만 반환하며 입력 객체를 변경하지 않는다.
- 4단계 안전 폴백(Fail-Safe Degradation):
  1) KIS 실시간 호가(`askp1`/`bidp1`)
  2) 웹소켓 1분 롤링 집계(`MinuteFlowAggregator` VWAP·체결불균형, stale 검증 포함)
  3) 분봉 기반 단기 VWAP(선택)
  4) 기존 현재가(`arrival_price`)
- 절대 불변식: `STOP_LOSS` 등 긴급 청산은 개장 직후 노이즈 필터나 Passive 대기의 영향을 절대 받지 않는다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Literal, Optional, Tuple
from zoneinfo import ZoneInfo

from core.utils.tick_size import adjust_to_tick_size, is_krx_etf

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")

UrgencyLevel = Literal["EMERGENCY", "AGGRESSIVE", "PASSIVE_ADAPTIVE"]
Side = Literal["buy", "sell"]

# 개장 노이즈 지연 및 Passive 대기를 절대 적용해서는 안 되는 긴급 청산 사유
# (단순 교체 청산 excluded_liquidation은 호가·VWAP 기반 일반 매도 경로를 탄다)
EMERGENCY_EXIT_REASONS = frozenset({
    "STOP_LOSS",
    "TRAILING_BREAKEVEN_EXIT",
    "US_INCOME_TR_STOP_LOSS",
    "US_INCOME_NAV_BREAK",
    "INCOME_STOP_LOSS",
    "INCOME_NAV_BREAK",
    "winddown_liquidation",
    "risk_excluded_liquidation",
    "cash_reserve_urgent",
})

# 개장 직후 호가 공백/허수 갭 노이즈 회피 대상 (신규 매수 전용)
OPENING_DEFER_REASONS = frozenset({
    "swing_signal",
    "onboarding_tranche",
})


@dataclass(frozen=True)
class OrderBookQuote:
    """최우선 매수/매도 호가 스냅샷."""
    bid1: float = 0.0
    ask1: float = 0.0
    bid1_qty: float = 0.0
    ask1_qty: float = 0.0

    @property
    def is_valid(self) -> bool:
        return self.bid1 > 0 and self.ask1 > 0 and self.ask1 >= self.bid1

    @property
    def mid_price(self) -> Optional[float]:
        if not self.is_valid:
            return None
        return (self.bid1 + self.ask1) / 2.0

    @property
    def spread_bps(self) -> Optional[float]:
        mid = self.mid_price
        if mid is None or mid <= 0:
            return None
        return ((self.ask1 - self.bid1) / mid) * 10_000.0


@dataclass(frozen=True)
class ExecutionPlan:
    """실행 계획 불변 결과 객체."""
    urgency: UrgencyLevel
    order_type: Literal["limit", "market"]
    limit_price: Optional[float]
    arrival_price: float
    should_defer: bool = False
    defer_reason: str = ""
    spread_bps: Optional[float] = None
    vwap_dev_pct: Optional[float] = None
    max_chase_pct: float = 0.005
    expected_saving_bps: float = 0.0
    reason_detail: str = ""

    def to_audit_dict(self) -> Dict[str, Any]:
        """decision_log.context_json 기록용 직렬화 딕셔너리."""
        return {
            "urgency": self.urgency,
            "order_type": self.order_type,
            "limit_price": self.limit_price,
            "arrival_price": self.arrival_price,
            "should_defer": self.should_defer,
            "defer_reason": self.defer_reason,
            "spread_bps": round(self.spread_bps, 2) if self.spread_bps is not None else None,
            "vwap_dev_pct": round(self.vwap_dev_pct, 5) if self.vwap_dev_pct is not None else None,
            "max_chase_pct": round(self.max_chase_pct, 5),
            "expected_saving_bps": round(self.expected_saving_bps, 2),
            "reason_detail": self.reason_detail,
        }


def parse_kis_asking_price(raw: Optional[Dict[str, Any]]) -> Optional[OrderBookQuote]:
    """KIS inquire-asking-price-exp-ccn 응답(output1)을 OrderBookQuote로 정규화한다."""
    if not raw or not isinstance(raw, dict):
        return None
    try:
        ask1 = float(raw.get("askp1") or 0)
        bid1 = float(raw.get("bidp1") or 0)
        ask1_qty = float(raw.get("askp_rsqn1") or 0)
        bid1_qty = float(raw.get("bidp_rsqn1") or 0)
    except (TypeError, ValueError):
        return None
    quote = OrderBookQuote(bid1=bid1, ask1=ask1, bid1_qty=bid1_qty, ask1_qty=ask1_qty)
    return quote if quote.is_valid else None


def is_emergency_reason(reason: str) -> bool:
    """손절·강제청산 등 즉각 체결이 최우선인 사유인지 판별한다."""
    return reason in EMERGENCY_EXIT_REASONS


def is_in_opening_noise_window(
    market: str,
    now_dt: Optional[datetime] = None,
    *,
    kr_avoid_min: int = 10,
    us_avoid_min: int = 15,
) -> bool:
    """장 시작 직후 호가 공백/허수 갭 노이즈 구간 여부를 판별한다.

    - 국내(KRX): 09:00 <= t < 09:00 + kr_avoid_min (KST)
    - 해외(US):  09:30 <= t < 09:30 + us_avoid_min (America/New_York, 서머타임 자동 반영)
    """
    if market == "overseas":
        if us_avoid_min <= 0:
            return False
        dt = now_dt.astimezone(NY) if now_dt is not None else datetime.now(tz=NY)
        open_minutes = 9 * 60 + 30
        cur_minutes = dt.hour * 60 + dt.minute
        return open_minutes <= cur_minutes < (open_minutes + us_avoid_min)

    if kr_avoid_min <= 0:
        return False
    dt = now_dt.astimezone(KST) if now_dt is not None else datetime.now(tz=KST)
    open_minutes = 9 * 60
    cur_minutes = dt.hour * 60 + dt.minute
    return open_minutes <= cur_minutes < (open_minutes + kr_avoid_min)


def extract_fresh_ws_metrics(
    ws_snapshot: Optional[Dict[str, Any]],
    *,
    now_ts: Optional[float] = None,
    max_stale_sec: int = 180,
) -> Tuple[Optional[float], float]:
    """웹소켓 1분 집계 스냅샷에서 신선한 (vwap, volume_imbalance)을 안전하게 추출한다.

    멀티계좌(ENABLE_WEBSOCKET=False) 또는 웹소켓 단절/지연 시 (None, 0.0)을 반환해
    하위 폴백 경로로 매끄럽게 위임한다.
    """
    if not ws_snapshot or not isinstance(ws_snapshot, dict):
        return None, 0.0

    last_epoch = ws_snapshot.get("last_minute_epoch")
    if last_epoch is not None and now_ts is not None:
        try:
            # 1분 버킷 시작 epoch 기준이므로 60초 여유를 더해 stale 판정
            if (now_ts - float(last_epoch)) > (max_stale_sec + 60):
                return None, 0.0
        except (TypeError, ValueError):
            return None, 0.0

    raw_vwap = ws_snapshot.get("rolling_vwap") or ws_snapshot.get("vwap")
    try:
        vwap = float(raw_vwap) if raw_vwap is not None else None
        if vwap is not None and vwap <= 0:
            vwap = None
    except (TypeError, ValueError):
        vwap = None

    try:
        imbalance = float(ws_snapshot.get("volume_imbalance") or 0.0)
    except (TypeError, ValueError):
        imbalance = 0.0
    imbalance = max(-1.0, min(1.0, imbalance))
    return vwap, imbalance


def compute_implementation_shortfall_bps(
    side: Side,
    arrival_price: float,
    fill_price: float,
) -> float:
    """도착가(의사결정 시점 가격) 대비 실제 체결가의 실행 손실(Implementation Shortfall, bps).

    - 양수(+): 불리한 체결 (슬리피지 비용 발생)
    - 음수(-): 유리한 체결 (실행 알파 획득)
    """
    if arrival_price <= 0 or fill_price <= 0:
        return 0.0
    if side == "buy":
        return ((fill_price - arrival_price) / arrival_price) * 10_000.0
    return ((arrival_price - fill_price) / arrival_price) * 10_000.0


def _expected_saving_bps(side: Side, arrival_price: float, planned_price: Optional[float]) -> float:
    """단순 현재가 지정가 대비 스마트 호가의 기대 절감 폭(bps, 양수=유리)."""
    if planned_price is None or arrival_price <= 0 or planned_price <= 0:
        return 0.0
    return -compute_implementation_shortfall_bps(side, arrival_price, planned_price)


def compute_overseas_exit_discount(
    reason: str,
    atr_pct: Optional[float],
    *,
    sl_min_disc: float = 0.008,
    sl_max_disc: float = 0.020,
    tp_min_disc: float = 0.004,
    tp_max_disc: float = 0.012,
) -> float:
    """해외 강제매도(손절/익절) 지정가 할인율을 변동성(ATR%)과 긴급도에 맞춰 동적 산출한다.

    기존 일괄 -2%(0.02) 할인은 저변동성 대형주·ETF 트레일링 익절 시 불필요한 호가 손실을
    유발하므로, 손절은 체결 확실성(0.8%~2.0%), 익절은 수익 보전(0.4%~1.2%) 범위로 차등화한다.
    """
    eff_atr = atr_pct if (atr_pct is not None and atr_pct > 0) else 0.020
    if is_emergency_reason(reason):
        raw = eff_atr * 0.65
        return max(sl_min_disc, min(sl_max_disc, raw))
    raw = eff_atr * 0.35
    return max(tp_min_disc, min(tp_max_disc, raw))


def plan_domestic_order(
    *,
    symbol: str,
    side: Side,
    reason: str,
    arrival_price: float,
    signal_strength: float = 0.5,
    quote: Optional[OrderBookQuote] = None,
    ws_snapshot: Optional[Dict[str, Any]] = None,
    intraday_vwap: Optional[float] = None,
    atr_pct: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    now_ts: Optional[float] = None,
    opening_avoid_min: int = 10,
    wide_spread_bps: float = 30.0,
    vwap_chase_threshold: float = 0.008,
    max_chase_pct: float = 0.005,
    max_passive_discount_pct: float = 0.006,
) -> ExecutionPlan:
    """국내(KRX) 주문의 긴급도·호가·개장 노이즈 지연 여부를 결정하는 순수 함수."""
    is_etf = is_krx_etf(symbol)
    fallback_limit = float(adjust_to_tick_size(arrival_price, market="domestic", is_etf=is_etf, side=side))

    # 1. 긴급 청산은 어떠한 지연/수동 대기 없이 즉시 집행
    if is_emergency_reason(reason):
        order_type: Literal["limit", "market"] = "market" if reason in ("STOP_LOSS", "TRAILING_BREAKEVEN_EXIT") else "limit"
        limit_p = None if order_type == "market" else fallback_limit
        return ExecutionPlan(
            urgency="EMERGENCY",
            order_type=order_type,
            limit_price=limit_p,
            arrival_price=arrival_price,
            max_chase_pct=0.0,
            reason_detail=f"긴급 청산({reason}) 즉시 집행",
        )

    # 2. 개장 직후 노이즈 구간 필터 (신규 매수 전용)
    if (
        side == "buy"
        and reason in OPENING_DEFER_REASONS
        and is_in_opening_noise_window("domestic", now_dt=now_dt, kr_avoid_min=opening_avoid_min)
    ):
        return ExecutionPlan(
            urgency="PASSIVE_ADAPTIVE",
            order_type="limit",
            limit_price=fallback_limit,
            arrival_price=arrival_price,
            should_defer=True,
            defer_reason=f"KRX 개장 직후 {opening_avoid_min}분 호가 노이즈 회피",
            reason_detail="opening_noise_window_defer",
        )

    # 3. 미시구조 지표 취합 (WS 신선도 검증 -> 분봉 VWAP 폴백)
    ws_vwap, vol_imbalance = extract_fresh_ws_metrics(ws_snapshot, now_ts=now_ts)
    ref_vwap = ws_vwap if ws_vwap is not None else (intraday_vwap if (intraday_vwap and intraday_vwap > 0) else None)
    vwap_dev = ((arrival_price - ref_vwap) / ref_vwap) if (ref_vwap is not None and ref_vwap > 0) else None
    spread_bps = quote.spread_bps if (quote is not None and quote.is_valid) else None
    is_wide_spread = spread_bps is not None and spread_bps > wide_spread_bps

    # 4. 매수 / 매도별 긴급도 및 호가 산출
    if side == "buy":
        strong_breakout = (
            reason == "swing_signal"
            and signal_strength >= 0.75
            and vol_imbalance >= 0.20
            and not is_wide_spread
            and (vwap_dev is None or vwap_dev <= vwap_chase_threshold)
        )
        if strong_breakout:
            raw_target = quote.ask1 if (quote is not None and quote.is_valid) else arrival_price
            planned = float(adjust_to_tick_size(raw_target, market="domestic", is_etf=is_etf, side="buy", round_mode="ceil"))
            return ExecutionPlan(
                urgency="AGGRESSIVE",
                order_type="limit",
                limit_price=planned,
                arrival_price=arrival_price,
                spread_bps=spread_bps,
                vwap_dev_pct=vwap_dev,
                max_chase_pct=max_chase_pct,
                expected_saving_bps=_expected_saving_bps("buy", arrival_price, planned),
                reason_detail=f"강한 돌파(str={signal_strength:.2f}, imb={vol_imbalance:+.2f}) 즉시 체결",
            )

        # 단기 과열(VWAP 상회), 넓은 호가 스프레드, 또는 분할 온보딩 -> Passive 호가로 추격 비용 절감
        need_passive = (
            reason == "onboarding_tranche"
            or is_wide_spread
            or (vwap_dev is not None and vwap_dev > vwap_chase_threshold)
            or vol_imbalance <= -0.15
        )
        if need_passive:
            floor_price = arrival_price * (1.0 - max_passive_discount_pct)
            candidates = [arrival_price]
            if quote is not None and quote.is_valid:
                candidates.append(quote.bid1)
            if ref_vwap is not None and ref_vwap < arrival_price:
                candidates.append(ref_vwap)
            raw_target = max(floor_price, min(candidates))
            planned = float(adjust_to_tick_size(raw_target, market="domestic", is_etf=is_etf, side="buy", round_mode="floor"))
            return ExecutionPlan(
                urgency="PASSIVE_ADAPTIVE",
                order_type="limit",
                limit_price=planned,
                arrival_price=arrival_price,
                spread_bps=spread_bps,
                vwap_dev_pct=vwap_dev,
                max_chase_pct=max_chase_pct,
                expected_saving_bps=_expected_saving_bps("buy", arrival_price, planned),
                reason_detail="과열/스프레드/온보딩 Passive 지정가",
            )

        # 중립: 호가 정보가 있으면 최우선 매수/현재가 중 보수적 기준, 없으면 현재가
        raw_target = quote.bid1 if (quote is not None and quote.is_valid and vol_imbalance < 0.15) else arrival_price
        planned = float(adjust_to_tick_size(raw_target, market="domestic", is_etf=is_etf, side="buy"))
        urgency: UrgencyLevel = "PASSIVE_ADAPTIVE" if planned < arrival_price else "AGGRESSIVE"
        return ExecutionPlan(
            urgency=urgency,
            order_type="limit",
            limit_price=planned,
            arrival_price=arrival_price,
            spread_bps=spread_bps,
            vwap_dev_pct=vwap_dev,
            max_chase_pct=max_chase_pct,
            expected_saving_bps=_expected_saving_bps("buy", arrival_price, planned),
            reason_detail="표준 지정가 매수",
        )

    # --- side == "sell" (평시 스윙 매도 / 밴드 상한 축소 / 트레일링 익절) ---
    if reason == "TRAILING_TAKE_PROFIT":
        # 트레일링 익절은 기존대로 시장가 또는 강한 매도 압력 시 즉시 체결 우선
        return ExecutionPlan(
            urgency="AGGRESSIVE",
            order_type="market",
            limit_price=None,
            arrival_price=arrival_price,
            spread_bps=spread_bps,
            vwap_dev_pct=vwap_dev,
            max_chase_pct=0.0,
            reason_detail="국내 트레일링 익절 즉시 체결",
        )

    sell_pressure_high = vol_imbalance <= -0.25 or signal_strength >= 0.75
    if sell_pressure_high and not is_wide_spread:
        raw_target = quote.bid1 if (quote is not None and quote.is_valid) else arrival_price
        planned = float(adjust_to_tick_size(raw_target, market="domestic", is_etf=is_etf, side="sell", round_mode="floor"))
        return ExecutionPlan(
            urgency="AGGRESSIVE",
            order_type="limit",
            limit_price=planned,
            arrival_price=arrival_price,
            spread_bps=spread_bps,
            vwap_dev_pct=vwap_dev,
            max_chase_pct=max_chase_pct,
            expected_saving_bps=_expected_saving_bps("sell", arrival_price, planned),
            reason_detail="매도 압력 우세 즉시 청산",
        )

    # 매도 압력이 약하거나 스프레드가 넓으면 ask1 / VWAP 상단 Passive 매도
    ceil_price = arrival_price * (1.0 + max_passive_discount_pct)
    sell_candidates = [arrival_price]
    if quote is not None and quote.is_valid:
        sell_candidates.append(quote.ask1)
    if ref_vwap is not None and ref_vwap > arrival_price:
        sell_candidates.append(ref_vwap)
    raw_target = min(ceil_price, max(sell_candidates))
    planned = float(adjust_to_tick_size(raw_target, market="domestic", is_etf=is_etf, side="sell", round_mode="ceil"))
    return ExecutionPlan(
        urgency="PASSIVE_ADAPTIVE" if planned > arrival_price else "AGGRESSIVE",
        order_type="limit",
        limit_price=planned,
        arrival_price=arrival_price,
        spread_bps=spread_bps,
        vwap_dev_pct=vwap_dev,
        max_chase_pct=max_chase_pct,
        expected_saving_bps=_expected_saving_bps("sell", arrival_price, planned),
        reason_detail="스프레드/VWAP 기반 Passive 매도",
    )


def plan_overseas_order(
    *,
    side: Side,
    reason: str,
    arrival_price: float,
    atr_pct: Optional[float] = None,
    intraday_vwap: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    opening_avoid_min: int = 15,
    vwap_chase_threshold: float = 0.008,
    max_passive_discount_pct: float = 0.005,
    is_exit_order: bool = False,
) -> ExecutionPlan:
    """해외(미국장) 주문의 동적 지정가·개장 노이즈 지연 여부를 결정하는 순수 함수."""
    fallback_limit = float(adjust_to_tick_size(arrival_price, market="overseas"))

    # 1. 해외 강제청산(손절/트레일링 익절/인컴 NAV 붕괴): 고정 -2% 대신 ATR·긴급도 적응형 할인
    if is_exit_order or is_emergency_reason(reason) or reason == "TRAILING_TAKE_PROFIT":
        discount = compute_overseas_exit_discount(reason, atr_pct)
        planned = float(adjust_to_tick_size(arrival_price * (1.0 - discount), market="overseas"))
        urgency: UrgencyLevel = "EMERGENCY" if is_emergency_reason(reason) else "AGGRESSIVE"
        # 기존 -2% 대비 절감 폭(bps)
        baseline_exit_price = arrival_price * 0.98
        saving_vs_2pct = ((planned - baseline_exit_price) / arrival_price) * 10_000.0 if arrival_price > 0 else 0.0
        return ExecutionPlan(
            urgency=urgency,
            order_type="limit",
            limit_price=planned,
            arrival_price=arrival_price,
            max_chase_pct=0.0,
            expected_saving_bps=saving_vs_2pct,
            reason_detail=f"해외 청산 ATR 적응형 할인(-{discount:.2%}, atr={atr_pct})",
        )

    # 2. 미국 정규장 개장 직후 노이즈 구간 필터 (신규 매수 전용)
    if (
        side == "buy"
        and reason in OPENING_DEFER_REASONS
        and is_in_opening_noise_window("overseas", now_dt=now_dt, us_avoid_min=opening_avoid_min)
    ):
        return ExecutionPlan(
            urgency="PASSIVE_ADAPTIVE",
            order_type="limit",
            limit_price=fallback_limit,
            arrival_price=arrival_price,
            should_defer=True,
            defer_reason=f"US 개장 직후 {opening_avoid_min}분 호가 노이즈 회피",
            reason_detail="us_opening_noise_window_defer",
        )

    vwap_dev = (
        (arrival_price - intraday_vwap) / intraday_vwap
        if (intraday_vwap is not None and intraday_vwap > 0)
        else None
    )

    if side == "buy" and vwap_dev is not None and vwap_dev > vwap_chase_threshold:
        floor_p = arrival_price * (1.0 - max_passive_discount_pct)
        raw_target = max(floor_p, intraday_vwap * 1.002)
        planned = float(adjust_to_tick_size(raw_target, market="overseas"))
        return ExecutionPlan(
            urgency="PASSIVE_ADAPTIVE",
            order_type="limit",
            limit_price=planned,
            arrival_price=arrival_price,
            vwap_dev_pct=vwap_dev,
            expected_saving_bps=_expected_saving_bps("buy", arrival_price, planned),
            reason_detail=f"US 단기 VWAP 괴리({vwap_dev:+.2%}) 추격 완화 지정가",
        )

    return ExecutionPlan(
        urgency="AGGRESSIVE",
        order_type="limit",
        limit_price=fallback_limit,
        arrival_price=arrival_price,
        vwap_dev_pct=vwap_dev,
        expected_saving_bps=0.0,
        reason_detail="US 표준 지정가",
    )
