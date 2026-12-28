# core/fundamentals/overseas_consensus.py
"""네이버페이 증권 해외주식 API 및 yfinance 기반 애널리스트 컨센서스 & 리서치 수집 모듈.

국내 종목의 core/fundamentals/naver_consensus.py와 동일한 인터페이스를 제공하여
밸류에이션(목표가 괴리율), PER, PBR, 52주 고저 및 증권사 리서치 리포트를 제공한다.
네이버 엔드포인트가 비어있거나 실패하면 yfinance로 자동 폴백한다.
실패 시 예외 대신 빈 dict/list를 반환한다.
"""
import logging
import re
from typing import Any, Dict, List, Optional

import requests

from core.fundamentals import yfinance_client
from core.utils import symbol_mapper
from core.utils.symbol_mapper import is_known_etf

logger = logging.getLogger(__name__)

_TIMEOUT_SEC = 5
_HEADERS = {"User-Agent": "Mozilla/5.0"}

_BASIC_API_URL = "https://api.stock.naver.com/stock/{reuters_code}/basic"
_CONSENSUS_API_URL = "https://api.stock.naver.com/stock/{reuters_code}/consensus"
_RESEARCH_API_URL = "https://api.stock.naver.com/stock/{reuters_code}/research"


def _to_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", str(raw))
    if not cleaned or cleaned in ("-", "."):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def fetch_overseas_consensus(ticker: str, exchange: Optional[str] = None) -> Dict[str, Any]:
    """해외 종목 애널리스트 컨센서스(목표주가, 투자의견, PER, PBR 등)를 가져온다 (동기 함수)."""
    clean_ticker = ticker.strip().upper()
    reuters_code = symbol_mapper.ticker_to_reuters_code(clean_ticker, exchange)

    consensus_data: Dict[str, Any] = {}
    basic_data: Dict[str, Any] = {}

    # 1. 네이버 컨센서스 조회
    try:
        resp = requests.get(_CONSENSUS_API_URL.format(reuters_code=reuters_code), headers=_HEADERS, timeout=_TIMEOUT_SEC)
        if resp.status_code == 200 and resp.text.strip():
            consensus_data = resp.json() or {}
    except Exception:
        logger.debug(f"네이버 해외 컨센서스 조회 실패 ({reuters_code})", exc_info=True)

    # 2. 네이버 기본 시세 조회 (PER/PBR/52주 고저 등)
    try:
        resp = requests.get(_BASIC_API_URL.format(reuters_code=reuters_code), headers=_HEADERS, timeout=_TIMEOUT_SEC)
        if resp.status_code == 200 and resp.text.strip():
            basic_data = resp.json() or {}
    except Exception:
        logger.debug(f"네이버 해외 기본시세 조회 실패 ({reuters_code})", exc_info=True)

    total_infos = {}
    for item in (basic_data.get("stockItemTotalInfos") or []):
        if isinstance(item, dict) and "code" in item:
            total_infos[item["code"]] = item.get("value")

    target_mean = _to_float(consensus_data.get("priceTargetMean"))
    recomm_mean = _to_float(consensus_data.get("recommMean"))
    recomm_source: Optional[str] = "naver" if recomm_mean is not None else None
    last_close = _to_float(basic_data.get("closePrice")) or _to_float(basic_data.get("closePriceRaw"))
    w52_high = _to_float(total_infos.get("highPriceOf52Weeks"))
    w52_low = _to_float(total_infos.get("lowPriceOf52Weeks"))
    per = _to_float(total_infos.get("per"))
    pbr = _to_float(total_infos.get("pbr"))

    # 3. 네이버 컨센서스 데이터가 부족하면 yfinance로 폴백 보강
    # (단, ETF는 개별 기업 목표주가 컨센서스가 없으므로 target_mean 폴백을 건너뛰고 종가 누락 시에만 조회)
    is_etf = is_known_etf(clean_ticker)
    should_fallback_yf = (not is_etf and target_mean is None) or (last_close is None)

    yf_data = {}
    if should_fallback_yf:
        yf_data = yfinance_client.fetch_analyst_targets(clean_ticker)
        if yf_data:
            if target_mean is None and not is_etf:
                target_mean = yf_data.get("target_price_mean")
            if recomm_mean is None and not is_etf:
                recomm_mean = yf_data.get("recomm_mean")
                if recomm_mean is not None:
                    recomm_source = "yfinance"
            if last_close is None:
                last_close = yf_data.get("last_close")
            if w52_high is None:
                w52_high = yf_data.get("w52_high")
            if w52_low is None:
                w52_low = yf_data.get("w52_low")
            if per is None and not is_etf:
                per = yf_data.get("per")
            if pbr is None and not is_etf:
                pbr = yf_data.get("pbr")

    researches = fetch_overseas_research(clean_ticker, exchange)

    return {
        "symbol": clean_ticker,
        "target_price_mean": target_mean,
        "target_low": _to_float(consensus_data.get("priceTargetLow")) or (yf_data or {}).get("price_target_low"),
        "target_high": _to_float(consensus_data.get("priceTargetHigh")) or (yf_data or {}).get("price_target_high"),
        "eps": (yf_data or {}).get("eps"),
        "fiscal_period": (yf_data or {}).get("fiscal_period"),
        "recomm_mean": recomm_mean,
        "recomm_source": recomm_source,
        "per": per,
        "pbr": pbr,
        "w52_high": w52_high,
        "w52_low": w52_low,
        "last_close": last_close,
        "researches": researches,
    }


def fetch_overseas_research(ticker: str, exchange: Optional[str] = None) -> List[Dict[str, Any]]:
    """해외 종목 리포트 목록(네이버 모닝스타 리포트 및 yfinance 등급변동 이력)을 수집한다."""
    clean_ticker = ticker.strip().upper()
    if not symbol_mapper.is_overseas_symbol(clean_ticker):
        return []

    # ETF(지수/배당/테마/단일종목) 처리:
    if is_known_etf(clean_ticker):
        # 1. 단일 기초자산 ETF (예: TSLW -> TSLA, NVDY -> NVDA)
        # 기초자산 원본 기업의 리서치를 대신 프록시 조회하여 제공
        try:
            from core.news.etf_mapper import resolve_etf_profile_sync
            profile = resolve_etf_profile_sync(clean_ticker)
            if profile and profile.get("type") == "SINGLE_STOCK" and profile.get("underlying"):
                underlying = profile["underlying"].strip().upper()
                if underlying != clean_ticker:
                    underlying_reports = fetch_overseas_research(underlying, exchange=None)
                    proxied_reports = []
                    for r in underlying_reports:
                        r_copy = dict(r)
                        r_copy["symbol"] = clean_ticker
                        r_copy["title"] = f"[{clean_ticker} 기초자산 {underlying}] {r.get('title', '')}"
                        proxied_reports.append(r_copy)
                    return proxied_reports
        except Exception as e:
            logger.debug(f"ETF 단일종목 프록시 리서치 조회 실패 ({clean_ticker}): {e}")

        # 2. 광범위 지수/배당/테마 ETF (SCHD, VOO, QQQ, GLD, SGOV 등)
        # ETF는 개별 기업 리서치 리포트 및 애널리스트 등급 변동(Upgrades/Downgrades)이 존재하지 않으므로 즉시 빈 목록 반환 (404 방지)
        return []

    reuters_code = symbol_mapper.ticker_to_reuters_code(clean_ticker, exchange)

    reports: List[Dict[str, Any]] = []

    # 1. 네이버 모닝스타 리포트 조회 (최근 365일 이내만 유효 — 2022년 중단 리포트가 yfinance 폴백을 막지 않도록 필터링)
    from datetime import datetime, timedelta
    cutoff_ymd = (datetime.now() - timedelta(days=365)).strftime("%Y%m%d")
    try:
        resp = requests.get(_RESEARCH_API_URL.format(reuters_code=reuters_code), headers=_HEADERS, timeout=_TIMEOUT_SEC)
        if resp.status_code == 200 and resp.text.strip():
            raw_reports = resp.json() or []
            for r in raw_reports:
                if not isinstance(r, dict):
                    continue
                raw_date = (r.get("analystNotePublishDate") or r.get("contentThesisPublishDate") or "").replace(".", "").replace("-", "").strip()
                if not raw_date or len(raw_date) < 8 or raw_date[:8] < cutoff_ymd:
                    continue
                reports.append({
                    "symbol": clean_ticker,
                    "broker": "Morningstar",
                    "title": r.get("title") or "Morningstar Research",
                    "date": raw_date[:8],
                    "fair_value": _to_float(r.get("fairValue")),
                    "rating": r.get("rating"),
                    "economic_moat": (r.get("economicMoatType") or {}).get("name") if isinstance(r.get("economicMoatType"), dict) else None,
                    "attach_url": r.get("originalPDF"),
                    "read_count": 0,
                    "research_id": r.get("researchId"),
                })
    except Exception:
        logger.debug(f"네이버 해외 리서치 조회 실패 ({reuters_code})", exc_info=True)

    # 2. 모닝스타 리포트가 없으면 yfinance upgrades/downgrades 이력으로 보강
    if not reports:
        yf_upgrades = yfinance_client.fetch_upgrades_downgrades(clean_ticker, max_items=5)
        for u in yf_upgrades:
            reports.append({
                "symbol": clean_ticker,
                "broker": u.get("broker", "WallStreet"),
                "title": u.get("title", ""),
                "date": u.get("date", ""),
                "fair_value": None,
                "rating": None,
                "economic_moat": None,
                "attach_url": None,
                "read_count": 0,
                "research_id": None,
            })

    return reports

