# core/us_market/signals.py
"""미국 주식 30분봉·일봉 결합 시그널 및 손절/트레일링 익절 감시 모듈.

Finance Jarvis의 기존 퀀트 알고리즘(RSI/MACD/볼린저밴드/추세국면 결합 및 ATR Exit Guard)을
미국 주식 및 ETF에 최적화하여 적용합니다.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional, Tuple

import pandas as pd
import pandas_ta as ta

from core.config import settings
from core.indicators import compute_atr_pct, compute_technical_signal
from core.signal_engine import combine_signals

logger = logging.getLogger(__name__)


def extract_indicator_snapshot(df: pd.DataFrame) -> Dict[str, Any]:
    """DataFrame의 최신 지표(RSI, MACD, 볼린저 밴드, 이평선) 스냅샷 추출."""
    if df.empty or len(df) < 20:
        return {}

    work = df.copy()
    try:
        work.ta.rsi(length=14, append=True)
        work.ta.macd(fast=12, slow=26, signal=9, append=True)
        work.ta.bbands(length=20, std=2, append=True)

        last = work.iloc[-1]
        close = float(last["close"])

        # RSI
        rsi_col = [c for c in work.columns if c.startswith("RSI_")]
        rsi_val = float(last[rsi_col[0]]) if rsi_col and pd.notna(last[rsi_col[0]]) else None

        # MACD
        macd_col = [c for c in work.columns if c.startswith("MACD_") and not c.startswith("MACDh_") and not c.startswith("MACDs_")]
        sig_col = [c for c in work.columns if c.startswith("MACDs_")]
        hist_col = [c for c in work.columns if c.startswith("MACDh_")]

        macd_val = float(last[macd_col[0]]) if macd_col and pd.notna(last[macd_col[0]]) else None
        macds_val = float(last[sig_col[0]]) if sig_col and pd.notna(last[sig_col[0]]) else None
        macdh_val = float(last[hist_col[0]]) if hist_col and pd.notna(last[hist_col[0]]) else None

        # 볼린저 밴드
        bbl_col = [c for c in work.columns if c.startswith("BBL_")]
        bbm_col = [c for c in work.columns if c.startswith("BBM_")]
        bbu_col = [c for c in work.columns if c.startswith("BBU_")]

        bbl_val = float(last[bbl_col[0]]) if bbl_col and pd.notna(last[bbl_col[0]]) else None
        bbm_val = float(last[bbm_col[0]]) if bbm_col and pd.notna(last[bbm_col[0]]) else None
        bbu_val = float(last[bbu_col[0]]) if bbu_col and pd.notna(last[bbu_col[0]]) else None

        # 이동평균
        sma20 = float(work["close"].rolling(20).mean().iloc[-1]) if len(work) >= 20 else None
        sma60 = float(work["close"].rolling(60).mean().iloc[-1]) if len(work) >= 60 else None

        return {
            "close": close,
            "rsi": round(rsi_val, 1) if rsi_val is not None else None,
            "macd": round(macd_val, 3) if macd_val is not None else None,
            "macd_signal": round(macds_val, 3) if macds_val is not None else None,
            "macd_hist": round(macdh_val, 3) if macdh_val is not None else None,
            "bb_lower": round(bbl_val, 2) if bbl_val is not None else None,
            "bb_middle": round(bbm_val, 2) if bbm_val is not None else None,
            "bb_upper": round(bbu_val, 2) if bbu_val is not None else None,
            "sma20": round(sma20, 2) if sma20 is not None else None,
            "sma60": round(sma60, 2) if sma60 is not None else None,
        }
    except Exception as e:
        logger.warning(f"지표 스냅샷 산출 예외: {e}")
        return {}


def evaluate_us_exit_guard(
    current_price: float,
    avg_entry_price: Optional[float],
    peak_price: Optional[float],
    atr_pct: Optional[float] = None,
    *,
    symbol: Optional[str] = None,
    nav_sma20: Optional[float] = None,
    is_uptrend: bool = False,
    df_daily: Optional[pd.DataFrame] = None,
    entry_opened_at: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """보유자의 손절 및 트레일링 익절 조건을 평가한다.

    - 고배당 커버드콜(인컴 슬리브, 3-Sleeve 활성 시): NAV 붕괴(Close < SMA20 × 0.96) 및 TR 손절(-6%)/트레일링(+6%/-5%) 우선 적용.
    - 일반/코어 종목:
      1. 손절: ATR 변동성 기반 동적 손절선(2.0x ATR, 상한 15%).
      2. 트레일링 익절: 진입 후 고점이 무장 기준 이상 달성 후 고점 대비 ATR 기반 하락 시 발동.
    """
    if not avg_entry_price or avg_entry_price <= 0 or current_price <= 0:
        return None

    pnl_pct = (current_price - avg_entry_price) / avg_entry_price
    effective_peak = max(peak_price or avg_entry_price, avg_entry_price, current_price)

    if symbol and getattr(settings, "US_THREE_SLEEVE_ENABLED", False):
        from core import exit_guard
        from core.us_market.strategy import (
            classify_us_symbol_role,
            compute_income_tr_prices,
            evaluate_us_income_guard,
            get_active_us_three_sleeve_config,
        )
        sym_role = classify_us_symbol_role(symbol)
        if sym_role == "CASH_PARKING":
            return None
        ts_cfg = get_active_us_three_sleeve_config()
        if sym_role == "TACTICAL_HIGH_BETA":
            tr_snap = compute_income_tr_prices(
                entry_price=avg_entry_price,
                current_price=current_price,
                raw_peak_price=effective_peak,
                df=df_daily,
                entry_opened_at=entry_opened_at,
            )
            inc_dec = evaluate_us_income_guard(
                current_price=current_price,
                nav_sma20=nav_sma20,
                entry_tr_price=tr_snap["entry_tr_price"],
                peak_tr_price=tr_snap["peak_tr_price"],
                current_tr_price=tr_snap["current_tr_price"],
                config=ts_cfg,
            )
            if inc_dec is not None:
                trig = "STOP_LOSS" if inc_dec.trigger_cooldown else "TRAILING_TAKE_PROFIT"
                return {
                    "trigger": trig,
                    "pnl_pct": round(pnl_pct * 100, 2),
                    "reason": f"🛡️ [{inc_dec.reason}] {inc_dec.detail}",
                }
            return None
        # 3-Sleeve 코어 슬리브: 실전 엔진(core/engine.py)과 동일하게 완화된 ATR 트레일링(+5% 이상 수익 시 15% 분할) 적용
        is_accum = bool(getattr(settings, "ACCUMULATION_MODE", False))
        core_dec = exit_guard.evaluate_exit(
            avg_entry_price,
            effective_peak,
            current_price,
            atr_pct,
            is_uptrend=is_uptrend,
            accumulation_mode=is_accum,
            has_target_weight=True,
            min_current_gain_pct=0.05,
            atr_mult=ts_cfg.core_trailing_atr_mult,
            arm_atr_mult=ts_cfg.core_trailing_arm_atr_mult,
            min_pct=ts_cfg.core_trailing_min_pct,
            max_pct=ts_cfg.core_trailing_max_pct,
            min_arm_pct=ts_cfg.core_trailing_min_arm_pct,
            uptrend_mult=ts_cfg.core_trailing_uptrend_mult,
            uptrend_sell_ratio=ts_cfg.core_trailing_sell_ratio_uptrend,
        )
        if core_dec is not None:
            drop_from_peak = (current_price - effective_peak) / effective_peak
            return {
                "trigger": core_dec.reason,
                "pnl_pct": round(pnl_pct * 100, 2),
                "drop_from_peak": round(drop_from_peak * 100, 2),
                "peak_price": effective_peak,
                "reason": (
                    f"🎯 [3-Sleeve 코어 분할익절] 최고가(${effective_peak:.2f}) 대비 "
                    f"{drop_from_peak * 100:.1f}% 하락 (15% 분할 익절, 평단 대비 {pnl_pct * 100:+.1f}%)"
                ),
            }
        return None

    # 1. ATR 변동성 기반 동적 손절 검사 (3번 안: 노이즈에 robust하게 대응)
    base_stop = abs(settings.STOP_LOSS_PCT)
    if atr_pct and atr_pct > 0:
        # 변동성이 큰 종목은 손절 폭을 atr_pct * 2.0까지 유연하게 확장하여 일중 노이즈 털림 방지 (상한 15%)
        dynamic_stop_pct = min(max(atr_pct * 2.0, base_stop), 0.15)
        stop_desc = f"변동성 적응 손절 기준 -{dynamic_stop_pct * 100:.1f}% (2.0x ATR)"
    else:
        dynamic_stop_pct = base_stop
        stop_desc = f"손절 기준 -{dynamic_stop_pct * 100:.1f}%"

    stop_threshold = -dynamic_stop_pct
    if pnl_pct <= stop_threshold:
        return {
            "trigger": "STOP_LOSS",
            "pnl_pct": round(pnl_pct * 100, 2),
            "reason": (
                f"🚨 [손절 경고] 평단가(${avg_entry_price:.2f}) 대비 "
                f"{pnl_pct * 100:.1f}% 하락 ({stop_desc} 도달)"
            ),
        }

    # 2. 트레일링 익절 검사 (exit_guard와 동일하게 수익 상태 + 비용 보전선 유지)
    from core import exit_guard
    trail_pct, arm_pct = exit_guard.trailing_params(atr_pct, is_uptrend=False)
    if effective_peak >= avg_entry_price * (1.0 + arm_pct):
        stop_price = exit_guard.trailing_stop_price(avg_entry_price, effective_peak, trail_pct)
        drop_from_peak = (current_price - effective_peak) / effective_peak
        if current_price > avg_entry_price and current_price <= stop_price:
            return {
                "trigger": "TRAILING_TAKE_PROFIT",
                "pnl_pct": round(pnl_pct * 100, 2),
                "drop_from_peak": round(drop_from_peak * 100, 2),
                "peak_price": effective_peak,
                "reason": (
                    f"🎯 [트레일링 익절 권고] 최고가(${effective_peak:.2f}) 대비 "
                    f"{drop_from_peak * 100:.1f}% 하락 (수익 보존 익절 타이밍, 평단 대비 +{pnl_pct * 100:.1f}%)"
                ),
            }

    return None


def check_buy_confirmation(
    df_30m: pd.DataFrame,
    df_daily: pd.DataFrame,
    intraday_snap: Dict[str, Any],
    daily_snap: Dict[str, Any],
) -> Tuple[bool, str]:
    """30분봉 및 일봉 캔들을 분석하여 거짓 반등(노이즈)에 의한 조기 매수를 차단한다 (4번 안).

    통과 조건:
    1. 최신 30분봉이 장대 음봉으로 하락 진행 중인 경우 매수 차단.
    2. 최소한 단기 저점 지지(양봉 마감 또는 Higher Low) 확인.
    3. 일봉이 20일선 아래에서 역배열 하락 추세일 때는, 30분봉이 20선(SMA20) 위로 올라서거나
       MACD 히스토그램이 양전환되어야만 매수 확증 인정 (떨어지는 칼날 매수 차단).
    """
    if df_30m.empty or len(df_30m) < 3:
        return True, ""

    last_bar = df_30m.iloc[-1]
    prev_bar = df_30m.iloc[-2]

    last_close = float(last_bar["close"])
    last_open = float(last_bar["open"])
    last_low = float(last_bar["low"])
    prev_low = float(prev_bar["low"])

    # 1. 음봉 하락 진행 중인 경우 확증 실패
    if last_close < last_open:
        candle_body_pct = (last_open - last_close) / last_open
        if candle_body_pct >= 0.003:  # -0.3% 이상의 음봉 하락 진행
            return False, "30분봉 음봉 하락 진행 중 (캔들 지지 미확인)"

    # 2. 일봉 중기 추세가 하락 추세인 경우 (일봉 종가 < SMA20)
    daily_close = daily_snap.get("close")
    daily_sma20 = daily_snap.get("sma20")
    if daily_close and daily_sma20 and daily_close < daily_sma20:
        sma20_30m = intraday_snap.get("sma20")
        macd_hist_30m = intraday_snap.get("macd_hist")
        if sma20_30m and last_close < sma20_30m and (macd_hist_30m is None or macd_hist_30m <= 0):
            return False, "일봉 하락 추세 중 30분봉 SMA20 하회 (역추세 노이즈 경계)"

    # 3. 연속 신저가 갱신 진행 중 (Lower Low 지속 시 하락 파동 진행)
    if len(df_30m) >= 3:
        p2_bar = df_30m.iloc[-3]
        p2_low = float(p2_bar["low"])
        if last_low < prev_low < p2_low and last_close <= last_open:
            return False, "연속 저점 이탈 진행 중 (바닥 다지기 미확인)"

    return True, "캔들 지지 및 단기 반등 확증"


def compute_us_signals(
    symbol: str,
    df_30m: pd.DataFrame,
    df_daily: pd.DataFrame,
    current_price: float,
    holding: Optional[Dict[str, Any]] = None,
    consensus: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """미국 종목의 30분봉 및 일봉 지표, 월가 컨센서스, 보유자 손절/익절을 종합 평가한다."""
    clean_sym = symbol.strip().upper()
    from core.us_market.strategy import (
        CASH_PARKING_ETFS,
        evaluate_us_live_symbol_signal,
        get_active_us_three_sleeve_config,
    )

    # 1. 일봉 기술적 지표 계산 + 백테스트 검증 롤링 소티노(Dual-Sortino) 시그널 결합
    ts_cfg = get_active_us_three_sleeve_config() if getattr(settings, "US_THREE_SLEEVE_ENABLED", False) else None
    daily_signal = compute_technical_signal(df_daily)
    us_sortino_sig = evaluate_us_live_symbol_signal(clean_sym, df_daily, three_sleeve_config=ts_cfg)
    if clean_sym in CASH_PARKING_ETFS:
        daily_signal = {"direction": "HOLD", "strength": 0.0, "is_uptrend": True, "is_downtrend": False}
    elif not df_daily.empty and len(df_daily) >= 15 and us_sortino_sig.get("direction") in ("BUY", "SELL"):
        daily_signal = {
            **daily_signal,
            "direction": us_sortino_sig["direction"],
            "strength": max(float(daily_signal.get("strength", 0.0)), float(us_sortino_sig["strength"])),
            "is_uptrend": us_sortino_sig["is_uptrend"],
            "is_downtrend": us_sortino_sig["is_downtrend"],
        }
    daily_snap = extract_indicator_snapshot(df_daily)

    # 2. 30분봉 기술적 지표 계산
    intraday_signal = compute_technical_signal(df_30m)
    intraday_snap = extract_indicator_snapshot(df_30m)

    # 3. 밸류에이션 / 월가 컨센서스 시그널
    # (4번 안 보정: 일봉 중기 추세가 하락세인 경우, 목표가 괴리율에 의한 맹목적 BUY 왜곡 억제)
    valuation_signal = None
    if consensus and consensus.get("target_gap_pct") is not None:
        gap = consensus["target_gap_pct"]
        recomm = (consensus.get("recommendation_key") or "").lower()
        daily_dir = daily_signal.get("direction", "HOLD")

        if gap >= 20.0 or "buy" in recomm:
            if daily_dir == "SELL":
                # 일봉 하락 추세 역배열 시 괴리율 매수 바이어스 억제 (HOLD 중립화)
                valuation_signal = {"direction": "HOLD", "strength": 0.0}
            else:
                strength = min(1.0, gap / 50.0) if gap > 0 else 0.5
                valuation_signal = {"direction": "BUY", "strength": max(0.4, strength)}
        elif gap <= -5.0 or "underperform" in recomm or "sell" in recomm:
            strength = min(1.0, abs(gap) / 20.0)
            valuation_signal = {"direction": "SELL", "strength": max(0.4, strength)}
        else:
            valuation_signal = {"direction": "HOLD", "strength": 0.0}

    # 4. 결합 시그널 산출
    # combine_signals: tech(0.30) + intraday(0.50) + valuation(0.20)
    combined = combine_signals(
        tech=daily_signal,
        intraday=intraday_signal,
        sentiment=None,
        valuation=valuation_signal,
    )
    combined_action = combined.get("direction", "HOLD")
    strength = round(float(combined.get("strength", 0.0)), 2)

    # 5. Exit Guard (손절 / 트레일링 익절) 평가 (3번 안: ATR 변동성 동적 손절)
    avg_price = holding.get("avg_entry_price") if holding else None
    peak_price = holding.get("peak_price") if holding else None
    atr_pct = compute_atr_pct(df_daily, settings.ATR_LENGTH) if not df_daily.empty else None

    if clean_sym in CASH_PARKING_ETFS:
        exit_info = None
        combined_action = "HOLD"
        strength = 0.0
    else:
        exit_info = evaluate_us_exit_guard(
            current_price,
            avg_price,
            peak_price,
            atr_pct,
            symbol=clean_sym,
            nav_sma20=us_sortino_sig.get("nav_sma20") if us_sortino_sig else None,
            is_uptrend=bool(us_sortino_sig.get("is_uptrend") or daily_signal.get("is_uptrend", False)),
            df_daily=df_daily,
            entry_opened_at=(holding.get("entry_opened_at") if holding else None),
        )

    # 6. 매수 확증 캔들 필터 검사 (4번 안: 노이즈 휩소 및 조기 매수 차단)
    is_buy_confirmed = True
    buy_confirm_reason = ""
    if combined_action == "BUY":
        is_buy_confirmed, buy_confirm_reason = check_buy_confirmation(
            df_30m=df_30m,
            df_daily=df_daily,
            intraday_snap=intraday_snap,
            daily_snap=daily_snap,
        )

    # 7. 사용자 친화적 판단 근거 및 권고 행동 문안 작성
    if exit_info:
        exit_trigger = exit_info["trigger"]
        action_recommendation = exit_info["reason"]
        final_action = "SELL"
    else:
        exit_trigger = "NONE"

        # 지표 기반 서술형 근거 생성
        intra_dir = intraday_signal.get("direction", "HOLD")
        daily_dir = daily_signal.get("direction", "HOLD")
        rsi_30m = intraday_snap.get("rsi")
        rsi_daily = daily_snap.get("rsi")

        reasons = []
        if intra_dir == "BUY":
            reasons.append("30분봉 단기 모멘텀 상승")
            if rsi_30m and rsi_30m < 45:
                reasons.append(f"30분봉 눌림목 구간(RSI {rsi_30m:.0f})")
        elif intra_dir == "SELL":
            reasons.append("30분봉 단기 과열/하락 압력")
            if rsi_30m and rsi_30m > 70:
                reasons.append(f"30분봉 과매수 이탈(RSI {rsi_30m:.0f})")

        if daily_dir == "BUY":
            reasons.append("일봉 중기 상승 추세")
        elif daily_dir == "SELL":
            reasons.append("일봉 하락 추세 경계")

        if consensus and consensus.get("target_gap_pct") is not None:
            gap = consensus["target_gap_pct"]
            prefix = f"기초자산({consensus['underlying']}) " if consensus.get("is_etf_proxy") and consensus.get("underlying") else ""
            if gap > 15 and daily_dir != "SELL":
                reasons.append(f"{prefix}월가 목표가 괴리율 +{gap:.1f}%")

        reason_text = ", ".join(reasons) if reasons else "단기 및 중기 지표 중립"

        if combined_action == "BUY":
            if not is_buy_confirmed:
                # 4번 안: 확증 필터 미통과 시 HOLD 전환 (노이즈 휩소 방지)
                final_action = "HOLD"
                action_recommendation = f"🟡 [관망/지지대기] {buy_confirm_reason}. 바닥 확인 전 조기 진입 차단 ({reason_text})"
            elif strength >= 0.6:
                final_action = "BUY"
                action_recommendation = f"🟢 [적극 매수] {reason_text} (시그널 강도 {int(strength*100)}%). 분할 매수 적기"
            else:
                final_action = "BUY"
                action_recommendation = f"🟢 [매수 관심] {reason_text} (시그널 강도 {int(strength*100)}%). 지지선 확인 후 접근"
        elif combined_action == "SELL":
            final_action = "SELL"
            if strength >= 0.6:
                action_recommendation = f"🔴 [비중 축소/매도] {reason_text} (시그널 강도 {int(strength*100)}%). 차익 실현 고려"
            else:
                action_recommendation = f"🔴 [분할 매도] {reason_text} (시그널 강도 {int(strength*100)}%). 리스크 관리"
        else:
            final_action = "HOLD"
            action_recommendation = f"🟡 [관망/보유] {reason_text}. 뚜렷한 진입 신호 대기"

    # 보유 포지션 손익률 계산
    pnl_pct = None
    if avg_price and avg_price > 0 and current_price > 0:
        pnl_pct = round(((current_price - avg_price) / avg_price) * 100, 2)

    return {
        "symbol": clean_sym,
        "price": current_price,
        "daily_signal": daily_signal,
        "intraday_signal": intraday_signal,
        "valuation_signal": valuation_signal,
        "combined_action": final_action,
        "strength": strength,
        "exit_trigger": exit_trigger,
        "action_recommendation": action_recommendation,
        "pnl_pct": pnl_pct,
        "daily_snapshot": daily_snap,
        "intraday_snapshot": intraday_snap,
        "sortino_signal": us_sortino_sig,
    }

