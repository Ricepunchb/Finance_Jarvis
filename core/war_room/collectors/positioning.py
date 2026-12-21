# core/war_room/collectors/positioning.py
"""기관 포지셔닝(CFTC COT) · 예측시장 확률(Kalshi) · 시장 심리(CNN Fear & Greed) 수집기.

모든 소스는 API 키가 필요 없는 공개 공식/준공식 엔드포인트이다:
1. CFTC Socrata TFF(Traders in Financial Futures) JSON API: 엔화·S&P500·나스닥·미10년국채·달러 투기 포지션
2. Kalshi Public Elections/Macro API: 미국 NBER 경기침체 확률 & 차기 FOMC 금리 결정 확률
3. CNN Fear & Greed Index JSON: 종합 지수 + 7개 하위 내부 체력 컴포넌트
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

CFTC_TFF_ENDPOINT = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
CFTC_CONTRACTS: Tuple[Dict[str, str], ...] = (
    {"code": "097741", "series_id": "CFTC_JPY_LEV_NET_PCT", "name": "CFTC 엔화 투기 순포지션 (%OI · 엔캐리)", "region": "GLOBAL"},
    {"code": "13874A", "series_id": "CFTC_SP500_LEV_NET_PCT", "name": "CFTC S&P500 투기 순포지션 (%OI)", "region": "US"},
    {"code": "209742", "series_id": "CFTC_NQ100_LEV_NET_PCT", "name": "CFTC 나스닥100 투기 순포지션 (%OI)", "region": "US"},
    {"code": "043602", "series_id": "CFTC_UST10Y_LEV_NET_PCT", "name": "CFTC 미 국채 10년 투기 순포지션 (%OI)", "region": "US"},
    {"code": "098662", "series_id": "CFTC_DXY_LEV_NET_PCT", "name": "CFTC 달러인덱스 투기 순포지션 (%OI)", "region": "GLOBAL"},
)

KALSHI_RECESSION_URL = "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXRECSSNBER&status=open&limit=6"
KALSHI_FOMC_URL = (
    "https://api.elections.kalshi.com/trade-api/v2/events"
    "?series_ticker=KXFEDDECISION&status=open&with_nested_markets=true&limit=2"
)

CNN_FG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CNN_FG_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://edition.cnn.com/markets/fear-and-greed",
    "Origin": "https://edition.cnn.com",
}


def _to_float(raw: Any) -> Optional[float]:
    if raw in (None, "", "null", "None"):
        return None
    try:
        v = float(raw)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def parse_cftc_contract_rows(spec: Dict[str, str], rows: List[Dict[str, Any]]) -> Optional[MacroMetricPoint]:
    """CFTC TFF 계약별 52주 레버리지 펀드 순포지션(% of OI) 및 Z-Score를 계산한다."""
    if not rows:
        return None
    parsed: List[Tuple[str, float]] = []
    for r in rows:
        dt = str(r.get("report_date_as_yyyy_mm_dd") or "")[:10]
        lng = _to_float(r.get("lev_money_positions_long"))
        sht = _to_float(r.get("lev_money_positions_short"))
        oi = _to_float(r.get("open_interest_all"))
        if not dt or lng is None or sht is None or not oi or oi <= 0:
            continue
        net_pct = ((lng - sht) / oi) * 100.0
        parsed.append((dt, net_pct))

    if not parsed:
        return None
    parsed.sort(key=lambda x: x[0])
    cur_dt, cur_val = parsed[-1]
    prev_val = parsed[-2][1] if len(parsed) >= 2 else None
    chg = round(cur_val - prev_val, 2) if prev_val is not None else None

    z: Optional[float] = None
    if len(parsed) >= 10:
        s = pd.Series([v for _, v in parsed[-52:]], dtype=float)
        std = float(s.std(ddof=0))
        z = 0.0 if (std <= 1e-12 or math.isnan(std)) else round((cur_val - float(s.mean())) / std, 2)

    sid = spec["series_id"]
    sig = "NEUTRAL"
    if sid == "CFTC_JPY_LEV_NET_PCT":
        # 투기세력 엔화 순매도 극단치(Z <= -1.8) = 엔캐리 청산 취약 경고
        if z is not None and z <= -2.0:
            sig = "DANGER"
        elif z is not None and z <= -1.3:
            sig = "WARNING"
        elif z is not None and z >= 1.2:
            sig = "POSITIVE"
    elif z is not None:
        if abs(z) >= 2.0:
            sig = "WARNING"

    return MacroMetricPoint(
        series_id=sid,
        name=spec["name"],
        region=spec["region"],
        category="SENTIMENT",
        horizon="LEADING",
        source="cftc",
        source_tier=0,
        value=round(cur_val, 2),
        prev_value=round(prev_val, 2) if prev_val is not None else None,
        change_pct=chg,
        z_score=z,
        unit="%OI",
        as_of_date=cur_dt,
        signal=sig,
        note=f"52주 Z={z:+.2f}" if z is not None else "CFTC TFF 레버리지펀드 순포지션",
    )


def _kalshi_prob_pct(mkt: Dict[str, Any]) -> Optional[float]:
    bid = _to_float(mkt.get("yes_bid_dollars"))
    ask = _to_float(mkt.get("yes_ask_dollars"))
    if bid is not None and ask is not None and ask >= bid and (bid > 0 or ask < 1.0):
        return ((bid + ask) / 2.0) * 100.0
    last = _to_float(mkt.get("last_price_dollars"))
    if last is not None:
        return last * 100.0
    return None


def parse_kalshi_recession_payload(data: Dict[str, Any]) -> List[MacroMetricPoint]:
    """Kalshi 경기침체(KXRECSSNBER) 마켓에서 내재 확률(%)을 추출한다."""
    markets = data.get("markets") or []
    candidates: List[Tuple[str, float, float, str]] = []
    for m in markets:
        prob = _kalshi_prob_pct(m)
        if prob is None:
            continue
        vol = _to_float(m.get("volume_fp")) or 0.0
        exp = str(m.get("expected_expiration_time") or m.get("close_time") or "9999")
        ticker = str(m.get("ticker") or "")
        candidates.append((exp, -vol, prob, ticker))
    if not candidates:
        return []
    # forward-looking: 만기까지 최소 45일 이상 남은 가장 가까운 연도 마켓 우선 (연말 2주 남은 마켓은 0.5%로 왜곡)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    liquid = [c for c in candidates if -c[1] >= 1000.0]
    pool = liquid or candidates
    forward_pool = []
    for c in pool:
        try:
            exp_d = datetime.strptime(c[0][:10], "%Y-%m-%d").date()
            cur_d = datetime.strptime(now_iso, "%Y-%m-%d").date()
            if (exp_d - cur_d).days >= 45:
                forward_pool.append(c)
        except ValueError:
            continue
    chosen = sorted(forward_pool or pool, key=lambda x: (x[0], x[1]))[0]
    prob = chosen[2]
    ticker = chosen[3]
    sig = "DANGER" if prob >= 45.0 else "WARNING" if prob >= 30.0 else "POSITIVE" if prob <= 15.0 else "NEUTRAL"
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return [
        MacroMetricPoint(
            series_id="KALSHI_US_RECESSION_PROB",
            name="예측시장 미국 경기침체 확률 (Kalshi)",
            region="US",
            category="GROWTH",
            horizon="LEADING",
            source="kalshi",
            source_tier=1,
            value=round(prob, 1),
            unit="%",
            as_of_date=today_str,
            signal=sig,
            note=f"마켓 {ticker} 내재 확률 {prob:.1f}%",
            extra={"ticker": ticker},
        )
    ]


def parse_kalshi_fomc_payload(data: Dict[str, Any]) -> List[MacroMetricPoint]:
    """Kalshi 차기 FOMC 결정(KXFEDDECISION)에서 인하/동결/인상 확률(%)을 추출한다."""
    events = data.get("events") or []
    if not events:
        return []
    # 가장 가까운 차기 회의 이벤트 선택 (strike_date ISO-8601 기준 정렬 — 27APR < 27MAR 알파벳 오정렬 방지)
    events_sorted = sorted(
        events,
        key=lambda e: (str(e.get("strike_date") or "9999-12-31"), str(e.get("event_ticker") or "")),
    )
    ev = events_sorted[0]
    ev_title = str(ev.get("title") or ev.get("event_ticker") or "FOMC")
    markets = ev.get("markets") or []
    cut_p = 0.0
    hold_p = 0.0
    hike_p = 0.0
    found = False
    for m in markets:
        p = _kalshi_prob_pct(m)
        if p is None:
            continue
        found = True
        tkr = str(m.get("ticker") or "").upper()
        sub = str(m.get("yes_sub_title") or "").lower()
        if "-C" in tkr or "cut" in sub:
            cut_p += p
        elif "-H0" in tkr or "maintain" in sub:
            hold_p += p
        elif "-H" in tkr or "hike" in sub:
            hike_p += p
    if not found:
        return []

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return [
        MacroMetricPoint(
            series_id="KALSHI_FOMC_CUT_PROB",
            name="차기 FOMC 금리 인하 확률 (Kalshi)",
            region="US",
            category="LIQUIDITY",
            horizon="LEADING",
            source="kalshi",
            source_tier=1,
            value=round(min(100.0, cut_p), 1),
            unit="%",
            as_of_date=today_str,
            signal="POSITIVE" if cut_p >= 60.0 else "NEUTRAL",
            note=f"{ev_title} 기준 (동결 {hold_p:.0f}% / 인상 {hike_p:.0f}%)",
        ),
        MacroMetricPoint(
            series_id="KALSHI_FOMC_HOLD_PROB",
            name="차기 FOMC 금리 동결 확률 (Kalshi)",
            region="US",
            category="LIQUIDITY",
            horizon="LEADING",
            source="kalshi",
            source_tier=1,
            value=round(min(100.0, hold_p), 1),
            unit="%",
            as_of_date=today_str,
            signal="NEUTRAL",
            note=f"{ev_title} 기준",
        ),
        MacroMetricPoint(
            series_id="KALSHI_FOMC_HIKE_PROB",
            name="차기 FOMC 금리 인상 확률 (Kalshi)",
            region="US",
            category="LIQUIDITY",
            horizon="LEADING",
            source="kalshi",
            source_tier=1,
            value=round(min(100.0, hike_p), 1),
            unit="%",
            as_of_date=today_str,
            signal="DANGER" if hike_p >= 50.0 else "WARNING" if hike_p >= 20.0 else "NEUTRAL",
            note=f"{ev_title} 기준 (매파 쇼크 위험 반영)",
        ),
    ]


_CNN_SPECS: Tuple[Tuple[str, str, str, str], ...] = (
    ("fear_and_greed", "CNN_FEAR_GREED", "CNN 공포·탐욕 종합 지수", "SENTIMENT"),
    ("market_momentum_sp500", "CNN_FG_MOMENTUM", "CNN 시장 모멘텀 (S&P500 vs 125MA)", "INTERNALS"),
    ("stock_price_strength", "CNN_FG_STRENGTH", "CNN 주가 강도 (NYSE 52주 신고/신저)", "INTERNALS"),
    ("stock_price_breadth", "CNN_FG_BREADTH", "CNN 시장 브레드스 (상승/하락 거래량)", "INTERNALS"),
    ("put_call_options", "CNN_FG_PUT_CALL", "CNN 풋/콜 옵션 심리 점수", "SENTIMENT"),
    ("market_volatility_vix", "CNN_FG_VIX", "CNN 변동성(VIX) 심리 점수", "SENTIMENT"),
    ("junk_bond_demand", "CNN_FG_JUNK_BOND", "CNN 정크본드 수요(신용선호) 점수", "CREDIT"),
    ("safe_haven_demand", "CNN_FG_SAFE_HAVEN", "CNN 안전자산 대비 주식 선호 점수", "SENTIMENT"),
)


def parse_cnn_fear_greed_payload(data: Dict[str, Any]) -> List[MacroMetricPoint]:
    """CNN Fear & Greed JSON에서 종합 점수 및 7개 하위 정량 컴포넌트를 파싱한다."""
    if not isinstance(data, dict):
        return []
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    points: List[MacroMetricPoint] = []
    for key, sid, label, cat in _CNN_SPECS:
        block = data.get(key)
        if not isinstance(block, dict):
            continue
        score = _to_float(block.get("score"))
        if score is None:
            continue
        prev = _to_float(block.get("previous_1_week")) or _to_float(block.get("previous_close"))
        chg = round(score - prev, 1) if prev is not None else None
        sig = "DANGER" if score <= 22 else "WARNING" if (score <= 35 or score >= 82) else "POSITIVE" if 45 <= score <= 68 else "NEUTRAL"
        points.append(
            MacroMetricPoint(
                series_id=sid,
                name=label,
                region="US",
                category=cat,
                horizon="LEADING" if cat == "INTERNALS" else "COINCIDENT",
                source="cnn",
                source_tier=1,
                value=round(score, 1),
                prev_value=round(prev, 1) if prev is not None else None,
                change_pct=chg,
                unit="pt",
                as_of_date=today_str,
                signal=sig,
                note=f"등급: {block.get('rating', '-')} (0=극단공포 · 100=극단탐욕)",
            )
        )
    return points


async def collect_cftc_cot_metrics() -> List[MacroMetricPoint]:
    points: List[MacroMetricPoint] = []
    async with aiohttp.ClientSession() as session:
        sem = asyncio.Semaphore(5)

        async def _one(spec: Dict[str, str]) -> Optional[MacroMetricPoint]:
            url = (
                f"{CFTC_TFF_ENDPOINT}?cftc_contract_market_code={spec['code']}"
                f"&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=52"
            )
            async with sem:
                rows = await fetch_with_retry(
                    session, url, timeout_sec=12.0, max_attempts=3, expect_json=True, label=f"cftc:{spec['code']}"
                )
            if isinstance(rows, list):
                return parse_cftc_contract_rows(spec, rows)
            return None

        results = await asyncio.gather(*(_one(s) for s in CFTC_CONTRACTS), return_exceptions=True)
        for r in results:
            if isinstance(r, MacroMetricPoint):
                points.append(r)
    return points


async def collect_kalshi_macro_probabilities() -> List[MacroMetricPoint]:
    points: List[MacroMetricPoint] = []
    async with aiohttp.ClientSession() as session:
        rec_res, fomc_res = await asyncio.gather(
            fetch_with_retry(session, KALSHI_RECESSION_URL, timeout_sec=10.0, max_attempts=2, expect_json=True, label="kalshi_rec"),
            fetch_with_retry(session, KALSHI_FOMC_URL, timeout_sec=10.0, max_attempts=2, expect_json=True, label="kalshi_fomc"),
            return_exceptions=True,
        )
    if isinstance(rec_res, dict):
        points.extend(parse_kalshi_recession_payload(rec_res))
    if isinstance(fomc_res, dict):
        points.extend(parse_kalshi_fomc_payload(fomc_res))
    return points


async def collect_cnn_fear_greed_metrics() -> List[MacroMetricPoint]:
    async with aiohttp.ClientSession() as session:
        data = await fetch_with_retry(
            session, CNN_FG_URL, headers=CNN_FG_HEADERS, timeout_sec=10.0, max_attempts=2, expect_json=True, label="cnn_fg"
        )
    return parse_cnn_fear_greed_payload(data)


async def collect_positioning_resilient(*, include_weekly: bool = True) -> Tuple[List[MacroMetricPoint], List[FallbackChainResult]]:
    """기관 포지셔닝(CFTC 주간), 예측시장(Kalshi), 시장심리(CNN)를 병렬 복원력 체인으로 수집한다."""
    tasks: List[Any] = [
        execute_fallback_chain(
            "PREDICTION_MARKET_ODDS",
            [ProviderSpec("Kalshi 예측시장 (FOMC·경기침체)", "kalshi", False, collect_kalshi_macro_probabilities)],
        ),
        execute_fallback_chain(
            "US_MARKET_SENTIMENT",
            [ProviderSpec("CNN 공포·탐욕 & 내부체력 7종", "cnn", False, collect_cnn_fear_greed_metrics)],
        ),
    ]
    if include_weekly:
        tasks.append(
            execute_fallback_chain(
                "CFTC_COT_POSITIONING",
                [ProviderSpec("CFTC TFF 선물 투기 포지션", "cftc", False, collect_cftc_cot_metrics)],
            )
        )
    results = await asyncio.gather(*tasks, return_exceptions=True)
    chains: List[FallbackChainResult] = [r for r in results if isinstance(r, FallbackChainResult)]
    merged: List[MacroMetricPoint] = []
    for c in chains:
        merged.extend(c.items)
    return merged, chains
