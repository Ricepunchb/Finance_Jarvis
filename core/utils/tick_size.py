# core/utils/tick_size.py
"""한국거래소(KRX) 주식/ETF 및 해외주식 호가 단위(Tick Size) 보정 모듈.

한국거래소 유가증권/코스닥 시장 업무규정 시행세칙:
[일반 주식 호가단위]
- 2,000원 미만: 1원
- 2,000원 이상 ~ 5,000원 미만: 5원
- 5,000원 이상 ~ 20,000원 미만: 10원
- 20,000원 이상 ~ 50,000원 미만: 50원
- 50,000원 이상 ~ 200,000원 미만: 100원
- 200,000원 이상 ~ 500,000원 미만: 500원
- 500,000원 이상: 1,000원

[상장지수펀드(ETF) / 상장지수증권(ETN) 호가단위]
- 2,000원 미만: 1원
- 2,000원 이상: 5원 (전 구간 5원 단일화)

[해외 주식 (미국)]
- 1달러 미만: 0.0001달러 또는 0.001달러 (소수점 4자리)
- 1달러 이상: 0.01달러 (센트 단위, 소수점 2자리)
"""
import json
import math
import sqlite3
from pathlib import Path
from typing import Optional, Set, Tuple, Union

_KOREAN_ETF_PREFIXES = (
    "KODEX", "TIGER", "KBSTAR", "RISE", "ACE", "SOL", "HANARO",
    "ARIRANG", "PLUS", "KOSEF", "KIWOOM", "TIMEFOLIO", "KINDEX", "WON",
)
_KNOWN_NUMERIC_KRX_ETFS: Set[str] = {
    "069500", "102110", "114800", "122630", "133690", "143850", "148020",
    "152100", "153130", "161510", "229200", "233740", "252670", "278530",
    "305720", "329200", "357870", "360750", "364980", "371460", "379800",
    "379810", "381170", "381180", "396500", "411060", "423160", "441680",
    "446720", "448290", "449450", "453810", "458730", "463250", "465580",
    "472150", "476800", "483280", "487240", "490600", "494420",
}
_ETF_MAP_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "etf_intelligence_map.json"
_ETF_JSON_CACHE: Tuple[float, Set[str]] = (0.0, set())
_DB_ETF_CACHE: Tuple[str, Set[str]] = ("", set())


def _is_etf_name(name: Optional[str]) -> bool:
    if not name:
        return False
    u = str(name).strip().upper()
    return any(u.startswith(p) for p in _KOREAN_ETF_PREFIXES) or "ETF" in u or "ETN" in u


def _load_json_krx_etfs() -> Set[str]:
    global _ETF_JSON_CACHE
    try:
        if not _ETF_MAP_FILE.exists():
            return set()
        mtime = _ETF_MAP_FILE.stat().st_mtime
        if _ETF_JSON_CACHE[0] == mtime:
            return _ETF_JSON_CACHE[1]
        data = json.loads(_ETF_MAP_FILE.read_text(encoding="utf-8"))
        syms = {
            str(k).strip().upper()
            for k in (data.keys() if isinstance(data, dict) else [])
            if len(str(k).strip()) == 6 and str(k).strip().isdigit()
        }
        _ETF_JSON_CACHE = (mtime, syms)
        return syms
    except Exception:
        return set()


def _load_db_krx_etfs() -> Set[str]:
    global _DB_ETF_CACHE
    try:
        from core.config import settings
        db_path = str(getattr(settings, "DB_PATH", "") or "")
        if not db_path or not Path(db_path).exists():
            return set()
        if _DB_ETF_CACHE[0] == db_path:
            return _DB_ETF_CACHE[1]
        conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True, timeout=0.5)
        try:
            rows = conn.execute("SELECT symbol, name FROM stock_master").fetchall()
        finally:
            conn.close()
        syms = {
            str(s).strip().upper()
            for s, n in rows
            if s and len(str(s).strip()) == 6 and _is_etf_name(n)
        }
        _DB_ETF_CACHE = (db_path, syms)
        return syms
    except Exception:
        return set()


def is_krx_etf(symbol: str, name: Optional[str] = None) -> bool:
    """KRX 종목코드가 ETF/ETN인지 판별 (문자 포함 코드, 이름 접두어, ETF 맵/stock_master 기반)."""
    if not symbol:
        return False
    sym = symbol.strip().upper()
    # 1. 종목코드에 알파벳이 들어간 경우 (예: 0040X0, 0000X0 등 합성/액티브 ETF/ETN)
    if len(sym) == 6 and any(c.isalpha() for c in sym) and any(c.isdigit() for c in sym):
        return True
    if any(c.isalpha() for c in sym) and len(sym) == 6:
        return True
    # 2. 종목명이 주어진 경우 ETF 브랜드/키워드 판별
    if _is_etf_name(name):
        return True
    # 3. 6자리 숫자 KRX ETF (정적 핵심셋 + etf_intelligence_map.json + stock_master)
    if len(sym) == 6 and sym.isdigit():
        if sym in _KNOWN_NUMERIC_KRX_ETFS:
            return True
        if sym in _load_json_krx_etfs():
            return True
        if sym in _load_db_krx_etfs():
            return True
    return False


def get_krx_tick_size(price: float, is_etf: bool = False) -> int:
    """가격 및 ETF 여부에 따른 KRX 최소 호가 단위(원) 반환."""
    p = max(0.0, float(price))
    if is_etf:
        if p < 2000.0:
            return 1
        return 5

    # 일반 주식 호가단위
    if p < 2000.0:
        return 1
    elif p < 5000.0:
        return 5
    elif p < 20000.0:
        return 10
    elif p < 50000.0:
        return 50
    elif p < 200000.0:
        return 100
    elif p < 500000.0:
        return 500
    else:
        return 1000


def adjust_to_tick_size(
    price: float,
    market: str = "domestic",
    is_etf: bool = False,
    side: str = "sell",
    round_mode: str = "nearest",
) -> Union[int, float]:
    """주문 가격을 거래소 호가 단위의 정수배로 보정합니다.

    Args:
        price: 원래 계산된 가격
        market: "domestic" | "overseas"
        is_etf: ETF 여부
        side: "buy" | "sell"
        round_mode: "nearest" (반올림), "floor" (내림), "ceil" (올림)
    """
    if price <= 0:
        return 0

    if market == "overseas":
        # 미국 주식: 1달러 이상 센트 단위 (0.01), 1달러 미만 4자리
        if price >= 1.0:
            return round(price, 2)
        return round(price, 4)

    # 국내 주식/ETF
    tick = get_krx_tick_size(price, is_etf=is_etf)
    p = float(price)

    if round_mode == "floor":
        adjusted = math.floor(p / tick) * tick
    elif round_mode == "ceil":
        adjusted = math.ceil(p / tick) * tick
    else:  # "nearest"
        adjusted = round(p / tick) * tick

    # 0원 이하 방지 (최소 1틱 보장)
    adjusted = max(tick, int(adjusted))
    return int(adjusted)

