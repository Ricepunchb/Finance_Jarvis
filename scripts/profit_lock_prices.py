"""Cache regular-session prices for the profit protection replay. No order endpoints."""
import asyncio
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from core.config import settings

ROOT = Path("data/profit_lock_20261222")
ROOT.mkdir(exist_ok=True)


def requests(profile, zone):
    con = sqlite3.connect(f"file:data/jarvis_{profile}.db?mode=ro",uri=True)
    targets = set()
    for sym, stamp in con.execute("SELECT symbol,ts FROM decision_log WHERE json_extract(context_json,'$.exit_check') IS NOT NULL"):
        day = datetime.fromtimestamp(stamp,zone).strftime("%Y%m%d")
        if "20261009" <= day <= "20261222":
            targets.add((sym,day))
    con.close()
    return sorted(targets, key=lambda v:v[1], reverse=True)


async def kr():
    from core.kis_client import AsyncKISClient
    from core.intraday import _fetch_historical_page_with_retry
    zone = ZoneInfo("Asia/Seoul")
    client = AsyncKISClient()
    try:
        days = requests(settings.PROFILE_NAME,zone)
        print(len(days),flush=True)
        for idx,(sym,day) in enumerate(days):
            path = ROOT / f"{sym}_{day}.csv"
            if path.exists():
                continue
            points = {}
            try:
                for hour in ("153000","133000","113000","093000"):
                    rows = await _fetch_historical_page_with_retry(client,sym,day,hour)
                    for r in rows:
                        h = r["stck_cntg_hour"]
                        if r["stck_bsop_date"] == day and "090000" <= h <= "153000":
                            points[h] = float(r["stck_prpr"])
                if points:
                    path.write_text("".join(f"{h},{points[h]}\n" for h in sorted(points)))
                if idx%20==0:
                    print(idx,day,len(points),flush=True)
            except Exception as exc:
                print(sym,day,type(exc).__name__,flush=True)
    finally:
        await client.close()


def us():
    import yfinance as yf
    zone = ZoneInfo("America/New_York")
    for sym in sorted({s for s,d in requests("meritz",zone)}):
        bars = yf.Ticker(sym).history(start="2026-11-05",end="2026-12-22",interval="5m",auto_adjust=False)
        print(sym,len(bars),flush=True)
        for day,group in bars.groupby(bars.index.date):
            path = ROOT / f"{sym}_{day:%Y%m%d}.csv"
            path.write_text("".join(f"{t:%H%M%S},{v}\n" for t,v in group.Close.items() if v>0))


if __name__ == "__main__":
    if settings.PROFILE_NAME == "meritz":
        us()
    elif settings.PROFILE_NAME in ("real","isa"):
        asyncio.run(kr())
