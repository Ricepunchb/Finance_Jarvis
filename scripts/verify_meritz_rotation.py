"""Offline sensitivity checks on cached US daily bars. Run from project root."""
from dataclasses import replace
from pathlib import Path
from collections import Counter
import pandas as pd
from core.backtest.us_strategy import run_us_three_sleeve_backtest
from core.us_market.strategy import get_active_us_three_sleeve_config


def main():
    data = {f.stem[6:]:pd.read_csv(f) for f in Path("data/profit_lock_20261222").glob("daily_*.csv")}
    assert len(data) == 15
    print("start,end,fee,days,risk,return_pct,mdd_pct,trades,stops,trims")
    for a,b in [("2023-01-03","2025-12-31"),("2026-01-02","2026-12-21")]:
        for fee in (.00015,.0025):
            for n in (20,30):
                for risk in ("off","full","staged"):
                    cfg = replace(get_active_us_three_sleeve_config(),rebalance_trading_days=n)
                    r = run_us_three_sleeve_backtest(sorted(data),data,a,b,initial_cash=4000,
                        config=cfg,fee_rate=fee,core_risk=(.35,.08,10) if risk!="off" else None,full_stop=risk=="full")
                    nav = pd.Series([s.total_equity for s in r.daily_snapshots])
                    counts = Counter(t.reason for t in r.trades)
                    assert nav.notna().all() and nav.min()>0 and min(s.cash for s in r.daily_snapshots)>=-.001
                    print(a,b,fee,n,risk,round(r.total_return_pct,2),round((nav/nav.cummax()-1).min()*100,2),
                          len(r.trades),counts["STOP_LOSS"],counts["US_CORE_CAP"]+counts["US_CORE_LOSS_REDUCTION"],sep=",",flush=True)


if __name__ == "__main__":
    main()
