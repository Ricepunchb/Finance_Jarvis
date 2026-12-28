# core/utils/us_calendar.py
"""미국 증시(NYSE/NASDAQ) 개장일 및 휴장일(연방 공휴일, 성금요일, 대체휴일) 판별 모듈."""
from datetime import date, datetime, time, timedelta
from typing import Optional, Set
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# 2024 ~ 2029년 NYSE / NASDAQ 정규장 휴장일 (YYYY-MM-DD 형식, 주말 제외 평일 휴장일)
US_MARKET_HOLIDAYS: Set[str] = {
    # 2024년
    "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27",
    "2024-06-19", "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25",
    # 2025년 (1/9 카터 대통령 국가 애도의 날 임시 휴장 포함)
    "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18",
    "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27",
    "2025-12-25",
    # 2026년
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    # 2027년
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    # 2028년
    "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
    "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
    # 2029년
    "2029-01-01", "2029-01-15", "2029-02-19", "2029-03-30", "2029-05-28",
    "2029-06-19", "2029-07-04", "2029-09-03", "2029-11-22", "2029-12-25",
}


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    """고정 공휴일의 NYSE 대체휴일(토->금, 일->월) 계산."""
    d = date(year, month, day)
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    back = (last.weekday() - weekday) % 7
    return last - timedelta(days=back)


def _good_friday(year: int) -> date:
    """Butcher's Gregorian Easter algorithm -> Good Friday (Easter - 2 days)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day) - timedelta(days=2)


def _is_us_holiday_rule(d: date) -> bool:
    """알고리즘 기반 NYSE/NASDAQ 정기 휴장일 방어선 (2030+ 연도 대비)."""
    y = d.year
    candidates = {
        _observed_fixed_holiday(y, 1, 1),    # New Year's Day
        _nth_weekday(y, 1, 0, 3),            # MLK Jr. Day (3rd Mon Jan)
        _nth_weekday(y, 2, 0, 3),            # Presidents' Day (3rd Mon Feb)
        _good_friday(y),                     # Good Friday
        _last_weekday(y, 5, 0),              # Memorial Day (last Mon May)
        _observed_fixed_holiday(y, 6, 19),   # Juneteenth
        _observed_fixed_holiday(y, 7, 4),    # Independence Day
        _nth_weekday(y, 9, 0, 1),            # Labor Day (1st Mon Sep)
        _nth_weekday(y, 11, 3, 4),           # Thanksgiving (4th Thu Nov)
        _observed_fixed_holiday(y, 12, 25),  # Christmas
    }
    # NYSE는 토요일 신정을 전년도 마지막 영업일로 앞당기지 않는다.
    return d in candidates


def is_us_trading_day(d: Optional[date] = None) -> bool:
    """주어진 날짜(기본값: 뉴욕 현지 오늘)가 미국 증시 정상 거래일인지 판별한다."""
    if d is None:
        d = datetime.now(tz=NY).date()

    if d.weekday() >= 5:
        return False

    if d.strftime("%Y-%m-%d") in US_MARKET_HOLIDAYS:
        return False

    if _is_us_holiday_rule(d):
        return False

    return True


def regular_close(day: date) -> time:
    """NYSE 공식 단축 거래일. https://www.nyse.com/trade/hours-calendars"""
    thanksgiving = _nth_weekday(day.year, 11, 3, 4)
    if day == thanksgiving + timedelta(days=1) or (day.month, day.day) in {(7, 3), (12, 24)}:
        return time(13)
    return time(16)


def add_us_trading_days(start: date, offset: int) -> date:
    """기준일 `start`로부터 미국 증시 거래일 기준 `offset`일 이동한 날짜를 반환한다.
    offset=0이면 거래일일 때 그대로, 휴장일이면 직후 거래일을 반환한다."""
    cur = start
    if offset == 0:
        while not is_us_trading_day(cur):
            cur += timedelta(days=1)
        return cur
    step = 1 if offset > 0 else -1
    remaining = abs(int(offset))
    while remaining > 0:
        cur += timedelta(days=step)
        if is_us_trading_day(cur):
            remaining -= 1
    return cur


def count_us_trading_days(start: date, end: date) -> int:
    """`start` 이후 `end`까지 남은 미국 증시 거래일 수를 반환한다.
    end == start면 0, end < start(기한 초과)면 -1을 반환한다."""
    if end == start:
        return 0
    if end < start:
        return -1
    count = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if is_us_trading_day(cur):
            count += 1
        cur += timedelta(days=1)
    return count


def is_us_market_open_now(dt: Optional[datetime] = None) -> bool:
    """현재 시각(뉴욕 현지)이 미국 정규장(단축장 반영, 주말·휴장일 제외)인지 확인."""
    if dt is None:
        now = datetime.now(tz=NY)
    elif dt.tzinfo is None:
        now = dt.replace(tzinfo=NY)
    else:
        now = dt.astimezone(NY)

    if not is_us_trading_day(now.date()):
        return False

    return time(9, 30) <= now.time() < regular_close(now.date())
