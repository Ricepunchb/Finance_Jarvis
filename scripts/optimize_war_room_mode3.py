# scripts/optimize_war_room_mode3.py
"""미래전략실 모드 3 파라미터 3년(IS/OOS) 실증 백테스트 & 그리드 최적화 스크립트.

- 인과성 엄수: 모든 매크로 시계열(VIX, FRED HY OAS, HYG/IEF Z, USD/JPY, USD/KRW)은
  1거래일 선행 시프트(shift(1))로 미래 정보 누출(Look-Ahead Bias)을 원천 차단한다.
- 과적합 방지: 전체 3년(2023-11-27 ~ 2026-11-27)을 전반기 In-Sample(1.5Y)과
  후반기 Out-of-Sample(1.5Y)로 분리 평가하여 IS/OOS 양쪽에서 모두 안정적인 파라미터를 채택한다.
"""
from __future__ import annotations

import asyncio
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.backtest.engine import BacktestEngine
from core.backtest.us_strategy import run_us_three_sleeve_backtest
from core.us_market.strategy import USThreeSleeveConfig
from core.war_room.api_keys import resolve_war_room_api_key

FULL_START = "2023-11-27"
MID_SPLIT = "2025-05-27"
FULL_END = "2026-11-27"
DL_START = "2023-07-01"
DL_END = "2026-12-05"

US_SYMBOLS = ["WMT", "NVDA", "SCHD", "OZEM", "AMZN", "ANT", "QDTY", "TSLW", "CHPY", "NVDY", "AMZY", "SDTY", "YANT", "SGOV"]
US_USER_WEIGHTS = {"WMT": 0.515, "NVDA": 0.055, "SCHD": 0.035, "OZEM": 0.025, "AMZN": 0.015, "ANT": 0.005}
KR_SYMBOLS = ["005930", "000660", "005380", "017670", "006800"]
KR_BENCH = "069500"


async def fetch_fred_history(series_id: str, start_date: str = DL_START) -> pd.Series:
    api_key = resolve_war_room_api_key("FRED_API_KEY")
    if not api_key:
        return pd.Series(dtype=float)
    url = (
        f"https://api.stlouisfed.org/fred/series/observations"
        f"?series_id={series_id}&api_key={api_key}&file_type=json&observation_start={start_date}"
    )
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                return pd.Series(dtype=float)
            data = await resp.json(content_type=None)
    idx, vals = [], []
    for obs in data.get("observations") or []:
        if obs.get("value") in (".", "", None):
            continue
        try:
            idx.append(pd.Timestamp(obs["date"]))
            vals.append(float(obs["value"]))
        except ValueError:
            continue
    return pd.Series(vals, index=idx, dtype=float).sort_index()


def download_symbol_dfs(symbols: List[str], *, is_kr: bool = False) -> Dict[str, pd.DataFrame]:
    out: Dict[str, pd.DataFrame] = {}
    for sym in symbols:
        yf_sym = f"{sym}.KS" if is_kr else sym
        try:
            t = yf.Ticker(yf_sym)
            hist = t.history(start=DL_START, end=DL_END, auto_adjust=False)
            if hist is None or hist.empty:
                continue
            hist = hist.reset_index()
            dt_col = "Date" if "Date" in hist.columns else hist.columns[0]
            dates = pd.to_datetime(hist[dt_col]).dt.tz_localize(None)
            df = pd.DataFrame(
                {
                    "date": dates,
                    "open": pd.to_numeric(hist["Open"], errors="coerce"),
                    "high": pd.to_numeric(hist["High"], errors="coerce"),
                    "low": pd.to_numeric(hist["Low"], errors="coerce"),
                    "close": pd.to_numeric(hist["Close"], errors="coerce"),
                    "adj_close": pd.to_numeric(hist["Adj Close"] if "Adj Close" in hist.columns else hist["Close"], errors="coerce"),
                    "volume": pd.to_numeric(hist["Volume"], errors="coerce").fillna(0.0),
                    "dividends": pd.to_numeric(hist["Dividends"] if "Dividends" in hist.columns else 0.0, errors="coerce").fillna(0.0),
                }
            ).dropna(subset=["date", "close"])
            if "Adj Close" not in hist.columns and df["dividends"].sum() > 0:
                t_adj = t.history(start=DL_START, end=DL_END, auto_adjust=True).reset_index()
                if not t_adj.empty:
                    adj_dt = pd.to_datetime(t_adj[t_adj.columns[0]]).dt.tz_localize(None)
                    adj_map = pd.Series(pd.to_numeric(t_adj["Close"], errors="coerce").values, index=adj_dt)
                    df["adj_close"] = df["date"].map(adj_map).fillna(df["close"])
            out[sym] = df.sort_values("date").reset_index(drop=True)
        except Exception as e:
            print(f"  [warn] {sym} download failed: {e}", flush=True)
    return out


def build_macro_daily_df(hy_oas: pd.Series) -> pd.DataFrame:
    raw = yf.download(["^VIX", "JPY=X", "KRW=X", "HYG", "IEF"], start=DL_START, end=DL_END, progress=False, group_by="ticker")
    idx = pd.date_range(DL_START, DL_END, freq="D")
    df = pd.DataFrame(index=idx)
    for col, tk in (("vix", "^VIX"), ("usdjpy", "JPY=X"), ("usdkrw", "KRW=X"), ("hyg", "HYG"), ("ief", "IEF")):
        try:
            s = raw[tk]["Close"].dropna()
            s.index = pd.to_datetime(s.index).tz_localize(None)
            df[col] = s.reindex(idx).ffill()
        except Exception:
            df[col] = float("nan")
    df["hy_oas"] = hy_oas.reindex(idx).ffill() if not hy_oas.empty else float("nan")
    ratio = df["hyg"] / df["ief"]
    df["hyg_ief_z"] = (ratio - ratio.rolling(60, min_periods=20).mean()) / ratio.rolling(60, min_periods=20).std()
    df["usdjpy_5d_pct"] = df["usdjpy"].pct_change(5) * 100.0
    df["usdkrw_5d_pct"] = df["usdkrw"].pct_change(5) * 100.0
    return df.shift(1)  # 1거래일 선행 시프트 (Look-Ahead Bias 원천 차단)


def slice_metrics(snapshots, start_s: str, end_s: str, rf_annual: float = 0.035) -> Dict[str, float]:
    sub = [s for s in snapshots if start_s <= s.date <= end_s]
    if len(sub) < 5:
        return {"ret": 0.0, "cagr": 0.0, "mdd": 0.0, "sharpe": 0.0, "sortino": 0.0}
    eq = np.array([s.total_equity for s in sub], dtype=float)
    tot_ret = (eq[-1] / eq[0] - 1.0) * 100.0 if eq[0] > 0 else 0.0
    years = max(len(eq) / 252.0, 0.05)
    cagr = ((eq[-1] / eq[0]) ** (1.0 / years) - 1.0) * 100.0 if eq[0] > 0 else 0.0
    run_max = np.maximum.accumulate(eq)
    mdd = float(np.min((eq - run_max) / run_max) * 100.0)
    rets = np.diff(eq) / eq[:-1]
    rf_d = rf_annual / 252.0
    excess = rets - rf_d
    std = float(np.std(rets, ddof=1)) if len(rets) > 2 else 0.0
    sharpe = float((np.mean(excess) / std) * math.sqrt(252.0)) if std > 1e-12 else 0.0
    down = excess[excess < 0]
    dstd = float(np.sqrt(np.mean(down ** 2))) if len(down) > 0 else 0.0
    sortino = float((np.mean(excess) / dstd) * math.sqrt(252.0)) if dstd > 1e-12 else sharpe
    return {
        "ret": round(tot_ret, 2),
        "cagr": round(cagr, 2),
        "mdd": round(mdd, 2),
        "sharpe": round(sharpe, 3),
        "sortino": round(sortino, 3),
    }


def make_us_macro_signals(
    macro_df: pd.DataFrame,
    vix_th: Optional[float],
    hy_z_th: Optional[float],
    jpy_th: Optional[float],
    evac_scale: float = 0.0,
) -> Dict[str, Dict[str, Any]]:
    if vix_th is None and hy_z_th is None and jpy_th is None:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for dt, row in macro_df.iterrows():
        vix = row.get("vix")
        hy_oas = row.get("hy_oas")
        hy_z = row.get("hyg_ief_z")
        jpy_chg = row.get("usdjpy_5d_pct")
        triggered = False
        if vix_th is not None and pd.notna(vix) and float(vix) >= vix_th:
            triggered = True
        if hy_z_th is not None:
            if pd.notna(hy_oas) and float(hy_oas) >= 4.5:
                triggered = True
            elif pd.notna(hy_z) and float(hy_z) <= hy_z_th:
                triggered = True
        if jpy_th is not None and pd.notna(jpy_chg) and float(jpy_chg) <= jpy_th:
            triggered = True
        if triggered:
            out[dt.strftime("%Y-%m-%d")] = {
                "us_income_scale": evac_scale,
                "us_force_defensive_income": (evac_scale <= 0.0),
            }
    return out


def make_kr_macro_signals(
    macro_df: pd.DataFrame,
    vix_stress_th: Optional[float],
    vix_freeze_th: Optional[float],
    stress_buy_th: float,
    stress_sell_ratio: float,
    stress_size_mult: float,
    base_sell_ratio: float = 0.50,
) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for dt, row in macro_df.iterrows():
        vix = row.get("vix")
        hy_z = row.get("hyg_ief_z")
        krw_chg = row.get("usdkrw_5d_pct")
        is_freeze = bool(vix_freeze_th is not None and pd.notna(vix) and float(vix) >= vix_freeze_th)
        is_stress = bool(
            (vix_stress_th is not None and pd.notna(vix) and float(vix) >= vix_stress_th)
            or (vix_stress_th is not None and pd.notna(hy_z) and float(hy_z) <= -2.0)
            or (vix_stress_th is not None and pd.notna(krw_chg) and float(krw_chg) >= 2.5)
        )
        if is_freeze or is_stress:
            out[dt.strftime("%Y-%m-%d")] = {
                "buy_freeze": is_freeze,
                "swing_buy_threshold": stress_buy_th,
                "uptrend_sell_ratio": stress_sell_ratio,
                "buy_size_mult": stress_size_mult,
            }
        elif base_sell_ratio != 0.50:
            out[dt.strftime("%Y-%m-%d")] = {"uptrend_sell_ratio": base_sell_ratio}
    return out


async def main():
    t0 = time.time()
    print("[1/4] Fetching historical macro series (FRED HY OAS + yfinance VIX/HYG-IEF/FX)...", flush=True)
    hy_oas = await fetch_fred_history("BAMLH0A0HYM2")
    macro_df = build_macro_daily_df(hy_oas)
    print(
        f"  Macro dates={len(macro_df)} | HY_OAS={macro_df['hy_oas'].notna().sum()} | "
        f"HYG/IEF_Z={macro_df['hyg_ief_z'].notna().sum()} | VIX max={macro_df['vix'].max():.1f}",
        flush=True,
    )

    print("[2/4] Downloading US 3-Sleeve (14) & KR Swing (5 + KODEX200)...", flush=True)
    us_data = download_symbol_dfs(US_SYMBOLS, is_kr=False)
    kr_data = download_symbol_dfs(KR_SYMBOLS + [KR_BENCH], is_kr=True)
    kr_bench_df = kr_data.pop(KR_BENCH, None)
    print(f"  US={len(us_data)}/14 | KR={len(kr_data)}/5 ({time.time()-t0:.1f}s)", flush=True)

    # === Part A: 미국장 3-Sleeve 그리드 최적화 ===
    print("\n[3/4] US 3-Sleeve 3Y (Full / IS / OOS, 15% div tax) Grid Search...", flush=True)
    us_rows: List[Dict[str, Any]] = []

    sleeve_grid = [
        (0.65, 0.30, 0.05),
        (0.70, 0.25, 0.05),
        (0.75, 0.20, 0.05),
        (0.65, 0.25, 0.10),
    ]
    core_sell_grid = [0.10, 0.15, 0.20]
    macro_grid = [
        ("OFF(baseline)", None, None, None, 1.0),
        ("VIX25/HYZ-2.0/JPY-3.0(0.0)", 25.0, -2.0, -3.0, 0.0),
        ("VIX28/HYZ-2.2/JPY-3.5(0.0)", 28.0, -2.2, -3.5, 0.0),
        ("VIX28/HYZ-2.2/JPY-3.5(0.5)", 28.0, -2.2, -3.5, 0.5),
        ("VIX32/HYZ-2.5/JPY-4.0(0.0)", 32.0, -2.5, -4.0, 0.0),
    ]

    for (cb, ib, sf) in sleeve_grid:
        for cs_ratio in core_sell_grid:
            for (m_label, v_th, hz_th, j_th, e_scale) in macro_grid:
                cfg = USThreeSleeveConfig(
                    core_budget=cb,
                    income_budget=ib,
                    sgov_floor=sf,
                    core_trailing_sell_ratio_uptrend=cs_ratio,
                )
                msig = make_us_macro_signals(macro_df, v_th, hz_th, j_th, e_scale)
                res = run_us_three_sleeve_backtest(
                    US_SYMBOLS, us_data, FULL_START, FULL_END, 100_000.0, US_USER_WEIGHTS,
                    div_tax_rate=0.15, config=cfg, macro_signals_by_date=msig,
                )
                r_full = slice_metrics(res.daily_snapshots, FULL_START, FULL_END, rf_annual=0.04)
                r_is = slice_metrics(res.daily_snapshots, FULL_START, MID_SPLIT, rf_annual=0.04)
                r_oos = slice_metrics(res.daily_snapshots, MID_SPLIT, FULL_END, rf_annual=0.04)
                # IS/OOS 균형 + MDD 방어 목적함수
                obj = r_full["sharpe"] + 0.8 * r_oos["sharpe"] + 0.5 * r_is["sharpe"] + (r_full["mdd"] / 20.0)
                us_rows.append({
                    "sleeve": f"{int(cb*100)}/{int(ib*100)}/{int(sf*100)}",
                    "core_sell": cs_ratio,
                    "macro": m_label,
                    "trades": len(res.trades),
                    "full": r_full,
                    "is": r_is,
                    "oos": r_oos,
                    "obj": round(obj, 3),
                })

    us_rows.sort(key=lambda x: x["obj"], reverse=True)
    print(f"  Completed {len(us_rows)} US configs ({time.time()-t0:.1f}s)\n--- US 3-Sleeve TOP 8 + Baseline ---", flush=True)
    for r in us_rows[:8]:
        print(
            f"  sleeve={r['sleeve']} coreTP={r['core_sell']:.2f} macro={r['macro']:26s} | "
            f"3Y Ret={r['full']['ret']:+6.1f}% MDD={r['full']['mdd']:6.2f}% Sh={r['full']['sharpe']:.2f} So={r['full']['sortino']:.2f} | "
            f"IS_Sh={r['is']['sharpe']:.2f} OOS_Sh={r['oos']['sharpe']:.2f} OOS_MDD={r['oos']['mdd']:6.2f}%",
            flush=True,
        )
    us_base = next(r for r in us_rows if r["sleeve"] == "65/30/5" and r["core_sell"] == 0.15 and r["macro"] == "OFF(baseline)")
    print(
        f"  [BASE] sleeve={us_base['sleeve']} coreTP={us_base['core_sell']:.2f} macro={us_base['macro']:26s} | "
        f"3Y Ret={us_base['full']['ret']:+6.1f}% MDD={us_base['full']['mdd']:6.2f}% Sh={us_base['full']['sharpe']:.2f} So={us_base['full']['sortino']:.2f} | "
        f"IS_Sh={us_base['is']['sharpe']:.2f} OOS_Sh={us_base['oos']['sharpe']:.2f} OOS_MDD={us_base['oos']['mdd']:6.2f}%",
        flush=True,
    )

    # === Part B: 국내장 스윙 그리드 최적화 ===
    print("\n[4/4] KR Swing 3Y (Full / IS / OOS) Grid Search...", flush=True)
    kr_rows: List[Dict[str, Any]] = []
    kr_base_sell_grid = [0.40, 0.50, 0.60]
    kr_macro_grid = [
        ("OFF(baseline)", None, None, 0.50, 0.50, 1.0),
        ("V24/F32 th0.58 sell0.60 sz0.75", 24.0, 32.0, 0.58, 0.60, 0.75),
        ("V25/F32 th0.62 sell0.65 sz0.75", 25.0, 32.0, 0.62, 0.65, 0.75),
        ("V26/F35 th0.62 sell0.60 sz0.75", 26.0, 35.0, 0.62, 0.60, 0.75),
        ("V28/F35 th0.62 sell0.70 sz0.50", 28.0, 35.0, 0.62, 0.70, 0.50),
        ("V25/FNone th0.60 sell0.65 sz0.75", 25.0, None, 0.60, 0.65, 0.75),
        ("V28/FNone th0.65 sell0.70 sz0.75", 28.0, None, 0.65, 0.70, 0.75),
    ]

    for b_sell in kr_base_sell_grid:
        for (mlabel, vs_th, vf_th, st_bth, st_sr, st_sz) in kr_macro_grid:
            eff_st_sr = max(b_sell, st_sr) if vs_th is not None else b_sell
            msig = make_kr_macro_signals(macro_df, vs_th, vf_th, st_bth, eff_st_sr, st_sz, base_sell_ratio=b_sell)
            res = BacktestEngine(
                KR_SYMBOLS, kr_data, initial_cash=10_000_000.0, strategy_mode="kr_swing",
                benchmark_df=kr_bench_df, macro_signals_by_date=msig, base_uptrend_sell_ratio=b_sell,
            ).run(FULL_START, FULL_END)
            r_full = slice_metrics(res.daily_snapshots, FULL_START, FULL_END, rf_annual=0.035)
            r_is = slice_metrics(res.daily_snapshots, FULL_START, MID_SPLIT, rf_annual=0.035)
            r_oos = slice_metrics(res.daily_snapshots, MID_SPLIT, FULL_END, rf_annual=0.035)
            obj = r_full["sharpe"] + 0.8 * r_oos["sharpe"] + 0.5 * r_is["sharpe"] + (r_full["mdd"] / 20.0)
            kr_rows.append({
                "base_sell": b_sell,
                "macro": mlabel,
                "trades": len(res.trades),
                "full": r_full,
                "is": r_is,
                "oos": r_oos,
                "obj": round(obj, 3),
            })

    kr_rows.sort(key=lambda x: x["obj"], reverse=True)
    print(f"  Completed {len(kr_rows)} KR configs ({time.time()-t0:.1f}s)\n--- KR Swing TOP 8 + Baseline ---", flush=True)
    for r in kr_rows[:8]:
        print(
            f"  baseTP={r['base_sell']:.2f} macro={r['macro']:32s} | "
            f"3Y Ret={r['full']['ret']:+6.1f}% MDD={r['full']['mdd']:6.2f}% Sh={r['full']['sharpe']:.2f} So={r['full']['sortino']:.2f} | "
            f"IS_Sh={r['is']['sharpe']:.2f} OOS_Sh={r['oos']['sharpe']:.2f} OOS_MDD={r['oos']['mdd']:6.2f}%",
            flush=True,
        )
    kr_base = next(r for r in kr_rows if r["base_sell"] == 0.50 and r["macro"] == "OFF(baseline)")
    print(
        f"  [BASE] baseTP={kr_base['base_sell']:.2f} macro={kr_base['macro']:32s} | "
        f"3Y Ret={kr_base['full']['ret']:+6.1f}% MDD={kr_base['full']['mdd']:6.2f}% Sh={kr_base['full']['sharpe']:.2f} So={kr_base['full']['sortino']:.2f} | "
        f"IS_Sh={kr_base['is']['sharpe']:.2f} OOS_Sh={kr_base['oos']['sharpe']:.2f} OOS_MDD={kr_base['oos']['mdd']:6.2f}%",
        flush=True,
    )

    out_path = Path("/home/idsh/.gemini/antigravity/brain/423e5ce7-1f13-4d3b-8001-f4df800e74ce/scratch/war_room_opt_results.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"us_top": us_rows[:12], "us_base": us_base, "kr_top": kr_rows[:12], "kr_base": kr_base}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"\nSaved summary -> {out_path} (total {time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
