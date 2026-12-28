# core/backtest/us_strategy.py
"""미국장 전용 국면 적응형 듀얼 소티노(Regime-Adaptive Dual-Sortino) 백테스트 시뮬레이터.

도메인 전략 코어(`core/us_market/strategy.py`)의 단일 벡터화 파이프라인(`compute_dual_sortino_matrices`)과
단일 설정 객체(`USDualSortinoConfig`)를 그대로 사용하여, 백테스트와 실전 운영 엔진 간의
수식 중복(DRY 위반) 및 구현 괴리(Implementation Drift)를 원천 차단합니다.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import math
import pandas as pd

from core import profit_protection as pp
from core.backtest.engine import BacktestResult, DailySnapshot, Position, TradeRecord
from core.us_market.strategy import (
    CASH_PARKING_ETFS,
    DEFAULT_US_STRATEGY_CONFIG,
    DEFAULT_US_THREE_SLEEVE_CONFIG,
    DEFENSIVE_CORE_ETFS,
    TACTICAL_HIGH_BETA_ETFS,
    TRADING_DAYS_PER_YEAR,
    USDualSortinoConfig,
    USThreeSleeveConfig,
    classify_us_symbol_role,
    compute_dual_sortino_matrices,
    compute_us_live_optimal_weights,
    evaluate_us_income_guard,
    evaluate_us_live_symbol_signal,
    is_income_covered_call_etf,
    is_us_portfolio,
)

__all__ = [
    "CASH_PARKING_ETFS",
    "DEFAULT_US_STRATEGY_CONFIG",
    "DEFAULT_US_THREE_SLEEVE_CONFIG",
    "DEFENSIVE_CORE_ETFS",
    "TACTICAL_HIGH_BETA_ETFS",
    "TRADING_DAYS_PER_YEAR",
    "USDualSortinoConfig",
    "USThreeSleeveConfig",
    "classify_us_symbol_role",
    "compute_dual_sortino_matrices",
    "compute_us_live_optimal_weights",
    "evaluate_us_income_guard",
    "evaluate_us_live_symbol_signal",
    "is_income_covered_call_etf",
    "is_us_portfolio",
    "run_us_adaptive_backtest",
    "run_us_three_sleeve_backtest",
]


def run_us_adaptive_backtest(
    symbols: List[str],
    data_by_symbol: Dict[str, pd.DataFrame],
    start_date: str,
    end_date: str,
    initial_cash: float = 10_000_000.0,
    fee_rate: float = 0.00015,
    slippage_pct: float = 0.0005,
    config: USDualSortinoConfig = DEFAULT_US_STRATEGY_CONFIG,
) -> BacktestResult:
    """도메인 코어(`compute_dual_sortino_matrices`)를 사용하는 미국장 전용 백테스트 실행기."""
    mats = compute_dual_sortino_matrices(symbols, data_by_symbol, config=config)
    if mats is None:
        return BacktestResult(
            initial_cash=initial_cash,
            final_equity=initial_cash,
            total_return_pct=0.0,
            daily_snapshots=[],
            trades=[],
            symbols=symbols,
            start_date=start_date,
            end_date=end_date,
        )

    close_df = mats.close_df
    open_df = pd.DataFrame({
        sym: frame.assign(date=pd.to_datetime(frame["date"].astype(str).str[:10]))
                  .drop_duplicates("date").set_index("date")["open"]
        for sym, frame in data_by_symbol.items() if not frame.empty and "open" in frame
    }).reindex(index=close_df.index, columns=close_df.columns)
    full_dt = close_df.index
    sim_dt = full_dt[(full_dt >= pd.to_datetime(start_date)) & (full_dt <= pd.to_datetime(end_date))]
    if len(sim_dt) == 0:
        return BacktestResult(
            initial_cash=initial_cash,
            final_equity=initial_cash,
            total_return_pct=0.0,
            daily_snapshots=[],
            trades=[],
            symbols=symbols,
            start_date=start_date,
            end_date=end_date,
        )

    cash = float(initial_cash)
    positions: Dict[str, Position] = {}
    trades: List[TradeRecord] = []
    snapshots: List[DailySnapshot] = []
    prev_equity = cash

    cur_target_a: Optional[str] = None
    cur_target_b: Optional[str] = None
    is_short_synthetic = len(full_dt) < 35

    for idx, dt in enumerate(sim_dt):
        cur_date_str = dt.strftime("%Y-%m-%d")

        # At today's open only the last completed session is known.
        i = full_dt.get_loc(dt)
        if i == 0:
            snapshots.append(DailySnapshot(cur_date_str, cash, 0.0, cash, 0.0, {}))
            continue
        prev = full_dt[i - 1]
        if is_short_synthetic:
            row_fb = mats.fallback_score.loc[prev]
            target_sym = str(row_fb.idxmax()) if row_fb.max() > -900 else mats.active_syms[0]
        else:
            if idx == 0 or i == 1 or idx % config.model_a_rebalance_days == 0:
                row_a = mats.score_a.loc[prev]
                cur_target_a = str(row_a.idxmax()) if row_a.max() > -900 else None

            if idx == 0 or i == 1 or idx % config.model_b_rebalance_days == 0:
                row_b = mats.score_b.loc[prev]
                cur_target_b = str(row_b.idxmax()) if row_b.max() > -900 else None

            b_val = float(mats.breadth_ma15.loc[prev])
            target_sym = cur_target_b if b_val <= config.breadth_defensive_threshold else cur_target_a

        # 1. 목표 종목 변경 시 기존 포지션 전량 청산 (미국장 증권거래세 0.0)
        for held_sym in list(positions.keys()):
            if held_sym != target_sym:
                pos = positions[held_sym]
                c_p = float(open_df.loc[dt, held_sym])
                if not math.isfinite(c_p) or c_p <= 0:
                    continue
                exec_p = c_p * (1.0 - slippage_pct)
                notional = pos.qty * exec_p
                fee = notional * fee_rate
                net_proceeds = notional - fee
                cost_basis = pos.avg_price * pos.qty
                realized_pnl = net_proceeds - cost_basis
                ret_pct = ((net_proceeds / cost_basis) - 1.0) * 100.0 if cost_basis > 0 else 0.0

                cash += net_proceeds
                del positions[held_sym]
                trades.append(
                    TradeRecord(
                        symbol=held_sym,
                        date=cur_date_str,
                        side="sell",
                        price=exec_p,
                        qty=pos.qty,
                        notional=notional,
                        fee=fee,
                        tax=0.0,
                        reason="TRAILING_TAKE_PROFIT" if realized_pnl > 0 else "us_regime_rotation_exit",
                        realized_pnl=realized_pnl,
                        return_pct=ret_pct,
                    )
                )

        # 2. 신규 목표 종목 진입
        if target_sym is not None and target_sym not in positions:
            c_p = float(open_df.loc[dt, target_sym])
            if c_p > 0 and cash > c_p * (1.0 + slippage_pct) * (1.0 + fee_rate):
                exec_p = c_p * (1.0 + slippage_pct)
                buy_qty = float(int((cash / (1.0 + fee_rate)) / exec_p))
                if buy_qty > 0:
                    notional = buy_qty * exec_p
                    fee = notional * fee_rate
                    total_cost = notional + fee
                    cash -= total_cost
                    positions[target_sym] = Position(
                        symbol=target_sym,
                        qty=buy_qty,
                        avg_price=total_cost / buy_qty,
                        peak_price=exec_p,
                        entry_date=cur_date_str,
                        entry_avg_price=exec_p,
                    )
                    trades.append(
                        TradeRecord(
                            symbol=target_sym,
                            date=cur_date_str,
                            side="buy",
                            price=exec_p,
                            qty=buy_qty,
                            notional=notional,
                            fee=fee,
                            tax=0.0,
                            reason="us_sortino_leader_entry",
                        )
                    )

        # 3. 당일 종가 스냅샷 기록
        pos_val = 0.0
        pos_dict: Dict[str, Dict[str, float]] = {}
        for sym, pos in positions.items():
            p = float(close_df.loc[dt, sym])
            pos.peak_price = max(pos.peak_price, p)
            val = pos.qty * p
            pos_val += val
            pos_dict[sym] = {"qty": pos.qty, "price": p, "value": val}

        total_eq = cash + pos_val
        daily_ret = ((total_eq / prev_equity) - 1.0) if prev_equity > 0 else 0.0
        snapshots.append(
            DailySnapshot(
                date=cur_date_str,
                cash=cash,
                positions_value=pos_val,
                total_equity=total_eq,
                daily_return=daily_ret,
                positions=pos_dict,
            )
        )
        prev_equity = total_eq

    final_eq = snapshots[-1].total_equity if snapshots else initial_cash
    tot_ret = float((final_eq / initial_cash - 1.0) * 100.0)

    return BacktestResult(
        initial_cash=initial_cash,
        final_equity=final_eq,
        total_return_pct=tot_ret,
        daily_snapshots=snapshots,
        trades=trades,
        symbols=symbols,
        start_date=start_date,
        end_date=end_date,
    )


def run_us_three_sleeve_backtest(
    symbols: List[str],
    data_by_symbol: Dict[str, pd.DataFrame],
    start_date: str,
    end_date: str,
    initial_cash: float = 100_000.0,
    target_weights: Optional[Dict[str, float]] = None,
    fee_rate: float = 0.00015,
    slippage_pct: float = 0.0005,
    div_tax_rate: float = 0.0,
    config: USThreeSleeveConfig = DEFAULT_US_THREE_SLEEVE_CONFIG,
    macro_signals_by_date: Optional[Dict[str, Dict[str, Any]]] = None,
    profit_flags: str = "",
    core_risk: tuple[float, float, int] | None = None,
    full_stop: bool = False,
) -> BacktestResult:
    """User Core 3-Sleeve (코어 65% + NAV-가드 인컴 30% + SGOV 쉴드 5%~35%) 순수 USD 백테스트 실행기.

    전일 신호의 다음 시가(open) 체결 + 배당금 현금 적립(dividends) + 수정종가(adj_close) Total-Return 시그널을
    정밀 분리하여 백테스트와 실전 엔진 간의 구현 괴리를 차단합니다.
    """
    clean_syms = sorted({s.strip().upper() for s in symbols if s and s.strip() and s in data_by_symbol and not data_by_symbol[s].empty})
    if not clean_syms:
        return BacktestResult(initial_cash, initial_cash, 0.0, [], [], symbols, start_date, end_date)

    if config.core_sgov:
        from core.us_market.strategy import validate_core_sgov_symbols
        validate_core_sgov_symbols(clean_syms)
        if set(clean_syms) != set(symbols):
            raise ValueError("Core/SGOV 일봉 데이터 누락")
    dual_cfg = USDualSortinoConfig(
        model_a_fast_ret_days=config.fast_ret_days,
        model_a_slow_ret_days=config.slow_ret_days,
        model_a_fast_sma_days=config.fast_sma_days,
        model_a_slow_sma_days=config.slow_sma_days,
        model_a_dvol_days=config.dvol_days,
        model_a_dvol_power=config.dvol_power,
        model_a_rebalance_days=config.rebalance_trading_days,
        breadth_sma_days=config.breadth_sma_days,
        breadth_ret_days=config.breadth_ret_days,
        breadth_min_ret=config.breadth_min_ret,
        breadth_ma_window=config.breadth_ma_window,
        breadth_defensive_threshold=config.breadth_defensive_threshold,
    )
    mats = compute_dual_sortino_matrices(
        clean_syms,
        data_by_symbol,
        config=dual_cfg,
        use_total_return=True,
        nav_sma_days=config.income_nav_sma_days,
        breadth_min_ret_override=config.breadth_min_ret,
    )
    if mats is None:
        return BacktestResult(initial_cash, initial_cash, 0.0, [], [], symbols, start_date, end_date)

    all_dates = sorted(set().union(*[set(pd.to_datetime(data_by_symbol[s]["date"].astype(str).str.slice(0, 10)).dropna().tolist()) for s in clean_syms]))
    full_dt = pd.DatetimeIndex(all_dates)
    sim_dt = full_dt[(full_dt >= pd.to_datetime(start_date)) & (full_dt <= pd.to_datetime(end_date))]
    if len(sim_dt) == 0:
        return BacktestResult(initial_cash, initial_cash, 0.0, [], [], symbols, start_date, end_date)

    close_df = pd.DataFrame(index=full_dt)
    open_df = pd.DataFrame(index=full_dt)
    sig_df = pd.DataFrame(index=full_dt)
    div_df = pd.DataFrame(0.0, index=full_dt, columns=clean_syms)
    atr_pct_df = pd.DataFrame(index=full_dt)
    for s in clean_syms:
        df_s = data_by_symbol[s].copy()
        df_s["date"] = pd.to_datetime(df_s["date"].astype(str).str.slice(0, 10))
        df_s = df_s.dropna(subset=["date"]).drop_duplicates("date").set_index("date")
        c_ser = pd.to_numeric(df_s["close"], errors="coerce").reindex(full_dt).ffill()
        h_ser = pd.to_numeric(df_s["high"], errors="coerce").reindex(full_dt).ffill() if "high" in df_s.columns else c_ser
        l_ser = pd.to_numeric(df_s["low"], errors="coerce").reindex(full_dt).ffill() if "low" in df_s.columns else c_ser
        a_ser = pd.to_numeric(df_s["adj_close"], errors="coerce").reindex(full_dt).ffill() if "adj_close" in df_s.columns else c_ser
        open_df[s] = pd.to_numeric(df_s["open"], errors="coerce").reindex(full_dt)
        close_df[s] = c_ser
        sig_df[s] = a_ser
        if "dividends" in df_s.columns:
            div_df[s] = pd.to_numeric(df_s["dividends"], errors="coerce").reindex(full_dt).fillna(0.0)
        prev_c = c_ser.shift(1)
        tr = pd.concat([h_ser - l_ser, (h_ser - prev_c).abs(), (l_ser - prev_c).abs()], axis=1).max(axis=1)
        atr_pct_df[s] = tr.rolling(14, min_periods=14).mean() / c_ser

    # 시가 진입의 원가를 전일 확정 조정계수와 당일 배당락으로 환산한다.
    adjusted_open = open_df * sig_df.shift(1) / (close_df.shift(1) - div_df).where(close_df.shift(1) > div_df)
    nav_sma_df = close_df.rolling(config.income_nav_sma_days, min_periods=config.income_nav_sma_days).mean()
    sma_fa = sig_df.rolling(config.fast_sma_days, min_periods=config.fast_sma_days).mean()
    sma_sa = sig_df.rolling(config.slow_sma_days, min_periods=config.slow_sma_days).mean()
    uptrend_df = (sig_df >= sma_fa) & (sma_fa >= sma_sa * 0.99)

    cash_sym = next((s for s in clean_syms if s in CASH_PARKING_ETFS), None)
    core_syms = [s for s in clean_syms if s not in CASH_PARKING_ETFS and not is_income_covered_call_etf(s)]
    inc_syms = [s for s in clean_syms if is_income_covered_call_etf(s)]
    user_w_map = {k.strip().upper(): float(v) for k, v in (target_weights or {}).items() if float(v) > 0}

    cash = float(initial_cash)
    positions: Dict[str, Position] = {}
    tr_state: Dict[str, Dict[str, float]] = {}  # sym -> {entry_sig, peak_sig}
    sl_cooldown: Dict[str, int] = {s: 0 for s in clean_syms}
    trades: List[TradeRecord] = []
    snapshots: List[DailySnapshot] = []
    prev_equity = cash
    prev_is_def: Optional[bool] = None
    days_since_rebal = 999

    pause = {}
    stopped_until = {}

    def _sell(sym: str, s_qty: float, c_p: float, dt_str: str, reason: str):
        nonlocal cash
        if sym not in positions:
            return
        pos = positions[sym]
        s_qty = min(float(int(s_qty)), pos.qty)
        if s_qty <= 0:
            return
        exec_p = c_p * (1.0 - slippage_pct)
        notional = s_qty * exec_p
        fee = notional * fee_rate
        net_p = notional - fee
        cost_part = pos.avg_price * s_qty
        rpnl = net_p - cost_part
        ret_pct = ((net_p / cost_part) - 1.0) * 100.0 if cost_part > 0 else 0.0
        if "1" in profit_flags and reason in pp.PROFITS:
            pause[sym] = pp.blocked_through(pd.Timestamp(dt_str).date(), True)
        cash += net_p
        pos.qty -= s_qty
        if pos.qty <= 0:
            del positions[sym]
            tr_state.pop(sym, None)
        trades.append(TradeRecord(sym, dt_str, "sell", exec_p, s_qty, notional, fee, 0.0, reason, rpnl, ret_pct))

    def _buy(sym: str, budget: float, c_p: float, s_p: float, dt_str: str, reason: str):
        nonlocal cash
        if sym in stopped_until and pd.Timestamp(dt_str) < stopped_until[sym]:
            return
        if sym in pause and pd.Timestamp(dt_str).date() <= pause[sym]:
            return
        if pd.isna(s_p) or pd.isna(c_p) or min(s_p, c_p) <= 0:
            return
        exec_p = c_p * (1.0 + slippage_pct)
        avail = min(budget, cash / (1.0 + fee_rate))
        b_qty = float(int(avail / exec_p))
        if b_qty <= 0:
            return
        notional = b_qty * exec_p
        fee = notional * fee_rate
        t_cost = notional + fee
        if t_cost > cash:
            return
        cash -= t_cost
        if sym in positions:
            pos = positions[sym]
            tot_cost = pos.avg_price * pos.qty + t_cost
            pos.qty += b_qty
            pos.avg_price = tot_cost / pos.qty
        else:
            positions[sym] = Position(sym, b_qty, t_cost / b_qty, c_p, dt_str, exec_p)
            tr_state[sym] = {"entry_sig": s_p, "peak_sig": s_p}
        trades.append(TradeRecord(sym, dt_str, "buy", exec_p, b_qty, notional, fee, 0.0, reason))

    for idx, dt in enumerate(sim_dt):
        cur_date_str = dt.strftime("%Y-%m-%d")
        for s in clean_syms:
            if sl_cooldown[s] > 0:
                sl_cooldown[s] -= 1

        # 0. 배당금 현금 적립
        for s, pos in positions.items():
            d_val = float(div_df.loc[dt, s])
            if d_val > 0 and pos.qty > 0:
                cash += pos.qty * d_val * (1.0 - div_tax_rate)

        i = full_dt.get_loc(dt)
        if i == 0:
            snapshots.append(DailySnapshot(cur_date_str, cash, 0.0, cash, 0.0, {}))
            continue
        prev = full_dt[i - 1]
        b_val = float(mats.breadth_ma15.reindex(full_dt).ffill().loc[prev]) if dt in full_dt else 0.5
        macro_row = (macro_signals_by_date or {}).get(prev.strftime("%Y-%m-%d")) or {}
        macro_inc_scale = float(macro_row.get("us_income_scale", 1.0))
        macro_def = bool(macro_row.get("us_force_defensive_income", False) or macro_inc_scale <= 0.0)
        is_def = (b_val <= config.breadth_defensive_threshold) or macro_def
        regime_flipped = prev_is_def is not None and is_def != prev_is_def
        prev_is_def = is_def

        if core_risk:
            from core.us_market.allocation import risk_trim, loss_zone
            cap, stop, days = core_risk
            prior_equity = snapshots[-1].total_equity if snapshots else cash
            for s in list(positions):
                if s not in core_syms:
                    continue
                prior, opening = close_df.loc[prev, s], open_df.loc[dt, s]
                if not (prior > 0 and opening > 0):
                    continue
                pos = positions[s]
                if full_stop and loss_zone(prior, pos.avg_price, stop):
                    _sell(s, pos.qty, opening, cur_date_str, "STOP_LOSS")
                    stopped_until[s] = dt + pd.Timedelta(days=days)
                else:
                    trim, reason = risk_trim(pos.qty, prior, pos.avg_price, prior_equity, cap, stop)
                    if loss_zone(prior, pos.avg_price, stop):
                        stopped_until[s] = max(stopped_until.get(s, dt), dt + pd.Timedelta(days=1))
                    if trim:
                        _sell(s, trim, opening, cur_date_str, reason)
                        stopped_until[s] = dt + pd.Timedelta(days=days if reason=="US_CORE_LOSS_REDUCTION" else 1)

        # 1A. 코어 슬리브 부분 트레일링 익절 (15% Scale-Out)
        for s in list(positions.keys()):
            if s not in core_syms:
                continue
            c_p = float(open_df.loc[dt, s])
            s_p = float(sig_df.loc[prev, s])
            st = tr_state.get(s)
            if pd.isna(c_p) or pd.isna(s_p) or not st or st["entry_sig"] <= 0:
                continue
            st["peak_sig"] = max(st["peak_sig"], s_p)
            atr_v = float(atr_pct_df.loc[prev, s]) if pd.notna(atr_pct_df.loc[prev, s]) else None
            is_up = bool(uptrend_df.loc[prev, s]) if pd.notna(uptrend_df.loc[prev, s]) else False
            if atr_v and atr_v > 0:
                arm_pct = max(config.core_trailing_arm_atr_mult * atr_v, config.core_trailing_min_arm_pct)
                trail_pct = min(max(config.core_trailing_atr_mult * atr_v, config.core_trailing_min_pct), config.core_trailing_max_pct)
            else:
                arm_pct, trail_pct = config.core_trailing_min_arm_pct, config.core_trailing_min_pct
            if is_up:
                arm_pct *= config.core_trailing_uptrend_mult
                trail_pct = min(trail_pct * config.core_trailing_uptrend_mult, config.core_trailing_max_pct)
            gain = (st["peak_sig"] - st["entry_sig"]) / st["entry_sig"]
            drop = (s_p - st["peak_sig"]) / st["peak_sig"]
            cur_g = (s_p - st["entry_sig"]) / st["entry_sig"]
            extra, st["floor"] = pp.protect(
                None, st["entry_sig"], st["peak_sig"], s_p, atr_v, is_up,
                config.core_trailing_sell_ratio_uptrend, previous=st.get("floor", 0),
                ratchet="2" in profit_flags, tighten="3" in profit_flags, core=config)
            if extra or (gain >= arm_pct and drop <= -trail_pct and cur_g > 0.05):
                eff_core_sell_r = float(macro_row.get("core_trailing_sell_ratio_us", config.core_trailing_sell_ratio_uptrend))
                s_qty = max(1.0, float(int(positions[s].qty * eff_core_sell_r)))
                _sell(s, s_qty, c_p, cur_date_str, "TRAILING_TAKE_PROFIT")
                if s in positions:
                    tr_state[s] = {"entry_sig": s_p, "peak_sig": s_p}

        # 1B. 인컴 슬리브 NAV 붕괴 / Total-Return 손절·익절 가드
        for s in list(positions.keys()):
            if s not in inc_syms:
                continue
            c_p = float(open_df.loc[dt, s])
            s_p = float(sig_df.loc[prev, s])
            nsma = float(nav_sma_df.loc[prev, s]) if pd.notna(nav_sma_df.loc[prev, s]) else None
            st = tr_state.get(s)
            if pd.isna(c_p) or pd.isna(s_p) or not st or st["entry_sig"] <= 0:
                continue
            st["peak_sig"] = max(st["peak_sig"], s_p)
            dec = evaluate_us_income_guard(float(close_df.loc[prev, s]), nsma, st["entry_sig"], st["peak_sig"], s_p, config=config)
            dec, st["floor"] = pp.protect(
                dec, st["entry_sig"], st["peak_sig"], s_p, None, bool(uptrend_df.loc[prev, s]),
                1., previous=st.get("floor", 0), ratchet="2" in profit_flags,
                tighten="3" in profit_flags, income=config)
            if dec is not None:
                _sell(s, positions[s].qty, c_p, cur_date_str, dec.reason)
                if getattr(dec, "trigger_cooldown", False):
                    sl_cooldown[s] = config.income_sl_cooldown_days

        # 2. 이벤트 기반 국면 전환 또는 20거래일 주기 리밸런싱
        days_since_rebal += 1
        if idx == 0 or i == 1 or regime_flipped or days_since_rebal >= config.rebalance_trading_days:
            days_since_rebal = 0
            tgt_w: Dict[str, float] = {s: 0.0 for s in clean_syms}
            listed_core = [s for s in core_syms if pd.notna(open_df.loc[dt, s]) and float(open_df.loc[dt, s]) > 0]
            if listed_core:
                w_sum = sum(user_w_map.get(s, 0.0) for s in listed_core)
                for s in listed_core:
                    u_w = (user_w_map.get(s, 0.0) / w_sum) if w_sum > 0 else (1.0 / len(listed_core))
                    if config.core_weight_mode == "equal":
                        tgt_w[s] = config.core_budget / len(listed_core)
                    elif config.core_weight_mode == "blend_50_50":
                        tgt_w[s] = (0.5 * u_w + 0.5 / len(listed_core)) * config.core_budget
                    else:
                        tgt_w[s] = u_w * config.core_budget

            if core_risk:
                for s in listed_core:
                    tgt_w[s] = min(tgt_w[s], core_risk[0])
            if not is_def and inc_syms and prev in mats.score_income.index:
                sc_row = mats.score_income.loc[prev]
                icands = [(s, float(sc_row.get(s, -999.0))) for s in inc_syms if float(sc_row.get(s, -999.0)) > 0 and sl_cooldown[s] == 0]
                icands.sort(key=lambda x: -x[1])
                eff_inc_budget = config.income_budget * max(0.0, min(1.0, macro_inc_scale))
                for s, _ in icands[: max(1, config.top_k_income)]:
                    tgt_w[s] = eff_inc_budget / max(1, config.top_k_income)

            if cash_sym:
                tgt_w[cash_sym] = max(0.0, 1.0 - sum(tgt_w.values()))

            tot_eq = cash + sum(pos.qty * float(open_df.loc[dt, s] if pd.notna(open_df.loc[dt, s]) else close_df.loc[prev, s]) for s, pos in positions.items())
            for s in list(positions.keys()):
                c_p = float(open_df.loc[dt, s])
                if pd.isna(c_p):
                    continue
                cur_w = (positions[s].qty * c_p / tot_eq) if tot_eq > 0 else 0.0
                tw = tgt_w.get(s, 0.0)
                if s in core_syms:
                    if cur_w - tw > config.core_band_ceiling_pct and c_p >= positions[s].avg_price * 1.01:
                        _sell(s, (cur_w - (tw + config.core_band_ceiling_pct * 0.5)) * tot_eq / c_p, c_p, cur_date_str, "core_band_ceiling_trim")
                else:
                    if tw == 0.0:
                        _sell(s, positions[s].qty, c_p, cur_date_str, "us_3sleeve_regime_exit")
                    elif cur_w - tw > config.income_drift_band_pct:
                        _sell(s, (cur_w - tw) * tot_eq / c_p, c_p, cur_date_str, "us_3sleeve_trim")

            tot_eq = cash + sum(pos.qty * float(open_df.loc[dt, s] if pd.notna(open_df.loc[dt, s]) else close_df.loc[prev, s]) for s, pos in positions.items())
            for s in listed_core + inc_syms:
                tw = tgt_w.get(s, 0.0)
                if tw <= 0:
                    continue
                c_p = float(open_df.loc[dt, s])
                s_p = float(adjusted_open.loc[dt, s])
                if pd.isna(c_p) or pd.isna(s_p) or c_p <= 0:
                    continue
                cur_val = positions[s].qty * c_p if s in positions else 0.0
                cur_w = (cur_val / tot_eq) if tot_eq > 0 else 0.0
                if tw - cur_w > (0.005 if idx == 0 else 0.02):
                    _buy(s, tw * tot_eq - cur_val, c_p, s_p, cur_date_str, "us_3sleeve_alloc")
            if cash_sym and config.park_idle_cash_in_sgov and cash > float(open_df.loc[dt, cash_sym]) * 1.01:
                _buy(cash_sym, cash, float(open_df.loc[dt, cash_sym]), float(adjusted_open.loc[dt, cash_sym]), cur_date_str, "us_sgov_parking")
        elif cash_sym and config.park_idle_cash_in_sgov and cash > float(open_df.loc[dt, cash_sym]) * 2.0:
            _buy(cash_sym, cash, float(open_df.loc[dt, cash_sym]), float(adjusted_open.loc[dt, cash_sym]), cur_date_str, "us_sgov_parking")

        pos_val = 0.0
        pos_dict: Dict[str, Dict[str, float]] = {}
        for sym, pos in positions.items():
            p_now = float(close_df.loc[dt, sym])
            pos.peak_price = max(pos.peak_price, p_now)
            val = pos.qty * p_now
            pos_val += val
            pos_dict[sym] = {"qty": pos.qty, "price": p_now, "value": val}
        total_eq = cash + pos_val
        daily_ret = ((total_eq / prev_equity) - 1.0) if prev_equity > 0 else 0.0
        snapshots.append(DailySnapshot(cur_date_str, cash, pos_val, total_eq, daily_ret, pos_dict))
        prev_equity = total_eq

    final_eq = snapshots[-1].total_equity if snapshots else initial_cash
    tot_ret = float((final_eq / initial_cash - 1.0) * 100.0)
    return BacktestResult(initial_cash, final_eq, tot_ret, snapshots, trades, symbols, start_date, end_date)
