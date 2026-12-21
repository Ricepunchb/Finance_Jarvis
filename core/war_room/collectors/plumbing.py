# core/war_room/collectors/plumbing.py
"""미국 단기자금시장(Plumbing) · 재무부 입찰 · 온체인 유동성 무인증 공식 수집기.

1. 미 재무부 Fiscal Data API (무인증 공식 JSON):
   - 일간 TGA (Treasury General Account) 잔고 (`FISCAL_US_TGA_DAILY`)
   - 미 국채 10Y / 30Y 명목 입찰 수요 (`FISCAL_US_10Y_BTC`, `FISCAL_US_10Y_INDIRECT_PCT`, `FISCAL_US_30Y_BTC`)
2. DefiLlama Stablecoin API (무인증 JSON):
   - 글로벌 스테이블코인 총 시가총액 & 30일 유동성 유입/유출 (`DEFILLAMA_STABLECOIN_MCAP_30D`, `DEFILLAMA_STABLECOIN_TOTAL_B`)
"""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import pandas as pd

from core.war_room.collectors.resilient import (
    FallbackChainResult,
    ProviderSpec,
    execute_fallback_chain,
    fetch_with_retry,
)
from core.war_room.models import MacroMetricPoint

logger = logging.getLogger(__name__)

FISCAL_TGA_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
    "v1/accounting/dts/operating_cash_balance?sort=-record_date&page[size]=80"
)
FISCAL_AUCTIONS_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
    "v1/accounting/od/auctions_query"
    "?filter=security_type:in:(Note,Bond),original_security_term:in:(10-Year,30-Year),inflation_index_security:eq:No"
    "&sort=-record_date&page[size]=50"
)
DEFILLAMA_STABLECOIN_URL = "https://stablecoins.llama.fi/stablecoincharts/all"


def _to_float(raw: Any) -> Optional[float]:
    if raw in (None, "", "null", "None"):
        return None
    try:
        v = float(str(raw).replace(",", "").strip())
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _zscore(values: List[float], window: int = 60) -> Optional[float]:
    if len(values) < 10:
        return None
    s = pd.Series(values[-window:], dtype=float)
    std = float(s.std(ddof=0))
    if std <= 1e-12 or math.isnan(std):
        return 0.0
    return round((float(s.iloc[-1]) - float(s.mean())) / std, 2)


def parse_fiscal_tga_payload(data: Dict[str, Any]) -> List[MacroMetricPoint]:
    """미 재무부 일간 재무보고서(DTS) JSON에서 TGA 잔고 시계열을 파싱한다."""
    rows = data.get("data") or []
    by_date: Dict[str, Tuple[int, float]] = {}
    for r in rows:
        acct = str(r.get("account_type") or "")
        if "Treasury General Account" not in acct:
            continue
        dt = str(r.get("record_date") or "")[:10]
        if not dt:
            continue
        # Closing Balance(우선순위 2)가 있으면 채택, 없으면 Opening Balance(우선순위 1)
        is_closing = "closing" in acct.lower()
        prio = 2 if is_closing else 1
        bal = _to_float(r.get("close_today_bal"))
        if bal is None:
            bal = _to_float(r.get("open_today_bal"))
        if bal is None or bal < 0:
            continue
        if dt not in by_date or prio > by_date[dt][0]:
            by_date[dt] = (prio, bal / 1000.0)  # M$ -> B$

    if not by_date:
        return []

    ordered = sorted((dt, val) for dt, (_, val) in by_date.items())
    cur_dt, cur_b = ordered[-1]
    prev_idx = -21 if len(ordered) >= 21 else (0 if len(ordered) >= 2 else -1)
    prev_b = ordered[prev_idx][1] if prev_idx >= 0 or len(ordered) >= 2 else None
    chg_pct = ((cur_b / prev_b) - 1.0) * 100.0 if prev_b and prev_b > 0 else 0.0
    z = _zscore([v for _, v in ordered], window=60)

    # TGA 급증(국채 발행/세수 흡수)은 시중 유동성 흡수 -> WARNING
    if chg_pct >= 20.0 or (z is not None and z >= 2.0):
        sig = "WARNING"
    elif chg_pct <= -15.0:
        sig = "POSITIVE"
    else:
        sig = "NEUTRAL"

    return [
        MacroMetricPoint(
            series_id="FISCAL_US_TGA_DAILY",
            name="미 재무부 TGA 일간 잔고 (Fiscal Data)",
            region="US",
            category="PLUMBING",
            horizon="LEADING",
            source="fiscal_data",
            source_tier=0,
            value=round(cur_b, 1),
            prev_value=round(prev_b, 1) if prev_b is not None else None,
            change_pct=round(chg_pct, 2),
            z_score=z,
            unit="B$",
            as_of_date=cur_dt,
            signal=sig,
            note=f"20거래일 변화 {chg_pct:+.1f}% (급증 시 시중 유동성 흡수)",
        )
    ]


def parse_fiscal_auctions_payload(data: Dict[str, Any]) -> List[MacroMetricPoint]:
    """미 재무부 국채 입찰 JSON에서 10년물·30년물 명목 국채 응찰률(Bid-to-Cover)과 간접입찰 비중을 파싱한다."""
    rows = data.get("data") or []
    by_term: Dict[str, List[Dict[str, Any]]] = {"10-Year": [], "30-Year": []}
    for r in rows:
        if str(r.get("inflation_index_security") or "").lower() == "yes":
            continue
        term = str(r.get("original_security_term") or r.get("security_term") or "")
        if term not in by_term:
            continue
        btc = _to_float(r.get("bid_to_cover_ratio"))
        if btc is None or btc <= 0:
            continue
        dt = str(r.get("record_date") or r.get("issue_date") or "")[:10]
        if not dt:
            continue
        ind = _to_float(r.get("indirect_bidder_accepted"))
        tot = _to_float(r.get("total_accepted"))
        ind_pct = (ind / tot * 100.0) if (ind is not None and tot and tot > 0) else None
        hy = _to_float(r.get("high_yield"))
        by_term[term].append(
            {"date": dt, "btc": btc, "ind_pct": ind_pct, "high_yield": hy}
        )

    points: List[MacroMetricPoint] = []
    for term, recs in by_term.items():
        if not recs:
            continue
        recs.sort(key=lambda x: x["date"])
        cur = recs[-1]
        prev = recs[-2] if len(recs) >= 2 else None
        btc = cur["btc"]
        prev_btc = prev["btc"] if prev else None
        if term == "10-Year":
            sig = "DANGER" if btc < 2.20 else "WARNING" if btc < 2.35 else "POSITIVE" if btc >= 2.55 else "NEUTRAL"
            points.append(
                MacroMetricPoint(
                    series_id="FISCAL_US_10Y_BTC",
                    name="미 국채 10년 입찰 응찰률 (Bid-to-Cover)",
                    region="US",
                    category="PLUMBING",
                    horizon="LEADING",
                    source="fiscal_data",
                    source_tier=0,
                    value=round(btc, 2),
                    prev_value=round(prev_btc, 2) if prev_btc is not None else None,
                    change_pct=round(btc - prev_btc, 2) if prev_btc is not None else None,
                    z_score=_zscore([x["btc"] for x in recs], window=24),
                    unit="x",
                    as_of_date=cur["date"],
                    signal=sig,
                    note=f"낙찰금리 {cur['high_yield']:.2f}%" if cur["high_yield"] is not None else "10년물 국채 수요 강도",
                )
            )
            if cur["ind_pct"] is not None:
                ind_p = cur["ind_pct"]
                prev_ind = prev["ind_pct"] if prev and prev["ind_pct"] is not None else None
                ind_sig = "DANGER" if ind_p < 52.0 else "WARNING" if ind_p < 58.0 else "POSITIVE" if ind_p >= 68.0 else "NEUTRAL"
                points.append(
                    MacroMetricPoint(
                        series_id="FISCAL_US_10Y_INDIRECT_PCT",
                        name="미 10년 국채 입찰 해외·간접 비중",
                        region="US",
                        category="PLUMBING",
                        horizon="LEADING",
                        source="fiscal_data",
                        source_tier=0,
                        value=round(ind_p, 1),
                        prev_value=round(prev_ind, 1) if prev_ind is not None else None,
                        change_pct=round(ind_p - prev_ind, 1) if prev_ind is not None else None,
                        unit="%",
                        as_of_date=cur["date"],
                        signal=ind_sig,
                        note="외국인·중앙은행 등 간접입찰 비중 (하락 시 미국채 해외 수요 약화)",
                    )
                )
        else:
            sig = "DANGER" if btc < 2.10 else "WARNING" if btc < 2.25 else "POSITIVE" if btc >= 2.45 else "NEUTRAL"
            points.append(
                MacroMetricPoint(
                    series_id="FISCAL_US_30Y_BTC",
                    name="미 국채 30년 입찰 응찰률 (Bid-to-Cover)",
                    region="US",
                    category="PLUMBING",
                    horizon="LEADING",
                    source="fiscal_data",
                    source_tier=0,
                    value=round(btc, 2),
                    prev_value=round(prev_btc, 2) if prev_btc is not None else None,
                    change_pct=round(btc - prev_btc, 2) if prev_btc is not None else None,
                    unit="x",
                    as_of_date=cur["date"],
                    signal=sig,
                    note=f"낙찰금리 {cur['high_yield']:.2f}%" if cur["high_yield"] is not None else "장기물 재정 부담·수요 점검",
                )
            )
    return points


def parse_defillama_stablecoins(rows: Any) -> List[MacroMetricPoint]:
    """DefiLlama 스테이블코인 시가총액 일간 시계열에서 총액과 30일 변화율을 파싱한다."""
    if not isinstance(rows, list) or len(rows) < 31:
        return []

    parsed: List[Tuple[str, float]] = []
    for r in rows[-120:]:
        if not isinstance(r, dict):
            continue
        ts_raw = _to_float(r.get("date"))
        usd_val = _to_float((r.get("totalCirculatingUSD") or {}).get("peggedUSD"))
        if ts_raw is None or usd_val is None or usd_val <= 0:
            continue
        dt = datetime.fromtimestamp(ts_raw, tz=timezone.utc).strftime("%Y-%m-%d")
        parsed.append((dt, usd_val / 1e9))  # B$

    if len(parsed) < 31:
        return []

    cur_dt, cur_b = parsed[-1]
    prev_30d_b = parsed[-31][1]
    chg_30d = ((cur_b / prev_30d_b) - 1.0) * 100.0 if prev_30d_b > 0 else 0.0
    sig = "DANGER" if chg_30d <= -4.0 else "WARNING" if chg_30d <= -1.5 else "POSITIVE" if chg_30d >= 2.5 else "NEUTRAL"

    return [
        MacroMetricPoint(
            series_id="DEFILLAMA_STABLECOIN_MCAP_30D",
            name="글로벌 스테이블코인 유동성 30일 변화율",
            region="GLOBAL",
            category="LIQUIDITY",
            horizon="LEADING",
            source="defillama",
            source_tier=0,
            value=round(chg_30d, 2),
            prev_value=round(prev_30d_b, 1),
            change_pct=round(chg_30d, 2),
            z_score=_zscore([v for _, v in parsed], window=60),
            unit="%",
            as_of_date=cur_dt,
            signal=sig,
            note=f"총 시가총액 ${cur_b:.1f}B (30일 전 ${prev_30d_b:.1f}B 대비 {chg_30d:+.2f}%)",
            extra={"total_mcap_b": round(cur_b, 2)},
        ),
        MacroMetricPoint(
            series_id="DEFILLAMA_STABLECOIN_TOTAL_B",
            name="글로벌 스테이블코인 총 시가총액",
            region="GLOBAL",
            category="LIQUIDITY",
            horizon="LEADING",
            source="defillama",
            source_tier=0,
            value=round(cur_b, 1),
            prev_value=round(prev_30d_b, 1),
            change_pct=round(chg_30d, 2),
            unit="B$",
            as_of_date=cur_dt,
            signal=sig,
            note=f"24/7 달러 온체인 유동성 풀 (30일 변화 {chg_30d:+.2f}%)",
        ),
    ]


async def collect_fiscal_tga_daily() -> List[MacroMetricPoint]:
    async with aiohttp.ClientSession() as session:
        data = await fetch_with_retry(
            session, FISCAL_TGA_URL, timeout_sec=12.0, max_attempts=3, expect_json=True, label="fiscal_tga"
        )
    return parse_fiscal_tga_payload(data)


async def collect_fiscal_treasury_auctions() -> List[MacroMetricPoint]:
    async with aiohttp.ClientSession() as session:
        data = await fetch_with_retry(
            session, FISCAL_AUCTIONS_URL, timeout_sec=12.0, max_attempts=3, expect_json=True, label="fiscal_auctions"
        )
    return parse_fiscal_auctions_payload(data)


async def collect_defillama_stablecoins() -> List[MacroMetricPoint]:
    async with aiohttp.ClientSession() as session:
        data = await fetch_with_retry(
            session, DEFILLAMA_STABLECOIN_URL, timeout_sec=15.0, max_attempts=2, expect_json=True, label="defillama"
        )
    return parse_defillama_stablecoins(data)


async def collect_plumbing_resilient() -> Tuple[List[MacroMetricPoint], List[FallbackChainResult]]:
    """미 재무부 TGA/국채입찰 및 온체인 스테이블코인 유동성을 병렬 복원력 체인으로 수집한다."""
    tga_task = execute_fallback_chain(
        "US_FISCAL_TGA",
        [ProviderSpec("미 재무부 Fiscal Data (일간 TGA)", "fiscal_data", False, collect_fiscal_tga_daily)],
    )
    auc_task = execute_fallback_chain(
        "US_TREASURY_AUCTIONS",
        [ProviderSpec("미 재무부 Fiscal Data (국채 입찰)", "fiscal_data", False, collect_fiscal_treasury_auctions)],
    )
    defi_task = execute_fallback_chain(
        "ONCHAIN_STABLECOIN_LIQUIDITY",
        [ProviderSpec("DefiLlama 스테이블코인 유동성", "defillama", False, collect_defillama_stablecoins)],
    )
    results = await asyncio.gather(tga_task, auc_task, defi_task, return_exceptions=True)
    chains: List[FallbackChainResult] = [r for r in results if isinstance(r, FallbackChainResult)]
    merged: List[MacroMetricPoint] = []
    for c in chains:
        merged.extend(c.items)
    return merged, chains
