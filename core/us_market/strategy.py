# core/us_market/strategy.py
"""미국장 Core 65 / SGOV 35 실전 전략 및 과거 3-Sleeve, Dual-Sortino 비교 엔진.

소프트웨어 공학적 설계 원칙:
1. 단일 진실 공급원 (Single Source of Truth & DRY):
   - 백테스트 시뮬레이터(`core/backtest/us_strategy.py`), 실시간 자동매매 엔진(`core/engine.py`),
     미국장 리밸런싱 엔진(`core/us_market/rebalance.py`), 30분 시그널 스캐너(`core/us_market/signals.py`),
     미국장 종목 발굴 엔진(`core/us_market/discovery.py`)이
     모두 이 모듈의 단일 수식(`compute_dual_sortino_matrices`, `evaluate_us_income_guard`)과
     단일 파라미터(`USDualSortinoConfig`, `USThreeSleeveConfig`)를 공유하여
     백테스트와 실전 매매 간의 구현 괴리(Implementation Drift)를 원천 차단합니다.
2. 단방향 의존성 규칙 (Clean Architecture Dependency Rule):
   - 실시간 운영 엔진(`core/engine.py`, `core/us_market/*`)이 백테스트 패키지(`core/backtest/*`)에 역의존하지 않고,
     실전 엔진과 백테스트 엔진이 모두 도메인 전략 계층인 `core/us_market/strategy.py`를 바라봅니다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

TRADING_DAYS_PER_YEAR = 252

# 현금 파킹형 초단기 국채 ETF (단타 매매 및 기계적 손절 제외)
CASH_PARKING_ETFS: Set[str] = {"SGOV", "BIL", "SHV", "SHY", "USFR", "TFLO"}

# 고배당 커버드콜 / 위클리 옵션 인컴 ETF (3-Sleeve 인컴 슬리브 전담: Total-Return + NAV 안정성 가드 필수)
TACTICAL_HIGH_BETA_ETFS: Set[str] = {
    "TSLW", "PLTW", "TSLY", "NVDY", "CONY", "MSTY", "SPCX",
    "AMZY", "CHPY", "QDTY", "SDTY", "XDTY", "RDTY", "YANT",
    "QDTE", "XDTE", "RDTE", "JEPI", "JEPQ", "ULTY", "YMAX", "YMAG",
    "AIPI", "FEPI", "NVYY", "TSYY", "APLY", "GOOY", "MSFO", "NFLY",
    "FBY", "PLTY", "SMCY", "LFGY", "GPTY", "NVDW", "AMZW", "GOOW",
    "MSFW", "METW", "AAPW", "HOOW", "COIW",
}

# 향후 신규 발굴/편입되는 커버드콜·옵션인컴 ETF를 자동 판별하기 위한 키워드
_INCOME_ETF_NAME_KEYWORDS = (
    "option income",
    "covered call",
    "yieldmax",
    "0dte",
    "weeklypay",
    "weekly pay",
    "income strategy etf",
    "커버드콜",
    "옵션인컴",
)

# 가치/배당 및 시장지수 방어형 코어 ETF (브레드스 측정 시 성장/매크로 엔진과 구분)
DEFENSIVE_CORE_ETFS: Set[str] = {"SCHD", "VOO", "SPY", "DIA", "IWM", "VTI"}


@dataclass(frozen=True)
class USDualSortinoConfig:
    """미국장 Dual-Sortino 기본 하이퍼파라미터."""
    # Model A: 중기 롤링 소티노 확장 국면 파라미터
    model_a_fast_ret_days: int = 15
    model_a_slow_ret_days: int = 30
    model_a_fast_sma_days: int = 10
    model_a_slow_sma_days: int = 20
    model_a_sma_tolerance: float = 0.998
    model_a_dvol_days: int = 30
    model_a_dvol_power: float = 2.0
    model_a_rebalance_days: int = 10

    # Model B: 단기 전술 소티노 방어/돌파 국면 파라미터
    model_b_fast_ret_days: int = 5
    model_b_slow_ret_days: int = 20
    model_b_fast_sma_days: int = 7
    model_b_slow_sma_days: int = 15
    model_b_dvol_days: int = 20
    model_b_dvol_power: float = 1.0
    model_b_rebalance_days: int = 2

    # 공통 모멘텀 가중치 및 브레드스 국면 전환 임계값
    fast_mom_weight: float = 0.40
    slow_mom_weight: float = 0.60
    min_raw_momentum: float = 0.005
    min_downside_vol_floor: float = 0.03
    breadth_sma_days: int = 20
    breadth_ret_days: int = 30
    breadth_min_ret: float = 0.02
    breadth_ma_window: int = 15
    breadth_defensive_threshold: float = 0.205


@dataclass(frozen=True)
class USThreeSleeveConfig:
    """3년 순수 USD 백테스트(IS/OOS + 배당세 15% 세후 + 소액 검증)로 확정된 User Core 3-Sleeve 파라미터.

    - 코어 슬리브 (65%): 사용자 핵심 성장/배당 코어 복리 운용 (완화된 15% 분할 익절, +12%p 밴드 상한)
    - 인컴 슬리브 (30%): 고배당 커버드콜 Top-2 (Total-Return 정배열 + Raw Close NAV 안정 필터 필수)
    - 현금 쉴드 (SGOV 5% ~ 35%): 미충족 인컴 슬롯 및 Risk-Off(Breadth <= 0.30) 시 즉시 SGOV 대피
    """
    core_budget: float = 0.65
    income_budget: float = 0.30
    sgov_floor: float = 0.05
    core_weight_mode: str = "user_weights"  # "user_weights" | "blend_50_50" | "equal"

    # Dual-Sortino & 리밸런싱·브레드스 파라미터
    fast_ret_days: int = 15
    slow_ret_days: int = 30
    fast_sma_days: int = 10
    slow_sma_days: int = 20
    dvol_days: int = 30
    dvol_power: float = 2.0
    rebalance_trading_days: int = 20
    breadth_sma_days: int = 20
    breadth_ret_days: int = 30
    breadth_min_ret: float = 0.01
    breadth_ma_window: int = 15
    breadth_defensive_threshold: float = 0.30
    top_k_income: int = 2

    # 인컴 슬리브 NAV 안정성 및 Total-Return 가드
    income_nav_sma_days: int = 20
    income_nav_break_pct: float = 0.96
    income_stop_loss_tr_pct: float = 0.06
    income_trail_arm_tr_pct: float = 0.06
    income_trail_drop_tr_pct: float = 0.05
    income_sl_cooldown_days: int = 10
    income_drift_band_pct: float = 0.04

    # 코어 슬리브 부분 익절 및 밴드 상한
    core_trailing_arm_atr_mult: float = 5.5
    core_trailing_atr_mult: float = 4.5
    core_trailing_min_arm_pct: float = 0.25
    core_trailing_min_pct: float = 0.08
    core_trailing_max_pct: float = 0.20
    core_trailing_uptrend_mult: float = 1.25
    core_trailing_sell_ratio_uptrend: float = 0.15
    core_band_ceiling_pct: float = 0.12
    park_idle_cash_in_sgov: bool = True
    core_sgov: bool = False
    position_cap: float = 0.35


DEFAULT_US_STRATEGY_CONFIG = USDualSortinoConfig()
DEFAULT_US_THREE_SLEEVE_CONFIG = USThreeSleeveConfig()


def get_active_us_three_sleeve_config() -> USThreeSleeveConfig:
    """현재 활성 프로필(settings / .env.meritz)에서 3-Sleeve 전략 설정을 로드한다."""
    from core.config import settings

    return USThreeSleeveConfig(
        core_sgov=settings.US_CORE_SGOV_ENABLED,
        position_cap=min(settings.US_CORE_POSITION_CAP, settings.MAX_POSITION_PCT),
        core_budget=float(getattr(settings, "US_CORE_BUDGET_PCT", 0.65)),
        income_budget=float(getattr(settings, "US_INCOME_BUDGET_PCT", 0.30)),
        sgov_floor=float(getattr(settings, "US_SGOV_FLOOR_PCT", 0.05)),
        core_weight_mode=str(getattr(settings, "US_CORE_WEIGHT_MODE", "user_weights")).strip().lower(),
        rebalance_trading_days=int(getattr(settings, "US_REBALANCE_TRADING_DAYS", 20)),
        breadth_defensive_threshold=float(getattr(settings, "US_BREADTH_DEFENSIVE_THRESHOLD", 0.30)),
        top_k_income=int(getattr(settings, "US_INCOME_TOP_K", 2)),
        income_nav_sma_days=int(getattr(settings, "US_INCOME_NAV_SMA_DAYS", 20)),
        income_nav_break_pct=float(getattr(settings, "US_INCOME_NAV_BREAK_PCT", 0.96)),
        income_stop_loss_tr_pct=float(getattr(settings, "US_INCOME_STOP_LOSS_TR_PCT", 0.06)),
        income_trail_arm_tr_pct=float(getattr(settings, "US_INCOME_TRAIL_ARM_TR_PCT", 0.06)),
        income_trail_drop_tr_pct=float(getattr(settings, "US_INCOME_TRAIL_DROP_TR_PCT", 0.05)),
        income_sl_cooldown_days=int(getattr(settings, "STOP_LOSS_COOLDOWN_DAYS", 10)),
        income_drift_band_pct=float(getattr(settings, "US_INCOME_DRIFT_BAND_PCT", 0.04)),
        core_trailing_arm_atr_mult=float(getattr(settings, "US_CORE_TRAILING_ARM_ATR_MULT", 5.5)),
        core_trailing_atr_mult=float(getattr(settings, "US_CORE_TRAILING_ATR_MULT", 4.5)),
        core_trailing_min_arm_pct=float(getattr(settings, "US_CORE_TRAILING_MIN_ARM_PCT", 0.25)),
        core_trailing_min_pct=float(getattr(settings, "US_CORE_TRAILING_MIN_PCT", 0.08)),
        core_trailing_max_pct=float(getattr(settings, "US_CORE_TRAILING_MAX_PCT", 0.20)),
        core_trailing_uptrend_mult=float(getattr(settings, "US_CORE_TRAILING_UPTREND_MULT", 1.25)),
        core_trailing_sell_ratio_uptrend=float(getattr(settings, "US_CORE_TRAILING_SELL_RATIO", 0.15)),
        core_band_ceiling_pct=float(getattr(settings, "US_CORE_BAND_CEILING_PCT", 0.12)),
        park_idle_cash_in_sgov=bool(getattr(settings, "US_PARK_IDLE_CASH_IN_SGOV", True)),
    )


@dataclass
class DualSortinoMatrices:
    """단일 수식으로 계산된 시계열 지표 및 스코어 매트릭스 컨테이너."""
    close_df: pd.DataFrame          # 시그널 산출 기준 가격 (adj_close 우선, 없으면 close)
    raw_close_df: pd.DataFrame      # 실제 거래 종가 (NAV 안정성 체크 및 체결가용)
    nav_sma20: pd.DataFrame         # raw_close 기준 20일 이동평균 (커버드콜 NAV 잠식 감지용)
    active_syms: List[str]
    core_pool: List[str]
    income_pool: List[str]
    growth_macro_pool: List[str]
    breadth_ma15: pd.Series
    score_a: pd.DataFrame
    score_b: pd.DataFrame
    score_income: pd.DataFrame      # Total-Return 정배열 + Raw Close NAV 안정 가드 통과 인컴 스코어
    fallback_score: pd.DataFrame
    dvol20: pd.DataFrame
    dvol30: pd.DataFrame
    sma7: pd.DataFrame
    sma10: pd.DataFrame
    sma15: pd.DataFrame
    sma20: pd.DataFrame
    raw_a: pd.DataFrame
    raw_b: pd.DataFrame


def is_us_portfolio(symbols: List[str]) -> bool:
    """대상 종목 리스트가 미국장(해외 주식/ETF) 포트폴리오인지 판별."""
    if not symbols:
        return False
    from core.utils.symbol_mapper import is_overseas_symbol
    ovs_count = sum(1 for s in symbols if is_overseas_symbol(s))
    return ovs_count > (len(symbols) / 2.0)


def is_income_covered_call_etf(symbol: str, name: str = "", universe_tag: str = "") -> bool:
    """고배당 커버드콜/옵션인컴 ETF 여부를 정적 화이트리스트 + 종목명/태그 패턴으로 동적 판별."""
    clean = (symbol or "").strip().upper()
    if clean in TACTICAL_HIGH_BETA_ETFS:
        return True
    tag_u = (universe_tag or "").strip().upper()
    if tag_u in ("US_INCOME_ETF", "COVERED_CALL", "OPTION_INCOME"):
        return True
    name_l = (name or "").strip().lower()
    if name_l and any(kw in name_l for kw in _INCOME_ETF_NAME_KEYWORDS):
        return True
    return False


def core_sgov_allowed(symbol: str, name: str = "", universe_tag: str = "") -> bool:
    """Shared eligibility for discovery, targets, replay and the final buy guard."""
    from core.news.etf_mapper import load_etf_map

    sym = symbol.strip().upper()
    if sym == "SGOV":
        return True
    if not sym or sym in CASH_PARKING_ETFS or is_income_covered_call_etf(sym, name, universe_tag):
        return False
    info = load_etf_map().get(sym, {})
    return (info.get("type") != "SINGLE_STOCK"
            and not is_income_covered_call_etf(sym, name=info.get("name") or ""))


def validate_core_sgov_symbols(symbols):
    if "SGOV" not in symbols:
        raise ValueError("Core/SGOV 전략에는 SGOV가 필요합니다.")
    blocked = sorted(s for s in symbols if not core_sgov_allowed(s))
    if blocked:
        raise ValueError(f"Core/SGOV 편입 불가 {blocked}")


def classify_us_symbol_role(symbol: str, name: str = "", universe_tag: str = "") -> str:
    """미국장 종목의 전략적 역할(CASH_PARKING / TACTICAL_HIGH_BETA / DEFENSIVE_CORE / GROWTH_MACRO_CORE) 분류."""
    clean = (symbol or "").strip().upper()
    if clean in CASH_PARKING_ETFS:
        return "CASH_PARKING"
    if is_income_covered_call_etf(clean, name=name, universe_tag=universe_tag):
        return "TACTICAL_HIGH_BETA"
    if clean in DEFENSIVE_CORE_ETFS:
        return "DEFENSIVE_CORE"
    return "GROWTH_MACRO_CORE"


def _to_naive_date(series: pd.Series) -> pd.Series:
    """tz-aware(yfinance 등)와 tz-naive(SQLite 등) 타임스탬프 혼재 시 항상 tz-naive 일자(YYYY-MM-DD)로 정규화."""
    return pd.to_datetime(series.astype(str).str.slice(0, 10), errors="coerce")


def compute_dual_sortino_matrices(
    symbols: List[str],
    data_by_symbol: Dict[str, pd.DataFrame],
    config: USDualSortinoConfig = DEFAULT_US_STRATEGY_CONFIG,
    *,
    use_total_return: bool = True,
    nav_sma_days: int = 20,
    breadth_min_ret_override: Optional[float] = None,
) -> Optional[DualSortinoMatrices]:
    """백테스트와 실전 엔진이 100% 공유하는 단일 벡터화 스코어링 파이프라인.

    - `adj_close` 컬럼이 존재하고 `use_total_return=True`이면 배당이 반영된 Total Return 가격으로
      모멘텀·이동평균·하방변동성을 계산해 주간/월간 배당락 왜곡을 원천 차단합니다.
    - `raw_close_df` 및 `nav_sma20`을 별도 보존하여 고배당 커버드콜 ETF의 원금 잠식(NAV Erosion) 여부를
      정확히 판별(`score_income`)합니다.
    - 브레드스(breadth_ma15) 분모는 전체 풀 크기가 아니라 '당일 실제 상장·유효한 종목 수'를 사용하여
      신규 상장 종목 혼재 시에도 국면 판단이 왜곡되지 않습니다.
    """
    active_syms = [
        s for s in symbols
        if s.strip().upper() not in CASH_PARKING_ETFS
        and s in data_by_symbol
        and data_by_symbol[s] is not None
        and not data_by_symbol[s].empty
    ]
    if not active_syms:
        active_syms = [
            s for s in symbols
            if s in data_by_symbol
            and data_by_symbol[s] is not None
            and not data_by_symbol[s].empty
        ]
    if not active_syms:
        return None

    all_dates_set = set()
    normalized_dfs: Dict[str, pd.DataFrame] = {}
    for s in active_syms:
        df_s = data_by_symbol[s].copy()
        if "date" not in df_s.columns:
            df_s = df_s.reset_index().rename(columns={"Date": "date", "Datetime": "date", "index": "date"})
        df_s["date"] = _to_naive_date(df_s["date"])
        df_s = df_s.dropna(subset=["date"]).drop_duplicates("date")
        normalized_dfs[s] = df_s
        all_dates_set.update(df_s["date"].tolist())
    full_dt = pd.DatetimeIndex(sorted(list(all_dates_set)))
    if len(full_dt) == 0:
        return None

    raw_close_df = pd.DataFrame(
        {
            s: (
                normalized_dfs[s]
                .set_index("date")
                .reindex(full_dt)["close"]
                .pipe(pd.to_numeric, errors="coerce")
                .ffill()
            )
            for s in active_syms
        }
    )

    if use_total_return:
        close_df = pd.DataFrame(
            {
                s: (
                    normalized_dfs[s]
                    .set_index("date")
                    .reindex(full_dt)["adj_close" if "adj_close" in normalized_dfs[s].columns else "close"]
                    .pipe(pd.to_numeric, errors="coerce")
                    .ffill()
                )
                for s in active_syms
            }
        )
    else:
        close_df = raw_close_df.copy()

    ret_df = close_df.pct_change(1).fillna(0.0)
    ann = math.sqrt(TRADING_DAYS_PER_YEAR)

    r_fast_b = close_df.pct_change(config.model_b_fast_ret_days)
    r_fast_a = close_df.pct_change(config.model_a_fast_ret_days)
    r_slow_b = close_df.pct_change(config.model_b_slow_ret_days)
    r_slow_a = close_df.pct_change(config.model_a_slow_ret_days)

    sma5 = close_df.rolling(5, min_periods=1).mean()
    sma7 = close_df.rolling(config.model_b_fast_sma_days, min_periods=2).mean()
    sma10 = close_df.rolling(config.model_a_fast_sma_days, min_periods=3).mean()
    sma15 = close_df.rolling(config.model_b_slow_sma_days, min_periods=5).mean()
    sma20 = close_df.rolling(config.model_a_slow_sma_days, min_periods=5).mean()
    nav_sma20 = raw_close_df.rolling(nav_sma_days, min_periods=min(nav_sma_days, 5)).mean()

    neg_r = ret_df.clip(upper=0.0)
    dvol20 = (
        np.sqrt((neg_r ** 2).rolling(config.model_b_dvol_days, min_periods=5).mean()) * ann
    ).clip(lower=config.min_downside_vol_floor)
    dvol30 = (
        np.sqrt((neg_r ** 2).rolling(config.model_a_dvol_days, min_periods=5).mean()) * ann
    ).clip(lower=config.min_downside_vol_floor)

    core_pool = [s for s in active_syms if not is_income_covered_call_etf(s)]
    if not core_pool:
        core_pool = list(active_syms)
    income_pool = [s for s in active_syms if is_income_covered_call_etf(s)]

    growth_macro_pool = [s for s in core_pool if s.strip().upper() not in DEFENSIVE_CORE_ETFS]
    if not growth_macro_pool:
        growth_macro_pool = list(core_pool)

    # 1. 인과적 시장 브레드스(Breadth) — 당일 실제 상장·유효 종목 수 기준 정규화
    eff_breadth_min_ret = (
        config.breadth_min_ret if breadth_min_ret_override is None else breadth_min_ret_override
    )
    valid_growth = close_df[growth_macro_pool].notna() & sma20[growth_macro_pool].notna()
    breadth_daily = (
        valid_growth
        & (close_df[growth_macro_pool] >= sma20[growth_macro_pool])
        & (r_slow_a[growth_macro_pool].fillna(-1.0) > eff_breadth_min_ret)
    ).sum(axis=1)
    valid_growth_cnt = valid_growth.sum(axis=1).clip(lower=1)
    breadth_ratio = breadth_daily / valid_growth_cnt
    breadth_ma15 = breadth_ratio.rolling(config.breadth_ma_window, min_periods=1).mean().fillna(0.67)

    # 2. Model A 스코어 (Core Macro/Growth Rolling Sortino)
    raw_a = (
        config.fast_mom_weight * r_fast_a[core_pool].fillna(0.0)
        + config.slow_mom_weight * r_slow_a[core_pool].fillna(r_fast_b[core_pool].fillna(0.0))
    )
    cond_a = (
        close_df[core_pool].notna()
        & sma20[core_pool].notna()
        & (close_df[core_pool] >= sma10[core_pool])
        & (sma10[core_pool] >= sma20[core_pool] * config.model_a_sma_tolerance)
        & (raw_a > config.min_raw_momentum)
    )
    score_a = (raw_a / (dvol30[core_pool] ** config.model_a_dvol_power)).where(cond_a, -999.0)

    # 3. Model B 스코어 (Tactical Fast Breakout Sortino)
    raw_b = (
        config.fast_mom_weight * r_fast_b[active_syms].fillna(0.0)
        + config.slow_mom_weight * r_slow_b[active_syms].fillna(r_fast_b[active_syms].fillna(0.0))
    )
    cond_b = (
        close_df[active_syms].notna()
        & sma15[active_syms].notna()
        & (close_df[active_syms] >= sma7[active_syms])
        & (sma7[active_syms] >= sma15[active_syms])
        & (raw_b > config.min_raw_momentum)
    )
    score_b = (raw_b / (dvol20[active_syms] ** config.model_b_dvol_power)).where(cond_b, -999.0)

    # 4. 3-Sleeve 인컴 스코어 (Total-Return 정배열 + Raw Close NAV 안정 가드 동시 충족)
    if income_pool:
        raw_inc = (
            config.fast_mom_weight * r_fast_a[income_pool].fillna(0.0)
            + config.slow_mom_weight * r_slow_a[income_pool].fillna(r_fast_b[income_pool].fillna(0.0))
        )
        nav_ok = (
            raw_close_df[income_pool].notna()
            & nav_sma20[income_pool].notna()
            & (raw_close_df[income_pool] >= nav_sma20[income_pool])
        )
        tr_uptrend = (
            close_df[income_pool].notna()
            & sma20[income_pool].notna()
            & (close_df[income_pool] >= sma10[income_pool])
            & (sma10[income_pool] >= sma20[income_pool] * 0.99)
            & (raw_inc > config.min_raw_momentum)
        )
        score_income = (raw_inc / (dvol30[income_pool] ** config.model_a_dvol_power)).where(
            nav_ok & tr_uptrend, -999.0
        )
    else:
        score_income = pd.DataFrame(index=full_dt)

    # 5. 초단기 데이터 폴백 스코어
    fallback_cond = close_df[core_pool] >= sma5[core_pool]
    fallback_score = r_fast_b[core_pool].fillna(0.0).where(fallback_cond, -999.0)

    return DualSortinoMatrices(
        close_df=close_df,
        raw_close_df=raw_close_df,
        nav_sma20=nav_sma20,
        active_syms=active_syms,
        core_pool=core_pool,
        income_pool=income_pool,
        growth_macro_pool=growth_macro_pool,
        breadth_ma15=breadth_ma15,
        score_a=score_a,
        score_b=score_b,
        score_income=score_income,
        fallback_score=fallback_score,
        dvol20=dvol20,
        dvol30=dvol30,
        sma7=sma7,
        sma10=sma10,
        sma15=sma15,
        sma20=sma20,
        raw_a=raw_a,
        raw_b=raw_b,
    )


@dataclass
class USIncomeExitDecision:
    reason: str          # "INCOME_STOP_LOSS" | "INCOME_NAV_BREAK" | "INCOME_TRAILING_TP"
    sell_ratio: float = 1.0
    trigger_cooldown: bool = False
    detail: str = ""


def evaluate_us_income_guard(
    current_price: float,
    nav_sma20: Optional[float],
    entry_tr_price: float,
    peak_tr_price: Optional[float],
    current_tr_price: float,
    config: USThreeSleeveConfig = DEFAULT_US_THREE_SLEEVE_CONFIG,
) -> Optional[USIncomeExitDecision]:
    """고배당 커버드콜(인컴 슬리브) 전용 손절·NAV 붕괴·Total-Return 트레일링 익절 순수 함수.

    백테스트·실전 엔진(`core/engine.py`)·알림 스캐너(`core/us_market/signals.py`)가 100% 공유한다.
    1. Total-Return 손절: 배당 포함 총수익이 -6% 이하로 하락 시 전량 청산 + 10일 쿨다운.
    2. NAV 붕괴 방어: 실제 종가가 20일 이동평균 대비 -4% 이탈(`Close < SMA20 * 0.96`) 시 원금 잠식 차단 전량 청산 + 10일 쿨다운.
    3. Total-Return 트레일링 익절: 총수익 고점 +6% 이상 달성 후 고점 대비 -5% 하락 시 전량 익절.
    """
    if current_price <= 0 or entry_tr_price <= 0 or current_tr_price <= 0:
        return None

    tr_pnl = (current_tr_price - entry_tr_price) / entry_tr_price
    if tr_pnl <= -config.income_stop_loss_tr_pct:
        return USIncomeExitDecision(
            reason="INCOME_STOP_LOSS",
            sell_ratio=1.0,
            trigger_cooldown=True,
            detail=f"인컴 ETF 총수익(TR) 손절 도달 ({tr_pnl * 100:+.1f}% <= -{config.income_stop_loss_tr_pct * 100:.1f}%)",
        )

    if nav_sma20 is not None and nav_sma20 > 0 and current_price < nav_sma20 * config.income_nav_break_pct:
        gap_pct = (current_price / nav_sma20 - 1.0) * 100.0
        return USIncomeExitDecision(
            reason="INCOME_NAV_BREAK",
            sell_ratio=1.0,
            trigger_cooldown=True,
            detail=f"고배당 ETF NAV 붕괴 방어 (현재가 ${current_price:.2f} < SMA20 ${nav_sma20:.2f} × {config.income_nav_break_pct:.2f}, {gap_pct:+.1f}%)",
        )

    eff_peak = max(peak_tr_price or entry_tr_price, entry_tr_price, current_tr_price)
    tr_peak_gain = (eff_peak - entry_tr_price) / entry_tr_price
    tr_drop = (current_tr_price - eff_peak) / eff_peak
    if tr_peak_gain >= config.income_trail_arm_tr_pct and tr_drop <= -config.income_trail_drop_tr_pct:
        return USIncomeExitDecision(
            reason="INCOME_TRAILING_TP",
            sell_ratio=1.0,
            trigger_cooldown=False,
            detail=f"인컴 ETF 총수익(TR) 트레일링 익절 (고점 대비 {tr_drop * 100:.1f}%, 총수익 {tr_pnl * 100:+.1f}%)",
        )

    return None


def merge_total_return_columns(
    broker_df: Optional[pd.DataFrame],
    yf_df: Optional[pd.DataFrame],
) -> Optional[pd.DataFrame]:
    """브로커 일봉(OHLCV)에 yfinance의 배당보정 비율(adj_close/close)과 dividends를 날짜 정렬 병합.

    - 브로커의 실시간 당일 캔들(OHLCV)을 보존하면서도 고배당 커버드콜 ETF의 배당락 왜곡을
      제거한 Total-Return(`adj_close`) 컬럼을 제공한다.
    - yf_df가 비어 있거나 adj_close가 없으면 원본 broker_df를 그대로 반환한다.
    """
    if broker_df is None or broker_df.empty:
        return yf_df if (yf_df is not None and not yf_df.empty) else broker_df
    if yf_df is None or yf_df.empty or "adj_close" not in yf_df.columns or "close" not in yf_df.columns:
        return broker_df

    try:
        out = broker_df.copy()
        yf_work = yf_df.copy()
        if "date" not in out.columns:
            out = out.reset_index().rename(columns={"Date": "date", "Datetime": "date", "index": "date"})
        if "date" not in yf_work.columns:
            yf_work = yf_work.reset_index().rename(columns={"Date": "date", "Datetime": "date", "index": "date"})

        out["_dt_key"] = _to_naive_date(out["date"])
        yf_work["_dt_key"] = _to_naive_date(yf_work["date"])
        yf_work = yf_work.dropna(subset=["_dt_key"]).drop_duplicates("_dt_key", keep="last").sort_values("_dt_key")

        yf_close = pd.to_numeric(yf_work["close"], errors="coerce")
        yf_adj = pd.to_numeric(yf_work["adj_close"], errors="coerce")
        valid_mask = (yf_close > 0) & (yf_adj > 0)
        if not valid_mask.any():
            return broker_df

        yf_work = yf_work.loc[valid_mask].copy()
        yf_work["_tr_ratio"] = yf_adj.loc[valid_mask] / yf_close.loc[valid_mask]
        if "dividends" in yf_work.columns:
            yf_work["_div"] = pd.to_numeric(yf_work["dividends"], errors="coerce").fillna(0.0)
        else:
            yf_work["_div"] = 0.0

        ratio_series = yf_work.set_index("_dt_key")["_tr_ratio"]
        div_series = yf_work.set_index("_dt_key")["_div"]

        # 날짜 union 기준으로 ffill/bfill하여 당일 실시간 브로커 캔들에도 최신 배당보정비율 적용
        all_idx = ratio_series.index.union(pd.DatetimeIndex(out["_dt_key"].dropna().unique())).sort_values()
        aligned_ratio = ratio_series.reindex(all_idx).ffill().bfill().fillna(1.0)
        aligned_div = div_series.reindex(all_idx).fillna(0.0)

        out_ratio = out["_dt_key"].map(aligned_ratio).fillna(1.0)
        out_close = pd.to_numeric(out["close"], errors="coerce")
        out["adj_close"] = out_close * out_ratio
        out["dividends"] = out["_dt_key"].map(aligned_div).fillna(0.0)
        out = out.drop(columns=["_dt_key"])
        return out
    except Exception:
        return broker_df


def compute_income_tr_prices(
    entry_price: float,
    current_price: float,
    raw_peak_price: Optional[float],
    df: Optional[pd.DataFrame],
    *,
    entry_opened_at: Optional[float] = None,
    persisted_peak_tr: Optional[float] = None,
    segment_start: Optional[float] = None,
    session_high: Optional[float] = None,
) -> Dict[str, float]:
    """보유 진입 시점 이후 누적 배당을 반영한 인컴 ETF Total-Return(TR) 가격 스냅샷 산출.

    - 백테스트(`core/backtest/us_strategy.py`)가 `adj_close`로 TR 손절(-6%) 및 TR 트레일링(+6%/-5%)을
      평가하는 것과 동일하게, 실전에서도 배당락으로 인한 원시 주가 하락이 총수익 손절로 오발동하지
      않도록 `r_now / r0` 배당보정 승수를 적용한다.
    - `entry_opened_at`이 없거나 `df`에 `adj_close`가 없으면 안전하게 `tr_factor=1.0`(원시 가격) 폴백.
    """
    base_peak = max(
        float(entry_price or 0.0),
        float(raw_peak_price or 0.0),
        float(persisted_peak_tr or 0.0),
        float(current_price or 0.0),
        float(session_high or 0.0),
    )
    fallback = {
        "entry_tr_price": float(entry_price or 0.0),
        "peak_tr_price": base_peak,
        "current_tr_price": float(current_price or 0.0),
        "tr_factor": 1.0,
    }
    if (
        entry_price <= 0
        or current_price <= 0
        or entry_opened_at is None
        or df is None
        or df.empty
        or "adj_close" not in df.columns
        or "close" not in df.columns
    ):
        return fallback

    try:
        work = df.copy()
        if "date" not in work.columns:
            work = work.reset_index().rename(columns={"Date": "date", "Datetime": "date", "index": "date"})
        work["_dt"] = _to_naive_date(work["date"])
        work["_c"] = pd.to_numeric(work["close"], errors="coerce")
        work["_ac"] = pd.to_numeric(work["adj_close"], errors="coerce")
        work = work.dropna(subset=["_dt", "_c", "_ac"])
        work = work[(work["_c"] > 0) & (work["_ac"] > 0)].drop_duplicates("_dt", keep="last").sort_values("_dt")
        if work.empty:
            return fallback

        work["_ratio"] = work["_ac"] / work["_c"]
        entry_dt = pd.Timestamp(
            datetime.fromtimestamp(float(entry_opened_at), tz=ZoneInfo("America/New_York")).date()
        )
        before = work[work["_dt"] <= entry_dt]
        r0 = float(before["_ratio"].iloc[-1]) if not before.empty else float(work["_ratio"].iloc[0])
        r_now = float(work["_ratio"].iloc[-1])
        if r0 <= 0 or r_now <= 0:
            return fallback

        tr_factor = max(1.0, r_now / r0)
        current_tr = float(current_price) * tr_factor

        # Keep dividend accrual from entry, but never restore pre-trim highs.
        peak_start = pd.Timestamp(datetime.fromtimestamp(
            segment_start or entry_opened_at, tz=ZoneInfo("America/New_York")
        ).date())
        after = work[work["_dt"] > peak_start]
        hist_peak_tr = 0.0
        if not after.empty:
            bar_factors = (after["_ratio"] / r0).clip(lower=1.0)
            hist_peak_tr = float((after["_c"] * bar_factors).max())

        peak_tr = max(
            float(entry_price),
            float(raw_peak_price or entry_price),
            float(persisted_peak_tr or entry_price),
            hist_peak_tr,
            float(session_high or 0.) * tr_factor,
            current_tr,
        )
        return {
            "entry_tr_price": float(entry_price),
            "peak_tr_price": float(peak_tr),
            "current_tr_price": float(current_tr),
            "tr_factor": float(tr_factor),
        }
    except Exception:
        return fallback


def evaluate_us_live_symbol_signal(
    symbol: str,
    df: Optional[pd.DataFrame],
    config: USDualSortinoConfig = DEFAULT_US_STRATEGY_CONFIG,
    three_sleeve_config: Optional[USThreeSleeveConfig] = None,
) -> Dict[str, Any]:
    """실시간 미국장 매매 엔진 및 30분 시그널 스캐너에서 단일 종목의 Dual-Sortino 시그널을 산출.

    내부적으로 `compute_dual_sortino_matrices` 단일 파이프라인을 재사용하여
    백테스트 수식과의 100% 일관성을 보장합니다.
    """
    clean_sym = (symbol or "").strip().upper()
    role_name = classify_us_symbol_role(clean_sym)
    ts_cfg = three_sleeve_config or DEFAULT_US_THREE_SLEEVE_CONFIG

    if role_name == "CASH_PARKING":
        return {
            "direction": "HOLD",
            "strength": 0.0,
            "is_uptrend": True,
            "is_downtrend": False,
            "skip_exit_guard": True,
            "role": role_name,
            "nav_ok": True,
            "nav_broken": False,
            "nav_sma20": None,
            "sortino_score_a": 0.0,
            "sortino_score_b": 0.0,
            "rationale": "초단기 국채 파킹 ETF — 기계적 손절 및 기술적 단타 매매 면제",
        }

    if df is None or df.empty or len(df) < 15:
        return {
            "direction": "HOLD",
            "strength": 0.0,
            "is_uptrend": False,
            "is_downtrend": False,
            "skip_exit_guard": False,
            "role": role_name,
            "nav_ok": False,
            "nav_broken": False,
            "nav_sma20": None,
            "sortino_score_a": 0.0,
            "sortino_score_b": 0.0,
            "rationale": "일봉 데이터 부족",
        }

    work_df = df.copy()
    if "date" not in work_df.columns:
        work_df = work_df.reset_index().rename(columns={"Date": "date", "Datetime": "date", "index": "date"})

    mats = compute_dual_sortino_matrices(
        [clean_sym], {clean_sym: work_df}, config=config, nav_sma_days=ts_cfg.income_nav_sma_days
    )
    if mats is None or len(mats.close_df) < 15:
        return {
            "direction": "HOLD",
            "strength": 0.0,
            "is_uptrend": False,
            "is_downtrend": False,
            "skip_exit_guard": False,
            "role": role_name,
            "nav_ok": False,
            "nav_broken": False,
            "nav_sma20": None,
            "sortino_score_a": 0.0,
            "sortino_score_b": 0.0,
            "rationale": "유효 종가 데이터 부족",
        }

    last_dt = mats.close_df.index[-1]
    c = float(mats.close_df.loc[last_dt, clean_sym])
    raw_c = float(mats.raw_close_df.loc[last_dt, clean_sym])
    nav_sma_val = mats.nav_sma20.loc[last_dt, clean_sym]
    nav_sma20_f = float(nav_sma_val) if pd.notna(nav_sma_val) else None
    nav_ok = bool(nav_sma20_f is not None and raw_c >= nav_sma20_f)
    nav_broken = bool(nav_sma20_f is not None and raw_c < nav_sma20_f * ts_cfg.income_nav_break_pct)

    sma7_v = float(mats.sma7.loc[last_dt, clean_sym])
    sma10_v = float(mats.sma10.loc[last_dt, clean_sym])
    sma20_v = float(mats.sma20.loc[last_dt, clean_sym])
    dvol30_v = float(mats.dvol30.loc[last_dt, clean_sym])

    raw_b_v = float(mats.raw_b.loc[last_dt, clean_sym])
    raw_a_v = float(mats.raw_a.loc[last_dt, clean_sym]) if clean_sym in mats.raw_a.columns else raw_b_v

    sc_b = max(0.0, float(mats.score_b.loc[last_dt, clean_sym]))
    sc_a = max(0.0, float(mats.score_a.loc[last_dt, clean_sym])) if clean_sym in mats.score_a.columns else 0.0
    sc_inc = max(0.0, float(mats.score_income.loc[last_dt, clean_sym])) if clean_sym in mats.score_income.columns else 0.0

    is_uptrend = bool((c >= sma10_v and sma10_v >= sma20_v * config.model_a_sma_tolerance) or sc_b > 0)
    is_downtrend = bool(c < sma10_v and sma10_v < sma20_v)

    if role_name == "TACTICAL_HIGH_BETA":
        if nav_broken:
            direction = "SELL"
            strength = 0.85
            rationale = f"고배당 인컴 ETF NAV 붕괴(SMA20 {ts_cfg.income_nav_break_pct*100:.0f}% 이탈) 방어 매도"
        elif sc_inc > 0 and nav_ok:
            direction = "BUY"
            strength = min(1.0, max(0.55, sc_inc / 10.0))
            rationale = f"고배당 인컴 ETF Total-Return 정배열 & NAV 안정 통과 (Score_Inc={sc_inc:.2f})"
        elif c < sma7_v * 0.99:
            direction = "SELL"
            strength = 0.80
            rationale = "고배당 인컴 ETF 단기 추세선(SMA7) 이탈 방어 매도"
        else:
            direction = "HOLD"
            strength = 0.0
            rationale = "고배당 인컴 ETF NAV/추세 관망 구간"
    else:
        if sc_a > 0 or sc_b > 0:
            direction = "BUY"
            strength = min(1.0, max(0.55, max(sc_a / 12.0, sc_b / 2.5)))
            rationale = f"미국장 롤링 소티노 정배열 주도 (Score_A={sc_a:.2f}, Score_B={sc_b:.2f})"
        elif is_downtrend and raw_a_v < -0.015:
            direction = "SELL"
            strength = min(1.0, max(0.60, abs(raw_a_v) * 5.0))
            rationale = f"미국장 중기 추세 역배열 이탈 (모멘텀={raw_a_v*100:+.1f}%)"
        else:
            direction = "HOLD"
            strength = 0.0
            rationale = "미국장 추세 중립 관망"

    return {
        "direction": direction,
        "strength": round(float(strength), 4),
        "is_uptrend": is_uptrend,
        "is_downtrend": is_downtrend,
        "skip_exit_guard": False,
        "role": role_name,
        "nav_ok": nav_ok,
        "nav_broken": nav_broken,
        "nav_sma20": round(nav_sma20_f, 4) if nav_sma20_f is not None else None,
        "sortino_score_a": round(sc_a, 3),
        "sortino_score_b": round(sc_b, 3),
        "sortino_score_income": round(sc_inc, 3),
        "dvol30_pct": round(dvol30_v * 100.0, 2),
        "rationale": rationale,
    }


def compute_us_live_optimal_weights(
    symbols: List[str],
    data_by_symbol: Dict[str, pd.DataFrame],
    top_k: int = 3,
    config: USDualSortinoConfig = DEFAULT_US_STRATEGY_CONFIG,
    *,
    user_core_weights: Optional[Dict[str, float]] = None,
    three_sleeve_config: Optional[USThreeSleeveConfig] = None,
    sl_cooldown_symbols: Optional[Set[str]] = None,
    war_room_income_scale: float = 1.0,
    war_room_force_defensive_income: bool = False,
) -> Dict[str, Any]:
    """실제 미국장 리밸런싱 엔진에서 단일 `compute_dual_sortino_matrices` 파이프라인을 사용해
    현재 시장 브레드스 국면을 진단하고 최적 목표 비중을 산출한다.

    - `user_core_weights` 또는 `three_sleeve_config`가 주어지면 3년 USD 백테스트로 검증된
      **3-Sleeve (User Core 65% + NAV-Guarded Income Top-2 30% + SGOV Cash Shield 5%~35%)**
      목표 비중을 산출한다.
    - 주어지지 않으면 기존 Dual-Sortino Top-K 하위 호환 모드로 동작한다.
    """
    clean_syms = [s.strip().upper() for s in symbols if s and s.strip()]
    cash_syms = [s for s in clean_syms if s in CASH_PARKING_ETFS]
    use_3sleeve = (three_sleeve_config is not None) or (user_core_weights is not None)
    ts_cfg = three_sleeve_config or DEFAULT_US_THREE_SLEEVE_CONFIG
    cooldown_set = {s.strip().upper() for s in (sl_cooldown_symbols or set())}
    if ts_cfg.core_sgov:
        validate_core_sgov_symbols(clean_syms)
        if ts_cfg.income_budget or not math.isclose(ts_cfg.core_budget + ts_cfg.sgov_floor, 1):
            raise ValueError("Core/SGOV 비중 설정 오류")

    mats = compute_dual_sortino_matrices(
        clean_syms,
        data_by_symbol,
        config=config,
        use_total_return=True,
        nav_sma_days=ts_cfg.income_nav_sma_days,
        breadth_min_ret_override=ts_cfg.breadth_min_ret if use_3sleeve else None,
    )
    if mats is None or len(mats.close_df) == 0:
        if ts_cfg.core_sgov:
            raise ValueError("Core/SGOV 일봉 부족으로 목표 갱신 보류")
        eq_w = round(1.0 / max(1, len(clean_syms)), 4)
        return {
            "regime": "NEUTRAL",
            "regime_label": "기본 균등 배분 (일봉 데이터 부족)",
            "is_defensive": False,
            "breadth_ma15": 0.5,
            "recommended_weights": {s: eq_w for s in clean_syms},
            "scores": {},
        }

    last_dt = mats.close_df.index[-1]
    breadth_ma15 = float(mats.breadth_ma15.loc[last_dt])
    score_a_row = mats.score_a.loc[last_dt].clip(lower=0.0) if not mats.score_a.empty else pd.Series(dtype=float)
    score_b_row = mats.score_b.loc[last_dt].clip(lower=0.0) if not mats.score_b.empty else pd.Series(dtype=float)
    score_inc_row = (
        mats.score_income.loc[last_dt].clip(lower=0.0)
        if not mats.score_income.empty
        else pd.Series(dtype=float)
    )

    if use_3sleeve:
        eff_inc_scale = max(0.0, min(1.0, float(war_room_income_scale)))
        breadth_defensive = breadth_ma15 <= ts_cfg.breadth_defensive_threshold
        macro_defensive = not ts_cfg.core_sgov and (war_room_force_defensive_income or eff_inc_scale <= 0.0)
        is_defensive_regime = breadth_defensive or macro_defensive
        regime_code = "THREE_SLEEVE_RISK_OFF" if is_defensive_regime else "THREE_SLEEVE_EXPANSION"
        if ts_cfg.core_sgov:
            regime_code = "CORE_SGOV_RISK_OFF" if is_defensive_regime else "CORE_SGOV_EXPANSION"
            regime_label = f"Core 65 / SGOV 35 ({'방어' if is_defensive_regime else '확장'}, Breadth={breadth_ma15:.2f})"
        elif breadth_defensive:
            regime_label = (
                f"🛡️ 3-Sleeve Risk-Off 방어 국면 (Breadth={breadth_ma15:.2f} <= {ts_cfg.breadth_defensive_threshold:.2f} ➔ 인컴 전량 SGOV 대피)"
            )
        elif macro_defensive:
            regime_label = (
                f"🏛️ 미래전략실 선제 Risk-Off 대피 (Breadth={breadth_ma15:.2f}, 거시/신용 경보 ➔ 인컴 30% 선제 SGOV 파킹, 코어 65% 유지)"
            )
        elif eff_inc_scale < 0.999:
            regime_label = (
                f"⚖️ 3-Sleeve 경계 확장 국면 (미래전략실 인컴 축소 {eff_inc_scale:.0%} ➔ 잔여 비중 SGOV 파킹)"
            )
        else:
            regime_label = (
                f"🚀 3-Sleeve 확장 국면 (Breadth={breadth_ma15:.2f} > {ts_cfg.breadth_defensive_threshold:.2f} ➔ User Core {ts_cfg.core_budget:.0%} + NAV-가드 인컴 {ts_cfg.income_budget:.0%} + SGOV {ts_cfg.sgov_floor:.0%})"
            )

        rec_weights: Dict[str, float] = {s: 0.0 for s in clean_syms}
        core_syms = [s for s in clean_syms if s not in CASH_PARKING_ETFS and not is_income_covered_call_etf(s)]
        inc_syms = [s for s in clean_syms if is_income_covered_call_etf(s)]
        anchor_map = {k.strip().upper(): float(v) for k, v in (user_core_weights or {}).items() if float(v) > 0}

        # 1) Core Sleeve (65%): User Core 비중 유지 (신규 편입/삭제 반영)
        eff_core_budget = ts_cfg.core_budget if core_syms else 0.0
        if core_syms:
            w_sum = sum(anchor_map.get(s, 0.0) for s in core_syms)
            n_c = len(core_syms)
            for s in core_syms:
                u_w = (anchor_map.get(s, 0.0) / w_sum) if w_sum > 0 else (1.0 / n_c)
                if ts_cfg.core_weight_mode == "equal":
                    rec_weights[s] = round(eff_core_budget / n_c, 4)
                elif ts_cfg.core_weight_mode == "blend_50_50":
                    rec_weights[s] = round((0.5 * u_w + 0.5 / n_c) * eff_core_budget, 4)
                else:
                    rec_weights[s] = round(u_w * eff_core_budget, 4)

        if ts_cfg.core_sgov and core_syms:
            # Preserve the cash floor even if rounding several anchors up.
            for s in core_syms:
                rec_weights[s] = min(rec_weights[s], ts_cfg.position_cap)
            excess = round(sum(rec_weights.values()) - eff_core_budget, 4)
            if excess > 0:
                largest = max(core_syms, key=rec_weights.get)
                rec_weights[largest] = round(rec_weights[largest] - excess, 4)

        # 2) Income Sleeve (30%): 확장 국면 & NAV 안정 + Total-Return 정배열 통과 Top-K(기본 2)
        income_nav_status: Dict[str, Dict[str, Any]] = {}
        selected_income: List[str] = []
        if inc_syms:
            icands = []
            for s in inc_syms:
                raw_c = float(mats.raw_close_df.loc[last_dt, s]) if s in mats.raw_close_df.columns and pd.notna(mats.raw_close_df.loc[last_dt, s]) else 0.0
                nsma = float(mats.nav_sma20.loc[last_dt, s]) if s in mats.nav_sma20.columns and pd.notna(mats.nav_sma20.loc[last_dt, s]) else 0.0
                sc_i = float(score_inc_row.get(s, 0.0))
                nav_ok = bool(raw_c > 0 and nsma > 0 and raw_c >= nsma)
                in_cd = s in cooldown_set
                income_nav_status[s] = {
                    "close": round(raw_c, 2),
                    "nav_sma20": round(nsma, 2),
                    "nav_ok": nav_ok,
                    "score_income": round(sc_i, 3),
                    "in_cooldown": in_cd,
                    "eligible": bool(not is_defensive_regime and sc_i > 0 and nav_ok and not in_cd),
                }
                if not is_defensive_regime and sc_i > 0 and nav_ok and not in_cd:
                    icands.append((s, sc_i))
            icands.sort(key=lambda x: x[1], reverse=True)
            k_inc = max(1, ts_cfg.top_k_income)
            selected_income = [s for s, _ in icands[:k_inc]]
            if selected_income:
                per_slot = round((ts_cfg.income_budget * eff_inc_scale) / k_inc, 4)
                for s in selected_income:
                    rec_weights[s] = per_slot

        # 3) SGOV Cash Shield: 바닥 5% + 미충족 인컴 슬롯 + Risk-Off 전액 자동 파킹
        allocated = sum(rec_weights.values())
        rem_sgov = max(0.0, 1.0 - allocated)
        if cash_syms and rem_sgov > 0.0001:
            per_cash = round(rem_sgov / len(cash_syms), 4)
            for cs in cash_syms:
                rec_weights[cs] = per_cash
        elif rem_sgov > 0.0001 and core_syms:
            # SGOV가 포트폴리오에 없는 예외 상황이면 코어로 비례 정규화
            cur_sum = sum(rec_weights.values())
            if cur_sum > 0:
                rec_weights = {k: round(v / cur_sum, 4) for k, v in rec_weights.items()}

        # 합계 1.0 정밀 보정
        w_sum = sum(rec_weights.values())
        if w_sum > 0 and abs(w_sum - 1.0) > 0.0001:
            anchor = cash_syms[0] if (cash_syms and rec_weights.get(cash_syms[0], 0.0) > 0) else max(rec_weights, key=lambda k: rec_weights[k])
            rec_weights[anchor] = round(rec_weights[anchor] + (1.0 - w_sum), 4)

        all_score_report = {}
        for s in mats.active_syms:
            sc_a_val = float(score_a_row.get(s, 0.0)) if s in score_a_row else 0.0
            sc_b_val = float(score_b_row.get(s, 0.0)) if s in score_b_row else 0.0
            sc_i_val = float(score_inc_row.get(s, 0.0)) if s in score_inc_row else 0.0
            all_score_report[s] = {
                "role": classify_us_symbol_role(s),
                "score_a": round(sc_a_val, 3),
                "score_b": round(sc_b_val, 3),
                "score_income": round(sc_i_val, 3),
                "active_score": round(sc_i_val if is_income_covered_call_etf(s) else sc_a_val, 3),
                "dvol30_pct": round(float(mats.dvol30.loc[last_dt, s] * 100.0), 2),
            }

        core_total = round(sum(rec_weights.get(s, 0.0) for s in core_syms), 4)
        inc_total = round(sum(rec_weights.get(s, 0.0) for s in inc_syms), 4)
        sgov_total = round(sum(rec_weights.get(s, 0.0) for s in cash_syms), 4)

        return {
            "strategy_mode": "us_core_sgov" if ts_cfg.core_sgov else "us_3sleeve",
            "regime": regime_code,
            "regime_label": regime_label,
            "is_defensive": is_defensive_regime,
            "breadth_ma15": round(breadth_ma15, 3),
            "breadth_threshold": ts_cfg.breadth_defensive_threshold,
            "recommended_weights": {k: v for k, v in rec_weights.items() if v > 0},
            "full_weights": rec_weights,
            "sleeve_breakdown": {
                "core_weight": core_total,
                "income_weight": inc_total,
                "sgov_weight": sgov_total,
                "selected_income": selected_income,
            },
            "income_nav_status": income_nav_status,
            "scores": all_score_report,
        }

    # --- Legacy Dual-Sortino Top-K 하위 호환 분기 ---
    is_defensive_regime = breadth_ma15 <= config.breadth_defensive_threshold
    active_scores = score_b_row if is_defensive_regime else score_a_row
    regime_code = "MODEL_B_TACTICAL" if is_defensive_regime else "MODEL_A_CORE_SORTINO"
    regime_label = (
        f"🛡️ Model B 전술 방어·단기 돌파 국면 (Breadth={breadth_ma15:.2f} <= {config.breadth_defensive_threshold})"
        if is_defensive_regime
        else f"🚀 Model A 중기 롤링-소티노 확장 국면 (Breadth={breadth_ma15:.2f} > {config.breadth_defensive_threshold})"
    )

    pos_candidates = [(s, float(val)) for s, val in active_scores.items() if float(val) > 0]
    pos_candidates.sort(key=lambda x: x[1], reverse=True)
    selected = pos_candidates[: max(1, top_k)]

    rec_weights = {s: 0.0 for s in clean_syms}
    if selected:
        tot_sc = sum(sc for _, sc in selected)
        cash_buffer = 0.10 if cash_syms else 0.0
        risk_budget = 1.0 - cash_buffer
        for s, sc in selected:
            rec_weights[s] = round((sc / tot_sc) * risk_budget, 4)
        if cash_syms:
            per_cash = round(cash_buffer / len(cash_syms), 4)
            for cs in cash_syms:
                rec_weights[cs] = per_cash
    else:
        fallback_targets = cash_syms or [s for s in clean_syms if s in DEFENSIVE_CORE_ETFS] or clean_syms
        per_fb = round(1.0 / len(fallback_targets), 4)
        for fs in fallback_targets:
            rec_weights[fs] = per_fb

    w_sum = sum(rec_weights.values())
    if w_sum > 0 and abs(w_sum - 1.0) > 0.0001:
        anchor = max(rec_weights, key=lambda k: rec_weights[k])
        rec_weights[anchor] = round(rec_weights[anchor] + (1.0 - w_sum), 4)

    all_score_report = {}
    for s in mats.active_syms:
        sc_a_val = float(score_a_row.get(s, 0.0)) if s in score_a_row else 0.0
        sc_b_val = float(score_b_row.get(s, 0.0)) if s in score_b_row else 0.0
        act_val = float(active_scores.get(s, 0.0)) if s in active_scores else 0.0
        all_score_report[s] = {
            "score_a": round(sc_a_val, 3),
            "score_b": round(sc_b_val, 3),
            "active_score": round(act_val, 3),
            "dvol30_pct": round(float(mats.dvol30.loc[last_dt, s] * 100.0), 2),
        }

    return {
        "regime": regime_code,
        "regime_label": regime_label,
        "is_defensive": is_defensive_regime,
        "breadth_ma15": round(breadth_ma15, 3),
        "recommended_weights": {k: v for k, v in rec_weights.items() if v > 0},
        "scores": all_score_report,
    }
