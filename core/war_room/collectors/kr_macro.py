# core/war_room/collectors/kr_macro.py
"""한국 공식 거시·수출·공시 전문 수집기 (관세청 10일 잠정치 + 한국은행 ECOS + Open DART).

우선순위 및 복원력(Resilience) 설계:
1. 한국 수출 선행지표:
   - 1순위: 관세청 수출 주요국가별 10일 단위 잠정치 통계 (cntyMmUtPrviExpAcrs, 3회 지수 백오프 재시도)
   - 2순위: 한국은행 ECOS 월간 수출금액 통계 (901Y118/T002, 3회 재시도)
   - 최후 폴백: regime_engine에서 yfinance(^SOX·HG=F) 프록시로 자동 대체
2. 한국 공식 거시 (기준금리·CPI·실업률·경기선행지수 순환변동치):
   - 1순위: 한국은행 ECOS OpenAPI (3회 지수 백오프 재시도)
   - 최후 폴백: regime_engine에서 yfinance(^KS11·KRW=X)로 자동 대체
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import aiohttp
import pandas as pd

from core.war_room.api_keys import resolve_war_room_api_key
from core.war_room.collectors.resilient import (
    FallbackChainResult,
    PermanentAPIError,
    ProviderSpec,
    TransientAPIError,
    execute_fallback_chain,
    fetch_with_retry,
)
from core.war_room.models import MacroMetricPoint

logger = logging.getLogger(__name__)

# 관세청 10일 단위 잠정치 공식 엔드포인트 (활용가이드 v1.0 기준)
CUSTOMS_10D_EXPORT_URL = "https://apis.data.go.kr/1220000/cntyMmUtPrviExpAcrs/getCntyMmUtPrviExpAcrs"

# 한국은행 ECOS 핵심 거시 통계표 코드 (수출 제외 — 수출은 별도 우선순위 체인에서 관리)
BOK_ECOS_CORE_SPECS: List[Dict[str, Any]] = [
    {
        "stat_code": "722Y001",
        "cycle": "M",
        "item_code": "0101000",
        "series_id": "ECOS_BOK_BASE_RATE",
        "name": "한국은행 기준금리",
        "category": "LIQUIDITY",
        "horizon": "COINCIDENT",
        "unit": "%",
        "transform": "level",
    },
    {
        "stat_code": "901Y009",
        "cycle": "M",
        "item_code": "0",
        "series_id": "ECOS_KR_CPI_YOY",
        "name": "한국 소비자물가 (CPI YoY)",
        "category": "INFLATION",
        "horizon": "LAGGING",
        "unit": "%",
        "transform": "yoy",
    },
    {
        "stat_code": "901Y027",
        "cycle": "M",
        "item_code": "I61BC",
        "item_name2_filter": "계절조정",
        "series_id": "ECOS_KR_UNRATE",
        "name": "한국 실업률 (계절조정)",
        "category": "LABOR",
        "horizon": "LAGGING",
        "unit": "%",
        "transform": "level",
    },
    {
        "stat_code": "901Y067",
        "cycle": "M",
        "item_code": "I16E",
        "series_id": "ECOS_KR_CLI",
        "name": "한국 경기선행지수 순환변동치",
        "category": "GROWTH",
        "horizon": "LEADING",
        "unit": "pt",
        "transform": "level",
    },
    # --- 한국 물가 심화 ---
    {
        "stat_code": "901Y010",
        "cycle": "M",
        "item_code": "DB",
        "series_id": "ECOS_KR_CORE_CPI_YOY",
        "name": "한국 근원 물가 (식료품·에너지 제외 YoY)",
        "category": "INFLATION",
        "horizon": "LAGGING",
        "unit": "%",
        "transform": "yoy",
    },
    {
        "stat_code": "404Y014",
        "cycle": "M",
        "item_code": "*AA",
        "series_id": "ECOS_KR_PPI_YOY",
        "name": "한국 생산자물가 (PPI YoY)",
        "category": "INFLATION",
        "horizon": "LEADING",
        "unit": "%",
        "transform": "yoy",
    },
    {
        "stat_code": "401Y015",
        "cycle": "M",
        "item_code": "*AA",
        "item_name2_filter": "원화기준",
        "series_id": "ECOS_KR_IMPORT_PRICE_YOY",
        "name": "한국 수입물가지수 (원화기준 YoY)",
        "category": "INFLATION",
        "horizon": "LEADING",
        "unit": "%",
        "transform": "yoy",
    },
    # --- 한국 심리지표·경기선행 ---
    {
        "stat_code": "513Y001",
        "cycle": "M",
        "item_code": "E2000",
        "series_id": "ECOS_KR_ESI",
        "name": "한국 경제심리지수 (ESI 순환변동치)",
        "category": "GROWTH",
        "horizon": "LEADING",
        "unit": "pt",
        "transform": "level",
    },
    {
        "stat_code": "511Y002",
        "cycle": "M",
        "item_code": "FME",
        "item_code2": "99988",
        "series_id": "ECOS_KR_CCSI",
        "name": "한국 소비자심리지수 (CCSI)",
        "category": "SENTIMENT",
        "horizon": "LEADING",
        "unit": "pt",
        "transform": "level",
    },
    {
        "stat_code": "511Y002",
        "cycle": "M",
        "item_code": "FMFA",
        "item_code2": "99988",
        "series_id": "ECOS_KR_INFL_EXP_CSI",
        "name": "한국 기대인플레이션 CSI (1년후)",
        "category": "INFLATION",
        "horizon": "LEADING",
        "unit": "pt",
        "transform": "level",
    },
    {
        "stat_code": "512Y014",
        "cycle": "M",
        "item_code": "C0000",
        "item_code2": "BA",
        "series_id": "ECOS_KR_MFG_BSI",
        "name": "한국 제조업 업황전망 BSI",
        "category": "GROWTH",
        "horizon": "LEADING",
        "unit": "pt",
        "transform": "level",
    },
    # --- 한국 유동성·외환·대외수지·성장 ---
    {
        "stat_code": "161Y005",
        "cycle": "M",
        "item_code": "BBHS00",
        "series_id": "ECOS_KR_M2_YOY",
        "name": "한국 광의통화 M2 (YoY)",
        "category": "LIQUIDITY",
        "horizon": "LEADING",
        "unit": "%",
        "transform": "yoy",
    },
    {
        "stat_code": "732Y001",
        "cycle": "M",
        "item_code": "99",
        "series_id": "ECOS_KR_FX_RESERVES_YOY",
        "name": "한국 외환보유액 증감률 (YoY)",
        "category": "LIQUIDITY",
        "horizon": "COINCIDENT",
        "unit": "%",
        "transform": "yoy",
    },
    {
        "stat_code": "403Y005",
        "cycle": "M",
        "item_code": "A",
        "series_id": "ECOS_KR_TERMS_OF_TRADE_YOY",
        "name": "한국 순상품교역조건 (수출입채산성 YoY)",
        "category": "GROWTH",
        "horizon": "LEADING",
        "unit": "%",
        "transform": "yoy",
    },
    {
        "stat_code": "301Y013",
        "cycle": "M",
        "item_code": "000000",
        "series_id": "ECOS_KR_CURRENT_ACCOUNT",
        "name": "한국 경상수지",
        "category": "GROWTH",
        "horizon": "COINCIDENT",
        "unit": "억$",
        "transform": "level_div100",
    },
    {
        "stat_code": "200Y108",
        "cycle": "Q",
        "item_code": "10601",
        "series_id": "ECOS_KR_GDP_YOY",
        "name": "한국 실질 GDP 성장률 (YoY)",
        "category": "GROWTH",
        "horizon": "LAGGING",
        "unit": "%",
        "transform": "yoy_q",
    },
]

# 한국은행 ECOS 일별 시장금리 (신용스프레드·PF 단기자금 경보 산출용, 817Y002)
BOK_ECOS_DAILY_RATE_SPECS: List[Dict[str, Any]] = [
    {"stat_code": "817Y002", "cycle": "D", "item_code": "010200000", "series_id": "ECOS_KR_KTB3Y", "name": "한국 국고채 3년 금리", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "%", "transform": "level"},
    {"stat_code": "817Y002", "cycle": "D", "item_code": "010210000", "series_id": "ECOS_KR_KTB10Y", "name": "한국 국고채 10년 금리", "category": "LIQUIDITY", "horizon": "LEADING", "unit": "%", "transform": "level"},
    {"stat_code": "817Y002", "cycle": "D", "item_code": "010300000", "series_id": "_ECOS_KR_CORP_AA", "name": "회사채 AA- 3년", "category": "CREDIT", "horizon": "LEADING", "unit": "%", "transform": "raw"},
    {"stat_code": "817Y002", "cycle": "D", "item_code": "010320000", "series_id": "_ECOS_KR_CORP_BBB", "name": "회사채 BBB- 3년", "category": "CREDIT", "horizon": "LEADING", "unit": "%", "transform": "raw"},
    {"stat_code": "817Y002", "cycle": "D", "item_code": "010502000", "series_id": "_ECOS_KR_CD91", "name": "CD 91일 금리", "category": "PLUMBING", "horizon": "LEADING", "unit": "%", "transform": "raw"},
    {"stat_code": "817Y002", "cycle": "D", "item_code": "010503000", "series_id": "_ECOS_KR_CP91", "name": "CP 91일 금리", "category": "PLUMBING", "horizon": "LEADING", "unit": "%", "transform": "raw"},
]

# 한국은행 ECOS 월간 수출금액 (관세청 10일 잠정치 실패 시 2순위 공식 백업)
BOK_ECOS_EXPORT_SPEC: Dict[str, Any] = {
    "stat_code": "901Y118",
    "cycle": "M",
    "item_code": "T002",
    "series_id": "ECOS_KR_EXPORT_YOY",
    "name": "한국 월간 수출금액 증감률 (ECOS YoY)",
    "category": "GROWTH",
    "horizon": "LEADING",
    "unit": "%",
    "transform": "yoy",
}

# 하위 호환용 전체 목록
BOK_ECOS_SPECS: List[Dict[str, Any]] = [*BOK_ECOS_CORE_SPECS, BOK_ECOS_EXPORT_SPEC]


def _parse_amount_thousand_usd(raw: Optional[str]) -> Optional[float]:
    """관세청 XML 숫자 문자열(예: '          61,687,593')을 float(천 달러)로 파싱한다."""
    if not raw:
        return None
    cleaned = raw.strip().replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _normalize_priod_bucket(priod_dt: str) -> Tuple[str, int, str]:
    """조회일자(`01~10`, `01~20`, `01~28/30/31`)를 (버킷키, 정렬순서, 종료일 문자열)로 정규화한다."""
    s = (priod_dt or "").strip()
    if s == "01~10":
        return "10D", 1, "10"
    if s == "01~20":
        return "20D", 2, "20"
    # 월말 잠정치(01~28, 01~29, 01~30, 01~31)는 윤년 차이를 감안해 동일 'FULL' 버킷으로 전년 동월과 매칭
    end_day = s.split("~")[-1].zfill(2) if "~" in s else "28"
    return "FULL", 3, end_day


def _validate_customs_xml(xml_text: str) -> None:
    """관세청 오픈API 에러코드(가이드 p.7)에 따라 일시 오류와 영구 오류를 구분한다."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise TransientAPIError(f"관세청 XML 파싱 실패: {exc}") from exc

    code = (root.findtext(".//resultCode") or "").strip()
    msg = (root.findtext(".//resultMsg") or "").strip()
    if code == "00":
        return
    if code in ("02", "03", "99"):
        raise PermanentAPIError(f"관세청 인증/요청 오류 (code={code}: {msg})")
    # code == "01" (서비스 시스템 오류) 또는 미지 오류는 일시 장애로 간주해 재시도
    raise TransientAPIError(f"관세청 시스템 일시 오류 (code={code}: {msg})")


def parse_customs_10d_export_xml(xml_text: str) -> List[MacroMetricPoint]:
    """관세청 10일 단위 잠정치 XML 응답에서 전체·대미·대중·대만 동기 대비(YoY) 지표를 산출한다."""
    _validate_customs_xml(xml_text)
    root = ET.fromstring(xml_text)

    # (YYYYMM, bucket) -> parsed record
    records: Dict[Tuple[str, str], Dict[str, Any]] = {}
    ordered_keys: List[Tuple[str, int, str]] = []

    for item in root.findall(".//item"):
        ym = (item.findtext("priodMon") or "").strip()
        priod_dt = (item.findtext("priodDt") or "").strip()
        if len(ym) != 6 or not ym.isdigit() or not priod_dt:
            continue
        bucket, rank, end_day = _normalize_priod_bucket(priod_dt)
        total = _parse_amount_thousand_usd(item.findtext("itemUsdAmt00"))
        if total is None or total <= 0:
            continue
        records[(ym, bucket)] = {
            "ym": ym,
            "priod_dt": priod_dt,
            "bucket": bucket,
            "end_day": end_day,
            "total": total,
            "cn": _parse_amount_thousand_usd(item.findtext("itemUsdAmt01")),
            "us": _parse_amount_thousand_usd(item.findtext("itemUsdAmt02")),
            "tw": _parse_amount_thousand_usd(item.findtext("itemUsdAmt07")),
        }
        ordered_keys.append((ym, rank, bucket))

    if not ordered_keys:
        return []

    ordered_keys.sort(key=lambda x: (x[0], x[1]))
    latest_ym, _, latest_bucket = ordered_keys[-1]
    latest = records[(latest_ym, latest_bucket)]

    prev_year_ym = f"{int(latest_ym[:4]) - 1}{latest_ym[4:6]}"
    yoy_base = records.get((prev_year_ym, latest_bucket))
    if yoy_base is None or not yoy_base.get("total"):
        return []

    def _yoy(cur_v: Optional[float], base_v: Optional[float]) -> Optional[float]:
        if cur_v is None or base_v is None or base_v <= 0:
            return None
        return round(((cur_v / base_v) - 1.0) * 100.0, 2)

    total_yoy = _yoy(latest["total"], yoy_base["total"])
    us_yoy = _yoy(latest["us"], yoy_base["us"])
    cn_yoy = _yoy(latest["cn"], yoy_base["cn"])
    tw_yoy = _yoy(latest["tw"], yoy_base["tw"])
    if total_yoy is None:
        return []

    # 직전 동일 기간(예: 전월 동일 10일 버킷) YoY 변화도 계산
    prev_total_yoy: Optional[float] = None
    for ym, _, bkt in reversed(ordered_keys[:-1]):
        if bkt != latest_bucket:
            continue
        p_cur = records.get((ym, bkt))
        p_base = records.get((f"{int(ym[:4]) - 1}{ym[4:6]}", bkt))
        if p_cur and p_base:
            prev_total_yoy = _yoy(p_cur["total"], p_base["total"])
            break

    as_of_date = f"{latest_ym[:4]}-{latest_ym[4:6]}-{latest['end_day']}"
    period_label = f"{latest_ym[:4]}.{latest_ym[4:6]} ({latest['priod_dt']}일)"

    def _export_sig(yoy: float) -> str:
        if yoy >= 8.0:
            return "POSITIVE"
        if yoy <= -8.0:
            return "DANGER"
        if yoy < 0.0:
            return "WARNING"
        return "NEUTRAL"

    breakdown_parts = []
    if us_yoy is not None:
        breakdown_parts.append(f"대미 {us_yoy:+.1f}%")
    if cn_yoy is not None:
        breakdown_parts.append(f"대중 {cn_yoy:+.1f}%")
    if tw_yoy is not None:
        breakdown_parts.append(f"대만 {tw_yoy:+.1f}%")

    points: List[MacroMetricPoint] = [
        MacroMetricPoint(
            series_id="CUSTOMS_KR_EXPORT_10D_YOY",
            name="한국 수출 10일 잠정치 (전체 YoY)",
            region="KR",
            category="GROWTH",
            horizon="LEADING",
            source="customs",
            source_tier=0,
            value=total_yoy,
            prev_value=prev_total_yoy,
            change_pct=round(total_yoy - prev_total_yoy, 2) if prev_total_yoy is not None else None,
            unit="%",
            as_of_date=as_of_date,
            signal=_export_sig(total_yoy),
            note=f"{period_label} ${latest['total']/1e6:.1f}B ({', '.join(breakdown_parts)})",
            extra={
                "priod_mon": latest_ym,
                "priod_dt": latest["priod_dt"],
                "total_usd_k": latest["total"],
                "us_yoy": us_yoy,
                "cn_yoy": cn_yoy,
                "tw_yoy": tw_yoy,
            },
        )
    ]

    for sid, label, yoy_val, amt_k in (
        ("CUSTOMS_KR_EXPORT_US_YOY", "한국 대미(US) 수출 잠정치 (YoY)", us_yoy, latest["us"]),
        ("CUSTOMS_KR_EXPORT_CN_YOY", "한국 대중(CN) 수출 잠정치 (YoY)", cn_yoy, latest["cn"]),
        ("CUSTOMS_KR_EXPORT_TW_YOY", "한국 대만(TW) 수출 잠정치 (AI/반도체 선행 YoY)", tw_yoy, latest["tw"]),
    ):
        if yoy_val is None or amt_k is None:
            continue
        points.append(
            MacroMetricPoint(
                series_id=sid,
                name=label,
                region="KR",
                category="GROWTH",
                horizon="LEADING",
                source="customs",
                source_tier=0,
                value=yoy_val,
                unit="%",
                as_of_date=as_of_date,
                signal=_export_sig(yoy_val),
                note=f"{period_label} ${amt_k/1e6:.2f}B (관세청 공식 10일 잠정치)",
            )
        )

    return points


async def collect_customs_trade_metrics() -> List[MacroMetricPoint]:
    """관세청 수출 주요국가별 10일 단위 잠정치 API를 지수 백오프 재시도로 수집한다."""
    api_key = resolve_war_room_api_key("CUSTOMS_API_KEY")
    if not api_key:
        raise PermanentAPIError("CUSTOMS_API_KEY 미설정")

    now = datetime.now()
    # 전년 동월 동일 10일 버킷 비교를 위해 최근 15개월 조회
    strt_yymm = (now - timedelta(days=460)).strftime("%Y%m")
    end_yymm = now.strftime("%Y%m")
    encoded_key = api_key if "%" in api_key else quote(api_key, safe="")
    url = f"{CUSTOMS_10D_EXPORT_URL}?strtYymm={strt_yymm}&endYymm={end_yymm}&serviceKey={encoded_key}"

    async with aiohttp.ClientSession() as session:
        xml_text = await fetch_with_retry(
            session,
            url,
            timeout_sec=12.0,
            max_attempts=3,
            expect_json=False,
            validator=_validate_customs_xml,
            label="customs_10d_export",
        )
    return parse_customs_10d_export_xml(xml_text)


def _validate_ecos_payload(data: Any) -> None:
    if not isinstance(data, dict):
        raise TransientAPIError("ECOS 응답이 JSON 객체가 아님")
    result = data.get("RESULT")
    if isinstance(result, dict):
        code = str(result.get("CODE") or "")
        msg = str(result.get("MESSAGE") or "")
        if code.startswith("ERROR-100") or code.startswith("ERROR-200"):
            raise PermanentAPIError(f"ECOS 인증/파라미터 오류 ({code}: {msg})")
        if code.startswith("ERROR-"):
            raise TransientAPIError(f"ECOS 일시 오류 ({code}: {msg})")


def _ecos_signal_for(series_id: str, val: float) -> str:
    if series_id == "ECOS_KR_CLI":
        return "POSITIVE" if val >= 100.5 else "WARNING" if val < 99.5 else "NEUTRAL"
    if series_id == "ECOS_KR_EXPORT_YOY":
        return "POSITIVE" if val >= 5.0 else "DANGER" if val <= -8.0 else "WARNING" if val < 0 else "NEUTRAL"
    if series_id in ("ECOS_KR_CPI_YOY", "ECOS_KR_CORE_CPI_YOY"):
        return "DANGER" if val >= 3.5 else "WARNING" if val >= 2.8 else "POSITIVE" if val <= 2.2 else "NEUTRAL"
    if series_id in ("ECOS_KR_PPI_YOY", "ECOS_KR_IMPORT_PRICE_YOY"):
        return "DANGER" if val >= 5.5 else "WARNING" if val >= 3.0 else "POSITIVE" if val <= 1.5 else "NEUTRAL"
    if series_id == "ECOS_KR_UNRATE":
        return "WARNING" if val >= 3.5 else "POSITIVE" if val <= 2.9 else "NEUTRAL"
    if series_id in ("ECOS_KR_ESI", "ECOS_KR_CCSI"):
        return "DANGER" if val < 88.0 else "WARNING" if val < 95.0 else "POSITIVE" if val >= 102.0 else "NEUTRAL"
    if series_id == "ECOS_KR_MFG_BSI":
        return "DANGER" if val < 62.0 else "WARNING" if val < 72.0 else "POSITIVE" if val >= 85.0 else "NEUTRAL"
    if series_id == "ECOS_KR_INFL_EXP_CSI":
        return "DANGER" if val >= 145.0 else "WARNING" if val >= 135.0 else "NEUTRAL"
    if series_id == "ECOS_KR_TERMS_OF_TRADE_YOY":
        return "DANGER" if val <= -6.0 else "WARNING" if val < -1.0 else "POSITIVE" if val >= 3.0 else "NEUTRAL"
    if series_id == "ECOS_KR_GDP_YOY":
        return "DANGER" if val < 0.5 else "WARNING" if val < 1.5 else "POSITIVE" if val >= 2.2 else "NEUTRAL"
    if series_id == "ECOS_KR_CREDIT_SPREAD_AA":
        return "DANGER" if val >= 1.40 else "WARNING" if val >= 0.90 else "POSITIVE" if val <= 0.55 else "NEUTRAL"
    if series_id == "ECOS_KR_CREDIT_SPREAD_BBB":
        return "DANGER" if val >= 7.50 else "WARNING" if val >= 6.80 else "NEUTRAL"
    if series_id == "ECOS_KR_PF_CP_SPREAD":
        return "DANGER" if val >= 0.80 else "WARNING" if val >= 0.45 else "POSITIVE" if val <= 0.25 else "NEUTRAL"
    if series_id == "ECOS_KR_TERM_SPREAD_10Y3Y":
        return "WARNING" if val < -0.1 else "POSITIVE" if val >= 0.2 else "NEUTRAL"
    return "NEUTRAL"


def _ecos_zscore(vals: List[float], window: int = 60) -> Optional[float]:
    if len(vals) < 10:
        return None
    s = pd.Series(vals[-window:], dtype=float)
    std = float(s.std(ddof=0))
    if std <= 1e-12 or math.isnan(std):
        return 0.0
    return round((float(s.iloc[-1]) - float(s.mean())) / std, 2)


def _ecos_as_of(raw_t: str, fallback: str) -> str:
    if len(raw_t) == 8 and raw_t.isdigit():
        return f"{raw_t[:4]}-{raw_t[4:6]}-{raw_t[6:8]}"
    if len(raw_t) == 6 and raw_t.isdigit():
        return f"{raw_t[:4]}-{raw_t[4:6]}-01"
    if len(raw_t) == 6 and raw_t[4] == "Q" and raw_t[5].isdigit():
        q_month = int(raw_t[5]) * 3
        return f"{raw_t[:4]}-{q_month:02d}-01"
    return fallback


def _build_ecos_kr_daily_spreads(raw_daily: Dict[str, List[Tuple[str, float]]]) -> List[MacroMetricPoint]:
    """ECOS 일별 시장금리(817Y002) 원시 맵에서 한국 신용·PF·장단기 스프레드를 산출한다."""
    ktb3 = dict(raw_daily.get("ECOS_KR_KTB3Y") or [])
    ktb10 = dict(raw_daily.get("ECOS_KR_KTB10Y") or [])
    aa = dict(raw_daily.get("_ECOS_KR_CORP_AA") or [])
    bbb = dict(raw_daily.get("_ECOS_KR_CORP_BBB") or [])
    cd = dict(raw_daily.get("_ECOS_KR_CD91") or [])
    cp = dict(raw_daily.get("_ECOS_KR_CP91") or [])

    points: List[MacroMetricPoint] = []
    specs = [
        ("ECOS_KR_TERM_SPREAD_10Y3Y", "한국 장단기 금리차 (국고10Y-3Y)", "CREDIT", ktb10, ktb3, "국고 10년 - 국고 3년"),
        ("ECOS_KR_CREDIT_SPREAD_AA", "한국 회사채 신용스프레드 (AA- - 국고3Y)", "CREDIT", aa, ktb3, "국내 기업 자금조달 스트레스"),
        ("ECOS_KR_CREDIT_SPREAD_BBB", "한국 비우량 신용스프레드 (BBB- - 국고3Y)", "CREDIT", bbb, ktb3, "한계기업 신용 리스크"),
        ("ECOS_KR_PF_CP_SPREAD", "한국 단기자금·PF 경색 경보 (CP91 - CD91)", "PLUMBING", cp, cd, "확대 시 부동산 PF·단기어음 경색"),
    ]
    for sid, name, cat, num_map, den_map, note_prefix in specs:
        common = sorted(set(num_map) & set(den_map))
        if len(common) < 2:
            continue
        series = [(d, num_map[d] - den_map[d]) for d in common]
        cur_d, cur_v = series[-1]
        prev_v = series[-6][1] if len(series) >= 6 else series[-2][1]
        chg = round(cur_v - prev_v, 3)
        z = _ecos_zscore([v for _, v in series], window=60)
        points.append(
            MacroMetricPoint(
                series_id=sid,
                name=name,
                region="KR",
                category=cat,
                horizon="LEADING",
                source="bok_ecos",
                source_tier=0,
                value=round(cur_v, 3),
                prev_value=round(prev_v, 3),
                change_pct=chg,
                z_score=z,
                unit="%p",
                as_of_date=_ecos_as_of(cur_d, datetime.now().strftime("%Y-%m-%d")),
                signal=_ecos_signal_for(sid, cur_v),
                note=f"{note_prefix} (5일 변화 {chg:+.3f}%p)",
            )
        )
    return points


async def _collect_ecos_specs(specs: List[Dict[str, Any]]) -> List[MacroMetricPoint]:
    """지정된 ECOS 통계표 스펙 목록을 병렬(Semaphore) + 3회 지수 백오프 재시도로 수집한다."""
    api_key = resolve_war_room_api_key("BOK_ECOS_API_KEY")
    if not api_key:
        raise PermanentAPIError("BOK_ECOS_API_KEY 미설정")

    now = datetime.now()
    points: List[MacroMetricPoint] = []
    raw_daily: Dict[str, List[Tuple[str, float]]] = {}

    async with aiohttp.ClientSession() as session:
        sem = asyncio.Semaphore(5)

        async def _fetch_spec(spec: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Tuple[str, float]]]:
            cycle = spec["cycle"]
            if cycle == "D":
                start_p = (now - timedelta(days=150)).strftime("%Y%m%d")
                end_p = now.strftime("%Y%m%d")
                limit_n = 160
            elif cycle == "Q":
                start_p = f"{now.year - 2}Q1"
                end_p = f"{now.year}Q4"
                limit_n = 40
            else:
                start_p = (now - timedelta(days=560)).strftime("%Y%m")
                end_p = now.strftime("%Y%m")
                limit_n = 100

            item_path = spec["item_code"]
            if spec.get("item_code2"):
                item_path = f"{item_path}/{spec['item_code2']}"

            url = (
                f"https://ecos.bok.or.kr/api/StatisticSearch/{api_key}/json/kr/1/{limit_n}/"
                f"{spec['stat_code']}/{cycle}/{start_p}/{end_p}/{item_path}"
            )
            async with sem:
                data = await fetch_with_retry(
                    session,
                    url,
                    timeout_sec=12.0,
                    max_attempts=3,
                    expect_json=True,
                    validator=_validate_ecos_payload,
                    label=f"ecos:{spec['series_id']}",
                )
            rows = (data.get("StatisticSearch") or {}).get("row") or []
            name2_filter = spec.get("item_name2_filter")
            vals: List[Tuple[str, float]] = []
            for r in rows:
                if name2_filter and str(r.get("ITEM_NAME2") or "").strip() != name2_filter:
                    continue
                raw_v = r.get("DATA_VALUE")
                t_str = str(r.get("TIME") or "")
                if raw_v in (None, "", "-"):
                    continue
                try:
                    fv = float(raw_v)
                    if math.isfinite(fv):
                        vals.append((t_str, fv))
                except ValueError:
                    continue
            vals.sort(key=lambda x: x[0])
            return spec, vals

        results = await asyncio.gather(*(_fetch_spec(sp) for sp in specs), return_exceptions=True)
        for res in results:
            if isinstance(res, PermanentAPIError):
                raise res
            if isinstance(res, Exception):
                logger.warning(f"[war_room] ECOS 항목 수집 스킵: {res}")
                continue
            spec, vals = res
            if spec["cycle"] == "D":
                raw_daily[spec["series_id"]] = vals
            if spec["transform"] == "raw" or len(vals) < 2:
                continue

            as_of_raw, latest_v = vals[-1]
            as_of = _ecos_as_of(as_of_raw, now.strftime("%Y-%m-%d"))
            val: Optional[float] = None
            prev_v: Optional[float] = None

            tf = spec["transform"]
            if tf == "level":
                val = latest_v
                prev_v = vals[-2][1]
            elif tf == "level_div100":
                val = latest_v / 100.0
                prev_v = vals[-2][1] / 100.0
            elif tf == "yoy" and len(vals) >= 13 and vals[-13][1] > 0:
                val = ((latest_v / vals[-13][1]) - 1.0) * 100.0
                if len(vals) >= 14 and vals[-14][1] > 0:
                    prev_v = ((vals[-2][1] / vals[-14][1]) - 1.0) * 100.0
            elif tf == "yoy_q" and len(vals) >= 5 and vals[-5][1] > 0:
                val = ((latest_v / vals[-5][1]) - 1.0) * 100.0
                if len(vals) >= 6 and vals[-6][1] > 0:
                    prev_v = ((vals[-2][1] / vals[-6][1]) - 1.0) * 100.0

            if val is None:
                continue
            chg = round(val - prev_v, 2) if prev_v is not None else None
            z = _ecos_zscore([v for _, v in vals], window=60) if tf in ("level", "level_div100") else None
            points.append(
                MacroMetricPoint(
                    series_id=spec["series_id"],
                    name=spec["name"],
                    region="KR",
                    category=spec["category"],
                    horizon=spec["horizon"],
                    source="bok_ecos",
                    source_tier=0,
                    value=round(val, 2),
                    prev_value=round(prev_v, 2) if prev_v is not None else None,
                    change_pct=chg,
                    z_score=z,
                    unit=spec["unit"],
                    as_of_date=as_of,
                    signal=_ecos_signal_for(spec["series_id"], val),
                    note=f"ECOS 공식 통계 (직전 대비 {chg:+.2f})" if chg is not None else "ECOS 공식 통계",
                )
            )

    if raw_daily:
        points.extend(_build_ecos_kr_daily_spreads(raw_daily))
    return points


def parse_naver_kospi_trend(data: Dict[str, Any]) -> List[MacroMetricPoint]:
    """네이버 증권 코스피 투자자별 매매동향 JSON에서 외국인·기관 일간 순매수를 파싱한다."""
    if not isinstance(data, dict):
        return []
    biz = str(data.get("bizdate") or "")
    as_of = f"{biz[:4]}-{biz[4:6]}-{biz[6:8]}" if len(biz) == 8 and biz.isdigit() else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _num(key: str) -> Optional[float]:
        raw = str(data.get(key) or "").replace(",", "").replace("+", "").strip()
        if not raw:
            return None
        try:
            v = float(raw)
            return v if math.isfinite(v) else None
        except ValueError:
            return None

    points: List[MacroMetricPoint] = []
    fgn = _num("foreignValue")
    inst = _num("institutionalValue")
    if fgn is not None:
        points.append(
            MacroMetricPoint(
                series_id="KR_KOSPI_FOREIGN_NET",
                name="코스피 외국인 일간 순매수",
                region="KR",
                category="INTERNALS",
                horizon="COINCIDENT",
                source="naver",
                source_tier=1,
                value=round(fgn, 1),
                unit="억원",
                as_of_date=as_of,
                signal="POSITIVE" if fgn >= 3000 else "DANGER" if fgn <= -5000 else "WARNING" if fgn <= -2000 else "NEUTRAL",
                note="한국 증시 방향성 핵심 외인 수급",
            )
        )
    if inst is not None:
        points.append(
            MacroMetricPoint(
                series_id="KR_KOSPI_INST_NET",
                name="코스피 기관 일간 순매수",
                region="KR",
                category="INTERNALS",
                horizon="COINCIDENT",
                source="naver",
                source_tier=1,
                value=round(inst, 1),
                unit="억원",
                as_of_date=as_of,
                signal="POSITIVE" if inst >= 2500 else "WARNING" if inst <= -2500 else "NEUTRAL",
                note="국내 기관 코스피 현물 수급",
            )
        )
    return points


async def collect_kr_investor_flows() -> List[MacroMetricPoint]:
    """네이버 금융 모바일 API로 코스피 외국인/기관 당일 순매수 수급을 수집한다."""
    url = "https://m.stock.naver.com/api/index/KOSPI/trend"
    async with aiohttp.ClientSession() as session:
        data = await fetch_with_retry(
            session,
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout_sec=10.0,
            max_attempts=2,
            expect_json=True,
            label="naver_kospi_trend",
        )
    return parse_naver_kospi_trend(data)


async def collect_bok_ecos_metrics() -> List[MacroMetricPoint]:
    """하위 호환 진입점: BOK_ECOS_API_KEY가 있으면 ECOS 핵심 거시 + 월간 수출을 수집한다."""
    if not resolve_war_room_api_key("BOK_ECOS_API_KEY"):
        return []
    try:
        return await _collect_ecos_specs(BOK_ECOS_SPECS)
    except Exception:
        return []


async def collect_kr_macro_resilient() -> Tuple[List[MacroMetricPoint], List[FallbackChainResult]]:
    """전문 API 우선 + 실패 시 하위 공식/프록시 폴백 체인으로 한국 거시·수출·시장금리·수급 지표를 수집한다."""
    export_task = execute_fallback_chain(
        "KR_EXPORT",
        [
            ProviderSpec(
                name="관세청 10일 잠정치 API",
                source_code="customs",
                is_fallback=False,
                fetcher=collect_customs_trade_metrics,
            ),
            ProviderSpec(
                name="한국은행 ECOS 월간 수출",
                source_code="bok_ecos",
                is_fallback=False,
                fetcher=lambda: _collect_ecos_specs([BOK_ECOS_EXPORT_SPEC]),
            ),
        ],
    )

    kr_macro_task = execute_fallback_chain(
        "KR_MACRO",
        [
            ProviderSpec(
                name="한국은행 ECOS 공식 거시 (물가·BSI·CCSI·M2·GDP)",
                source_code="bok_ecos",
                is_fallback=False,
                fetcher=lambda: _collect_ecos_specs(BOK_ECOS_CORE_SPECS),
            ),
        ],
    )

    kr_rates_task = execute_fallback_chain(
        "KR_DAILY_RATES",
        [
            ProviderSpec(
                name="한국은행 ECOS 일별 시장금리·신용/PF 스프레드",
                source_code="bok_ecos",
                is_fallback=False,
                fetcher=lambda: _collect_ecos_specs(BOK_ECOS_DAILY_RATE_SPECS),
            ),
        ],
    )

    kr_flow_task = execute_fallback_chain(
        "KR_INVESTOR_FLOWS",
        [
            ProviderSpec(
                name="네이버 금융 코스피 외인·기관 수급",
                source_code="naver",
                is_fallback=False,
                fetcher=collect_kr_investor_flows,
            ),
        ],
    )

    results = await asyncio.gather(export_task, kr_macro_task, kr_rates_task, kr_flow_task, return_exceptions=True)
    chains: List[FallbackChainResult] = [r for r in results if isinstance(r, FallbackChainResult)]
    merged: List[MacroMetricPoint] = []
    for c in chains:
        merged.extend(c.items)
    return merged, chains


async def collect_kr_macro_and_customs() -> List[MacroMetricPoint]:
    """기존 호출 호환 래퍼 (resilient 체인의 수집 지표만 반환)."""
    pts, _ = await collect_kr_macro_resilient()
    return pts


async def collect_dart_corporate_events() -> List[Dict[str, Any]]:
    """DART_API_KEY가 설정된 경우 최근 7일간 국내 상장사(코스피·코스닥) 주요 거버넌스 공시를 재시도 수집한다."""
    api_key = resolve_war_room_api_key("DART_API_KEY")
    if not api_key:
        return []

    now = datetime.now()
    bgn_de = (now - timedelta(days=7)).strftime("%Y%m%d")
    end_de = now.strftime("%Y%m%d")
    url = (
        f"https://opendart.fss.or.kr/api/list.json?crtfc_key={api_key}"
        f"&bgn_de={bgn_de}&end_de={end_de}&pblntf_ty=B&page_count=50"
    )
    high_risk_keywords = ("횡령", "배임", "거래정지", "부도", "회생", "영업정지", "파산", "리콜", "소송")
    medium_risk_keywords = ("유상증자",)
    events: List[Dict[str, Any]] = []
    seen_corp_topic: set[Tuple[str, str]] = set()

    def _validate_dart(data: Any) -> None:
        if not isinstance(data, dict):
            raise TransientAPIError("DART JSON 형식 오류")
        st = str(data.get("status") or "")
        if st in ("000", "013"):  # 000=정상, 013=조회된 데이터 없음
            return
        if st in ("010", "011"):  # 미등록/사용 불가 키
            raise PermanentAPIError(f"DART 인증 오류 ({st}: {data.get('message')})")
        raise TransientAPIError(f"DART 일시 오류 ({st}: {data.get('message')})")

    try:
        async with aiohttp.ClientSession() as session:
            data = await fetch_with_retry(
                session,
                url,
                timeout_sec=12.0,
                max_attempts=3,
                expect_json=True,
                validator=_validate_dart,
                label="open_dart_list",
            )
        if data.get("status") != "000":
            return []
        for item in data.get("list") or []:
            corp_cls = str(item.get("corp_cls") or "").strip().upper()
            stock_code = str(item.get("stock_code") or "").strip()
            if corp_cls not in ("Y", "K") or not stock_code:
                continue

            report_nm = str(item.get("report_nm") or "")
            is_high = any(kw in report_nm for kw in high_risk_keywords)
            is_med = any(kw in report_nm for kw in medium_risk_keywords)
            if not (is_high or is_med):
                continue

            clean_topic = re.sub(r"\[[^\]]+\]", "", report_nm).strip()
            dedupe_key = (stock_code, clean_topic)
            if dedupe_key in seen_corp_topic:
                continue
            seen_corp_topic.add(dedupe_key)

            corp = str(item.get("corp_name") or "")
            rcept_no = str(item.get("rcept_no") or "")
            mkt_label = "코스피" if corp_cls == "Y" else "코스닥"
            events.append(
                {
                    "event_id": f"dart:{stock_code}:{rcept_no}",
                    "domain": "CORPORATE_SCANDAL",
                    "title": f"[DART {mkt_label}] {corp}({stock_code}) — {report_nm}",
                    "summary": f"{mkt_label} 상장사 주요사항보고서 접수 ({item.get('rcept_dt', '')})",
                    "source": "금융감독원 Open DART",
                    "source_tier": 0,
                    "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}",
                    "published_at": now.timestamp(),
                    "severity_score": 82 if is_high else 58,
                    "affected_symbols": [stock_code],
                }
            )
            if len(events) >= 10:
                break
    except Exception as e:
        logger.warning(f"[war_room] DART 주요공시 수집 실패(스킵): {e}")
    return events
