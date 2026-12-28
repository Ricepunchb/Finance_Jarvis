# core/utils/krx_calendar.py
"""한국거래소(KRX) 개장일 및 휴장일(공휴일, 근로자의 날, 연말 폐장일 등) 판별 모듈.

한국거래소 증권시장 업무규정에 따른 휴장일:
1. 토요일, 일요일
2. 관공서의 공휴일에 관한 규정에 따른 공휴일 (대체공휴일 포함)
3. 근로자의 날 (5월 1일)
4. 연말 최종 매매일 다음 날 (통상 12월 31일, 31일이 주말이면 직전 평일)
"""
from datetime import date, datetime, timedelta
from typing import Optional, Set
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")

# 2024 ~ 2028년 한국거래소 확정/예정 증시 휴장일 (YYYY-MM-DD 형식, 주말 제외 평일 휴장일 목록)
KRX_HOLIDAYS: Set[str] = {
    # 2024년
    "2024-01-01", "2024-02-09", "2024-02-12", "2024-03-01", "2024-04-10",
    "2024-05-01", "2024-05-06", "2024-05-15", "2024-06-06", "2024-08-15",
    "2024-09-16", "2024-09-17", "2024-09-18", "2024-10-01", "2024-10-03",
    "2024-10-09", "2024-12-25", "2024-12-31",

    # 2025년
    "2025-01-01", "2025-01-27", "2025-01-28", "2025-01-29", "2025-01-30",
    "2025-03-03", "2025-05-01", "2025-05-05", "2025-05-06", "2025-06-06",
    "2025-08-15", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
    "2025-10-09", "2025-12-25", "2025-12-31",

    # 2026년
    "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18", "2026-03-02",
    "2026-05-01", "2026-05-05", "2026-05-25", "2026-06-03", "2026-08-17",
    "2026-09-24", "2026-09-25", "2026-10-05", "2026-10-09", "2026-12-25",
    "2026-12-31",

    # 2027년
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03",
    "2027-05-05", "2027-05-13", "2027-06-07", "2027-08-16", "2027-09-15",
    "2027-09-16", "2027-10-04", "2027-10-11", "2027-12-31",

    # 2028년
    "2028-01-03", "2028-01-26", "2028-01-27", "2028-03-01", "2028-05-01",
    "2028-05-02", "2028-05-05", "2028-06-06", "2028-08-15", "2028-10-02",
    "2028-10-03", "2028-10-04", "2028-10-09", "2028-12-25", "2028-12-29",
}


def is_krx_trading_day(d: Optional[date] = None) -> bool:
    """주어진 날짜(기본값: 오늘 KST)가 한국거래소 정상 거래일인지 판별."""
    if d is None:
        d = datetime.now(tz=KST).date()

    # 1. 주말(토, 일) 제외
    if d.weekday() >= 5:
        return False

    # 2. 증시 휴장일 목록 확인
    date_str = d.strftime("%Y-%m-%d")
    if date_str in KRX_HOLIDAYS:
        return False

    # 3. 고정 공휴일 기본 규칙 (목록 누락 시의 방어선)
    # 신정(1/1), 삼일절(3/1), 근로자의 날(5/1), 어린이날(5/5), 현충일(6/6),
    # 광복절(8/15), 개천절(10/3), 한글날(10/9), 성탄절(12/25), 연말 폐장일(12/31)
    if (d.month, d.day) in [
        (1, 1), (3, 1), (5, 1), (5, 5), (6, 6),
        (8, 15), (10, 3), (10, 9), (12, 25), (12, 31)
    ]:
        return False

    return True


def last_krx_trading_day(d: Optional[date] = None) -> date:
    """주어진 날짜(기본값: 오늘 KST)가 휴장일이면 직전 KRX 거래일을 반환한다.
    거래일이면 그대로 반환한다."""
    cur = d if d is not None else datetime.now(tz=KST).date()
    for _ in range(15):
        if is_krx_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return cur


def add_krx_trading_days(start: date, offset: int) -> date:
    """기준일 `start`로부터 KRX 거래일 기준 `offset`일 이동한 날짜를 반환한다.
    offset=0이면 거래일일 때 그대로, 휴장일이면 직후 거래일을 반환한다."""
    cur = start
    if offset == 0:
        while not is_krx_trading_day(cur):
            cur += timedelta(days=1)
        return cur
    step = 1 if offset > 0 else -1
    remaining = abs(int(offset))
    while remaining > 0:
        cur += timedelta(days=step)
        if is_krx_trading_day(cur):
            remaining -= 1
    return cur


def count_krx_trading_days(start: date, end: date) -> int:
    """`start` 이후 `end`까지 남은 KRX 거래일 수를 반환한다.
    end == start면 0, end < start(기한 초과)면 -1을 반환한다."""
    if end == start:
        return 0
    if end < start:
        return -1
    count = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if is_krx_trading_day(cur):
            count += 1
        cur += timedelta(days=1)
    return count


def is_krx_market_open_now(dt: Optional[datetime] = None) -> bool:
    """현재 시각(KST)이 KRX 정규장 개장 중(09:00 ~ 15:30, 공휴일 제외)인지 확인."""
    if dt is None:
        dt = datetime.now(tz=KST)
    else:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        else:
            dt = dt.astimezone(KST)

    # 거래일인지 확인
    if not is_krx_trading_day(dt.date()):
        return False

    # 정규장 매매시간: 09:00:00 ~ 15:30:00
    open_time = dt.replace(hour=9, minute=0, second=0, microsecond=0)
    close_time = dt.replace(hour=15, minute=30, second=0, microsecond=0)
    return open_time <= dt <= close_time

