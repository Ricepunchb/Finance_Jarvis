# core/war_room/collectors/market_macro.py
"""Tier 0 거시경제 및 시장 스트레스 수집기 (No-Key First: yfinance + FRED 무인증 공개 CSV).

API 키 없이도 미국·글로벌 금리, 신용 스프레드, 환율(원/달러·엔캐리), 원자재,
변동성(VIX/MOVE), 섹터 로테이션, 미국 빅테크 어닝 브레드스, 그리고
FRED 공식 시계열(CPI·Core PCE·고용·실업수당·기준금리·장단기금리차·하이일드 OAS·연준 순유동성)을
모두 수집할 수 있다.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import pandas as pd

from core.war_room.api_keys import resolve_war_room_api_key
from core.war_room.collectors.michigan import collect_michigan_inflation_expectations
from core.war_room.collectors.resilient import (
    FallbackChainResult,
    PermanentAPIError,
    ProviderSpec,
    execute_fallback_chain,
    fetch_with_retry,
)
from core.war_room.models import MacroMetricPoint

logger = logging.getLogger(__name__)

# yfinance 기반 일간 시장 스트레스·선행·내부체력 지표 정의
YFINANCE_MACRO_TICKERS: Dict[str, Dict[str, Any]] = {
    "^TNX": {"series_id": "YF_US10Y", "name": "미국 10년물 국채금리", "region": "US", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "%", "scale": 1.0},
    "^IRX": {"series_id": "YF_US3M", "name": "미국 3개월물 국채금리", "region": "US", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "%", "scale": 1.0},
    "^VIX": {"series_id": "YF_VIX", "name": "VIX 변동성 지수", "region": "US", "category": "CREDIT", "horizon": "COINCIDENT", "unit": "pt", "scale": 1.0},
    "^VIX3M": {"series_id": "YF_VIX3M", "name": "VIX 3개월 변동성 (VIX3M)", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "pt", "scale": 1.0},
    "^VIX9D": {"series_id": "YF_VIX9D", "name": "VIX 9일 초단기 변동성 (VIX9D)", "region": "US", "category": "CREDIT", "horizon": "COINCIDENT", "unit": "pt", "scale": 1.0},
    "^VVIX": {"series_id": "YF_VVIX", "name": "VVIX (변동성의 변동성)", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "pt", "scale": 1.0},
    "^SKEW": {"series_id": "YF_SKEW", "name": "CBOE SKEW 꼬리위험 지수", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "pt", "scale": 1.0},
    "^MOVE": {"series_id": "YF_MOVE", "name": "MOVE 채권 변동성 지수", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "pt", "scale": 1.0},
    "DX-Y.NYB": {"series_id": "YF_DXY", "name": "달러 인덱스 (DXY)", "region": "GLOBAL", "category": "LIQUIDITY", "horizon": "COINCIDENT", "unit": "pt", "scale": 1.0},
    "KRW=X": {"series_id": "YF_USDKRW", "name": "원/달러 환율 (USD/KRW)", "region": "KR", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "원", "scale": 1.0},
    "JPY=X": {"series_id": "YF_USDJPY", "name": "엔/달러 환율 (엔캐리 경보)", "region": "GLOBAL", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "엔", "scale": 1.0},
    "CNY=X": {"series_id": "YF_USDCNY", "name": "위안/달러 환율 (USD/CNY)", "region": "GLOBAL", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "위안", "scale": 1.0},
    "AUDJPY=X": {"series_id": "YF_AUDJPY", "name": "호주달러/엔 (AUD/JPY 캐리)", "region": "GLOBAL", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "엔", "scale": 1.0},
    "CL=F": {"series_id": "YF_WTI", "name": "WTI 국제유가", "region": "GLOBAL", "category": "INFLATION", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "NG=F": {"series_id": "YF_NATGAS", "name": "천연가스 선물", "region": "GLOBAL", "category": "INFLATION", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "GC=F": {"series_id": "YF_GOLD", "name": "국제 금 선물", "region": "GLOBAL", "category": "INFLATION", "horizon": "COINCIDENT", "unit": "$", "scale": 1.0},
    "SI=F": {"series_id": "YF_SILVER", "name": "국제 은 선물", "region": "GLOBAL", "category": "INFLATION", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "HG=F": {"series_id": "YF_COPPER", "name": "구리 선물 (경기 선행 Dr.Copper)", "region": "GLOBAL", "category": "GROWTH", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "DBA": {"series_id": "YF_AGRI", "name": "글로벌 농산물 ETF (DBA)", "region": "GLOBAL", "category": "INFLATION", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "SPY": {"series_id": "YF_SPY", "name": "S&P 500 ETF (SPY)", "region": "US", "category": "MARKET", "horizon": "COINCIDENT", "unit": "$", "scale": 1.0},
    "RSP": {"series_id": "YF_RSP", "name": "S&P 500 동일가중 ETF (RSP)", "region": "US", "category": "INTERNALS", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "QQQ": {"series_id": "YF_QQQ", "name": "나스닥 100 ETF (QQQ)", "region": "US", "category": "MARKET", "horizon": "COINCIDENT", "unit": "$", "scale": 1.0},
    "IWM": {"series_id": "YF_IWM", "name": "러셀 2000 소형주 ETF (IWM)", "region": "US", "category": "INTERNALS", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "IWF": {"series_id": "YF_IWF", "name": "러셀 1000 성장주 ETF (IWF)", "region": "US", "category": "INTERNALS", "horizon": "COINCIDENT", "unit": "$", "scale": 1.0},
    "IWD": {"series_id": "YF_IWD", "name": "러셀 1000 가치주 ETF (IWD)", "region": "US", "category": "INTERNALS", "horizon": "COINCIDENT", "unit": "$", "scale": 1.0},
    "SPHB": {"series_id": "YF_SPHB", "name": "S&P 500 고베타 ETF (SPHB)", "region": "US", "category": "INTERNALS", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "SPLV": {"series_id": "YF_SPLV", "name": "S&P 500 저변동 ETF (SPLV)", "region": "US", "category": "INTERNALS", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "^SOX": {"series_id": "YF_SOX", "name": "필라델피아 반도체 지수", "region": "GLOBAL", "category": "GROWTH", "horizon": "LEADING", "unit": "pt", "scale": 1.0},
    "SMH": {"series_id": "YF_SMH", "name": "반도체 ETF (SMH)", "region": "US", "category": "GROWTH", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "^KS11": {"series_id": "YF_KOSPI", "name": "코스피 지수 (KOSPI)", "region": "KR", "category": "MARKET", "horizon": "COINCIDENT", "unit": "pt", "scale": 1.0},
    "EEM": {"series_id": "YF_EEM", "name": "신흥국 주식 ETF (EEM)", "region": "GLOBAL", "category": "INTERNALS", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "FXI": {"series_id": "YF_CHINA_FXI", "name": "중국 대형주 ETF (FXI)", "region": "GLOBAL", "category": "GROWTH", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "HYG": {"series_id": "YF_HYG", "name": "하이일드 채권 ETF (HYG)", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "LQD": {"series_id": "YF_LQD", "name": "투자등급 회사채 ETF (LQD)", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "IEF": {"series_id": "YF_IEF", "name": "미국 중기국채 ETF (IEF)", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "TLT": {"series_id": "YF_TLT", "name": "미국 장기국채 ETF (TLT)", "region": "US", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "TIP": {"series_id": "YF_TIP", "name": "미국 물가연동채 ETF (TIP)", "region": "US", "category": "INFLATION", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "XLY": {"series_id": "YF_XLY", "name": "미국 경기소비재 ETF (XLY)", "region": "US", "category": "GROWTH", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "XLP": {"series_id": "YF_XLP", "name": "미국 필수소비재 ETF (XLP)", "region": "US", "category": "GROWTH", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "KRE": {"series_id": "YF_KRE", "name": "미국 지역은행 ETF (KRE)", "region": "US", "category": "CREDIT", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "XLF": {"series_id": "YF_XLF", "name": "미국 금융주 ETF (XLF)", "region": "US", "category": "CREDIT", "horizon": "COINCIDENT", "unit": "$", "scale": 1.0},
    "XLU": {"series_id": "YF_XLU", "name": "미국 유틸리티 ETF (XLU)", "region": "US", "category": "INTERNALS", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "BTC-USD": {"series_id": "YF_BTC_USD", "name": "비트코인 (24/7 유동성 프록시)", "region": "GLOBAL", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "$", "scale": 1.0},
    "ZQ=F": {"series_id": "_YF_ZQ", "name": "연방기금금리 선물 (ZQ)", "region": "US", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "pt", "scale": 1.0, "raw_only": True},
}

# 미국 어닝 브레드스 산출용 빅테크·대표주 바스켓 (yfinance 무인증 조회)
EARNINGS_BREADTH_BELLWETHERS: Tuple[str, ...] = (
    "NVDA", "MSFT", "AAPL", "AMZN", "META", "GOOGL", "TSLA",
    "AVGO", "JPM", "WMT", "UNH", "XOM", "CAT", "TSM",
)

# FRED 공식 시계열 명세 (키 없이 fredgraph.csv로 바로 수집, FRED_API_KEY가 있으면 공식 JSON 사용)
FRED_SERIES_SPECS: List[Dict[str, Any]] = [
    # 물가
    {"fred_id": "CPIAUCSL", "series_id": "FRED_US_CPI_YOY", "name": "미국 소비자물가 (CPI YoY)", "category": "INFLATION", "horizon": "LAGGING", "transform": "yoy", "unit": "%"},
    {"fred_id": "CPILFESL", "series_id": "FRED_US_CORE_CPI_YOY", "name": "미국 근원 소비자물가 (Core CPI YoY)", "category": "INFLATION", "horizon": "LAGGING", "transform": "yoy", "unit": "%"},
    {"fred_id": "PCEPILFE", "series_id": "FRED_US_CORE_PCE_YOY", "name": "미국 근원 PCE 물가 (YoY)", "category": "INFLATION", "horizon": "LAGGING", "transform": "yoy", "unit": "%"},
    {"fred_id": "CORESTICKM159SFRBATL", "series_id": "FRED_US_STICKY_CPI", "name": "애틀랜타 연은 Sticky Core CPI", "category": "INFLATION", "horizon": "LAGGING", "transform": "level", "unit": "%"},
    {"fred_id": "PCETRIM12M159SFRBDAL", "series_id": "FRED_US_TRIMMED_PCE", "name": "댈러스 연은 Trimmed Mean PCE", "category": "INFLATION", "horizon": "LAGGING", "transform": "level", "unit": "%"},
    {"fred_id": "PPIFIS", "series_id": "FRED_US_PPI_MOM", "name": "미국 생산자물가 (PPI MoM)", "category": "INFLATION", "horizon": "LAGGING", "transform": "mom", "unit": "%"},
    {"fred_id": "PPIFES", "series_id": "FRED_US_CORE_PPI_MOM", "name": "미국 근원 생산자물가 (식품·에너지 제외, MoM)", "category": "INFLATION", "horizon": "LAGGING", "transform": "mom", "unit": "%"},
    {"fred_id": "CES0500000003", "series_id": "FRED_US_AHE_YOY", "name": "미국 민간 시간당 평균임금 (YoY)", "category": "INFLATION", "horizon": "COINCIDENT", "transform": "yoy", "unit": "%"},
    # 기대인플레 & 실질금리 & 텀프리미엄
    {"fred_id": "DFII10", "series_id": "FRED_DFII10", "name": "미국 10년 TIPS 실질금리", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level", "unit": "%"},
    {"fred_id": "DFII5", "series_id": "FRED_DFII5", "name": "미국 5년 TIPS 실질금리", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level", "unit": "%"},
    {"fred_id": "T10YIE", "series_id": "FRED_T10YIE", "name": "미국 10년 BEI 기대인플레이션", "category": "INFLATION", "horizon": "LEADING", "transform": "level", "unit": "%"},
    {"fred_id": "T5YIFR", "series_id": "FRED_T5YIFR", "name": "미국 5Y5Y 선도 기대인플레이션", "category": "INFLATION", "horizon": "LEADING", "transform": "level", "unit": "%"},
    {"fred_id": "DGS2", "series_id": "FRED_DGS2", "name": "미국 국채 2년물 금리", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level", "unit": "%"},
    {"fred_id": "DGS10", "series_id": "_FRED_DGS10", "name": "미국 국채 10년물 금리 (원시)", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "raw", "unit": "%"},
    {"fred_id": "DGS30", "series_id": "FRED_DGS30", "name": "미국 국채 30년물 금리", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level", "unit": "%"},
    {"fred_id": "THREEFYTP10", "series_id": "FRED_ACM_TP10", "name": "NY Fed ACM 10년 기간프리미엄", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level", "unit": "%p"},
    {"fred_id": "MORTGAGE30US", "series_id": "FRED_MORTGAGE30US", "name": "미국 30년 모기지 금리", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level", "unit": "%"},
    # 고용
    {"fred_id": "UNRATE", "series_id": "FRED_US_UNRATE", "name": "미국 실업률", "category": "LABOR", "horizon": "LAGGING", "transform": "level", "unit": "%"},
    {"fred_id": "SAHMREALTIME", "series_id": "FRED_US_SAHM", "name": "공식 샴의 법칙 경기침체 지수", "category": "LABOR", "horizon": "COINCIDENT", "transform": "level", "unit": "%p"},
    {"fred_id": "ICSA", "series_id": "FRED_US_ICSA", "name": "미국 신규 실업수당 청구건수", "category": "LABOR", "horizon": "LEADING", "transform": "level_k", "unit": "천건"},
    {"fred_id": "CCSA", "series_id": "FRED_US_CCSA", "name": "미국 계속 실업수당 청구건수", "category": "LABOR", "horizon": "LEADING", "transform": "level_k", "unit": "천건"},
    {"fred_id": "PAYEMS", "series_id": "FRED_US_NFP_MOM", "name": "미국 비농업고용 월간 증감 (NFP)", "category": "LABOR", "horizon": "COINCIDENT", "transform": "diff", "unit": "천명"},
    {"fred_id": "JTSJOL", "series_id": "FRED_US_JOLTS_OPENINGS", "name": "미국 JOLTS 구인건수", "category": "LABOR", "horizon": "LEADING", "transform": "level", "unit": "천건"},
    {"fred_id": "JTSQUR", "series_id": "FRED_US_JOLTS_QUITS", "name": "미국 JOLTS 자발적 이직률 (Quits)", "category": "LABOR", "horizon": "LEADING", "transform": "level", "unit": "%"},
    # 기준금리·신용·자금시장(Plumbing)
    {"fred_id": "FEDFUNDS", "series_id": "FRED_FEDFUNDS", "name": "미국 연준 기준금리 (EFFR)", "category": "LIQUIDITY", "horizon": "COINCIDENT", "transform": "level", "unit": "%"},
    {"fred_id": "T10Y2Y", "series_id": "FRED_T10Y2Y", "name": "미국 장단기 금리차 (10Y-2Y)", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "%p"},
    {"fred_id": "T10Y3M", "series_id": "FRED_T10Y3M", "name": "미국 장단기 금리차 (10Y-3M 공식)", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "%p"},
    {"fred_id": "BAMLH0A0HYM2", "series_id": "FRED_HY_OAS", "name": "미국 하이일드 신용 스프레드 (HY OAS)", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "%p"},
    {"fred_id": "BAMLC0A0CM", "series_id": "FRED_IG_OAS", "name": "미국 투자등급 회사채 스프레드 (IG OAS)", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "%p"},
    {"fred_id": "BAMLH0A1HYBB", "series_id": "_FRED_BB_OAS", "name": "미국 BB 등급 채권 OAS (원시)", "category": "CREDIT", "horizon": "LEADING", "transform": "raw", "unit": "%p"},
    {"fred_id": "BAMLH0A3HYC", "series_id": "FRED_CCC_OAS", "name": "미국 CCC 이하 부실채권 스프레드 (CCC OAS)", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "%p"},
    {"fred_id": "SOFR", "series_id": "_FRED_SOFR", "name": "담보부 익일물 금리 SOFR (원시)", "category": "PLUMBING", "horizon": "LEADING", "transform": "raw", "unit": "%"},
    {"fred_id": "IORB", "series_id": "_FRED_IORB", "name": "연준 지급준비금 금리 IORB (원시)", "category": "PLUMBING", "horizon": "LEADING", "transform": "raw", "unit": "%"},
    {"fred_id": "NFCI", "series_id": "FRED_NFCI", "name": "시카고 연은 금융여건지수 (NFCI)", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "pt"},
    {"fred_id": "STLFSI4", "series_id": "FRED_STLFSI4", "name": "세인트루이스 연은 금융스트레스지수", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "pt"},
    {"fred_id": "DRTSCILM", "series_id": "FRED_SLOOS", "name": "연준 은행 대출태도 강화비율 (SLOOS)", "category": "CREDIT", "horizon": "LEADING", "transform": "level", "unit": "%p"},
    {"fred_id": "DRCCLACBS", "series_id": "FRED_US_CC_DELINQ", "name": "미국 상업은행 신용카드 연체율", "category": "CREDIT", "horizon": "COINCIDENT", "transform": "level", "unit": "%"},
    {"fred_id": "BUSLOANS", "series_id": "FRED_US_BUSLOANS_YOY", "name": "미국 상업은행 기업대출 (YoY)", "category": "CREDIT", "horizon": "LEADING", "transform": "yoy", "unit": "%"},
    # 성장·나우캐스트·주택·심리
    {"fred_id": "GDPC1", "series_id": "FRED_US_GDP_YOY", "name": "미국 실질 GDP 성장률 (YoY)", "category": "GROWTH", "horizon": "LAGGING", "transform": "yoy_q", "unit": "%"},
    {"fred_id": "GDPNOW", "series_id": "FRED_US_GDPNOW", "name": "애틀랜타 연은 GDPNow 실시간 성장률", "category": "GROWTH", "horizon": "COINCIDENT", "transform": "level", "unit": "%"},
    {"fred_id": "WEI", "series_id": "FRED_US_WEI", "name": "뉴욕 연은 주간경제지수 (WEI)", "category": "GROWTH", "horizon": "COINCIDENT", "transform": "level", "unit": "%"},
    {"fred_id": "RSXFS", "series_id": "FRED_US_RETAIL_YOY", "name": "미국 소매판매 증감률 (YoY)", "category": "GROWTH", "horizon": "COINCIDENT", "transform": "yoy", "unit": "%"},
    {"fred_id": "RSFSXMV", "series_id": "FRED_US_CORE_RETAIL_MOM", "name": "미국 근원 소매판매 (자동차 제외, MoM)", "category": "GROWTH", "horizon": "COINCIDENT", "transform": "mom", "unit": "%"},
    {"fred_id": "INDPRO", "series_id": "FRED_US_INDPRO_YOY", "name": "미국 산업생산 (YoY)", "category": "GROWTH", "horizon": "COINCIDENT", "transform": "yoy", "unit": "%"},
    {"fred_id": "NEWORDER", "series_id": "FRED_US_NEWORDER_YOY", "name": "미국 핵심 자본재 수주 (CapEx YoY)", "category": "GROWTH", "horizon": "LEADING", "transform": "yoy", "unit": "%"},
    {"fred_id": "PERMIT", "series_id": "FRED_US_PERMIT", "name": "미국 신규 주택 건축허가", "category": "GROWTH", "horizon": "LEADING", "transform": "level", "unit": "천건"},
    {"fred_id": "HOUST", "series_id": "FRED_US_HOUST", "name": "미국 신규 주택착공", "category": "GROWTH", "horizon": "LEADING", "transform": "level", "unit": "천건"},
    {"fred_id": "GACDFSA066MSFRBPHI", "series_id": "FRED_US_PHILLY_FED", "name": "필라델피아 연은 제조업 활동지수", "category": "GROWTH", "horizon": "LEADING", "transform": "level", "unit": "pt"},
    {"fred_id": "GACDISA066MSFRBNY", "series_id": "FRED_US_EMPIRE_MFG", "name": "뉴욕 연은 엠파이어 제조업 지수", "category": "GROWTH", "horizon": "LEADING", "transform": "level", "unit": "pt"},
    {"fred_id": "UMCSENT", "series_id": "FRED_US_UMCSENT", "name": "미시간대 소비자심리지수", "category": "SENTIMENT", "horizon": "LEADING", "transform": "level", "unit": "pt"},
    {"fred_id": "USEPUINDXD", "series_id": "FRED_USEPUINDXD", "name": "미국 일간 경제정책 불확실성 (EPU)", "category": "SENTIMENT", "horizon": "LEADING", "transform": "level", "unit": "pt"},
    {"fred_id": "GEPUCURRENT", "series_id": "FRED_GEPU", "name": "글로벌 경제정책 불확실성 (GEPU)", "category": "SENTIMENT", "horizon": "LEADING", "transform": "level", "unit": "pt"},
    # 글로벌 유동성 & 일본 금리
    {"fred_id": "M2SL", "series_id": "FRED_US_M2_YOY", "name": "미국 M2 통화량 (YoY)", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "yoy", "unit": "%"},
    {"fred_id": "WRMFNS", "series_id": "FRED_US_MMF", "name": "미국 MMF 총잔고 (대기자금)", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level_t_from_b", "unit": "조$"},
    {"fred_id": "IRLTLT01JPM156N", "series_id": "FRED_JP10Y", "name": "일본 국채 10년물 금리", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "level", "unit": "%"},
    {"fred_id": "ECBASSETSW", "series_id": "_FRED_ECB_ASSETS", "name": "유럽중앙은행(ECB) 총자산", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "raw", "unit": "M€"},
    {"fred_id": "JPNASSETS", "series_id": "_FRED_BOJ_ASSETS", "name": "일본은행(BOJ) 총자산", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "raw", "unit": "억¥"},
    # 순유동성 계산용 구성요소 (WALCL - RRP - TGA)
    {"fred_id": "WALCL", "series_id": "_FRED_WALCL", "name": "연준 총자산", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "raw", "unit": "M$"},
    {"fred_id": "RRPONTSYD", "series_id": "_FRED_RRP", "name": "연준 역레포 잔고", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "raw", "unit": "B$"},
    {"fred_id": "WTREGEN", "series_id": "_FRED_TGA", "name": "미 재무부 일반계정 (TGA)", "category": "LIQUIDITY", "horizon": "LEADING", "transform": "raw", "unit": "M$"},
]


def _compute_zscore(series: pd.Series, window: int = 60) -> Optional[float]:
    clean = series.dropna().astype(float)
    if len(clean) < 10:
        return None
    tail = clean.iloc[-window:] if len(clean) >= window else clean
    mean = float(tail.mean())
    std = float(tail.std(ddof=0))
    if std <= 1e-12 or math.isnan(std):
        return 0.0
    return round((float(clean.iloc[-1]) - mean) / std, 2)


def _compute_return_zscore(series: pd.Series, lookback_days: int = 5, window: int = 60) -> Optional[float]:
    clean = series.dropna().astype(float)
    if len(clean) < lookback_days + 10:
        return None
    rets = clean.pct_change(lookback_days).dropna()
    if len(rets) < 10:
        return None
    return _compute_zscore(rets, window=window)


def _classify_market_signal(series_id: str, value: float, z_score: Optional[float], change_pct: Optional[float]) -> str:
    z = z_score or 0.0
    if series_id == "YF_VIX":
        if value >= 30:
            return "DANGER"
        if value >= 22:
            return "WARNING"
        return "POSITIVE" if value <= 16 else "NEUTRAL"
    if series_id == "YF_VIX_TERM_RATIO":
        if value >= 1.0:
            return "DANGER"
        if value >= 0.92:
            return "WARNING"
        return "POSITIVE" if value <= 0.85 else "NEUTRAL"
    if series_id == "YF_SKEW":
        if value >= 150:
            return "DANGER"
        if value >= 140:
            return "WARNING"
        return "POSITIVE" if value <= 125 else "NEUTRAL"
    if series_id == "YF_VVIX":
        if value >= 115:
            return "DANGER"
        if value >= 100:
            return "WARNING"
        return "POSITIVE" if value <= 85 else "NEUTRAL"
    if series_id == "YF_MOVE":
        if value >= 130:
            return "DANGER"
        if value >= 110:
            return "WARNING"
        return "POSITIVE" if value <= 95 else "NEUTRAL"
    if series_id == "YF_USDKRW":
        if value >= 1450 or z >= 2.0:
            return "DANGER"
        if value >= 1380 or z >= 1.2:
            return "WARNING"
        return "POSITIVE" if value <= 1320 else "NEUTRAL"
    if series_id in ("YF_USDJPY", "YF_AUDJPY"):
        # 급격한 엔화 강세(USD/JPY, AUD/JPY 급락) = 엔캐리 청산 경보
        if (change_pct is not None and change_pct <= -3.0) or z <= -2.0:
            return "DANGER"
        if (change_pct is not None and change_pct <= -1.5) or z <= -1.2:
            return "WARNING"
        return "POSITIVE" if (series_id == "YF_AUDJPY" and z >= 0.6) else "NEUTRAL"
    if series_id == "YF_XLU_SPY_RATIO":
        # 유틸리티/S&P500 급등 = 경기 방어 쏠림 경보
        if z >= 1.8:
            return "DANGER"
        if z >= 0.9:
            return "WARNING"
        return "POSITIVE" if z <= -0.5 else "NEUTRAL"
    if series_id in (
        "YF_HYG_IEF_RATIO",
        "YF_XLY_XLP_RATIO",
        "YF_COPPER",
        "YF_SOX",
        "YF_RSP_SPY_RATIO",
        "YF_IWM_SPY_RATIO",
        "YF_SPHB_SPLV_RATIO",
        "YF_COPPER_GOLD_RATIO",
        "YF_KRE_XLF_RATIO",
        "YF_EEM_SPY_RATIO",
        "YF_SMH_SPY_RATIO",
        "YF_BTC_USD",
    ):
        if z <= -1.8:
            return "DANGER"
        if z <= -0.8:
            return "WARNING"
        return "POSITIVE" if z >= 0.5 else "NEUTRAL"
    if series_id == "YF_SPREAD_10Y3M":
        if value < -0.5:
            return "WARNING"
        return "POSITIVE" if value > 0.2 else "NEUTRAL"
    if series_id in ("YF_WTI", "YF_AGRI"):
        if (series_id == "YF_WTI" and value >= 95) or z >= 2.0:
            return "DANGER"
        if (series_id == "YF_WTI" and value >= 82) or z >= 1.2:
            return "WARNING"
        return "NEUTRAL"
    return "NEUTRAL"


def _download_yfinance_macro_sync(period: str = "1y") -> List[MacroMetricPoint]:
    """yfinance 일괄 배치 다운로드로 시장 거시·스트레스·변동성 구조·브레드스·파생 비율 지표를 산출한다."""
    import yfinance as yf

    tickers = list(YFINANCE_MACRO_TICKERS.keys())
    try:
        raw = yf.download(
            tickers,
            period=period,
            interval="1d",
            group_by="ticker",
            auto_adjust=True,
            progress=False,
            threads=True,
        )
    except Exception as e:
        logger.warning(f"[war_room] yfinance 배치 다운로드 실패: {e}")
        return []

    if raw is None or raw.empty:
        return []

    closes_map: Dict[str, pd.Series] = {}
    for sym in tickers:
        try:
            if isinstance(raw.columns, pd.MultiIndex):
                if sym in raw.columns.get_level_values(0):
                    s = raw[sym]["Close"].dropna()
                else:
                    continue
            else:
                s = raw["Close"].dropna()
            if len(s) >= 2:
                closes_map[sym] = s.astype(float)
        except Exception:
            continue

    points: List[MacroMetricPoint] = []
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # 1. 개별 시장 지표
    for sym, spec in YFINANCE_MACRO_TICKERS.items():
        if spec.get("raw_only"):
            continue
        s = closes_map.get(sym)
        if s is None or len(s) < 2:
            continue
        cur_val = float(s.iloc[-1]) * spec["scale"]
        prev_idx = -6 if len(s) >= 6 else -2
        prev_val = float(s.iloc[prev_idx]) * spec["scale"]
        chg_pct = ((cur_val / prev_val) - 1.0) * 100.0 if prev_val > 0 else 0.0
        z_level = _compute_zscore(s, window=60)
        z_ret = _compute_return_zscore(s, lookback_days=5, window=60)
        as_of = str(s.index[-1].date()) if hasattr(s.index[-1], "date") else today_str

        # 변동성/환율/유가/크립토 급변 판단용으로 수준 Z와 수익률 Z 중 적합한 반응 기록
        eff_z = (
            z_ret
            if (sym in ("JPY=X", "AUDJPY=X", "CL=F", "GC=F", "^KS11", "SPY", "BTC-USD") and z_ret is not None)
            else z_level
        )
        sig = _classify_market_signal(spec["series_id"], cur_val, eff_z, chg_pct)

        points.append(
            MacroMetricPoint(
                series_id=spec["series_id"],
                name=spec["name"],
                region=spec["region"],
                category=spec["category"],
                horizon=spec["horizon"],
                source="yfinance",
                source_tier=0,
                value=round(cur_val, 3),
                prev_value=round(prev_val, 3),
                change_pct=round(chg_pct, 2),
                z_score=eff_z,
                unit=spec["unit"],
                as_of_date=as_of,
                signal=sig,
                note=f"5거래일 변화 {chg_pct:+.2f}%",
                extra={"ticker": sym, "z_level": z_level, "z_ret_5d": z_ret},
            )
        )

    # 2. 파생 복합 프록시 (변동성 기간구조, 브레드스, 팩터, 크로스에셋, 은행 스트레스, 장단기 금리차, 연준선물 내재금리)
    def _add_ratio(
        num_sym: str,
        den_sym: str,
        series_id: str,
        name: str,
        category: str,
        horizon: str,
        note_prefix: str,
        region: str = "US",
    ) -> None:
        if num_sym not in closes_map or den_sym not in closes_map:
            return
        df_pair = pd.concat([closes_map[num_sym].rename("a"), closes_map[den_sym].rename("b")], axis=1).dropna()
        if len(df_pair) < 10:
            return
        ratio = df_pair["a"] / df_pair["b"]
        cur = float(ratio.iloc[-1])
        prev = float(ratio.iloc[-6] if len(ratio) >= 6 else ratio.iloc[-2])
        chg = ((cur / prev) - 1.0) * 100.0 if prev > 0 else 0.0
        z = _compute_zscore(ratio, window=60)
        as_of = str(ratio.index[-1].date()) if hasattr(ratio.index[-1], "date") else today_str
        points.append(
            MacroMetricPoint(
                series_id=series_id,
                name=name,
                region=region,
                category=category,
                horizon=horizon,
                source="yfinance",
                source_tier=0,
                value=round(cur, 4),
                prev_value=round(prev, 4),
                change_pct=round(chg, 2),
                z_score=z,
                unit="ratio",
                as_of_date=as_of,
                signal=_classify_market_signal(series_id, cur, z, chg),
                note=f"{note_prefix} (5일 {chg:+.2f}%)",
            )
        )

    _add_ratio("HYG", "IEF", "YF_HYG_IEF_RATIO", "신용 건전성 프록시 (HYG/IEF)", "CREDIT", "LEADING", "하락 시 신용 경색·위험회피")
    _add_ratio("TIP", "IEF", "YF_TIP_IEF_RATIO", "시장 기대인플레 프록시 (TIP/IEF)", "INFLATION", "LEADING", "상승 시 시장 인플레 우려 확대")
    _add_ratio("XLY", "XLP", "YF_XLY_XLP_RATIO", "경기민감/방어 로테이션 (XLY/XLP)", "GROWTH", "LEADING", "상승 시 위험선호·경기 확장 기대")
    _add_ratio("^VIX", "^VIX3M", "YF_VIX_TERM_RATIO", "VIX 기간구조 (VIX/VIX3M)", "CREDIT", "LEADING", "1.0 이상 백워데이션 시 단기 패닉 경보")
    _add_ratio("RSP", "SPY", "YF_RSP_SPY_RATIO", "시장 브레드스 (동일가중 RSP/SPY)", "INTERNALS", "LEADING", "하락 시 빅테크 쏠림·내부 체력 약화")
    _add_ratio("IWM", "SPY", "YF_IWM_SPY_RATIO", "중소형주 체력 (IWM/SPY)", "INTERNALS", "LEADING", "상승 시 경기 확산·리스크온")
    _add_ratio("IWF", "IWD", "YF_IWF_IWD_RATIO", "성장/가치 스타일 로테이션 (IWF/IWD)", "INTERNALS", "COINCIDENT", "금리 민감 성장 vs 가치 상대강도")
    _add_ratio("SPHB", "SPLV", "YF_SPHB_SPLV_RATIO", "고베타/저변동 리스크선호 (SPHB/SPLV)", "INTERNALS", "LEADING", "하락 시 기관 위험회피 전환")
    _add_ratio("HG=F", "GC=F", "YF_COPPER_GOLD_RATIO", "구리/금 비율 (글로벌 경기/금리 선행)", "GROWTH", "LEADING", "상승 시 글로벌 실물경기 확장", region="GLOBAL")
    _add_ratio("SI=F", "GC=F", "YF_SILVER_GOLD_RATIO", "은/금 비율 (산업·인플레 민감도)", "INFLATION", "LEADING", "상승 시 리플레이션 압력", region="GLOBAL")
    _add_ratio("KRE", "XLF", "YF_KRE_XLF_RATIO", "지역은행 스트레스 (KRE/XLF)", "CREDIT", "LEADING", "급락 시 중소은행·CRE 신용경색 경보")
    _add_ratio("XLU", "SPY", "YF_XLU_SPY_RATIO", "방어주 쏠림 비율 (XLU/SPY)", "INTERNALS", "LEADING", "급등 시 방어적 대피 진행")
    _add_ratio("EEM", "SPY", "YF_EEM_SPY_RATIO", "신흥국 상대강도 (EEM/SPY)", "INTERNALS", "LEADING", "상승 시 글로벌 달러유동성 완화", region="GLOBAL")
    _add_ratio("SMH", "SPY", "YF_SMH_SPY_RATIO", "반도체 상대강도 (SMH/SPY)", "GROWTH", "LEADING", "AI·글로벌 설비투자 사이클 선행")

    if "ZQ=F" in closes_map and len(closes_map["ZQ=F"]) >= 2:
        zq = closes_map["ZQ=F"]
        implied = 100.0 - zq
        cur = float(implied.iloc[-1])
        prev = float(implied.iloc[-6] if len(implied) >= 6 else implied.iloc[-2])
        chg = round(cur - prev, 3)
        z = _compute_zscore(implied, window=60)
        as_of = str(implied.index[-1].date()) if hasattr(implied.index[-1], "date") else today_str
        points.append(
            MacroMetricPoint(
                series_id="YF_IMPLIED_FED_RATE",
                name="연방기금금리 선물 내재금리 (ZQ=F)",
                region="US",
                category="LIQUIDITY",
                horizon="LEADING",
                source="yfinance",
                source_tier=0,
                value=round(cur, 3),
                prev_value=round(prev, 3),
                change_pct=chg,
                z_score=z,
                unit="%",
                as_of_date=as_of,
                signal="POSITIVE" if chg <= -0.10 else "WARNING" if chg >= 0.15 else "NEUTRAL",
                note=f"선물 내재 정책금리 기대 (5일 변화 {chg:+.3f}%p)",
            )
        )

    if "^TNX" in closes_map and "^IRX" in closes_map:
        df_yc = pd.concat([closes_map["^TNX"].rename("y10"), closes_map["^IRX"].rename("y3m")], axis=1).dropna()
        if len(df_yc) >= 5:
            spread = df_yc["y10"] - df_yc["y3m"]
            cur = float(spread.iloc[-1])
            prev = float(spread.iloc[-6] if len(spread) >= 6 else spread.iloc[-2])
            z = _compute_zscore(spread, window=60)
            as_of = str(spread.index[-1].date()) if hasattr(spread.index[-1], "date") else today_str
            points.append(
                MacroMetricPoint(
                    series_id="YF_SPREAD_10Y3M",
                    name="미국 장단기 금리차 (10Y-3M)",
                    region="US",
                    category="CREDIT",
                    horizon="LEADING",
                    source="yfinance",
                    source_tier=0,
                    value=round(cur, 3),
                    prev_value=round(prev, 3),
                    change_pct=round(cur - prev, 3),
                    z_score=z,
                    unit="%p",
                    as_of_date=as_of,
                    signal=_classify_market_signal("YF_SPREAD_10Y3M", cur, z, None),
                    note="장기 역전 후 급격한 정상화(Bear/Bull Steepening) 구간 주시",
                )
            )

    return points


def _collect_us_earnings_breadth_sync() -> Optional[MacroMetricPoint]:
    """미국 빅테크·산업 대표주 바스켓의 최근 분기 EPS 서프라이즈 Beat 비율을 yfinance로 산출한다."""
    import yfinance as yf

    beats = 0
    misses = 0
    surprises: List[float] = []
    details: List[Dict[str, Any]] = []

    for sym in EARNINGS_BREADTH_BELLWETHERS:
        try:
            t = yf.Ticker(sym)
            eh = getattr(t, "earnings_history", None)
            if eh is not None and not eh.empty:
                row = eh.iloc[-1]
                sp = row.get("surprisePercent")
                if sp is not None and not pd.isna(sp):
                    # yfinance surprisePercent는 항상 소수 비율(예: 0.0827 = +8.27%)
                    sp_pct = float(sp) * 100.0
                    surprises.append(sp_pct)
                    if sp_pct >= 0:
                        beats += 1
                    else:
                        misses += 1
                    details.append({"symbol": sym, "surprise_pct": round(sp_pct, 2)})
        except Exception:
            continue

    total = beats + misses
    if total < 3:
        return None

    beat_rate = (beats / total) * 100.0
    sorted_sp = sorted(surprises)
    mid = len(sorted_sp) // 2
    median_surprise = (
        sorted_sp[mid] if len(sorted_sp) % 2 == 1 else (sorted_sp[mid - 1] + sorted_sp[mid]) / 2.0
    )
    sig = "POSITIVE" if beat_rate >= 70.0 else "WARNING" if beat_rate < 55.0 else "NEUTRAL"
    return MacroMetricPoint(
        series_id="YF_US_EARNINGS_BREADTH",
        name="미국 대표주 어닝 서프라이즈 Beat 비율",
        region="US",
        category="EARNINGS",
        horizon="COINCIDENT",
        source="yfinance",
        source_tier=0,
        value=round(beat_rate, 1),
        prev_value=None,
        change_pct=round(median_surprise, 2),
        z_score=None,
        unit="%",
        as_of_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        signal=sig,
        note=f"표본 {total}종목 중 {beats}개 Beat (중앙값 서프라이즈 {median_surprise:+.1f}%)",
        extra={"beats": beats, "total": total, "median_surprise_pct": round(median_surprise, 2), "samples": details[:10]},
    )


async def _fetch_fred_series_official_json(session: aiohttp.ClientSession, fred_id: str, api_key: str) -> List[Tuple[str, float]]:
    """FRED 공식 JSON API를 3회 지수 백오프 재시도로 조회한다."""
    url = (
        f"https://api.stlouisfed.org/fred/series/observations"
        f"?series_id={fred_id}&api_key={api_key}&file_type=json&sort_order=desc&limit=60"
    )
    data = await fetch_with_retry(
        session,
        url,
        timeout_sec=12.0,
        max_attempts=3,
        expect_json=True,
        label=f"fred_api:{fred_id}",
    )
    rows: List[Tuple[str, float]] = []
    for obs in reversed(data.get("observations") or []):
        val_str = obs.get("value", ".")
        if val_str in (".", "", None):
            continue
        try:
            rows.append((obs["date"], float(val_str)))
        except ValueError:
            continue
    return rows


async def _fetch_fred_series_public_csv(session: aiohttp.ClientSession, fred_id: str) -> List[Tuple[str, float]]:
    """FRED 무인증 공개 CSV 백업 엔드포인트(빠른 타임아웃, 최대 2회 시도)."""
    csv_url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={fred_id}"
    text = await fetch_with_retry(
        session,
        csv_url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; FinanceJarvis-WarRoom/1.0)"},
        timeout_sec=6.0,
        max_attempts=2,
        expect_json=False,
        label=f"fred_csv:{fred_id}",
    )
    rows: List[Tuple[str, float]] = []
    reader = csv.reader(io.StringIO(text))
    next(reader, None)
    for row in reader:
        if len(row) < 2 or row[1] in (".", "", None):
            continue
        try:
            rows.append((row[0].strip(), float(row[1])))
        except ValueError:
            continue
    return rows[-120:]


async def _fetch_fred_series_csv(session: aiohttp.ClientSession, fred_id: str) -> List[Tuple[str, float]]:
    """하위 호환 래퍼: FRED 공식 API 우선(재시도) -> 실패 시 무인증 CSV 폴백."""
    api_key = resolve_war_room_api_key("FRED_API_KEY")
    if api_key:
        try:
            rows = await _fetch_fred_series_official_json(session, fred_id, api_key)
            if rows:
                return rows
        except PermanentAPIError:
            logger.warning(f"[war_room] FRED_API_KEY 인증/요청 오류 — 공개 CSV 폴백 시도 ({fred_id})")
        except Exception as e:
            logger.debug(f"[war_room] FRED API '{fred_id}' 재시도 후 실패, 공개 CSV 폴백: {e}")

    try:
        return await _fetch_fred_series_public_csv(session, fred_id)
    except Exception as e:
        logger.debug(f"[war_room] FRED CSV '{fred_id}' 조회 오류: {e}")
        return []


def _signal_for_fred(series_id: str, val: float, prev: Optional[float]) -> str:
    if series_id in ("FRED_US_CPI_YOY", "FRED_US_CORE_PCE_YOY", "FRED_US_CORE_CPI_YOY", "FRED_US_STICKY_CPI", "FRED_US_TRIMMED_PCE"):
        if val >= 3.5:
            return "DANGER"
        if val >= 2.8:
            return "WARNING"
        return "POSITIVE" if val <= 2.3 else "NEUTRAL"
    if series_id in ("FRED_T10YIE", "FRED_T5YIFR"):
        if val >= 2.8:
            return "DANGER"
        if val >= 2.45:
            return "WARNING"
        return "POSITIVE" if 1.9 <= val <= 2.3 else "NEUTRAL"
    if series_id == "FRED_US_AHE_YOY":
        if val >= 4.5:
            return "DANGER"
        if val >= 3.8:
            return "WARNING"
        return "POSITIVE" if val <= 3.3 else "NEUTRAL"
    if series_id == "FRED_DFII10":
        if val >= 2.6:
            return "DANGER"
        if val >= 2.1:
            return "WARNING"
        return "POSITIVE" if val <= 1.5 else "NEUTRAL"
    if series_id == "FRED_ACM_TP10":
        if val >= 1.2:
            return "DANGER"
        if val >= 0.7:
            return "WARNING"
        return "POSITIVE" if val <= 0.3 else "NEUTRAL"
    if series_id == "FRED_HY_OAS":
        if val >= 5.0:
            return "DANGER"
        if val >= 4.0:
            return "WARNING"
        return "POSITIVE" if val <= 3.3 else "NEUTRAL"
    if series_id == "FRED_CCC_OAS":
        if val >= 12.0:
            return "DANGER"
        if val >= 9.5:
            return "WARNING"
        return "POSITIVE" if val <= 7.5 else "NEUTRAL"
    if series_id == "FRED_CCC_BB_SPREAD":
        if val >= 8.5:
            return "DANGER"
        if val >= 6.5:
            return "WARNING"
        return "POSITIVE" if val <= 4.5 else "NEUTRAL"
    if series_id == "FRED_HY_IG_SPREAD":
        if val >= 3.8:
            return "DANGER"
        if val >= 3.0:
            return "WARNING"
        return "POSITIVE" if val <= 2.2 else "NEUTRAL"
    if series_id == "FRED_IG_OAS":
        if val >= 1.7:
            return "DANGER"
        if val >= 1.3:
            return "WARNING"
        return "POSITIVE" if val <= 1.0 else "NEUTRAL"
    if series_id == "FRED_SOFR_IORB_SPREAD":
        if val >= 15.0:
            return "DANGER"
        if val >= 5.0:
            return "WARNING"
        return "POSITIVE" if val <= 0.0 else "NEUTRAL"
    if series_id == "FRED_NFCI":
        if val >= 0.5:
            return "DANGER"
        if val >= 0.0:
            return "WARNING"
        return "POSITIVE" if val <= -0.3 else "NEUTRAL"
    if series_id == "FRED_STLFSI4":
        if val >= 1.0:
            return "DANGER"
        if val >= 0.2:
            return "WARNING"
        return "POSITIVE" if val <= -0.2 else "NEUTRAL"
    if series_id == "FRED_SLOOS":
        if val >= 30.0:
            return "DANGER"
        if val >= 10.0:
            return "WARNING"
        return "POSITIVE" if val <= -5.0 else "NEUTRAL"
    if series_id == "FRED_US_CC_DELINQ":
        if val >= 3.5:
            return "DANGER"
        if val >= 2.8:
            return "WARNING"
        return "POSITIVE" if val <= 2.2 else "NEUTRAL"
    if series_id in ("FRED_T10Y2Y", "FRED_T10Y3M"):
        if val < -0.3:
            return "WARNING"
        return "POSITIVE" if val >= 0.1 else "NEUTRAL"
    if series_id == "FRED_US_ICSA":
        # 천 건 단위
        if val >= 280:
            return "DANGER"
        if val >= 245:
            return "WARNING"
        return "POSITIVE" if val <= 220 else "NEUTRAL"
    if series_id == "FRED_US_CCSA":
        if val >= 2000:
            return "DANGER"
        if val >= 1850:
            return "WARNING"
        return "POSITIVE" if val <= 1700 else "NEUTRAL"
    if series_id == "FRED_US_SAHM":
        if val >= 0.50:
            return "DANGER"
        if val >= 0.30:
            return "WARNING"
        return "POSITIVE" if val <= 0.15 else "NEUTRAL"
    if series_id == "FRED_US_UNRATE":
        if val >= 4.8:
            return "DANGER"
        if val >= 4.3:
            return "WARNING"
        return "POSITIVE" if val <= 4.0 else "NEUTRAL"
    if series_id == "FRED_US_NFP_MOM":
        if val < 50:
            return "DANGER"
        if val < 110:
            return "WARNING"
        return "POSITIVE" if val >= 150 else "NEUTRAL"
    if series_id in ("FRED_US_GDP_YOY", "FRED_US_GDPNOW", "FRED_US_WEI"):
        if val < 0.5:
            return "DANGER"
        if val < 1.5:
            return "WARNING"
        return "POSITIVE" if val >= 2.2 else "NEUTRAL"
    if series_id in ("FRED_US_EMPIRE_MFG", "FRED_US_PHILLY_FED"):
        if val <= -15.0:
            return "DANGER"
        if val < 0.0:
            return "WARNING"
        return "POSITIVE" if val >= 8.0 else "NEUTRAL"
    if series_id == "FRED_USEPUINDXD":
        if val >= 400.0:
            return "DANGER"
        if val >= 250.0:
            return "WARNING"
        return "POSITIVE" if val <= 120.0 else "NEUTRAL"
    if series_id == "FRED_GEPU":
        if val >= 320.0:
            return "DANGER"
        if val >= 230.0:
            return "WARNING"
        return "POSITIVE" if val <= 150.0 else "NEUTRAL"
    if series_id == "FRED_G3_CB_LIQUIDITY_MOM":
        if val <= -4.0:
            return "DANGER"
        if val <= -1.5:
            return "WARNING"
        return "POSITIVE" if val >= 1.5 else "NEUTRAL"
    if series_id == "FRED_US_M2_YOY":
        if val < 0.0:
            return "WARNING"
        return "POSITIVE" if val >= 3.5 else "NEUTRAL"
    if series_id == "FRED_NET_LIQUIDITY":
        if prev is not None and val < prev * 0.97:
            return "WARNING"
        if prev is not None and val > prev * 1.01:
            return "POSITIVE"
    return "NEUTRAL"


async def _collect_fred_via_mode(mode: str) -> List[MacroMetricPoint]:
    """mode='api'(공식 JSON, 3회 재시도) 또는 mode='csv'(무인증 공개 CSV)로 미국 거시 지표를 수집한다."""
    api_key = resolve_war_room_api_key("FRED_API_KEY")
    if mode == "api" and not api_key:
        raise PermanentAPIError("FRED_API_KEY 미설정")

    source_name = "fred_api" if mode == "api" else "fred_csv"
    raw_map: Dict[str, List[Tuple[str, float]]] = {}
    csv_rows: Dict[str, List[Tuple[str, float]]] = {}

    async with aiohttp.ClientSession() as session:
        sem = asyncio.Semaphore(8)

        async def _fetch_one(fred_id: str, *, use_api: bool) -> Tuple[str, List[Tuple[str, float]]]:
            async with sem:
                if use_api:
                    return fred_id, await _fetch_fred_series_official_json(session, fred_id, api_key)
                return fred_id, await _fetch_fred_series_public_csv(session, fred_id)

        results = await asyncio.gather(
            *(_fetch_one(spec["fred_id"], use_api=mode == "api") for spec in FRED_SERIES_SPECS),
            return_exceptions=True,
        )
        for res in results:
            if isinstance(res, tuple):
                raw_map[res[0]] = res[1]

        points = _build_fred_metric_points(raw_map, source_name)
        if mode == "api" and points:
            collected = {point.series_id for point in points}
            missing = [
                spec["fred_id"] for spec in FRED_SERIES_SPECS
                if spec["transform"] != "raw" and spec["series_id"] not in collected
            ]
            results = await asyncio.gather(
                *(_fetch_one(fred_id, use_api=False) for fred_id in missing), return_exceptions=True,
            )
            for res in results:
                if isinstance(res, tuple):
                    csv_rows[res[0]] = res[1]

    return points + _build_fred_metric_points(csv_rows, "fred_csv")


def _monthly_changes(obs: List[Tuple[str, float]]) -> List[Optional[float]]:
    values_by_month = {obs_date[:7]: value for obs_date, value in obs}
    changes = []
    for obs_date, value in obs[-2:]:
        month_start = date.fromisoformat(obs_date).replace(day=1)
        prior_month = (month_start - timedelta(days=1)).isoformat()[:7]
        base = values_by_month.get(prior_month)
        change = (round((value / base - 1) * 100, 1) or 0.0) if base is not None and base > 0 else None
        changes.append(change)
    return changes


def _build_fred_metric_points(
    raw_map: Dict[str, List[Tuple[str, float]]], source_name: str
) -> List[MacroMetricPoint]:
    points: List[MacroMetricPoint] = []
    for spec in FRED_SERIES_SPECS:
        if spec["transform"] == "raw":
            continue
        obs = raw_map.get(spec["fred_id"]) or []
        if len(obs) < 2:
            continue
        tf = spec["transform"]
        as_of, latest_raw = obs[-1]
        val: Optional[float] = None
        prev_val: Optional[float] = None
        z_val: Optional[float] = None
        mom3: Optional[float] = None
        note = ""

        if tf == "level":
            val = latest_raw
            prev_val = obs[-2][1]
            if len(obs) >= 15:
                z_val = _compute_zscore(pd.Series([v for _, v in obs]), window=60)
            if len(obs) >= 4:
                mom3 = round(latest_raw - obs[-4][1], 3)
            # 실업률의 경우 샴의 법칙(Sahm Rule) 근사 계산
            if spec["series_id"] == "FRED_US_UNRATE" and len(obs) >= 15:
                vals = [v for _, v in obs]
                ma3 = sum(vals[-3:]) / 3.0
                min_12m_ma3 = min(sum(vals[i - 2 : i + 1]) / 3.0 for i in range(len(vals) - 12, len(vals)))
                sahm = ma3 - min_12m_ma3
                note = f"샴의 법칙 지수 {sahm:+.2f}%p (0.50%p 이상 침체 경보)"
        elif tf == "level_t_from_b":
            val = latest_raw / 1000.0
            prev_val = obs[-2][1] / 1000.0
            if len(obs) >= 15:
                z_val = _compute_zscore(pd.Series([v / 1000.0 for _, v in obs]), window=60)
            if len(obs) >= 4:
                mom3 = round((latest_raw - obs[-4][1]) / 1000.0, 3)
        elif tf == "level_k":
            val = latest_raw / 1000.0
            prev_val = obs[-2][1] / 1000.0
            if len(obs) >= 15:
                z_val = _compute_zscore(pd.Series([v / 1000.0 for _, v in obs]), window=60)
            if len(obs) >= 4:
                ma4 = sum(v for _, v in obs[-4:]) / 4000.0
                note = f"4주 이동평균 {ma4:.1f}천건"
                mom3 = round((latest_raw - obs[-4][1]) / 1000.0, 2)
        elif tf == "diff":
            val = latest_raw - obs[-2][1]
            prev_val = (obs[-2][1] - obs[-3][1]) if len(obs) >= 3 else None
            note = f"직전월 {prev_val:+.0f}천명" if prev_val is not None else ""
        elif tf == "mom":
            prev_val, val = _monthly_changes(obs)
        elif tf == "yoy" and len(obs) >= 13:
            base = obs[-13][1]
            prev_base = obs[-14][1] if len(obs) >= 14 else None
            if base > 0:
                val = ((latest_raw / base) - 1.0) * 100.0
                if prev_base and prev_base > 0:
                    prev_val = ((obs[-2][1] / prev_base) - 1.0) * 100.0
                if len(obs) >= 16 and obs[-16][1] > 0:
                    yoy_3ago = ((obs[-4][1] / obs[-16][1]) - 1.0) * 100.0
                    mom3 = round(val - yoy_3ago, 2)
        elif tf == "yoy_q" and len(obs) >= 5:
            base = obs[-5][1]
            prev_base = obs[-6][1] if len(obs) >= 6 else None
            if base > 0:
                val = ((latest_raw / base) - 1.0) * 100.0
                if prev_base and prev_base > 0:
                    prev_val = ((obs[-2][1] / prev_base) - 1.0) * 100.0

        if val is None:
            continue
        chg = round(val - prev_val, 3) if prev_val is not None else None
        sig = _signal_for_fred(spec["series_id"], val, prev_val)
        extra: Dict[str, Any] = {"fred_id": spec["fred_id"]}
        if mom3 is not None:
            extra["momentum_3obs"] = mom3
        points.append(
            MacroMetricPoint(
                series_id=spec["series_id"],
                name=spec["name"],
                region="US" if spec["series_id"] != "FRED_GEPU" else "GLOBAL",
                category=spec["category"],
                horizon=spec["horizon"],
                source=source_name,
                source_tier=0,
                value=round(val, 2),
                prev_value=round(prev_val, 2) if prev_val is not None else None,
                change_pct=chg,
                z_score=z_val,
                unit=spec["unit"],
                as_of_date=as_of,
                signal=sig,
                note=note or (f"직전 대비 {chg:+.2f}" if chg is not None else ""),
                extra=extra,
            )
        )

    # 연준 순유동성 (Net Liquidity = WALCL(M$) - RRP(B$*1000) - TGA(M$)) -> 조 달러(T$)
    walcl = raw_map.get("WALCL") or []
    rrp = raw_map.get("RRPONTSYD") or []
    tga = raw_map.get("WTREGEN") or []
    if walcl and rrp and tga:
        cur_net_t = (walcl[-1][1] - (rrp[-1][1] * 1000.0) - tga[-1][1]) / 1_000_000.0
        prev_idx_w = -5 if len(walcl) >= 5 else 0
        prev_idx_r = -21 if len(rrp) >= 21 else 0
        prev_idx_t = -5 if len(tga) >= 5 else 0
        prev_net_t = (walcl[prev_idx_w][1] - (rrp[prev_idx_r][1] * 1000.0) - tga[prev_idx_t][1]) / 1_000_000.0
        chg_pct = ((cur_net_t / prev_net_t) - 1.0) * 100.0 if prev_net_t > 0 else 0.0
        points.append(
            MacroMetricPoint(
                series_id="FRED_NET_LIQUIDITY",
                name="연준 순유동성 (WALCL-RRP-TGA)",
                region="US",
                category="LIQUIDITY",
                horizon="LEADING",
                source=source_name,
                source_tier=0,
                value=round(cur_net_t, 3),
                prev_value=round(prev_net_t, 3),
                change_pct=round(chg_pct, 2),
                z_score=None,
                unit="조$",
                as_of_date=walcl[-1][0],
                signal=_signal_for_fred("FRED_NET_LIQUIDITY", cur_net_t, prev_net_t),
                note=f"1개월 전 대비 {chg_pct:+.2f}% (자산 {walcl[-1][1]/1e6:.2f}T - RRP {rrp[-1][1]/1e3:.2f}T - TGA {tga[-1][1]/1e6:.2f}T)",
            )
        )

    # 파생 1: 단기자금시장(Plumbing) 레포 스프레드 (SOFR - IORB, bp)
    sofr_obs = raw_map.get("SOFR") or []
    iorb_obs = raw_map.get("IORB") or []
    if sofr_obs and iorb_obs:
        sofr_map = dict(sofr_obs)
        iorb_map = dict(iorb_obs)
        common_dates = sorted(set(sofr_map) & set(iorb_map))
        if common_dates:
            spreads = [(d, (sofr_map[d] - iorb_map[d]) * 100.0) for d in common_dates]
            cur_d, cur_bp = spreads[-1]
            prev_bp = spreads[-6][1] if len(spreads) >= 6 else (spreads[-2][1] if len(spreads) >= 2 else None)
            z_bp = _compute_zscore(pd.Series([v for _, v in spreads]), window=60) if len(spreads) >= 10 else None
            points.append(
                MacroMetricPoint(
                    series_id="FRED_SOFR_IORB_SPREAD",
                    name="단기자금 레포 스프레드 (SOFR-IORB)",
                    region="US",
                    category="PLUMBING",
                    horizon="LEADING",
                    source=source_name,
                    source_tier=0,
                    value=round(cur_bp, 1),
                    prev_value=round(prev_bp, 1) if prev_bp is not None else None,
                    change_pct=round(cur_bp - prev_bp, 1) if prev_bp is not None else None,
                    z_score=z_bp,
                    unit="bp",
                    as_of_date=cur_d,
                    signal=_signal_for_fred("FRED_SOFR_IORB_SPREAD", cur_bp, prev_bp),
                    note=f"SOFR {sofr_map[cur_d]:.2f}% - IORB {iorb_map[cur_d]:.2f}% (양수 급등 시 레포 유동성 경색)",
                )
            )

    # 파생 2: 신용 계층 분해 (CCC - BB 스프레드 & HY - IG 스프레드)
    hy_obs = raw_map.get("BAMLH0A0HYM2") or []
    ig_obs = raw_map.get("BAMLC0A0CM") or []
    bb_obs = raw_map.get("BAMLH0A1HYBB") or []
    ccc_obs = raw_map.get("BAMLH0A3HYC") or []
    if ccc_obs and bb_obs:
        ccc_map, bb_map = dict(ccc_obs), dict(bb_obs)
        common_d = sorted(set(ccc_map) & set(bb_map))
        if common_d:
            vals = [(d, ccc_map[d] - bb_map[d]) for d in common_d]
            cur_d, cur_v = vals[-1]
            prev_v = vals[-6][1] if len(vals) >= 6 else (vals[-2][1] if len(vals) >= 2 else None)
            points.append(
                MacroMetricPoint(
                    series_id="FRED_CCC_BB_SPREAD",
                    name="신용 위험 계층 (CCC - BB 스프레드)",
                    region="US",
                    category="CREDIT",
                    horizon="LEADING",
                    source=source_name,
                    source_tier=0,
                    value=round(cur_v, 2),
                    prev_value=round(prev_v, 2) if prev_v is not None else None,
                    change_pct=round(cur_v - prev_v, 2) if prev_v is not None else None,
                    z_score=_compute_zscore(pd.Series([v for _, v in vals]), window=60) if len(vals) >= 10 else None,
                    unit="%p",
                    as_of_date=cur_d,
                    signal=_signal_for_fred("FRED_CCC_BB_SPREAD", cur_v, prev_v),
                    note=f"CCC {ccc_map[cur_d]:.2f}%p - BB {bb_map[cur_d]:.2f}%p (한계기업 부도 전이 선행)",
                )
            )
    if hy_obs and ig_obs:
        hy_map, ig_map = dict(hy_obs), dict(ig_obs)
        common_d = sorted(set(hy_map) & set(ig_map))
        if common_d:
            vals = [(d, hy_map[d] - ig_map[d]) for d in common_d]
            cur_d, cur_v = vals[-1]
            prev_v = vals[-6][1] if len(vals) >= 6 else (vals[-2][1] if len(vals) >= 2 else None)
            points.append(
                MacroMetricPoint(
                    series_id="FRED_HY_IG_SPREAD",
                    name="하이일드 - 투자등급 스프레드 (HY-IG)",
                    region="US",
                    category="CREDIT",
                    horizon="LEADING",
                    source=source_name,
                    source_tier=0,
                    value=round(cur_v, 2),
                    prev_value=round(prev_v, 2) if prev_v is not None else None,
                    change_pct=round(cur_v - prev_v, 2) if prev_v is not None else None,
                    z_score=_compute_zscore(pd.Series([v for _, v in vals]), window=60) if len(vals) >= 10 else None,
                    unit="%p",
                    as_of_date=cur_d,
                    signal=_signal_for_fred("FRED_HY_IG_SPREAD", cur_v, prev_v),
                    note=f"HY {hy_map[cur_d]:.2f}%p - IG {ig_map[cur_d]:.2f}%p",
                )
            )

    # 파생 3: 미-일 10년물 국채금리차 (DGS10 - JP10Y, 엔캐리 펀더멘털 동인)
    dgs10_obs = raw_map.get("DGS10") or []
    jp10_obs = raw_map.get("IRLTLT01JPM156N") or []
    if dgs10_obs and jp10_obs:
        cur_us10 = dgs10_obs[-1][1]
        cur_jp10 = jp10_obs[-1][1]
        cur_sp = cur_us10 - cur_jp10
        prev_sp = None
        if len(dgs10_obs) >= 2 and len(jp10_obs) >= 2:
            prev_sp = dgs10_obs[-2][1] - jp10_obs[-2][1]
        points.append(
            MacroMetricPoint(
                series_id="FRED_US_JP_10Y_SPREAD",
                name="미-일 국채 10년 금리차 (엔캐리 동인)",
                region="GLOBAL",
                category="LIQUIDITY",
                horizon="LEADING",
                source=source_name,
                source_tier=0,
                value=round(cur_sp, 2),
                prev_value=round(prev_sp, 2) if prev_sp is not None else None,
                change_pct=round(cur_sp - prev_sp, 2) if prev_sp is not None else None,
                unit="%p",
                as_of_date=dgs10_obs[-1][0],
                signal="WARNING" if cur_sp <= 1.8 else "NEUTRAL",
                note=f"미10Y {cur_us10:.2f}% - 일10Y {cur_jp10:.2f}% (축소 시 엔캐리 청산 압력)",
            )
        )

    # 파생 4: G3 중앙은행(Fed + ECB + BOJ) 자산 모멘텀 (각 자산 3개월 변화율 평균)
    ecb_obs = raw_map.get("ECBASSETSW") or []
    boj_obs = raw_map.get("JPNASSETS") or []
    cb_chgs: List[Tuple[str, float]] = []
    if len(walcl) >= 13 and walcl[-13][1] > 0:
        cb_chgs.append(("Fed", ((walcl[-1][1] / walcl[-13][1]) - 1.0) * 100.0))
    if len(ecb_obs) >= 13 and ecb_obs[-13][1] > 0:
        cb_chgs.append(("ECB", ((ecb_obs[-1][1] / ecb_obs[-13][1]) - 1.0) * 100.0))
    if len(boj_obs) >= 4 and boj_obs[-4][1] > 0:
        cb_chgs.append(("BOJ", ((boj_obs[-1][1] / boj_obs[-4][1]) - 1.0) * 100.0))
    if len(cb_chgs) >= 2:
        avg_g3 = sum(v for _, v in cb_chgs) / len(cb_chgs)
        detail = ", ".join(f"{k} {v:+.1f}%" for k, v in cb_chgs)
        points.append(
            MacroMetricPoint(
                series_id="FRED_G3_CB_LIQUIDITY_MOM",
                name="G3 중앙은행 자산 모멘텀 (3M%)",
                region="GLOBAL",
                category="LIQUIDITY",
                horizon="LEADING",
                source=source_name,
                source_tier=0,
                value=round(avg_g3, 2),
                change_pct=round(avg_g3, 2),
                unit="%",
                as_of_date=walcl[-1][0] if walcl else ecb_obs[-1][0],
                signal=_signal_for_fred("FRED_G3_CB_LIQUIDITY_MOM", avg_g3, None),
                note=f"주요 중앙은행 3개월 대차대조표 변화 ({detail})",
                extra={"components": {k: round(v, 2) for k, v in cb_chgs}},
            )
        )

    return points


async def collect_fred_macro_metrics() -> List[MacroMetricPoint]:
    """FRED 공식 API(3회 재시도) -> 무인증 CSV 체인으로 미국 공식 거시·유동성 지표를 수집한다."""
    res = await execute_fallback_chain(
        "US_OFFICIAL_MACRO",
        [
            ProviderSpec(
                name="미국 연준 FRED Official API",
                source_code="fred_api",
                is_fallback=False,
                fetcher=lambda: _collect_fred_via_mode("api"),
            ),
            ProviderSpec(
                name="FRED 무인증 공개 CSV",
                source_code="fred_csv",
                is_fallback=False,
                fetcher=lambda: _collect_fred_via_mode("csv"),
            ),
        ],
    )
    return res.items


async def collect_us_and_market_resilient(
    *, include_earnings: bool = True
) -> Tuple[List[MacroMetricPoint], List[FallbackChainResult]]:
    """미국 공식 거시(FRED API -> CSV -> 최후 yfinance 프록시) + 글로벌 실시간 시장을 병렬 수집한다."""
    us_macro_task = execute_fallback_chain(
        "US_OFFICIAL_MACRO",
        [
            ProviderSpec(
                name="미국 연준 FRED Official API",
                source_code="fred_api",
                is_fallback=False,
                fetcher=lambda: _collect_fred_via_mode("api"),
            ),
            ProviderSpec(
                name="FRED 무인증 공개 CSV",
                source_code="fred_csv",
                is_fallback=False,
                fetcher=lambda: _collect_fred_via_mode("csv"),
            ),
        ],
    )
    yf_task = asyncio.to_thread(_download_yfinance_macro_sync)
    michigan_task = execute_fallback_chain(
        "US_MICHIGAN_INFLATION_EXPECTATIONS",
        [ProviderSpec("미시간대 소비자 설문 공개 CSV", "umich_sca_csv", False, collect_michigan_inflation_expectations)],
    )
    tasks: List[Any] = [us_macro_task, yf_task, michigan_task]
    if include_earnings:
        tasks.append(asyncio.to_thread(_collect_us_earnings_breadth_sync))

    results = await asyncio.gather(*tasks, return_exceptions=True)
    us_chain = results[0] if isinstance(results[0], FallbackChainResult) else FallbackChainResult("US_OFFICIAL_MACRO")
    yf_pts = results[1] if isinstance(results[1], list) else []
    michigan_chain = results[2] if isinstance(results[2], FallbackChainResult) else FallbackChainResult("US_MICHIGAN_INFLATION_EXPECTATIONS")
    earn_pt = results[3] if (len(results) > 3 and isinstance(results[3], MacroMetricPoint)) else None

    # 공식 FRED가 실패하고 yfinance 프록시로 대체된 경우 계보(lineage)에 명시
    if not us_chain.items and yf_pts:
        us_chain.active_provider = "yfinance 시장 프록시 (Fallback)"
        us_chain.active_source_code = "yfinance"
        us_chain.used_fallback = True

    merged: List[MacroMetricPoint] = []
    merged.extend(us_chain.items)
    merged.extend(yf_pts)
    merged.extend(michigan_chain.items)
    if earn_pt is not None:
        merged.append(earn_pt)
    return merged, [us_chain, michigan_chain]


async def collect_all_market_and_us_macro(*, include_earnings: bool = True) -> List[MacroMetricPoint]:
    """기존 호출 호환 래퍼."""
    pts, _ = await collect_us_and_market_resilient(include_earnings=include_earnings)
    return pts
