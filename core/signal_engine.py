# core/signal_engine.py
"""종목 1개·사이클 1회에 대해 정확히 하나의 액션(또는 NO_OP)을 만드는 단일 결정 함수.

스윙 우선(swing-primary) 구조: 목표비중 밴드는 더 이상 매매 "방향"을 정하지 않는다.
밴드+버퍼를 넘어선 과대비중만 시그널과 무관하게 강제로 축소하는 상한(ceiling) 역할로
축소됐고, 그 외의 모든 매수/매도 방향과 타이밍은 기술+분봉(30분봉)+뉴스감성+밸류에이션
시그널을 결합한 스윙 시그널이 정한다. 저비중은 리스크가 아니므로 "강제 매수"는 만들지
않는다 — 매수 여부/시점은 전적으로 스윙 시그널의 몫이다.

손절/트레일링익절(core/exit_guard.py)은 이 함수와 별개의, 의도적으로 우회하는 경로다
(engine.py에서 decide() 호출 전에 먼저 평가된다) — 이 함수는 "평시" 매매만 다룬다.
"""
from dataclasses import dataclass
from typing import Any, Dict, Optional

from core.config import settings
from core.rebalancer import compute_drift
from core.risk import RiskManager

# 밴드 안에서 시그널만으로 스윙매매를 시작하려면 넘어야 하는 최소 강도.
SWING_SIGNAL_THRESHOLD = 0.5
# 밴드+버퍼를 넘으면(과대비중) 시그널과 무관하게 강제 축소하는 상한의 여유폭.
BAND_CEILING_BUFFER_PCT = 0.05
# 스윙매매 1회의 최대 크기 (총자산 대비, 시그널 강도에 비례해 스케일).
SWING_TRADE_MAX_EQUITY_FRACTION = 0.15

Signal = Dict[str, Any]  # {"direction": "BUY"|"SELL"|"HOLD", "strength": float}


@dataclass
class Action:
    side: str  # "buy" | "sell"
    qty: float
    order_type: str  # "limit" | "market"
    price: Optional[float]
    reason: str


def compute_ceiling_weight(target_weight: float, band: float, is_uptrend: bool) -> float:
    """과대비중 강제 축소선(ceiling_weight)을 계산한다 (실전·백테스트 1:1 공유).

    상승 추세 종목은 주도주 소익절 방지를 위해 버퍼를 2배 허용하되,
    AI 리밸런싱이 목표비중을 대폭 하향했을 때 보유비중이 목표의 2배를 넘도록 방치되는 것을 막기 위해
    상대 상한(max(target * 1.8, target + band + 4%p))을 함께 적용한다.
    """
    buffer_pct = BAND_CEILING_BUFFER_PCT * (2.0 if is_uptrend else 1.0)
    raw_ceiling = target_weight + band + buffer_pct
    if target_weight > 0:
        rel_cap = max(
            target_weight * settings.BAND_CEILING_RELATIVE_MULT,
            target_weight + band + settings.BAND_CEILING_RELATIVE_MIN_BUF,
        )
        return min(raw_ceiling, rel_cap)
    return raw_ceiling


def _score(sig: Signal) -> float:
    m = {"BUY": 1.0, "SELL": -1.0, "HOLD": 0.0}
    return m.get(sig.get("direction", "HOLD"), 0.0) * float(sig.get("strength", 0.0))


def is_bad_news_veto(
    sentiment: Optional[Signal],
    *,
    enabled: Optional[bool] = None,
    threshold: Optional[float] = None,
) -> bool:
    """극단적 악재 뉴스(SELL & strength >= threshold)일 때 신규 매수만 차단하는 비대칭 Veto."""
    use_veto = settings.NEWS_VETO_ENABLED if enabled is None else enabled
    if not use_veto or not sentiment:
        return False
    th = settings.NEWS_VETO_STRENGTH_THRESHOLD if threshold is None else threshold
    return sentiment.get("direction") == "SELL" and float(sentiment.get("strength", 0.0)) >= th


def combine_signals(
    tech: Signal,
    intraday: Optional[Signal],
    sentiment: Optional[Signal] = None,
    valuation: Optional[Signal] = None,
    flow: Optional[Signal] = None,
    *,
    tech_weight: Optional[float] = None,
    intraday_weight: Optional[float] = None,
    flow_weight: Optional[float] = None,
    valuation_weight: Optional[float] = None,
    flow_confirm_boost: Optional[float] = None,
    flow_divergence_veto: Optional[float] = None,
) -> Signal:
    """수급(flow) 선행 방향 + 기술적 지표(tech/intraday) 확인 결합 함수.

    - 뉴스(sentiment)는 뒷북·희석 방지를 위해 방향성 가중합에서 제외하며(하위호환 인자만 유지),
      decide()의 비대칭 악재 Veto 게이트로만 사용한다.
    - 수급과 기술 지표의 방향이 일치하면 강도를 부스트(FLOW_CONFIRM_BOOST)한다.
    - 결합 방향이 BUY인데 수급이 강한 SELL이면 매수를 억제(HOLD 강등)한다.
    """
    _ = sentiment  # 방향성 합산 미사용 (Veto 전용)
    w_tech = settings.SIGNAL_WEIGHT_TECH if tech_weight is None else tech_weight
    w_intra = settings.SIGNAL_WEIGHT_INTRADAY if intraday_weight is None else intraday_weight
    w_flow = settings.SIGNAL_WEIGHT_FLOW if flow_weight is None else flow_weight
    w_val = settings.SIGNAL_WEIGHT_VALUATION if valuation_weight is None else valuation_weight
    boost = settings.FLOW_CONFIRM_BOOST if flow_confirm_boost is None else flow_confirm_boost
    div_veto = (
        settings.FLOW_DIVERGENCE_VETO_STRENGTH
        if flow_divergence_veto is None
        else flow_divergence_veto
    )

    parts = [(tech, w_tech)]
    if intraday is not None:
        parts.append((intraday, w_intra))
    if flow is not None:
        parts.append((flow, w_flow))
    if valuation is not None:
        parts.append((valuation, w_val))

    total_weight = sum(w for _, w in parts)
    if total_weight <= 0:
        return {"direction": "HOLD", "strength": 0.0}

    combined_score = sum(_score(sig) * w for sig, w in parts) / total_weight

    # 기술적 축(일봉+30분봉)과 수급 축의 합의/역행 판정
    tech_parts = [(tech, w_tech)] + ([(intraday, w_intra)] if intraday is not None else [])
    tech_w_sum = sum(w for _, w in tech_parts)
    tech_axis = sum(_score(s) * w for s, w in tech_parts) / tech_w_sum if tech_w_sum > 0 else 0.0

    detail_tags = []
    if flow is not None:
        flow_dir = flow.get("direction", "HOLD")
        flow_str = float(flow.get("strength", 0.0))
        if flow_dir == "BUY" and tech_axis > 0.15:
            combined_score = min(1.0, combined_score * boost)
            detail_tags.append("flow_confirmed_buy")
        elif flow_dir == "SELL" and tech_axis < -0.15:
            combined_score = max(-1.0, combined_score * boost)
            detail_tags.append("flow_confirmed_sell")
        elif combined_score > 0.15 and flow_dir == "SELL" and flow_str >= div_veto:
            return {
                "direction": "HOLD",
                "strength": 0.0,
                "detail": f"flow_divergence_veto(flow_sell={flow_str:.2f})",
            }

    direction = "BUY" if combined_score > 0.15 else "SELL" if combined_score < -0.15 else "HOLD"
    res: Signal = {"direction": direction, "strength": min(1.0, abs(combined_score))}
    if detail_tags:
        res["detail"] = ",".join(detail_tags)
    return res


def should_skip_integer_lot_trade(
    *,
    side: str,
    qty: float,
    price: float,
    current_position_value: float,
    target_weight: float,
    total_equity: float,
    est_cost_bps: Optional[float] = None,
    margin_mult: Optional[float] = None,
) -> bool:
    """P1-2: 정수 주식 1주 단위가 클 때(예: 1주 10.58%) 주문 전후 목표 오차와 추정 거래비용을 비교한다.
    정수 주문이 목표 비중 오차를 줄이지 못하거나(err_after >= err_before),
    오차 개선 기대액이 추정 왕복 거래비용×배수 이하이면 반복 주문을 억제(True)한다.
    """
    if qty <= 0 or price <= 0 or total_equity <= 0:
        return True
    cur_w = current_position_value / total_equity
    delta_val = qty * price if side == "buy" else -qty * price
    post_val = max(0.0, current_position_value + delta_val)
    post_w = post_val / total_equity
    err_before = abs(cur_w - target_weight)
    err_after = abs(post_w - target_weight)
    if err_after >= err_before - 1e-9:
        return True
    cost_bps = float(settings.INTEGER_LOT_EST_COST_BPS if est_cost_bps is None else est_cost_bps)
    mult = float(settings.INTEGER_LOT_COST_MARGIN_MULT if margin_mult is None else margin_mult)
    improvement_val = (err_before - err_after) * total_equity
    est_cost_val = (qty * price) * (cost_bps / 10_000.0) * max(1.0, mult)
    return improvement_val <= est_cost_val


async def _onboarding_action(
    *, symbol: Optional[str], combined: Signal, drift, target_weight: float, price: float,
    current_position_value: float, total_equity: float, risk: RiskManager,
    accumulation_mode: bool = False, is_downtrend: bool = False,
    news_veto: bool = False, risk_off_block: bool = False,
    onboarding_budget_mult: float = 1.0,
    onboarding_days_override: Optional[int] = None,
    war_room_buy_veto: bool = False,
    meta_buy_veto: bool = False,
    meta_size_mult: float = 1.0,
    meta_apply_to_onboarding: bool = False,
    risk_size_mult: float = 1.0,
    integer_lot_cost_guard: bool = False,
) -> Optional[Action]:
    """분할 온보딩 매수. 스윙 시그널 문턱(0.5)은 "언제 비중을 키우느냐"를 정하는 용도라, 신규
    편입/저비중 종목이 목표비중까지 가는 경로가 없었다. 퀀트의 통상 방식대로 목표비중과의 갭을
    (목표금액 / ONBOARDING_DAYS)의 일일 예산만큼 여러 사이클에 나눠 메운다(TWAP 성격).
    시그널은 진입 여부가 아니라 "명백한 하락 신호일 때만 보류"하는 최소 필터로만 쓴다."""
    if not settings.ONBOARDING_ENABLED or symbol is None or target_weight <= 0:
        return None
    if news_veto or risk_off_block or war_room_buy_veto:
        return None
    # 아직 1주도 보유하지 않은 신규 편입 종목은 target_weight <= band(예: 5% vs ±5%)라도 온보딩을 시작한다.
    if drift.required_direction != "BUY" and not (current_position_value <= 0 and target_weight > 0):
        return None

    # 일반 스윙 모드에서 확정적 하락 추세(SMA20 < SMA60 이고 현재가 < SMA20)일 때는
    # 떨어지는 칼날(Falling Knife) 물타기를 방지하기 위해 단기 이평선(SMA20) 안착 전까지 온보딩 보류.
    # (단, 상승추세 SMA20>=SMA60 내 눌림목이나 바닥권에서 SMA20을 돌파한 초동 반등 종목은 정상 진입 허용)
    if not accumulation_mode and is_downtrend:
        if settings.REQUIRE_UPTREND_FOR_ONBOARDING or settings.REQUIRE_SMA20_FOR_BUY:
            return None

    # 일반 스윙 모드는 단기 SELL 시 온보딩을 보류하지만,
    # 적립식(ISA/DCA) 모드는 극단적 패닉셀(strength >= 0.85)이 아니면 저가 분할 적립(DCA)을 허용한다.
    if combined["direction"] == "SELL":
        if not accumulation_mode or combined["strength"] >= 0.85:
            return None

    gap_value = (target_weight - drift.current_weight) * total_equity
    eff_days = max(1, int(onboarding_days_override or settings.ONBOARDING_DAYS))
    daily_budget = (target_weight * total_equity / eff_days) * max(0.1, float(onboarding_budget_mult))
    already_today = await risk.onboarding_notional_today(symbol)
    remaining_today = daily_budget - already_today
    trade_value = min(gap_value, remaining_today)
    if trade_value <= 0:
        return None

    qty = risk.clamp_qty_to_notional(trade_value / price, price, symbol=symbol)
    qty = risk.clamp_buy_qty_to_position_cap(qty, price, current_position_value, total_equity)
    qty = float(int(qty))
    # 1주가 1회 주문 한도(최대 2배)보다 비싸거나 일일 온보딩 예산보다 비싸더라도,
    # 목표 비중 갭(gap_value) 안에 1주 이상 들어가고 당일 첫 온보딩이면 최소 1주 매수를 허용한다.
    max_order_notional = risk.get_max_order_notional(symbol=symbol, price=price)
    if qty <= 0 and price <= 2 * max_order_notional and gap_value >= price:
        if trade_value >= price or (already_today <= 0 and price <= max_order_notional):
            if risk.clamp_buy_qty_to_position_cap(1.0, price, current_position_value, total_equity) >= 1.0:
                qty = 1.0
    if qty <= 0:
        return None
    if integer_lot_cost_guard and should_skip_integer_lot_trade(
        side="buy",
        qty=qty,
        price=price,
        current_position_value=current_position_value,
        target_weight=target_weight,
        total_equity=total_equity,
    ):
        return None
    return Action(side="buy", qty=qty, order_type="limit", price=price, reason="onboarding_tranche")


async def decide(
    *,
    symbol: Optional[str] = None,
    current_weight: float,
    target_weight: float,
    band: float,
    tech_signal: Signal,
    intraday_signal: Optional[Signal],
    sentiment_signal: Optional[Signal],
    valuation_signal: Optional[Signal] = None,
    flow_signal: Optional[Signal] = None,
    market_regime: Optional[str] = None,
    is_defensive: bool = False,
    price: float,
    current_position_qty: float,
    current_position_value: float,
    total_equity: float,
    risk: RiskManager,
    winding_down: bool = False,
    winddown_liquidating: bool = False,
    accumulation_mode: Optional[bool] = None,
    avg_price: float = 0.0,
    swing_signal_threshold: float = SWING_SIGNAL_THRESHOLD,
    buy_size_mult: float = 1.0,
    onboarding_budget_mult: float = 1.0,
    onboarding_days_override: Optional[int] = None,
    war_room_buy_veto: bool = False,
    meta_buy_veto: bool = False,
    meta_size_mult: float = 1.0,
    meta_apply_to_onboarding: bool = False,
    risk_size_mult: float = 1.0,
    exclusion_reason: str = "candidate_dropout",
    defer_isa_dropout: Optional[bool] = None,
    integer_lot_cost_guard: Optional[bool] = None,
) -> Optional[Action]:
    if price <= 0 or total_equity <= 0:
        return None

    if accumulation_mode is None:
        accumulation_mode = getattr(settings, "ACCUMULATION_MODE", False)
    if defer_isa_dropout is None:
        defer_isa_dropout = bool(getattr(settings, "ISA_DROPOUT_LIQUIDATION_DEFER", False))
    if integer_lot_cost_guard is None:
        integer_lot_cost_guard = bool(getattr(settings, "INTEGER_LOT_COST_GUARD_ENABLED", False))

    if winding_down:
        # 사용자가 포트폴리오에서 삭제한 종목: 신규매수는 하지 않고 보유분만 정리한다. 즉시 청산이
        # 아니라 "적절한 매도 타이밍"(결합 시그널 SELL)을 기다리되, 이미 정리 매도가 시작됐거나
        # 기한이 지났으면(winddown_liquidating) 시그널과 무관하게 남은 수량을 끝까지 매도한다.
        if current_position_qty <= 0:
            return None
        if not winddown_liquidating:
            combined = combine_signals(
                tech_signal, intraday_signal, sentiment_signal, valuation_signal, flow=flow_signal
            )
            if combined["direction"] != "SELL":
                return None
        qty = risk.clamp_qty_to_notional(current_position_qty, price, symbol=symbol)
        qty = float(max(1, int(min(qty, current_position_qty))))
        reason = "winddown_liquidation" if winddown_liquidating else "winddown_signal_sell"
        return Action(side="sell", qty=qty, order_type="limit", price=price, reason=reason)

    if target_weight <= 0:
        # "제외 종목" — 단순 후보 탈락(candidate_dropout)과 위험 한도 위반(risk_limit)을 구분한다.
        # 위험 한도 위반은 즉시 청산을 허용하고, ISA/적립식 계좌에서 단순 후보 탈락 유예 플래그가 켜진 경우에만
        # 신규 매수 차단 상태로 보유분 청산을 유예한다(기본값 OFF — 리플레이 검증 후 활성화).
        if current_position_qty <= 0:
            return None
        if bool(accumulation_mode) and defer_isa_dropout and exclusion_reason == "candidate_dropout":
            return None
        side = "sell"
        # 주문 한도보다 비싼 종목(1주 > 한도)도 청산은 되어야 하므로 최소 1주는 허용한다.
        qty = risk.clamp_qty_to_notional(current_position_qty, price, symbol=symbol)
        qty = float(max(1, int(min(qty, current_position_qty))))
        reason = "risk_excluded_liquidation" if exclusion_reason == "risk_limit" else "excluded_liquidation"
        return Action(side=side, qty=qty, order_type="limit", price=price, reason=reason)

    combined = combine_signals(
        tech_signal, intraday_signal, sentiment_signal, valuation_signal, flow=flow_signal
    )
    drift = compute_drift(current_weight, target_weight, band)
    is_uptrend = bool(tech_signal.get("is_uptrend", False))
    ceiling_weight = compute_ceiling_weight(target_weight, band, is_uptrend)
    news_veto = is_bad_news_veto(sentiment_signal)
    is_accumulation = bool(accumulation_mode)
    risk_off_block = (
        market_regime == "RISK_OFF" and not is_defensive and not is_accumulation
    )

    if drift.required_direction == "SELL" and current_weight > ceiling_weight:
        # 밴드+버퍼를 넘어선 과대비중:
        # 손실 보호(Loss Protection Guard): 평단가 대비 손실 상태(현재가 < 평단가 * 0.99)인 종목은
        # 밴드 상한을 초과하더라도 기계적으로 강제 손실 매도하지 않는다.
        # 신규 현금 유입(CASH_INFLOW) 시 타 과소비중 자산 매수를 통해 비중을 자연스럽게 희석한다.
        if avg_price > 0 and price < avg_price * 0.99:
            return None
        # 목표비중이 아니라 밴드 경계(edge_weight())까지만 축소한다(경계 안쪽은 시그널의 몫).
        side = "sell"
        qty = (current_weight - drift.edge_weight()) * total_equity / price
        reason = "band_ceiling_forced_trim"
    else:
        is_downtrend = bool(tech_signal.get("is_downtrend", False))
        # ISA/적립식 계좌: 단기 기술적 하락 시그널에 의한 분할 매도(swing_signal sell) 차단.
        # 우량 자산을 모아가는 장기 계좌에서 바닥 털림을 방지한다.
        # (단, 손절/익절/밴드상한초과/제외청산은 위와 exit_guard에서 정상 실행됨)
        if is_accumulation and combined["direction"] == "SELL":
            return await _onboarding_action(
                symbol=symbol, combined=combined, drift=drift, target_weight=target_weight, price=price,
                current_position_value=current_position_value, total_equity=total_equity, risk=risk,
                accumulation_mode=is_accumulation, is_downtrend=is_downtrend,
                news_veto=news_veto, risk_off_block=risk_off_block,
                onboarding_budget_mult=onboarding_budget_mult,
                onboarding_days_override=onboarding_days_override,
                war_room_buy_veto=war_room_buy_veto,
                integer_lot_cost_guard=integer_lot_cost_guard,
            )

        eff_threshold = float(swing_signal_threshold) if combined["direction"] == "BUY" else SWING_SIGNAL_THRESHOLD
        if combined["direction"] == "HOLD" or combined["strength"] < eff_threshold:
            return await _onboarding_action(
                symbol=symbol, combined=combined, drift=drift, target_weight=target_weight, price=price,
                current_position_value=current_position_value, total_equity=total_equity, risk=risk,
                accumulation_mode=is_accumulation, is_downtrend=is_downtrend,
                news_veto=news_veto, risk_off_block=risk_off_block,
                onboarding_budget_mult=onboarding_budget_mult * (max(0.1, float(risk_size_mult)) if not is_accumulation else 1.0),
                onboarding_days_override=onboarding_days_override,
                war_room_buy_veto=war_room_buy_veto or (meta_buy_veto and meta_apply_to_onboarding and not is_accumulation),
                integer_lot_cost_guard=integer_lot_cost_guard,
            )
        side = combined["direction"].lower()
        if side == "buy":
            if news_veto or risk_off_block or war_room_buy_veto or (meta_buy_veto and not is_accumulation):
                return None
            if not is_accumulation and is_downtrend and settings.REQUIRE_SMA20_FOR_BUY:
                return None
        trade_value = combined["strength"] * SWING_TRADE_MAX_EQUITY_FRACTION * total_equity
        if side == "buy":
            trade_value *= max(0.0, float(buy_size_mult)) * max(0.0, float(meta_size_mult)) * max(0.0, float(risk_size_mult))
            # 백테스트(core/backtest/engine.py)와 동일하게 스윙 매수 상한은 target_weight + band까지만 허용.
            # 강제 축소선(ceiling_weight = target + band + buffer)까지 매수하면 직후 소폭 상승 시
            # band_ceiling_forced_trim -> 30분 뒤 swing_signal 재매수 핑퐁이 반복되는 결함을 원천 차단한다.
            buy_ceiling_weight = target_weight + band
            room_value = max(0.0, buy_ceiling_weight * total_equity - current_position_value)
            trade_value = min(trade_value, room_value)
        elif is_defensive:
            # 방어 헤지 자산(채권·금·단기국채 등)은 포트폴리오 전략적 비중 앵커 역할을 수행한다.
            # 단기 스윙 매도로 손실 청산하거나 목표 비중(target_weight) 미만으로 헤지를 훼손하지 않으며,
            # 목표 초과분(overweight)에 한해서만 수익 구간 부분 축소를 허용한다.
            # (전면 청산은 AI 리밸런싱 제외 또는 exit_guard 손절·트레일링 경로가 전담한다.)
            if avg_price > 0 and price < avg_price * 0.99:
                return None
            excess_value = max(0.0, current_position_value - target_weight * total_equity)
            trade_value = min(trade_value, excess_value)
        else:
            trade_value = min(trade_value, current_position_value)
        if trade_value <= 0:
            return None
        qty = trade_value / price
        reason = "swing_signal"

    # 최종 리스크 클램프 (베토가 아니라 한도 축소) — 기존과 동일
    qty = risk.clamp_qty_to_notional(qty, price, symbol=symbol)
    if side == "buy":
        qty = risk.clamp_buy_qty_to_position_cap(qty, price, current_position_value, total_equity)
    else:
        qty = min(qty, current_position_qty)  # 보유 수량 이상 매도 불가

    qty = float(int(qty))  # 국내주식은 정수 단위 주문
    if qty <= 0:
        return None

    if integer_lot_cost_guard and reason in ("band_ceiling_forced_trim", "swing_signal"):
        if should_skip_integer_lot_trade(
            side=side,
            qty=qty,
            price=price,
            current_position_value=current_position_value,
            target_weight=target_weight,
            total_equity=total_equity,
        ):
            return None

    return Action(side=side, qty=qty, order_type="limit", price=price, reason=reason)
