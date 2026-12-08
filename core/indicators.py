# core/indicators.py
"""기술적 지표 기반 매매 시그널. pandas-ta로 계산하며 수식을 직접 구현하지 않는다
(단, CCI는 예외 - pandas_ta 3.0.6의 cci() 자체에 버그가 있어 직접 계산한다. 아래
_compute_cci 참고)."""
import math
from typing import Any, Dict, List, Optional

import pandas as pd
import pandas_ta as ta

MIN_BARS_REQUIRED = 35
CCI_COLUMN = "CCI_20"


def _first_matching_column(df: pd.DataFrame, prefix: str) -> Optional[str]:
    for col in df.columns:
        if col.startswith(prefix):
            return col
    return None


def _compute_cci(df: pd.DataFrame, length: int = 20, c: float = 0.015) -> pd.Series:
    """CCI = (전형가 - 전형가의 이동평균) / (c * 전형가의 평균절대편차).

    pandas_ta 3.0.6의 cci()는 괄호 누락으로 이 식이 아니라
    "전형가 - 이동평균/(c*평균절대편차)"를 계산해 터무니없는 값을 낸다(실측 검증됨,
    수동 계산 대비 수백~수천 배 차이) - 그래서 여기서만 표준 공식대로 직접 계산한다."""
    typical_price = (df["high"] + df["low"] + df["close"]) / 3
    sma_tp = typical_price.rolling(length).mean()
    mean_deviation = (typical_price - sma_tp).abs().rolling(length).mean()
    return (typical_price - sma_tp) / (c * mean_deviation)


def chart_rows_to_dataframe(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    """KIS inquire-daily-itemchartprice의 output2 리스트를 OHLCV DataFrame으로 변환.

    KIS는 최신 날짜가 먼저 오도록 반환하므로 시간 순으로 뒤집어준다.
    """
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.rename(
        columns={
            "stck_bsop_date": "date",
            "stck_oprc": "open",
            "stck_hgpr": "high",
            "stck_lwpr": "low",
            "stck_clpr": "close",
            "acml_vol": "volume",
        }
    )
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d")
    df = df.sort_values("date").reset_index(drop=True)
    return df


def chart_rows_to_dataframe_overseas(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    """해외주식 일봉(meritz_overseas.get_daily_chart) 리스트를 OHLCV DataFrame으로 변환.

    메리츠 원시 필드(date/oprc/hprc/lprc/prpr/acml_vol)와 정규화 필드(xymd/open/high/low/clos/tvol)를
    모두 수용한다.
    """
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    rename_map = {}
    if "date" not in df.columns and "xymd" in df.columns:
        rename_map["xymd"] = "date"
    if "open" not in df.columns and "oprc" in df.columns:
        rename_map["oprc"] = "open"
    if "high" not in df.columns and "hprc" in df.columns:
        rename_map["hprc"] = "high"
    if "low" not in df.columns and "lprc" in df.columns:
        rename_map["lprc"] = "low"
    if "close" not in df.columns:
        if "prpr" in df.columns:
            rename_map["prpr"] = "close"
        elif "clos" in df.columns:
            rename_map["clos"] = "close"
    if "volume" not in df.columns:
        if "acml_vol" in df.columns:
            rename_map["acml_vol"] = "volume"
        elif "tvol" in df.columns:
            rename_map["tvol"] = "volume"
    if rename_map:
        df = df.rename(columns=rename_map)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["date"] = pd.to_datetime(df["date"], format="%Y%m%d")
    df = df.sort_values("date").reset_index(drop=True)
    return df


def compute_technical_signal(df: pd.DataFrame) -> Dict[str, Any]:
    """RSI/MACD/볼린저밴드 및 이동평균 추세를 종합해 -1.0(강한 매도)~+1.0(강한 매수) 점수를 낸다.

    단순 평균회귀(역추세)에 치우쳐 강한 상승장에서 주도주를 조기 매도하거나 하락장에서
    물타기하는 한계를 극복하기 위해, 이동평균선(SMA20/SMA60) 기반의 추세 국면(Trend Regime)을
    반영합니다:
    - 상승 추세(Uptrend): RSI 50~75를 모멘텀 매수(+0.6), 40~50을 눌림목 매수(+0.9)로 해석하며,
      볼린저 밴드 상단 돌파(%B >= 0.8)를 '밴드 워킹 추세 지속(+0.8)'으로 인정.
    - 하락 추세(Downtrend): 반등 시 매도(-1.0), 과매도(<30)에서도 추가 하락 위험 경계(-0.2).
    - 횡보/중립: 기존의 부드러운 연속값 평균회귀 점수 유지.
    """
    if len(df) < MIN_BARS_REQUIRED:
        return {
            "direction": "HOLD",
            "strength": 0.0,
            "detail": "데이터 부족",
            "is_uptrend": False,
            "is_downtrend": False,
            "above_sma20": True,
        }

    work = df.copy()
    work.ta.rsi(length=14, append=True)
    work.ta.macd(fast=12, slow=26, signal=9, append=True)
    work.ta.bbands(length=20, std=2, append=True)
    last = work.iloc[-1]
    close = float(last["close"])

    sma20 = float(work["close"].rolling(20).mean().iloc[-1]) if len(work) >= 20 else close
    above_sma20 = (close >= sma20)
    if len(work) >= 60:
        sma60 = float(work["close"].rolling(60).mean().iloc[-1])
        # 종가가 20일선 아래로 이탈하면 상승추세 우대(무조건 매수 가산·넓은 트레일링/버퍼)를 즉시 해제한다.
        is_uptrend = (sma20 >= sma60) and above_sma20
        is_downtrend = (sma20 < sma60) and (close < sma20)
    else:
        is_uptrend = False
        is_downtrend = False

    votes: List[float] = []

    # 1. RSI
    rsi_col = _first_matching_column(work, "RSI_")
    if rsi_col and pd.notna(last.get(rsi_col)):
        rsi = float(last[rsi_col])
        if is_uptrend:
            if rsi >= 80.0:
                vote_rsi = -0.5  # 극단적 과열 시에만 완만한 경고
            elif rsi >= 50.0:
                vote_rsi = 0.6   # 강세 모멘텀 지속
            elif rsi >= 40.0:
                vote_rsi = 0.9   # 추세 내 최적의 눌림목 매수
            else:
                vote_rsi = 0.2
        elif is_downtrend:
            if rsi < 30.0:
                vote_rsi = -0.2  # 하락장 과매도는 하락 지속 위험 (물타기 금지)
            elif rsi > 40.0:
                vote_rsi = -1.0  # 하락장 반등 시 강력 매도
            else:
                vote_rsi = -0.6
        else:
            # 횡보/중립: 50=중립, 30/70에서 ±1.0 선형 보간
            vote_rsi = (50.0 - rsi) / 20.0
        votes.append(max(-1.0, min(1.0, vote_rsi)))

    # 2. MACD
    macd_col = _first_matching_column(work, "MACD_")
    macd_sig_col = _first_matching_column(work, "MACDs_")
    if macd_col and macd_sig_col and pd.notna(last.get(macd_col)) and pd.notna(last.get(macd_sig_col)):
        macd = last[macd_col]
        macd_signal = last[macd_sig_col]
        hist_col = _first_matching_column(work, "MACDh_")
        last_hist = last[hist_col] if hist_col else None
        hist_std = work[hist_col].tail(20).std() if hist_col else None
        if hist_std is not None and pd.notna(hist_std) and hist_std > 1e-9 and last_hist is not None and pd.notna(last_hist):
            vote_macd = math.tanh(last_hist / hist_std)
        else:
            vote_macd = 1.0 if macd > macd_signal else -1.0
        votes.append(vote_macd)

    # 3. 볼린저 밴드
    bb_lower_col = _first_matching_column(work, "BBL_")
    bb_upper_col = _first_matching_column(work, "BBU_")
    if bb_lower_col and bb_upper_col and pd.notna(last.get(bb_lower_col)) and pd.notna(last.get(bb_upper_col)):
        bb_lower = last[bb_lower_col]
        bb_upper = last[bb_upper_col]
        if bb_upper > bb_lower:
            percent_b = (close - bb_lower) / (bb_upper - bb_lower)
            if is_uptrend:
                if percent_b >= 0.8:
                    vote_bb = 0.8  # 상승장 상단 돌파는 강력한 모멘텀 (Band Walking)
                elif percent_b <= 0.3:
                    vote_bb = 1.0  # 밴드 하단 터치는 매수 기회
                else:
                    vote_bb = 0.4
            elif is_downtrend:
                if percent_b <= 0.2:
                    vote_bb = -0.8  # 하락장 밴드 하단 이탈은 추가 하락 가속
                elif percent_b >= 0.6:
                    vote_bb = -1.0  # 하락장 밴드 반등 시 강력 매도
                else:
                    vote_bb = -0.5
            else:
                vote_bb = 1.0 - 2.0 * percent_b
            votes.append(max(-1.0, min(1.0, vote_bb)))

    # 4. 추세 국면 팩터 가산/감산
    if is_uptrend:
        votes.append(0.8)
    elif is_downtrend:
        votes.append(-0.8)

    score = sum(votes) / len(votes) if votes else 0.0
    direction = "BUY" if score > 0.15 else "SELL" if score < -0.15 else "HOLD"
    return {
        "direction": direction,
        "strength": min(1.0, abs(score)),
        "detail": f"score={score:.2f}",
        "is_uptrend": is_uptrend,
        "is_downtrend": is_downtrend,
        "above_sma20": above_sma20,
    }


def compute_technical_detail(df: pd.DataFrame) -> Dict[str, Any]:
    """RSI/MACD/CCI/볼린저밴드의 원시 수치를 그대로 반환한다.

    compute_technical_signal과는 완전히 독립된 함수다 — 일부러 계산을 공유하지 않는다.
    이 함수는 signal_engine의 실거래 판단(compute_technical_signal)에는 전혀 쓰이지
    않고, AI 포트폴리오 에이전트가 참고할 원시 컨텍스트로만 쓰인다. 공유 헬퍼로 묶으면
    리팩터링 실수 하나가 실거래 경로까지 건드릴 위험이 생기므로, 약간의 중복 계산을
    감수하고 분리를 유지한다(90개 안팎의 행이라 계산 비용 자체는 무시할 수준).
    """
    if len(df) < MIN_BARS_REQUIRED:
        return {}

    work = df.copy()
    work.ta.rsi(length=14, append=True)
    work.ta.macd(fast=12, slow=26, signal=9, append=True)
    work.ta.bbands(length=20, std=2, append=True)
    # pandas_ta 3.0.6의 cci()는 소스 코드에 괄호가 빠져 있다: 올바른 식은
    # (typical_price - sma(typical_price)) / (c * mad(typical_price))인데 실제 코드는
    # typical_price - sma(typical_price) / (c * mad(typical_price))로 계산돼 터무니없이
    # 큰 값이 나온다 (실측 검증됨). RSI/MACD/BB는 수동 계산과 정확히 일치함을 확인했으니
    # 이 세 개는 그대로 쓰고, CCI만 직접 계산한다.
    work[CCI_COLUMN] = _compute_cci(work, length=20)
    last = work.iloc[-1]

    detail: Dict[str, Any] = {}

    try:
        rsi = last[_first_matching_column(work, "RSI_")]
        if pd.notna(rsi):
            detail["rsi"] = round(float(rsi), 1)  # <30 과매도(매수관점), >70 과매수
    except KeyError:
        pass

    try:
        macd = last[_first_matching_column(work, "MACD_")]
        macd_signal = last[_first_matching_column(work, "MACDs_")]
        if pd.notna(macd) and pd.notna(macd_signal):
            detail["macd"] = round(float(macd), 2)
            detail["macd_signal"] = round(float(macd_signal), 2)
            detail["macd_cross"] = "golden" if macd > macd_signal else "dead"
    except KeyError:
        pass

    cci = last[CCI_COLUMN]
    if pd.notna(cci):
        detail["cci"] = round(float(cci), 1)  # >100 과매수/강한상승, <-100 과매도/강한하락

    try:
        bb_lower = last[_first_matching_column(work, "BBL_")]
        bb_upper = last[_first_matching_column(work, "BBU_")]
        close = last["close"]
        if pd.notna(bb_lower) and pd.notna(bb_upper) and bb_upper > bb_lower:
            # %B: 0=하단 밴드, 0.5=중단(이동평균), 1=상단 밴드
            detail["bb_percent_b"] = round(float((close - bb_lower) / (bb_upper - bb_lower)), 2)
    except KeyError:
        pass

    return detail


def compute_atr_pct(df: pd.DataFrame, length: int) -> Optional[float]:
    """ATR(단순 이동평균 True Range) / 최근 종가. 봉이 부족하거나 값이 비정상이면 None."""
    if df is None or df.empty or len(df) < length + 1:
        return None
    prev_close = df["close"].shift(1)
    true_range = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()], axis=1
    ).max(axis=1)
    atr = true_range.rolling(length).mean().iloc[-1]
    last_close = df["close"].iloc[-1]
    if pd.isna(atr) or pd.isna(last_close) or last_close <= 0 or atr <= 0:
        return None
    return float(atr / last_close)
