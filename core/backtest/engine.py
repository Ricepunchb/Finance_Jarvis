# core/backtest/engine.py
"""이벤트 기반 포트폴리오 백테스팅 시뮬레이터.

Finance Jarvis의 실제 운영 엔진 규칙을 1:1로 반영합니다:
1. 손절(-7%) 및 ATR 트레일링 익절 (최우선 평가, exit_guard.evaluate_exit)
2. 기술적 지표 연속값 시그널 (RSI, MACD, BBands, indicators.compute_technical_signal)
3. 밴드 상한 강제 축소 및 분할 온보딩 (signal_engine)
4. 거래 비용 모델링 (수수료, 증권거래세, 슬리피지)
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import pandas as pd

from core import exit_guard, flow_signals, indicators, market_regime, meta_labeling, portfolio_risk, profit_protection, signal_engine
from core.config import settings


@dataclass
class Position:
    symbol: str
    qty: float
    avg_price: float
    peak_price: float
    entry_date: str
    entry_avg_price: float
    partial_tp_taken: bool = False


@dataclass
class TradeRecord:
    symbol: str
    date: str
    side: str  # "buy" | "sell"
    price: float
    qty: float
    notional: float
    fee: float
    tax: float
    reason: str
    realized_pnl: float = 0.0
    return_pct: float = 0.0


@dataclass
class DailySnapshot:
    date: str
    cash: float
    positions_value: float
    total_equity: float
    daily_return: float
    positions: Dict[str, Dict[str, float]]  # {symbol: {"qty": qty, "price": close, "value": value}}


@dataclass
class BacktestResult:
    initial_cash: float
    final_equity: float
    total_return_pct: float
    daily_snapshots: List[DailySnapshot]
    trades: List[TradeRecord]
    symbols: List[str]
    start_date: str
    end_date: str


class BacktestEngine:
    def __init__(
        self,
        symbols: List[str],
        data_by_symbol: Dict[str, pd.DataFrame],
        initial_cash: float = 10_000_000.0,
        target_weights: Optional[Dict[str, float]] = None,
        fee_rate: float = settings.BACKTEST_DEFAULT_FEE_PCT,
        tax_rate: float = settings.BACKTEST_DEFAULT_TAX_PCT,
        slippage_pct: float = settings.BACKTEST_DEFAULT_SLIPPAGE_PCT,
        stop_loss_pct: float = settings.STOP_LOSS_PCT,
        stop_loss_cooldown_days: int = settings.STOP_LOSS_COOLDOWN_DAYS,
        onboarding_days: int = settings.ONBOARDING_DAYS,
        max_position_pct: float = settings.MAX_POSITION_PCT,
        max_order_notional: float = float(settings.MAX_ORDER_NOTIONAL_KRW),
        require_uptrend_for_onboarding: bool = settings.REQUIRE_UPTREND_FOR_ONBOARDING,
        require_sma20_for_buy: bool = settings.REQUIRE_SMA20_FOR_BUY,
        allow_expensive_stock_single_share: bool = True,
        strategy_mode: str = "auto",
        use_flow_signal: bool = True,
        flow_weight: float = settings.SIGNAL_WEIGHT_FLOW,
        flow_confirm_boost: float = settings.FLOW_CONFIRM_BOOST,
        flow_divergence_veto: float = settings.FLOW_DIVERGENCE_VETO_STRENGTH,
        use_market_regime: bool = settings.MARKET_REGIME_ENABLED,
        benchmark_df: Optional[pd.DataFrame] = None,
        macro_signals_by_date: Optional[Dict[str, Dict[str, Any]]] = None,
        base_uptrend_sell_ratio: float = 0.5,
        base_swing_threshold: float = signal_engine.SWING_SIGNAL_THRESHOLD,
        use_meta_labeling: bool = False,
        use_cross_sectional_ranking: bool = False,
        meta_retrain_days: int = 20,
        meta_min_prob: float = settings.META_MIN_PROB,
        meta_horizon_days: int = settings.META_HORIZON_DAYS,
        use_vol_targeting: bool = False,
        use_corr_guard: bool = False,
        target_stock_vol: float = settings.RISK_TARGET_STOCK_VOL,
        corr_cluster_threshold: float = settings.RISK_CORR_CLUSTER_THRESHOLD,
        max_corr_cluster_pct: float = settings.RISK_MAX_CORR_CLUSTER_PCT,
        profit_add_guard: bool = True,
    ):
        self.symbols = symbols
        self.data = data_by_symbol
        self.initial_cash = initial_cash
        self.profit_add_guard = profit_add_guard
        self.profit_add_limits = 0
        self.cash = initial_cash
        self.fee_rate = fee_rate
        self.tax_rate = tax_rate
        self.slippage_pct = slippage_pct
        self.stop_loss_pct = stop_loss_pct
        self.stop_loss_cooldown_days = stop_loss_cooldown_days
        self.onboarding_days = onboarding_days
        self.max_position_pct = max_position_pct
        self.max_order_notional = max_order_notional
        self.require_uptrend_for_onboarding = require_uptrend_for_onboarding
        self.require_sma20_for_buy = require_sma20_for_buy
        self.allow_expensive_stock_single_share = allow_expensive_stock_single_share
        self.use_flow_signal = use_flow_signal
        self.flow_weight = flow_weight
        self.flow_confirm_boost = flow_confirm_boost
        self.flow_divergence_veto = flow_divergence_veto
        self.use_market_regime = use_market_regime
        self.benchmark_df = benchmark_df
        self.macro_signals_by_date = macro_signals_by_date or {}
        self.base_uptrend_sell_ratio = float(base_uptrend_sell_ratio)
        self.base_swing_threshold = float(base_swing_threshold)
        self.strategy_mode = (strategy_mode or "auto").strip().lower()
        self.use_meta_labeling = bool(use_meta_labeling)
        self.use_cross_sectional_ranking = bool(use_cross_sectional_ranking)
        self.meta_retrain_days = max(5, int(meta_retrain_days))
        self.meta_min_prob = float(meta_min_prob)
        self.meta_horizon_days = max(5, int(meta_horizon_days))
        self._meta_model: Optional[meta_labeling.MetaModelArtifact] = None
        self._meta_last_train_idx: int = -10_000
        self._meta_precomputed_records: Optional[List[Any]] = None
        self._trading_day_idx: int = 0
        self.use_vol_targeting = bool(use_vol_targeting)
        self.use_corr_guard = bool(use_corr_guard)
        self.target_stock_vol = float(target_stock_vol)
        self.corr_cluster_threshold = float(corr_cluster_threshold)
        self.max_corr_cluster_pct = float(max_corr_cluster_pct)
        self._cov_cache_date: str = ""
        self._cov_cache_est: Optional[portfolio_risk.CovarianceEstimate] = None

        # 균등 비중 기본값
        if target_weights is None or not target_weights:
            eq_weight = round(1.0 / max(1, len(symbols)), 4)
            self.target_weights = {s: eq_weight for s in symbols}
        else:
            self.target_weights = target_weights
            # 사용자가 명시적으로 전달한 target_weights 중 기본 max_position_pct보다 큰 비중이 있는 경우 수용
            max_tw = max(self.target_weights.values(), default=0.0)
            if max_tw > self.max_position_pct:
                self.max_position_pct = min(1.0, max_tw + settings.REBALANCE_BAND_PCT)

        self.positions: Dict[str, Position] = {}
        self.trades: List[TradeRecord] = []
        self.snapshots: List[DailySnapshot] = []
        self.last_sl_date: Dict[str, str] = {}

    def run(self, start_date: str, end_date: str) -> BacktestResult:
        effective_mode = self.strategy_mode
        if effective_mode == "auto":
            from core.backtest.us_strategy import is_us_portfolio
            effective_mode = "us_adaptive" if is_us_portfolio(self.symbols) else "kr_swing"

        if effective_mode in ("us_3sleeve", "us_core_sgov"):
            from core.backtest.us_strategy import run_us_three_sleeve_backtest
            from core.us_market.strategy import USThreeSleeveConfig, get_active_us_three_sleeve_config
            core_sgov = effective_mode == "us_core_sgov"
            cfg = get_active_us_three_sleeve_config()
            if core_sgov and not cfg.core_sgov:
                cfg = USThreeSleeveConfig(core_sgov=True, income_budget=0, sgov_floor=.35,
                                           rebalance_trading_days=30)
            elif not core_sgov and cfg.core_sgov:
                cfg = USThreeSleeveConfig(rebalance_trading_days=cfg.rebalance_trading_days)
            return run_us_three_sleeve_backtest(
                symbols=self.symbols,
                data_by_symbol=self.data,
                start_date=start_date,
                end_date=end_date,
                initial_cash=self.initial_cash,
                target_weights=self.target_weights,
                fee_rate=self.fee_rate,
                slippage_pct=self.slippage_pct,
                config=cfg,
                div_tax_rate=.15 if core_sgov else 0.,
                core_risk=(cfg.position_cap, .08, 10) if core_sgov else None,
                macro_signals_by_date=self.macro_signals_by_date,
            )

        if effective_mode == "us_adaptive":
            from core.backtest.us_strategy import run_us_adaptive_backtest
            return run_us_adaptive_backtest(
                symbols=self.symbols,
                data_by_symbol=self.data,
                start_date=start_date,
                end_date=end_date,
                initial_cash=self.initial_cash,
                fee_rate=self.fee_rate,
                slippage_pct=self.slippage_pct,
            )

        # 거래일 집합 생성 (지표 콜드스타트 이후 구간 대상)
        all_dates = set()
        for df in self.data.values():
            if not df.empty:
                df_sub = df[(df["date"] >= pd.to_datetime(start_date)) & (df["date"] <= pd.to_datetime(end_date))]
                all_dates.update(df_sub["date"].dt.strftime("%Y-%m-%d").tolist())

        trading_dates = sorted(list(all_dates))
        if not trading_dates:
            return BacktestResult(
                initial_cash=self.initial_cash,
                final_equity=self.initial_cash,
                total_return_pct=0.0,
                daily_snapshots=[],
                trades=[],
                symbols=self.symbols,
                start_date=start_date,
                end_date=end_date,
            )

        prev_equity = self.initial_cash

        for day_idx, cur_date in enumerate(trading_dates):
            self._trading_day_idx = day_idx
            if self.use_meta_labeling:
                self._maybe_refresh_meta_model((pd.Timestamp(cur_date) - pd.Timedelta(days=1)).date().isoformat(), day_idx)
            # 시가 주문 후 장중 손절을 적용한다. 당일 저가가 시가 주문을 바꾸지 않는다.
            self._evaluate_signals_and_weights(cur_date)
            self._evaluate_exits(cur_date)

            # 3. 당일 종가 기준 일별 스냅샷 기록
            snapshot = self._record_daily_snapshot(cur_date, prev_equity)
            self.snapshots.append(snapshot)
            prev_equity = snapshot.total_equity

        final_equity = self.snapshots[-1].total_equity if self.snapshots else self.initial_cash
        total_return_pct = float((final_equity / self.initial_cash - 1.0) * 100.0)

        return BacktestResult(
            initial_cash=self.initial_cash,
            final_equity=final_equity,
            total_return_pct=total_return_pct,
            daily_snapshots=self.snapshots,
            trades=self.trades,
            symbols=self.symbols,
            start_date=start_date,
            end_date=end_date,
        )

    def _get_bar_at(self, symbol: str, cur_date: str) -> Optional[pd.Series]:
        df = self.data.get(symbol)
        if df is None or df.empty:
            return None
        rows = df[df["date"] == pd.to_datetime(cur_date)]
        return rows.iloc[0] if not rows.empty else None

    def _get_historical_slice(self, symbol: str, cur_date: str) -> pd.DataFrame:
        df = self.data.get(symbol)
        if df is None or df.empty:
            return pd.DataFrame()
        return df[df["date"] < pd.to_datetime(cur_date)].copy()

    def _evaluate_exits(self, cur_date: str) -> None:
        """손절(-7%)과 ATR 트레일링 익절을 평가하여 트리거 시 당일 청산.
        
        상승 추세(is_uptrend) 종목은 노이즈로 털리지 않도록 트레일링 여유폭을 확대하고,
        50% 분할 익절(Scale-Out)을 적용하여 잔여 수량으로 랠리를 끝까지 추종합니다.
        """
        symbols_held = list(self.positions.keys())

        for symbol in symbols_held:
            pos = self.positions.get(symbol)
            if not pos:
                continue
            bar = self._get_bar_at(symbol, cur_date)
            if bar is None:
                continue

            low = float(bar["low"])
            high = float(bar["high"])
            open_p = float(bar["open"])
            # 이동평균 및 ATR 계산을 위한 슬라이스
            hist = self._get_historical_slice(symbol, cur_date)
            close_p = float(hist["close"].iloc[-1]) if len(hist) else open_p
            if len(hist) >= 60:
                sma20 = float(hist["close"].rolling(20).mean().iloc[-1])
                sma60 = float(hist["close"].rolling(60).mean().iloc[-1])
                is_uptrend = (sma20 >= sma60) and (close_p >= sma20)
                is_downtrend = (sma20 < sma60) and (close_p < sma20)
            else:
                is_uptrend = False
                is_downtrend = False

            atr_pct = None
            if len(hist) >= 15:
                tr = pd.concat([
                    hist["high"] - hist["low"],
                    (hist["high"] - hist["close"].shift(1)).abs(),
                    (hist["low"] - hist["close"].shift(1)).abs(),
                ], axis=1).max(axis=1)
                atr = float(tr.rolling(14).mean().iloc[-1])
                if close_p > 0:
                    atr_pct = atr / close_p

            # 당일 고가는 다음 거래일부터 추적 기준에 포함한다.

            # 1. 손절 체크: 장중 최저가가 평단 대비 -6%/-7% 도달 여부 (전량 청산)
            if (low - pos.avg_price) / pos.avg_price <= -self.stop_loss_pct:
                exec_price = min(open_p, pos.avg_price * (1.0 - self.stop_loss_pct))
                exec_price = max(exec_price, low)
                self._execute_sell(symbol, pos.qty, exec_price, cur_date, "STOP_LOSS")
                self.last_sl_date[symbol] = cur_date
                continue

            # 1.5. 2차 잔여 물량 본전 보호: 1차 분할 익절 이후 확정 하락추세(is_downtrend)에서
            # 종가가 본전 보전선(+0.3%) 이하로 내려오면 잔여 전량 정리
            if (
                pos.partial_tp_taken
                and is_downtrend
                and close_p <= pos.avg_price * (1.0 + exit_guard.TRAILING_BREAKEVEN_FLOOR_PCT)
            ):
                self._execute_sell(symbol, pos.qty, open_p, cur_date, "TRAILING_BREAKEVEN_EXIT")
                continue

            # 2. 트레일링 익절 체크
            trail_pct, arm_pct = exit_guard.trailing_params(atr_pct, is_uptrend=is_uptrend)
            peak = max(pos.peak_price, pos.avg_price)
            if settings.PROFIT_TREND_LOCK:
                _, stop_price = profit_protection.protect(
                    None, pos.avg_price, peak, close_p, atr_pct, is_uptrend, .5, tighten=True)
            elif (peak - pos.avg_price) / pos.avg_price >= arm_pct:
                stop_price = exit_guard.trailing_stop_price(pos.avg_price, peak, trail_pct, is_uptrend=is_uptrend)
            else:
                stop_price = 0.
            if stop_price > 0:
                # 고점 대비 하락 또는 비용/수익 보전선 도달 여부
                if low <= stop_price:
                    exec_price = min(open_p, stop_price)
                    exec_price = max(exec_price, low)
                    # 익절(Take Profit)은 반드시 평단가 초과(수익 상태)에서만 실행 (손실 구간은 STOP_LOSS 전담)
                    if exec_price > pos.avg_price:
                        target_w = self.target_weights.get(symbol, 0.0)
                        macro_row = self.macro_signals_by_date.get(str(hist["date"].iloc[-1])[:10]) or {}
                        up_ratio = float(macro_row.get("uptrend_sell_ratio", self.base_uptrend_sell_ratio))
                        sell_ratio = up_ratio if (is_uptrend or target_w > 0) else 1.0
                        sell_qty = max(1.0, float(int(pos.qty * sell_ratio)))
                        self._execute_sell(symbol, sell_qty, exec_price, cur_date, "TRAILING_TAKE_PROFIT")
                        if symbol in self.positions:
                            self.positions[symbol].peak_price = exec_price
                            self.positions[symbol].partial_tp_taken = True
                        continue

            pos.peak_price = max(pos.peak_price, high)

    def _maybe_refresh_meta_model(self, cur_date: str, day_idx: int) -> None:
        """Purged Walk-Forward 방식으로 주기적 Meta-Labeling 모델을 재학습한다 (미래 누수 0)."""
        if (day_idx - self._meta_last_train_idx) < self.meta_retrain_days:
            return
        self._meta_last_train_idx = day_idx
        if self._meta_precomputed_records is None:
            self._meta_precomputed_records = meta_labeling.precompute_universe_records(
                self.data,
                benchmark_df=self.benchmark_df,
                horizon_days=self.meta_horizon_days,
                stop_loss_pct=self.stop_loss_pct,
                flow_weight=self.flow_weight,
            )
        X, y, intervals = meta_labeling.filter_purged_records(
            self._meta_precomputed_records, cutoff_date=cur_date, include_ready=True
        )
        self._meta_model = meta_labeling.fit_meta_model(
            X, y, cutoff_date=cur_date, intervals=intervals,
        )

    def _get_daily_cov_estimate(self, cur_date: str) -> Optional[portfolio_risk.CovarianceEstimate]:
        if self._cov_cache_date == cur_date and self._cov_cache_est is not None:
            return self._cov_cache_est
        rets: Dict[str, pd.Series] = {}
        for sym in self.symbols:
            hist = self._get_historical_slice(sym, cur_date)
            if len(hist) >= 6:
                ser = hist.set_index("date")["close"].astype(float).pct_change().dropna()
                if len(ser) >= 5:
                    rets[sym] = ser
        est = portfolio_risk.estimate_shrunk_covariance(rets, lookback=60) if len(rets) >= 2 else None
        self._cov_cache_date = cur_date
        self._cov_cache_est = est
        return est

    def _compute_risk_multiplier(
        self, symbol: str, cur_date: str, cur_total_equity: float
    ) -> float:
        """Phase 3 변동성 타겟팅·상관 클러스터 스로틀링 통합 배수."""
        mult = 1.0
        if self.use_vol_targeting:
            hist = self._get_historical_slice(symbol, cur_date)
            if len(hist) >= 6:
                sym_vol = portfolio_risk.compute_ewma_volatility(hist["close"])
                mult *= portfolio_risk.compute_vol_target_multiplier(
                    sym_vol, target_vol=self.target_stock_vol
                )

        if self.use_corr_guard and cur_total_equity > 0:
            cov_est = self._get_daily_cov_estimate(cur_date)
            held_weights: Dict[str, float] = {}
            for s, pos in self.positions.items():
                bar = self._get_bar_at(s, cur_date)
                p = float(bar["open"]) if bar is not None else pos.avg_price
                held_weights[s] = (pos.qty * p) / cur_total_equity
            res = portfolio_risk.compute_correlation_throttle(
                symbol,
                held_weights,
                cov_est,
                cluster_corr_th=self.corr_cluster_threshold,
                max_cluster_weight=self.max_corr_cluster_pct,
                is_defensive=market_regime.is_defensive_asset(symbol),
            )
            mult *= res.multiplier
        return float(max(0.25, min(1.50, mult)))

    def _execute_buy_plan(
        self,
        *,
        symbol: str,
        cur_date: str,
        close_p: float,
        cur_pos_val: float,
        cur_weight: float,
        target_weight: float,
        cur_total_equity: float,
        direction: str,
        strength: float,
        is_downtrend: bool,
        allow_buy: bool,
        eff_buy_th: float,
        eff_buy_size_mult: float,
        macro_row: Dict[str, Any],
        meta_dec: Optional[meta_labeling.MetaDecision],
        risk_mult: float,
    ) -> None:
        if not allow_buy or target_weight <= 0:
            return

        meta_allow = True if meta_dec is None else meta_dec.allow_buy
        meta_mult = 1.0 if meta_dec is None else meta_dec.size_mult

        # 3. 분할 온보딩 매수 (하락 추세 종목은 물타기 방지를 위해 유예)
        if settings.ONBOARDING_ENABLED and cur_weight < (target_weight - settings.REBALANCE_BAND_PCT):
            if direction != "SELL" and not is_downtrend:
                gap_val = (target_weight - cur_weight) * cur_total_equity
                eff_ob_mult = float(macro_row.get("onboarding_budget_mult", 1.0)) * max(0.1, risk_mult)
                daily_budget = ((target_weight * cur_total_equity) / max(1, self.onboarding_days)) * eff_ob_mult
                buy_val = min(gap_val, daily_budget, self.max_order_notional)
                max_allowed_val = (self.max_position_pct * cur_total_equity) - cur_pos_val
                buy_val = min(buy_val, max_allowed_val, self.cash)

                buy_qty = float(int(buy_val / close_p))
                if buy_qty <= 0 and self.allow_expensive_stock_single_share:
                    if self.cash >= close_p and (cur_pos_val + close_p) <= (self.max_position_pct * cur_total_equity):
                        if gap_val >= close_p * 0.5:
                            buy_qty = 1.0

                if buy_qty > 0:
                    self._execute_buy(symbol, buy_qty, close_p, cur_date, "onboarding_tranche")
                    return

        # 4. 스윙 시그널 매수
        if direction == "BUY" and strength >= eff_buy_th:
            if not meta_allow:
                return
            ceiling_weight = min(self.max_position_pct, target_weight + settings.REBALANCE_BAND_PCT)
            max_allowed_val = max(0.0, (ceiling_weight * cur_total_equity) - cur_pos_val)
            if max_allowed_val <= 0:
                return
            swing_budget = (
                cur_total_equity
                * signal_engine.SWING_TRADE_MAX_EQUITY_FRACTION
                * strength
                * max(0.0, eff_buy_size_mult)
                * max(0.0, meta_mult)
                * max(0.0, risk_mult)
            )
            swing_budget = min(swing_budget, self.max_order_notional)
            buy_val = min(swing_budget, max_allowed_val, self.cash)

            buy_qty = float(int(buy_val / close_p))
            if buy_qty <= 0 and self.allow_expensive_stock_single_share:
                if self.cash >= close_p and (cur_pos_val + close_p) <= (ceiling_weight * cur_total_equity):
                    if swing_budget >= close_p * 0.5:
                        buy_qty = 1.0

            if buy_qty > 0:
                self._execute_buy(symbol, buy_qty, close_p, cur_date, f"swing_signal_buy (str={strength:.2f})")

    def _evaluate_signals_and_weights(self, cur_date: str) -> None:
        """기술적 시그널, 밴드 상한 강제축소, 분할 온보딩 매수 평가 (2-Pass 횡단면 랭킹 지원)."""
        cur_total_equity = self._calculate_current_equity(cur_date)
        if cur_total_equity <= 0:
            return

        deferred_buys: List[meta_labeling.BuyCandidate[Dict[str, Any]]] = []

        for symbol in self.symbols:
            bar = self._get_bar_at(symbol, cur_date)
            if bar is None:
                continue

            close_p = float(bar["open"])
            if close_p <= 0:
                continue

            pos = self.positions.get(symbol)
            cur_qty = pos.qty if pos else 0.0
            cur_pos_val = cur_qty * close_p
            cur_weight = cur_pos_val / cur_total_equity
            target_weight = self.target_weights.get(symbol, 0.0)

            hist = self._get_historical_slice(symbol, cur_date)
            if len(hist) < indicators.MIN_BARS_REQUIRED:
                continue

            if len(hist) >= 60:
                sma20 = float(hist["close"].rolling(20).mean().iloc[-1])
                sma60 = float(hist["close"].rolling(60).mean().iloc[-1])
                is_uptrend = (sma20 >= sma60) and (close_p >= sma20)
                is_downtrend = (sma20 < sma60) and (close_p < sma20)
                is_structural_downtrend = (sma20 < sma60)
            else:
                sma20 = close_p
                sma60 = close_p
                is_uptrend = False
                is_downtrend = False
                is_structural_downtrend = False

            # 손절 후 재진입 쿨다운 (역추세 연속 손절 방지)
            if self.stop_loss_cooldown_days > 0 and symbol in self.last_sl_date:
                last_d = pd.to_datetime(self.last_sl_date[symbol])
                cur_d = pd.to_datetime(cur_date)
                days_since_sl = (cur_d - last_d).days
                if days_since_sl < self.stop_loss_cooldown_days:
                    continue
                if close_p < sma20:
                    continue

            allow_buy = True
            if self.require_sma20_for_buy and close_p < sma20:
                allow_buy = False
            if self.require_uptrend_for_onboarding and is_structural_downtrend:
                allow_buy = False

            # 1. 밴드 상한 강제 축소 (Pass 1 즉시 집행)
            band_ceiling = signal_engine.compute_ceiling_weight(
                target_weight, settings.REBALANCE_BAND_PCT, is_uptrend
            )
            if cur_weight > band_ceiling and cur_qty > 0:
                if not (pos and pos.avg_price > 0 and close_p < pos.avg_price * 0.99):
                    excess_val = (cur_weight - (target_weight + settings.REBALANCE_BAND_PCT)) * cur_total_equity
                    trim_qty = min(cur_qty, float(int(excess_val / close_p)))
                    if trim_qty > 0:
                        self._execute_sell(symbol, trim_qty, close_p, cur_date, "band_ceiling_forced_trim")
                        continue

            # 2. 기술적 지표 + Layer A 수급(OHLCV) + 시장 레짐 결합
            is_defensive = market_regime.is_defensive_asset(symbol)
            tech_sig = indicators.compute_technical_signal(hist)
            bench_hist = None
            if self.benchmark_df is not None and not self.benchmark_df.empty:
                bench_hist = self.benchmark_df[self.benchmark_df["date"] < pd.Timestamp(cur_date)]

            flow_sig = (
                flow_signals.compute_ohlcv_flow_signal(
                    hist, benchmark_df=bench_hist, is_defensive=is_defensive
                )
                if self.use_flow_signal
                else None
            )
            combined = signal_engine.combine_signals(
                tech_sig,
                None,
                None,
                None,
                flow=flow_sig,
                flow_weight=self.flow_weight,
                flow_confirm_boost=self.flow_confirm_boost,
                flow_divergence_veto=self.flow_divergence_veto,
            )
            direction = combined.get("direction", "HOLD")
            strength = float(combined.get("strength", 0.0))

            regime_lbl = None
            if self.use_market_regime and bench_hist is not None and len(bench_hist) >= 2:
                regime = market_regime.evaluate_market_regime(bench_hist, benchmark_symbol="BENCH")
                regime_lbl = regime.regime
                if regime.regime == "RISK_OFF" and not is_defensive:
                    allow_buy = False

            macro_row = self.macro_signals_by_date.get(str(hist["date"].iloc[-1])[:10]) or {}
            if macro_row.get("buy_freeze") and not is_defensive:
                allow_buy = False
            eff_buy_th = float(macro_row.get("swing_buy_threshold", self.base_swing_threshold))
            eff_buy_size_mult = float(macro_row.get("buy_size_mult", 1.0))

            # 매도는 Pass 1에서 즉시 집행 (현금 확보 우선)
            if direction == "SELL" and strength >= signal_engine.SWING_SIGNAL_THRESHOLD and cur_qty > 0:
                if target_weight > 0:
                    if is_defensive and pos and pos.avg_price > 0 and close_p < pos.avg_price * 0.99:
                        continue
                    excess_swing_val = max(0.0, cur_pos_val - (target_weight * cur_total_equity))
                    if excess_swing_val > 0:
                        sell_budget = excess_swing_val * strength
                        sell_qty = min(cur_qty, float(int(sell_budget / close_p)))
                        if sell_qty > 0:
                            self._execute_sell(symbol, sell_qty, close_p, cur_date, f"swing_signal_sell (str={strength:.2f})")
                else:
                    sell_budget = cur_pos_val * strength
                    sell_qty = min(cur_qty, float(int(sell_budget / close_p)))
                    if sell_qty > 0:
                        self._execute_sell(symbol, sell_qty, close_p, cur_date, f"swing_signal_sell (str={strength:.2f})")
                continue

            # Meta-Labeling 평가 (활성화 시)
            flow_score = float(flow_sig.get("score", 0.0)) if flow_sig else 0.0
            meta_dec = None
            if self.use_meta_labeling and direction == "BUY":
                feat = meta_labeling.extract_signal_features(
                    hist,
                    combined_strength=strength,
                    flow_score=flow_score,
                    benchmark_df=bench_hist,
                    regime_label=regime_lbl,
                )
                meta_dec = meta_labeling.evaluate_meta_decision(
                    self._meta_model, feat, min_prob=self.meta_min_prob,
                )

            buy_payload = {
                "symbol": symbol,
                "close_p": close_p,
                "cur_pos_val": cur_pos_val,
                "cur_weight": cur_weight,
                "target_weight": target_weight,
                "direction": direction,
                "strength": strength,
                "is_downtrend": is_downtrend,
                "allow_buy": allow_buy,
                "eff_buy_th": eff_buy_th,
                "eff_buy_size_mult": eff_buy_size_mult,
                "macro_row": macro_row,
                "meta_dec": meta_dec,
            }

            if self.use_cross_sectional_ranking:
                if allow_buy and target_weight > 0:
                    rel_20d = meta_labeling.compute_relative_strength_20d(hist, bench_hist)
                    deferred_buys.append(
                        meta_labeling.BuyCandidate(
                            symbol=symbol,
                            combined_strength=strength if direction == "BUY" else 0.0,
                            flow_score=flow_score,
                            rel_strength_20d=rel_20d,
                            meta_prob=meta_dec.prob if meta_dec is not None else None,
                            payload=buy_payload,
                        )
                    )
            else:
                risk_mult = self._compute_risk_multiplier(symbol, cur_date, cur_total_equity)
                self._execute_buy_plan(
                    cur_date=cur_date,
                    cur_total_equity=cur_total_equity,
                    risk_mult=risk_mult,
                    **buy_payload,
                )

        # Pass 2: 횡단면 기대 엣지 순으로 정렬 후 상위 후보부터 가용 현금 배분
        if self.use_cross_sectional_ranking and deferred_buys:
            ranked = meta_labeling.rank_buy_candidates(deferred_buys)
            for cand, _score in ranked:
                if self.cash <= 0:
                    break
                p = cand.payload
                risk_mult = self._compute_risk_multiplier(cand.symbol, cur_date, cur_total_equity)
                self._execute_buy_plan(
                    cur_date=cur_date,
                    cur_total_equity=cur_total_equity,
                    risk_mult=risk_mult,
                    **p,
                )

    def _execute_buy(self, symbol: str, qty: float, price: float, cur_date: str, reason: str) -> None:
        exec_price = price * (1.0 + self.slippage_pct)
        if self.profit_add_guard and settings.PROFIT_TREND_LOCK and symbol in self.positions:
            pos = self.positions[symbol]
            hist = self._get_historical_slice(symbol, cur_date)
            atr = indicators.compute_atr_pct(hist, settings.ATR_LENGTH)
            close = hist["close"]
            up = bool(len(close) >= 60 and price >= close.tail(20).mean() >= close.tail(60).mean())
            requested = qty
            for expected in (price, exec_price):
                qty = profit_protection.domestic_add_limit(
                    pos.qty, qty, pos.avg_price, pos.peak_price, price, expected, atr, up)
            if qty < requested:
                self.profit_add_limits += 1
            if qty <= 0:
                return
        notional = exec_price * qty
        fee = notional * self.fee_rate
        total_cost = notional + fee

        if total_cost > self.cash:
            qty = float(int((self.cash / (1.0 + self.fee_rate)) / exec_price))
            if qty <= 0:
                return
            notional = exec_price * qty
            fee = notional * self.fee_rate
            total_cost = notional + fee

        self.cash -= total_cost

        if symbol in self.positions:
            pos = self.positions[symbol]
            old_qty = pos.qty
            new_qty = old_qty + qty
            pos.avg_price = ((pos.avg_price * old_qty) + notional) / new_qty
            pos.qty = new_qty
            pos.peak_price = max(pos.peak_price, exec_price)
        else:
            self.positions[symbol] = Position(
                symbol=symbol,
                qty=qty,
                avg_price=exec_price,
                peak_price=exec_price,
                entry_date=cur_date,
                entry_avg_price=exec_price,
            )

        self.trades.append(TradeRecord(
            symbol=symbol,
            date=cur_date,
            side="buy",
            price=exec_price,
            qty=qty,
            notional=notional,
            fee=fee,
            tax=0.0,
            reason=reason,
        ))

    def _execute_sell(self, symbol: str, qty: float, price: float, cur_date: str, reason: str) -> None:
        if symbol not in self.positions or qty <= 0:
            return

        pos = self.positions[symbol]
        qty = min(qty, pos.qty)
        exec_price = price * (1.0 - self.slippage_pct)
        notional = exec_price * qty
        fee = notional * self.fee_rate
        tax = notional * self.tax_rate
        net_proceeds = notional - fee - tax

        self.cash += net_proceeds
        cost_basis = pos.avg_price * qty
        realized_pnl = net_proceeds - cost_basis
        ret_pct = ((net_proceeds / cost_basis) - 1.0) * 100.0 if cost_basis > 0 else 0.0

        pos.qty -= qty
        if pos.qty <= 0.0001:
            del self.positions[symbol]

        self.trades.append(TradeRecord(
            symbol=symbol,
            date=cur_date,
            side="sell",
            price=exec_price,
            qty=qty,
            notional=notional,
            fee=fee,
            tax=tax,
            reason=reason,
            realized_pnl=realized_pnl,
            return_pct=ret_pct,
        ))

    def _calculate_current_equity(self, cur_date: str) -> float:
        equity = self.cash
        for sym, pos in self.positions.items():
            bar = self._get_bar_at(sym, cur_date)
            p = float(bar["open"]) if bar is not None else pos.avg_price
            equity += pos.qty * p
        return equity

    def _record_daily_snapshot(self, cur_date: str, prev_equity: float) -> DailySnapshot:
        pos_val = 0.0
        pos_dict = {}
        for sym, pos in self.positions.items():
            bar = self._get_bar_at(sym, cur_date)
            p = float(bar["close"]) if bar is not None else pos.avg_price
            val = pos.qty * p
            pos_val += val
            pos_dict[sym] = {"qty": pos.qty, "price": p, "value": val}

        total_equity = self.cash + pos_val
        daily_ret = ((total_equity / prev_equity) - 1.0) if prev_equity > 0 else 0.0

        return DailySnapshot(
            date=cur_date,
            cash=self.cash,
            positions_value=pos_val,
            total_equity=total_equity,
            daily_return=daily_ret,
            positions=pos_dict,
        )
