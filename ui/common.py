# ui/common.py
"""app.py(분석 대시보드)와 각 탭이 공유하는 API 호출/포맷터. 읽기 전용이라 api_get만 둔다.

pages/1_KIS_자동매매.py에도 같은 이름의 헬퍼가 있다 — 그쪽은 건드리지 않으므로 동작을 맞춰 둔 것이다
(실패 시 예외 대신 None, 호출부가 `or {}` 등으로 처리).
"""
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import requests
import streamlit as st

from core.config import settings

API_BASE = os.environ.get("JARVIS_API_BASE", f"http://127.0.0.1:{settings.API_PORT}")
KST = timezone(timedelta(hours=9))

REASON_LABELS = {
    "STOP_LOSS": "손절",
    "TRAILING_TAKE_PROFIT": "트레일링 익절",
    "TRAILING_BREAKEVEN_EXIT": "트레일링 본전보호",
    "swing_signal": "스윙 시그널",
    "band_ceiling_forced_trim": "밴드상한 강제축소",
    "onboarding_tranche": "분할 온보딩",
}
STATUS_LABELS = {
    "FILLED": "체결", "PARTIALLY_FILLED": "부분체결", "REJECTED": "거부", "CANCELLED": "취소",
    "NOT_SUBMITTED": "미전송", "SUBMITTED": "전송됨(미체결)", "PENDING": "대기", "UNKNOWN": "미확인",
}
MARKER_LABELS = {"executed": "체결", "rejected": "거부·취소", "not_submitted": "미전송", "pending": "미체결", "noop": "관망"}


def api_get(path: str, timeout: float = 20, **params) -> Optional[Any]:
    try:
        resp = requests.get(f"{API_BASE}{path}", params=params or None, timeout=timeout)
    except requests.RequestException:
        return None
    if resp.status_code >= 400:
        return None
    return resp.json()


def api_post(
    path: str,
    json_body: Optional[Any] = None,
    timeout: float = 60,
    **kwargs: Any,
) -> Optional[Any]:
    try:
        if json_body is not None and "json" not in kwargs:
            kwargs["json"] = json_body
        resp = requests.post(f"{API_BASE}{path}", timeout=timeout, **kwargs)
    except requests.RequestException as e:
        st.error(f"서버 요청 실패: {e}")
        return None
    if resp.status_code >= 400:
        try:
            err_detail = resp.json().get("detail", resp.text)
        except Exception:
            err_detail = resp.text
        st.error(f"오류: {err_detail}")
        return None
    return resp.json()


def api_delete(path: str, timeout: float = 20) -> Optional[Any]:
    try:
        resp = requests.delete(f"{API_BASE}{path}", timeout=timeout)
    except requests.RequestException:
        return None
    if resp.status_code >= 400:
        return None
    return resp.json()


def cached_get(path: str, ttl: float = 60, timeout: float = 180, fresh: bool = False, **params) -> Optional[Any]:
    """세션 단위 TTL 캐시. 실패(None)는 캐시하지 않아 다음 런에서 재시도한다.

    fresh=True면 캐시를 무시하고 서버에 refresh=true로 새로 받되, 결과는 같은 캐시 키에 저장한다.
    """
    store: Dict[str, Any] = st.session_state.setdefault("_api_cache", {})
    key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    hit = store.get(key)
    if not fresh and hit and time.time() - hit[0] < ttl:
        return hit[1]
    data = api_get(path, timeout=timeout, **({"refresh": "true"} if fresh else {}), **params)
    if data is not None:
        store[key] = (time.time(), data)
    return data


def clear_cache() -> None:
    st.session_state.pop("_api_cache", None)


def fmt_kst(ts: Optional[float], fmt: str = "%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(ts, tz=KST).strftime(fmt) if ts else "-"


def is_usd_account() -> bool:
    try:
        broker = getattr(settings, "BROKER", "kis").lower()
        pname = getattr(settings, "PROFILE_NAME", "").lower()
        return broker == "meritz" or pname == "meritz"
    except Exception:
        return False


def account_currency(data: Optional[Dict[str, Any]] = None) -> str:
    """API 응답의 currency 필드를 우선 사용하고, 없으면 현재 프로세스 프로필로 판별한다."""
    cur = (data or {}).get("currency")
    if isinstance(cur, str) and cur.upper() in ("USD", "KRW"):
        return cur.upper()
    return "USD" if is_usd_account() else "KRW"


def currency_unit(currency: Optional[str] = None) -> str:
    """표 컬럼 헤더·축 제목용 짧은 통화 표기 ('USD' 또는 '원')."""
    cur = (currency or account_currency()).upper()
    return "USD" if cur == "USD" else "원"


def currency_display_label(currency: Optional[str] = None) -> str:
    """헤더·안내용 통화 표기 ('USD ($)' 또는 'KRW (원)')."""
    cur = (currency or account_currency()).upper()
    return "USD ($)" if cur == "USD" else "KRW (원)"


def fmt_money(v: Optional[float], signed: bool = False, currency: Optional[str] = None) -> str:
    if v is None:
        return "-"
    cur = (currency or account_currency()).upper()
    if cur == "USD":
        if signed:
            sign = "+" if v > 0 else ("-" if v < 0 else "")
            return f"{sign}${abs(v):,.2f}"
        return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"
    return f"{v:+,.0f}원" if signed else f"{v:,.0f}원"


def fmt_krw(v: Optional[float], signed: bool = False, currency: Optional[str] = None) -> str:
    """호환용 통화 포맷터: 메리츠 해외 계좌는 USD($), 국내 KIS 계좌는 KRW(원)로 자동 포맷팅."""
    return fmt_money(v, signed=signed, currency=currency)


def fmt_usd(v: Optional[float], signed: bool = False) -> str:
    return fmt_money(v, signed=signed, currency="USD")


def plotly_money_hover(var: str = "y", signed: bool = False, currency: Optional[str] = None) -> str:
    """Plotly hovertemplate용 통화 포맷 문자열 (예: '%{y:+$,.2f}' 또는 '%{y:+,.0f}원')."""
    cur = (currency or account_currency()).upper()
    if cur == "USD":
        return f"%{{{var}:+$,.2f}}" if signed else f"%{{{var}:$,.2f}}"
    return f"%{{{var}:+,.0f}}원" if signed else f"%{{{var}:,.0f}}원"


def plotly_money_axis_kwargs(currency: Optional[str] = None) -> Dict[str, Any]:
    """Plotly 금액 축 포맷 옵션 (SI 축약 k/M 방지 및 원/$ 단위 명시, 음수 부호 정상화)."""
    cur = (currency or account_currency()).upper()
    if cur == "USD":
        return {"tickprefix": "", "ticksuffix": "", "tickformat": "$,.2f"}
    return {"tickprefix": "", "ticksuffix": "원", "tickformat": ",.0f"}


def number_col_money_format(signed: bool = False, currency: Optional[str] = None) -> str:
    """st.column_config.NumberColumn용 금액 포맷 문자열."""
    cur = (currency or account_currency()).upper()
    if cur == "USD":
        return "%+,.2f" if signed else "%,.2f"
    return "%+,.0f" if signed else "%,.0f"


def fmt_pct(v: Optional[float], signed: bool = False, digits: int = 2) -> str:
    """v는 비율(0.0123 → 1.23%)."""
    if v is None:
        return "-"
    return f"{v * 100:+.{digits}f}%" if signed else f"{v * 100:.{digits}f}%"


def symbol_label(symbol: str, names: Optional[Dict[str, str]]) -> str:
    cleaned = symbol
    if cleaned.startswith("00000A"):
        cleaned = cleaned[6:]
    elif cleaned.startswith("A") and len(cleaned) == 7 and cleaned[1:].isdigit():
        cleaned = cleaned[1:]

    name = (names or {}).get(cleaned) or (names or {}).get(symbol)
    return f"{name}({cleaned})" if name else symbol


def today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")
