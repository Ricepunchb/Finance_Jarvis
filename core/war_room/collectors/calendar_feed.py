# core/war_room/collectors/calendar_feed.py
"""미래전략실 이벤트 캘린더 수집기 (거시 정기 일정 + yfinance 대표 실적 + 선택적 Finnhub 컨센서스).

API 키 없이도 FOMC·한국 금통위·미국 CPI·고용보고서(NFP)·Core PCE 정기 일정과
글로벌 대표 기업 실적 발표일을 자동으로 생성하고, 각 이벤트별 3대 시나리오(상회/부합/하회)
대응 가이드를 제공한다. `FINNHUB_API_KEY`가 있으면 월가 예상치(컨센서스)를 자동 보강한다.
"""
from __future__ import annotations

import asyncio
import calendar
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from core.war_room.api_keys import resolve_war_room_api_key

logger = logging.getLogger(__name__)

_WATCHED_US_RELEASES = (
    (re.compile(r"\b(?:philadelphia|philly)\s+fed\b.*\b(?:manufacturing|business outlook|business index)\b", re.I), "GROWTH"),
    (re.compile(r"\bretail sales\b", re.I), "GROWTH"),
    (re.compile(r"\b(?:ppi|producer pric(?:e|es))\b|\bmichigan\b.*\binflation\b", re.I), "INFLATION"),
    (re.compile(r"\binitial\b.*\bclaims\b", re.I), "LABOR"),
)

# 대표 실적 발표일 추적 대상 (미국 빅테크 + 국내 대표 반도체)
CALENDAR_EARNINGS_TICKERS: Tuple[Tuple[str, str, str], ...] = (
    ("NVDA", "엔비디아 (NVDA)", "US"),
    ("MSFT", "마이크로소프트 (MSFT)", "US"),
    ("AAPL", "애플 (AAPL)", "US"),
    ("AMZN", "아마존 (AMZN)", "US"),
    ("META", "메타 (META)", "US"),
    ("GOOGL", "알파벳 (GOOGL)", "US"),
    ("TSLA", "테슬라 (TSLA)", "US"),
    ("AVGO", "브로드컴 (AVGO)", "US"),
    ("TSM", "TSMC (TSM)", "GLOBAL"),
    ("005930.KS", "삼성전자", "KR"),
    ("000660.KS", "SK하이닉스", "KR"),
)

# 연준 FOMC 주요 정례회의 종료일 (발표일 기준 — 공식 연준 캘린더)
KNOWN_FOMC_DATES: Tuple[str, ...] = (
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-16",
    "2027-07-28", "2027-09-22", "2027-11-03", "2027-12-15",
)

# 한국은행 금융통화위원회 통화정책방향 결정회의 일정 (매년 1·2·4·5·7·8·10·11월 목요일 근사)
KNOWN_BOK_MONTHS: Tuple[int, ...] = (1, 2, 4, 5, 7, 8, 10, 11)

SCENARIO_TEMPLATES: Dict[str, Dict[str, str]] = {
    "FOMC": {
        "hot": "매파적 동결/점도표 상향 → 미 10년물 금리·달러 급등, 성장주 밸류에이션 압박 및 방어 비중 점검",
        "inline": "시장 컨센서스 부합 → 불확실성 해소, 연준 기자회견 톤(고용 vs 물가 우선순위)에 따라 방향성 결정",
        "cool": "비둘기파적 인하/완화 시사 → 유동성 우호·실질금리 하락, 반도체·성장 코어 및 신흥국 수급 개선",
    },
    "BOK": {
        "hot": "매파적 금리 동결/환율 경계 강조 → 원/달러 안정 시도, 국내 내수·성장주 단기 숨고르기",
        "inline": "예상 부합 결정 → 외국인 선물 수급 및 미 연준 금리차 변화 주시",
        "cool": "금리 인하/경기 부양 시사 → 국내 채권·배당·금융 우호, 단 원화 약세(환율 급등) 동반 여부 경계",
    },
    "CPI": {
        "hot": "컨센서스 상회(끈적한 물가) → 금리 인하 후퇴·국채금리 급등, 에너지/원자재 제외 성장주 단기 조정",
        "inline": "예상 부합 → 디스인플레이션 경로 유지 확인, 실적·펀더멘털 장세 복귀",
        "cool": "컨센서스 하회(물가 둔화) → 골디락스 강화·장기금리 안정, 미국 기술주·국내 수출주 우호",
    },
    "NFP": {
        "hot": "고용 서프라이즈 + 임금 급등 → 경기 견조하나 금리 부담 재부각 (Good News is Bad News 점검)",
        "inline": "완만한 둔화(적정 고용) → 연착륙·골디락스 최적 시나리오",
        "cool": "고용 급랭 + 실업률 급등 → 경기침체 공포 부각, 하이일드 스프레드 동반 확대 시 방어 전환 점검",
    },
    "PCE": {
        "hot": "연준 핵심 물가 재상승 → FOMC 매파 전환 경계, 단기채/현금 쉴드 우위",
        "inline": "연준 목표 경로 부합 → 시장 중립~완만 우호",
        "cool": "근원 PCE 안정 → 연준 완화 여력 확대, 위험자산 전반 우호",
    },
    "EARNINGS": {
        "hot": "매출·EPS Beat + Forward 가이던스 상향 → 섹터 동반 리레이팅 및 실적 장세 연장",
        "inline": "컨센서스 부합 → 선반영 차익매물 소화 후 CapEx/마진율 세부 항목에 따라 차별화",
        "cool": "가이던스 하향/CapEx 둔화 → 밸류체인 연쇄 조정 경계 (2차 나비효과 점검)",
    },
}


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    """해당 연월의 n번째 요일(0=월..6=일) 날짜를 반환한다."""
    first_wd, days_in_month = calendar.monthrange(year, month)
    day = 1 + (weekday - first_wd) % 7 + (nth - 1) * 7
    day = min(day, days_in_month)
    return date(year, month, day)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """해당 연월의 마지막 요일 날짜를 반환한다."""
    _, days_in_month = calendar.monthrange(year, month)
    d = date(year, month, days_in_month)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def build_recurring_macro_calendar(anchor_date: Optional[date] = None, months_ahead: int = 3) -> List[Dict[str, Any]]:
    """API 키 없이도 동작하는 향후 3개월 공식 거시 이벤트 일정을 생성한다."""
    today = anchor_date or date.today()
    start_window = today - timedelta(days=7)
    end_window = today + timedelta(days=months_ahead * 31)
    events: List[Dict[str, Any]] = []

    # 1. FOMC 정례회의
    for d_str in KNOWN_FOMC_DATES:
        d = date.fromisoformat(d_str)
        if start_window <= d <= end_window:
            events.append(
                {
                    "event_key": f"fomc:{d_str}",
                    "event_date": d_str,
                    "event_time_kst": "익일 03:00~04:00 KST",
                    "region": "US",
                    "category": "CENTRAL_BANK",
                    "title": "미국 연준 FOMC 기준금리 결정 & 기자회견",
                    "importance": "HIGH",
                    "scenarios": SCENARIO_TEMPLATES["FOMC"],
                    "source": "fed_schedule",
                }
            )

    # 2. 월별 반복 거시 지표 (NFP 첫째 금요일, CPI 둘째 수요일 근사, Core PCE 마지막 금요일, 금통위)
    from core.utils.us_calendar import is_us_trading_day

    y, m = today.year, today.month
    for offset in range(-1, months_ahead + 2):
        total_m = (y * 12 + (m - 1)) + offset
        ty, tm = divmod(total_m, 12)
        tm += 1
        ym_tag = f"{ty}-{tm:02d}"

        # 미국 비농업고용(NFP): 매월 첫째 금요일 (신정 등 미국 휴장일이면 다음 주 금요일로 이연)
        nfp_d = _nth_weekday(ty, tm, 4, 1)
        if not is_us_trading_day(nfp_d):
            nfp_d += timedelta(days=7)
        if start_window <= nfp_d <= end_window:
            events.append(
                {
                    "event_key": f"us_nfp:{ym_tag}",
                    "event_date": nfp_d.isoformat(),
                    "event_time_kst": "21:30~22:30 KST",
                    "region": "US",
                    "category": "LABOR",
                    "title": "미국 비농업고용(NFP) & 실업률 발표",
                    "importance": "HIGH",
                    "scenarios": SCENARIO_TEMPLATES["NFP"],
                    "source": "bls_schedule",
                }
            )

        # 미국 CPI: 매월 둘째 주 수요일 근사 (10~15일 사이, 휴장일 시 익영업일)
        cpi_d = _nth_weekday(ty, tm, 2, 2)
        if cpi_d.day < 10:
            cpi_d += timedelta(days=7)
        while not is_us_trading_day(cpi_d):
            cpi_d += timedelta(days=1)
        if start_window <= cpi_d <= end_window:
            events.append(
                {
                    "event_key": f"us_cpi:{ym_tag}",
                    "event_date": cpi_d.isoformat(),
                    "event_time_kst": "21:30~22:30 KST",
                    "region": "US",
                    "category": "INFLATION",
                    "title": "미국 소비자물가지수 (CPI / Core CPI) 발표",
                    "importance": "HIGH",
                    "scenarios": SCENARIO_TEMPLATES["CPI"],
                    "source": "bls_schedule",
                }
            )

        # 미국 Core PCE: 매월 마지막 금요일 (성탄절 등 휴장일 시 직전 영업일로 순연)
        pce_d = _last_weekday(ty, tm, 4)
        while not is_us_trading_day(pce_d):
            pce_d -= timedelta(days=1)
        if start_window <= pce_d <= end_window:
            events.append(
                {
                    "event_key": f"us_pce:{ym_tag}",
                    "event_date": pce_d.isoformat(),
                    "event_time_kst": "21:30~22:30 KST",
                    "region": "US",
                    "category": "INFLATION",
                    "title": "미국 근원 PCE 물가지수 발표 (연준 최우선 물가지표)",
                    "importance": "HIGH",
                    "scenarios": SCENARIO_TEMPLATES["PCE"],
                    "source": "bea_schedule",
                }
            )

        # 한국은행 금융통화위원회 (정례 월 둘째~넷째 목요일)
        if tm in KNOWN_BOK_MONTHS:
            bok_d = _nth_weekday(ty, tm, 3, 3 if tm in (1, 4, 7, 10) else 4)
            if start_window <= bok_d <= end_window:
                events.append(
                    {
                        "event_key": f"kr_bok:{ym_tag}",
                        "event_date": bok_d.isoformat(),
                        "event_time_kst": "10:00 KST",
                        "region": "KR",
                        "category": "CENTRAL_BANK",
                        "title": "한국은행 금융통화위원회 기준금리 결정",
                        "importance": "HIGH",
                        "scenarios": SCENARIO_TEMPLATES["BOK"],
                        "source": "bok_schedule",
                    }
                )

    return events


def _collect_yfinance_earnings_calendar_sync(anchor_date: Optional[date] = None) -> List[Dict[str, Any]]:
    """yfinance로 글로벌·국내 대표주 예정 실적 발표일을 조회한다."""
    import yfinance as yf

    today = anchor_date or date.today()
    start_w = today - timedelta(days=5)
    end_w = today + timedelta(days=90)
    out: List[Dict[str, Any]] = []

    for ticker, label, region in CALENDAR_EARNINGS_TICKERS:
        try:
            cal = getattr(yf.Ticker(ticker), "calendar", None)
            if not isinstance(cal, dict):
                continue
            raw_dates = cal.get("Earnings Date")
            if not raw_dates:
                continue
            first_d = raw_dates[0] if isinstance(raw_dates, (list, tuple)) else raw_dates
            if hasattr(first_d, "date"):
                ev_d = first_d.date()
            elif isinstance(first_d, date):
                ev_d = first_d
            else:
                ev_d = date.fromisoformat(str(first_d)[:10])

            if not (start_w <= ev_d <= end_w):
                continue

            eps_est = cal.get("Earnings Average")
            rev_est = cal.get("Revenue Average")
            cons_parts = []
            if eps_est is not None:
                cons_parts.append(f"EPS 예상 {float(eps_est):.2f}")
            if rev_est is not None and float(rev_est) > 0:
                cons_parts.append(f"매출 예상 ${float(rev_est)/1e9:.1f}B" if region != "KR" else f"매출 예상 {float(rev_est)/1e12:.1f}조")

            out.append(
                {
                    "event_key": f"earn:{ticker}:{ev_d.isoformat()}",
                    "event_date": ev_d.isoformat(),
                    "event_time_kst": "장 마감 후 / 장전",
                    "region": region,
                    "category": "EARNINGS",
                    "title": f"{label} 분기 실적 발표",
                    "importance": "HIGH" if ticker in ("NVDA", "MSFT", "AAPL", "005930.KS", "000660.KS") else "MEDIUM",
                    "consensus_value": " / ".join(cons_parts),
                    "scenarios": SCENARIO_TEMPLATES["EARNINGS"],
                    "source": "yfinance",
                }
            )
        except Exception:
            continue
    return out


async def _collect_finnhub_macro_calendar(health: Optional[dict] = None) -> List[Dict[str, Any]]:
    """FINNHUB_API_KEY가 설정된 경우 월가 예상치(컨센서스)가 포함된 거시 일정을 보강한다."""
    health = {} if health is None else health
    health["status"] = "missing_key"
    api_key = resolve_war_room_api_key("FINNHUB_API_KEY")
    if not api_key:
        return []

    health["status"] = "error"
    today = date.today()
    from_d = (today - timedelta(days=7)).isoformat()
    to_d = (today + timedelta(days=30)).isoformat()
    url = f"https://finnhub.io/api/v1/calendar/economic?from={from_d}&to={to_d}"
    events: List[Dict[str, Any]] = []
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url, headers={"X-Finnhub-Token": api_key}, timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status != 200:
                    health["status"] = f"HTTP {resp.status}"
                    logger.warning("[war_room] Finnhub 거시 캘린더 HTTP %s", resp.status)
                    return []
                data = await resp.json(content_type=None)
                if not isinstance(data.get("economicCalendar"), list):
                    return []
                for item in data["economicCalendar"]:
                    country = str(item.get("country") or "").upper()
                    if country not in ("US", "KR", "JP", "EU", "CN"):
                        continue
                    ev_name = str(item.get("event") or "").strip()
                    if not ev_name:
                        continue
                    watched_category = None
                    if country == "US":
                        watched_category = next(
                            (category for pattern, category in _WATCHED_US_RELEASES if pattern.search(ev_name)), None,
                        )
                    is_high = str(item.get("impact") or "").lower() == "high"
                    if not (is_high or watched_category):
                        continue
                    ev_time = str(item.get("time") or "")
                    ev_date = ev_time[:10] if len(ev_time) >= 10 else today.isoformat()
                    key_prefix = f"finnhub:{country}:{ev_date}:"
                    legacy_key = key_prefix + ev_name[:30]
                    ev_lower = ev_name.lower()
                    is_price_release = "cpi" in ev_lower or "pce" in ev_lower
                    is_central_bank = any(
                        kw in ev_lower
                        for kw in ("fomc", "federal reserve", "fed interest", "fed rate", "boj", "ecb", "bok", "bank of korea")
                    )
                    category = watched_category or (
                        "INFLATION" if is_price_release else ("CENTRAL_BANK" if is_central_bank else "MACRO")
                    )
                    values = {
                        field: str(item[key]) if item.get(key) is not None else ""
                        for field, key in (("consensus_value", "estimate"), ("previous_value", "prev"), ("actual_value", "actual"))
                    }
                    events.append(
                        {
                            "event_key": key_prefix + ev_name if watched_category else legacy_key,
                            "legacy_event_key": legacy_key,
                            "event_date": ev_date,
                            "event_time_kst": ev_time[11:16] + " UTC" if len(ev_time) >= 16 else "",
                            "region": "US" if country == "US" else "KR" if country == "KR" else "GLOBAL",
                            "category": category,
                            "title": f"[{country}] {ev_name}",
                            "importance": "HIGH" if is_high else "MEDIUM",
                            **values,
                            "scenarios": SCENARIO_TEMPLATES["CPI"] if (is_price_release or watched_category == "INFLATION") else {},
                            "source": "finnhub",
                        }
                    )
    except Exception:
        logger.warning("Finnhub 캘린더 조회 실패", exc_info=True)
    else:
        health["status"] = "ok" if events else "empty"
    return events


async def collect_calendar_events(*, include_earnings: bool = True, health: Optional[dict] = None) -> List[Dict[str, Any]]:
    """정기 거시 캘린더 + (선택)yfinance 실적 일정 + 선택적 Finnhub 컨센서스를 통합 반환한다."""
    base = build_recurring_macro_calendar()
    tasks: List[Any] = [_collect_finnhub_macro_calendar(health)]
    if include_earnings:
        tasks.append(asyncio.to_thread(_collect_yfinance_earnings_calendar_sync))
    results = await asyncio.gather(*tasks, return_exceptions=True)

    merged = list(base)
    for res in results:
        if isinstance(res, list):
            merged.extend(res)
    merged.sort(key=lambda e: (e.get("event_date", ""), e.get("importance", "Z")))
    return merged
