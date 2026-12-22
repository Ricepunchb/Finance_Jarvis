"""Additional US daily stress test, previous close signal and next open execution."""
import sqlite3
import pandas as pd
from core.backtest.us_strategy import run_us_three_sleeve_backtest
from core.us_market.strategy import get_active_us_three_sleeve_config
from scripts.backtest_profit_protection import ROOT, US


def main():
    assert US
    import yfinance as yf
    con = sqlite3.connect("file:data/jarvis_meritz.db?mode=ro",uri=True)
    symbols = [r[0] for r in con.execute("SELECT DISTINCT symbol FROM decision_log WHERE ts < 1797919380 "
                                        "AND json_extract(context_json,'$.exit_check') IS NOT NULL ORDER BY 1")]
    con.close()
    data = {}
    for sym in symbols:
        path = ROOT / f"daily_{sym}.csv"
        if not path.exists():
            bars = yf.Ticker(sym).history(start="2022-07-01",end="2026-12-22",auto_adjust=False)
            if bars.empty:
                continue
            bars.index = bars.index.strftime("%Y-%m-%d")
            bars.columns = bars.columns.str.lower().str.replace(" ","_")
            bars.to_csv(path,index_label="date")
        data[sym] = pd.read_csv(path)
    print("universe",list(data),flush=True)
    for start,end in (("2023-01-03","2025-12-31"),("2026-01-02","2026-12-21")):
        for flags in ("","1","2","3","12","13","23","123"):
            result = run_us_three_sleeve_backtest(list(data),data,start,end,initial_cash=4000,
                config=get_active_us_three_sleeve_config(),profit_flags=flags)
            curve = pd.Series([s.total_equity for s in result.daily_snapshots])
            print(start,flags or "base",round(result.total_return_pct,3),
                  round(100*(curve/curve.cummax()-1).min(),3),len(result.trades),flush=True)


if __name__ == "__main__":
    main()
