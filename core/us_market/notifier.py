# core/us_market/notifier.py
"""텔레그램(Telegram) 모바일 푸시 발송 모듈.

허용된 텔레그램 이벤트 트리거 (4종):
1. REBALANCE     : 포트폴리오에 실제 리밸런싱이 일어날 때
2. TRADE_BUY     : 실제 매수 체결이 일어날 때
3. TRADE_SELL    : 실제 매도 체결이 일어날 때
4. NEWS_SURPRISE : 모니터링 중인 종목의 서프라이즈 뉴스가 포착될 때

그 외 30분 시그널 예고, 단순 리밸런싱 계획 권고 등은 텔레그램으로 발송하지 않는다.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")

# 허용된 텔레그램 알림 이벤트 트리거 4종 (매매/뉴스 이벤트; 운영 시스템 경보·War Room 브리핑은 별도 경로)
ALLOWED_TELEGRAM_TRIGGERS: Tuple[str, ...] = (
    "REBALANCE",
    "TRADE_BUY",
    "TRADE_SELL",
    "NEWS_SURPRISE",
)

# 동일 유형 LLM 크레딧/예산 경보 중복 발송 방지 (프로세스 내 1차 쿨다운)
_LAST_LLM_CREDIT_ALERT_SENT: Dict[str, float] = {}

# 동일 종목에 대한 동일 시그널 반복 발송 방지 (레거시 테스트 호환 참조용)
_ALERT_COOLDOWN_SEC = 3600
_LAST_ALERT_SENT: Dict[str, Tuple[str, float]] = {}  # symbol -> (action, timestamp)

# 동일 종목 뉴스 서프라이즈 반복 발송 방지 (쿨다운 3시간)
_NEWS_ALERT_COOLDOWN_SEC = 3600 * 3
_LAST_NEWS_ALERT_SENT: Dict[str, Tuple[str, float]] = {}  # symbol -> (topic_key, timestamp)

# 종목 코드 -> 종목명 메모리 캐시
_SYMBOL_NAME_CACHE: Dict[str, str] = {}
_STATIC_SEED_NAMES: Optional[Dict[str, str]] = None


from core.config import settings


def _load_static_symbol_names() -> Dict[str, str]:
    """로컬 JSON 시드(etf_intelligence_map.json, us_candidate_universe_seed.json)에서 종목명 매핑 로드."""
    global _STATIC_SEED_NAMES
    if _STATIC_SEED_NAMES is not None:
        return _STATIC_SEED_NAMES

    mapping: Dict[str, str] = {}
    root = Path(__file__).resolve().parent.parent.parent / "data"

    etf_path = root / "etf_intelligence_map.json"
    if etf_path.is_file():
        try:
            data = json.loads(etf_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for sym, info in data.items():
                    if isinstance(info, dict):
                        nm = (info.get("ko_name") or info.get("name") or "").strip()
                        if nm and nm.upper() != str(sym).strip().upper():
                            mapping[str(sym).strip().upper()] = nm
        except Exception:
            pass

    seed_path = root / "us_candidate_universe_seed.json"
    if seed_path.is_file():
        try:
            data = json.loads(seed_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        sym = str(item.get("symbol") or "").strip().upper()
                        nm = str(item.get("name") or "").strip()
                        if sym and nm and nm.upper() != sym and sym not in mapping:
                            mapping[sym] = nm
        except Exception:
            pass

    _STATIC_SEED_NAMES = mapping
    return mapping


def _lookup_symbol_name_in_dbs(symbol: str) -> Optional[str]:
    """현재 프로필 DB 및 로컬 jarvis_*.db(stock_master, us_news_watchlist, us_watchlist, candidate_universe)에서 종목명 조회."""
    clean_sym = symbol.strip().upper()
    candidate_dbs: List[Path] = []
    cur_db = Path(getattr(settings, "DB_PATH", "data/jarvis.db"))
    if cur_db.is_file():
        candidate_dbs.append(cur_db)
    data_dir = cur_db.parent if cur_db.parent.exists() else (Path(__file__).resolve().parent.parent.parent / "data")
    if data_dir.exists():
        for f in sorted(data_dir.glob("jarvis_*.db")):
            if f.name == Path(getattr(settings, "INTEL_DB_PATH", "jarvis_intel.db")).name:
                continue
            if f not in candidate_dbs:
                candidate_dbs.append(f)

    queries = (
        ("stock_master", "SELECT name FROM stock_master WHERE symbol = ? LIMIT 1"),
        ("us_news_watchlist", "SELECT name FROM us_news_watchlist WHERE symbol = ? LIMIT 1"),
        ("us_watchlist", "SELECT name FROM us_watchlist WHERE symbol = ? LIMIT 1"),
        ("candidate_universe", "SELECT name FROM candidate_universe WHERE symbol = ? LIMIT 1"),
    )

    for db_path in candidate_dbs:
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            cur = conn.cursor()
            tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for tbl, sql in queries:
                if tbl not in tables:
                    continue
                row = cur.execute(sql, (clean_sym,)).fetchone()
                if row and row[0]:
                    nm = str(row[0]).strip()
                    if nm and nm.upper() != clean_sym:
                        conn.close()
                        return nm
            conn.close()
        except Exception:
            continue
    return None


def resolve_symbol_name(
    symbol: str,
    explicit_name: Optional[str] = None,
    *,
    allow_network: bool = True,
) -> str:
    """종목 코드(예: 005930, WMT, SGOV)에 대응하는 사람이 읽기 쉬운 종목명을 조회한다."""
    clean_sym = (symbol or "").strip().upper()
    if not clean_sym:
        return ""

    if explicit_name:
        exp = str(explicit_name).strip()
        if exp and exp.upper() != clean_sym:
            _SYMBOL_NAME_CACHE[clean_sym] = exp
            return exp

    if clean_sym in _SYMBOL_NAME_CACHE:
        return _SYMBOL_NAME_CACHE[clean_sym]

    # 1. 로컬 프로필 DB 조회 (stock_master / us_news_watchlist / us_watchlist / candidate_universe)
    db_name = _lookup_symbol_name_in_dbs(clean_sym)
    if db_name:
        _SYMBOL_NAME_CACHE[clean_sym] = db_name
        return db_name

    # 2. 로컬 JSON 시드 조회 (ETF 맵 / 미국 후보군 시드)
    static_name = _load_static_symbol_names().get(clean_sym)
    if static_name:
        _SYMBOL_NAME_CACHE[clean_sym] = static_name
        return static_name

    # 3. 온라인 폴백 (네이버 자동완성 API; pytest 중에는 네트워크 호출 생략)
    if allow_network and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from core.utils.symbol_mapper import search_naver_symbol
            info = search_naver_symbol(clean_sym)
            if info and info.get("name"):
                nm = str(info["name"]).strip()
                if nm and nm.upper() != clean_sym:
                    _SYMBOL_NAME_CACHE[clean_sym] = nm
                    return nm
        except Exception:
            pass

    return ""


def format_symbol_with_name(
    symbol: str,
    explicit_name: Optional[str] = None,
    *,
    allow_network: bool = True,
) -> str:
    """'WMT (월마트)' 또는 '005930 (삼성전자)' 형식으로 코드와 종목명을 함께 포맷한다."""
    clean_sym = (symbol or "").strip().upper()
    if not clean_sym:
        return ""
    resolved = resolve_symbol_name(clean_sym, explicit_name=explicit_name, allow_network=allow_network)
    if resolved and resolved.upper() != clean_sym:
        return f"{clean_sym} ({resolved})"
    return clean_sym


def get_telegram_config() -> Tuple[Optional[str], Optional[str]]:
    """환경변수 또는 설정 파일에서 텔레그램 봇 토큰 및 채팅 ID 조회."""
    token = (
        getattr(settings, "TELEGRAM_BOT_TOKEN", None)
        or os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("TG_BOT_TOKEN")
    )
    chat_id = (
        getattr(settings, "TELEGRAM_CHAT_ID", None)
        or os.getenv("TELEGRAM_CHAT_ID")
        or os.getenv("TG_CHAT_ID")
    )

    # pytest 실행 중에는 루트 .env 실토큰 자동 탐색을 차단하여 테스트 중 실발송을 방지한다.
    if os.getenv("PYTEST_CURRENT_TEST"):
        return (token or None), (chat_id or None)

    # 프로필 파일에 누락된 경우 루트 .env 및 타 프로필 .env.*에서 탐색 (다계좌 공통 알림 보장)
    if not token or not chat_id:
        try:
            root = Path(__file__).resolve().parent.parent.parent
            candidate_files = [root / ".env"] + sorted(root.glob(".env.*"))
            for f in candidate_files:
                if f.name.endswith(".template") or not f.is_file():
                    continue
                lines = f.read_text(encoding="utf-8").splitlines()
                for line in lines:
                    line = line.strip()
                    if not token and line.startswith("TELEGRAM_BOT_TOKEN="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            token = val
                    if not chat_id and line.startswith("TELEGRAM_CHAT_ID="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            chat_id = val
                    if token and chat_id:
                        break
                if token and chat_id:
                    break
        except Exception:
            pass

    return (token or None), (chat_id or None)



def send_telegram_message_with_result(
    token: str,
    chat_id: str,
    text: str,
    parse_mode: str = "Markdown",
    timeout: int = 10,
) -> Tuple[bool, str]:
    """Telegram Bot API를 통한 단일 메시지 전송 및 결과/오류 메시지 반환."""
    if not token or not str(token).strip():
        return False, "봇 토큰(TELEGRAM_BOT_TOKEN)이 비어 있습니다."
    if not chat_id or not str(chat_id).strip():
        return False, "채팅 ID(TELEGRAM_CHAT_ID)가 비어 있습니다."
    if not text:
        return False, "메시지 내용이 비어 있습니다."

    url = f"https://api.telegram.org/bot{str(token).strip()}/sendMessage"
    payload: Dict[str, Any] = {
        "chat_id": str(chat_id).strip(),
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        resp = requests.post(url, json=payload, timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {}

        if resp.status_code == 200 and data.get("ok"):
            logger.info("텔레그램 알림 발송 성공")
            return True, "성공"

        err_desc = data.get("description", resp.text)
        logger.warning(f"텔레그램 알림 발송 실패: status={resp.status_code}, response={resp.text}")

        # 사용자 친화적 가이드 추가
        if "chat not found" in err_desc.lower():
            err_desc += " ➔ [원인 & 해결법]: 1) 스마트폰/PC 텔레그램에서 생성한 봇(@..._bot) 대화방에 들어가 하단의 [시작(Start)] 버튼(또는 /start)을 반드시 한 번 먼저 눌러주셔야 합니다. (봇은 먼저 말을 걸 수 없습니다) 2) Chat ID는 @아이디가 아닌 순수 숫자(예: 123456789)여야 합니다."
        elif "unauthorized" in err_desc.lower():
            err_desc += " ➔ [원인 & 해결법]: 봇 토큰(HTTP API Token)이 올바르지 않습니다. BotFather가 발급해 준 전체 토큰 문자열을 다시 확인해주세요."

        return False, err_desc
    except Exception as e:
        logger.warning(f"텔레그램 전송 중 네트워크 예외: {e}")
        return False, f"네트워크 통신 오류: {e}"


def send_telegram_message(
    token: str,
    chat_id: str,
    text: str,
    parse_mode: str = "Markdown",
    timeout: int = 10,
) -> bool:
    """Telegram Bot API를 통한 단일 메시지 전송 (동기 함수)."""
    ok, _ = send_telegram_message_with_result(token, chat_id, text, parse_mode, timeout)
    return ok


async def send_telegram_message_async(token: str, chat_id: str, text: str) -> Tuple[bool, str]:
    """비동기 텔레그램 메시지 발송."""
    return await asyncio.to_thread(send_telegram_message_with_result, token, chat_id, text)


def _clean_emojis(text: str) -> str:
    if not text:
        return ""
    # 불필요한 시각적 이모지 및 특수 구분선 제거
    cleaned = re.sub(r"[🚨🎯🔔⚠️ℹ️📌💵📊🟢🔴🟡📝⏰💡⚡🏢📈🤖]+", "", text)
    return cleaned.strip()


def format_signal_alert_message(signal_data: Dict[str, Any], market_status_str: str = "") -> str:
    """쓸데없는 이모지를 배제하고 종목명과 판정을 최우선으로 강조한 고가독성 텔레그램 메시지 서식."""
    sym = signal_data.get("symbol", "").upper()
    price = signal_data.get("price", 0.0)
    action = signal_data.get("combined_action", "HOLD")
    strength = int(signal_data.get("strength", 0.0) * 100)
    exit_trigger = signal_data.get("exit_trigger", "NONE")
    recommendation = _clean_emojis(signal_data.get("action_recommendation", ""))
    pnl_pct = signal_data.get("pnl_pct")

    now_kst = datetime.now(tz=KST).strftime("%m-%d %H:%M KST")

    # 1. 핵심 정보 (종목명 · 판정)
    if exit_trigger == "STOP_LOSS":
        action_name = "손절 (STOP LOSS)"
    elif exit_trigger == "TRAILING_TAKE_PROFIT":
        action_name = "익절 (TRAILING TP)"
    elif action == "BUY":
        action_name = "매수 (BUY)"
    elif action == "SELL":
        action_name = "매도 (SELL)"
    else:
        action_name = "관망 (HOLD)"

    # 헤더: 알림 배너 및 잠금화면에서 바로 핵심을 확인할 수 있도록 종목명과 판정 전면 배치
    lines = [
        f"[{sym}] {action_name}",
        "",
        f"• 현재가: ${price:,.2f}",
    ]

    # 2. 부차적 정보 정렬
    if pnl_pct is not None:
        lines.append(f"• 보유손익: {pnl_pct:+.2f}%")

    if exit_trigger == "NONE" and action in ("BUY", "SELL") and strength > 0:
        lines.append(f"• 시그널강도: {strength}%")

    if recommendation:
        lines.append(f"• 판단근거: {recommendation}")

    time_str = now_kst
    if market_status_str:
        time_str += f" ({market_status_str})"
    lines.append(f"• 기준시각: {time_str}")

    return "\n".join(lines)


async def notify_signal_if_needed(
    signal_data: Dict[str, Any],
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
    market_status_str: str = "",
    last_alert_key: Optional[str] = None,
    min_strength: Optional[float] = None,
) -> bool:
    """[비활성화] 30분 기술 시그널 예고는 허용된 텔레그램 이벤트 트리거(리밸런싱/실제매수/실제매도/서프라이즈뉴스)가 아니므로 발송하지 않는다."""
    sym = signal_data.get("symbol", "")
    logger.debug("30분 시그널 텔레그램 알림 비활성화 정책으로 발송 생략 (symbol=%s)", sym)
    return False


async def notify_news_surprise_if_needed(
    symbol: str,
    analysis: Any,
    company_name: str = "",
    sources: Optional[List[str]] = None,
    cluster_count: int = 1,
    published_ts: Optional[float] = None,
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
    threshold: int = 75,
    monitored_symbols: Optional[Iterable[str]] = None,
) -> Tuple[bool, str]:
    """모니터링 중인 종목의 Surprise 점수가 threshold(기본 75점) 이상일 때만 정갈한 텔레그램 알림을 발송."""
    sym_u = (symbol or "").strip().upper()
    if monitored_symbols is not None:
        monitored_set = {str(s).strip().upper() for s in monitored_symbols if s and str(s).strip()}
        if sym_u not in monitored_set:
            logger.info("'%s'는 현재 뉴스 모니터링 대상 종목이 아니므로 텔레그램 발송 생략", sym_u)
            return False, f"모니터링 대상 외 종목({sym_u})"

    effective_token, effective_chat_id = token, chat_id
    if not effective_token or not effective_chat_id:
        env_token, env_chat_id = get_telegram_config()
        effective_token = effective_token or env_token
        effective_chat_id = effective_chat_id or env_chat_id

    if not effective_token or not effective_chat_id:
        logger.warning("텔레그램 토큰 또는 Chat ID 미설정으로 뉴스 알림 발송 생략 (symbol=%s)", symbol)
        return False, "텔레그램 토큰 또는 Chat ID 미설정"

    score = getattr(analysis, "surprise_score", None)
    if score is None and isinstance(analysis, dict):
        score = analysis.get("surprise_score", 0)
    score = int(score or 0)

    if score < threshold:
        logger.info(f"'{symbol}' 서프라이즈 점수({score}점)가 임계값({threshold}점) 미만으로 텔레그램 발송 생략")
        return False, f"서프라이즈 점수({score}점)가 임계값({threshold}점) 미만"

    # 3시간 이내 동일 종목 중복 알림 방지 쿨다운
    now = time.time()
    rationale_str = str(getattr(analysis, "rationale", "") or company_name or "")
    topic_words = {w.lower() for w in re.findall(r"\b[A-Za-z]{3,}\b", rationale_str)}
    topic_key = "_".join(sorted(topic_words)[:4])

    if sym_u in _LAST_NEWS_ALERT_SENT:
        past_key, last_ts = _LAST_NEWS_ALERT_SENT[sym_u]
        elapsed = now - last_ts
        if elapsed < _NEWS_ALERT_COOLDOWN_SEC:
            logger.info(
                f"'{sym_u}' 최근 뉴스 알림 발송됨 ({int(elapsed / 60)}분 전) "
                f"➔ 텔레그램 중복 발송 생략 (3시간 쿨다운)"
            )
            return False, f"최근 {int(elapsed / 60)}분 전 알림 발송됨 (3시간 쿨다운)"

    from core.us_market.surprise import format_news_surprise_telegram_message

    def _build_and_send() -> Tuple[bool, str]:
        resolved_company_name = resolve_symbol_name(sym_u, explicit_name=company_name)
        msg = format_news_surprise_telegram_message(
            symbol=symbol,
            company_name=resolved_company_name,
            analysis=analysis,
            sources=sources or [],
            cluster_count=cluster_count,
            published_ts=published_ts,
        )
        # 이모지 배제 및 특수기호 깨짐 방지를 위해 parse_mode="" (Plain Text) 전송
        return send_telegram_message_with_result(
            effective_token,
            effective_chat_id,
            msg,
            parse_mode="",
        )

    ok, desc = await asyncio.to_thread(_build_and_send)
    if ok:
        _LAST_NEWS_ALERT_SENT[sym_u] = (topic_key, now)
    return ok, desc


def format_trade_fill_telegram_message(
    *,
    side: str,
    symbol: str,
    qty: float,
    price: float,
    market: str = "domestic",
    symbol_name: Optional[str] = None,
    profile: Optional[str] = None,
    reason: str = "",
    order_no: str = "",
    filled_ts: Optional[float] = None,
) -> str:
    """실제 매수/매도 체결 발생 시 발송하는 정갈한 텔레그램 메시지 포맷."""
    side_l = (side or "").strip().lower()
    if side_l == "buy":
        header = "[실제 매수 체결]"
    elif side_l == "sell":
        header = "[실제 매도 체결]"
    else:
        header = f"[매매 체결 ({side_l.upper()})]"

    now_kst = datetime.fromtimestamp(filled_ts or time.time(), tz=KST).strftime("%m-%d %H:%M KST")
    is_overseas = str(market or "domestic").lower() == "overseas"
    amt = float(qty) * float(price)
    if is_overseas:
        price_str = f"${price:,.2f}"
        amt_str = f"${amt:,.2f}"
    else:
        price_str = f"{price:,.0f}원"
        amt_str = f"{amt:,.0f}원"

    qty_str = f"{int(qty)}주" if float(qty).is_integer() else f"{qty:,.4f}주"
    prof_label = (profile or getattr(settings, "PROFILE_NAME", "") or "default").upper()
    symbol_display = format_symbol_with_name(symbol, explicit_name=symbol_name)

    lines = [
        header,
        f"- 계좌 프로필: {prof_label} ({'해외' if is_overseas else '국내'})",
        f"- 대상 종목: {symbol_display}",
        f"- 체결 수량: {qty_str}",
        f"- 체결 단가: {price_str}",
        f"- 체결 금액: {amt_str}",
    ]
    if order_no:
        lines.append(f"- 주문 번호: {order_no}")
    if reason:
        lines.append(f"- 체결 사유: {_clean_emojis(reason)}")
    lines.append(f"- 체결 시각: {now_kst}")
    return "\n".join(lines)


async def notify_trade_fill(
    *,
    side: str,
    symbol: str,
    qty: float,
    price: float,
    market: str = "domestic",
    symbol_name: Optional[str] = None,
    profile: Optional[str] = None,
    reason: str = "",
    order_no: str = "",
    filled_ts: Optional[float] = None,
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> Tuple[bool, str]:
    """실제 매수(TRADE_BUY) 또는 실제 매도(TRADE_SELL) 체결 시 텔레그램 알림을 발송한다."""
    side_l = (side or "").strip().lower()
    if side_l not in ("buy", "sell"):
        return False, f"지원하지 않는 매매 방향: {side}"
    if float(qty or 0) <= 0:
        return False, "체결 수량이 0 이하"

    # 가상/시뮬레이션 주문(SHADOW_*, SIM_*)은 실제 체결이 아니므로 제외
    odno_u = str(order_no or "").strip().upper()
    if odno_u.startswith("SHADOW_") or odno_u.startswith("SIM_"):
        logger.debug("가상 체결(%s)은 실제 매매 알림에서 제외", odno_u)
        return False, "가상 체결 제외"

    effective_token, effective_chat_id = token, chat_id
    if not effective_token or not effective_chat_id:
        env_token, env_chat_id = get_telegram_config()
        effective_token = effective_token or env_token
        effective_chat_id = effective_chat_id or env_chat_id

    if not effective_token or not effective_chat_id:
        logger.debug("텔레그램 미설정으로 체결 알림 생략 (symbol=%s, side=%s)", symbol, side_l)
        return False, "텔레그램 토큰 또는 Chat ID 미설정"

    def _build_and_send() -> Tuple[bool, str]:
        msg = format_trade_fill_telegram_message(
            side=side_l,
            symbol=symbol,
            qty=qty,
            price=price,
            market=market,
            symbol_name=symbol_name,
            profile=profile,
            reason=reason,
            order_no=order_no,
            filled_ts=filled_ts,
        )
        return send_telegram_message_with_result(
            effective_token,
            effective_chat_id,
            msg,
            parse_mode="",
        )

    return await asyncio.to_thread(_build_and_send)


def format_rebalance_event_telegram_message(
    *,
    title: str,
    summary: str = "",
    weights: Optional[Dict[str, float]] = None,
    executed_orders: Optional[List[Dict[str, Any]]] = None,
    symbol_names: Optional[Dict[str, str]] = None,
    profile: Optional[str] = None,
    event_ts: Optional[float] = None,
) -> str:
    """포트폴리오에 실제 리밸런싱이 일어났을 때 발송하는 정갈한 텔레그램 메시지."""
    now_kst = datetime.fromtimestamp(event_ts or time.time(), tz=KST).strftime("%m-%d %H:%M KST")
    prof_label = (profile or getattr(settings, "PROFILE_NAME", "") or "default").upper()
    names_map = {str(k).strip().upper(): str(v).strip() for k, v in (symbol_names or {}).items() if v}

    def _lbl(sym_raw: Any, item_name: Optional[str] = None) -> str:
        s = str(sym_raw or "").strip().upper()
        return format_symbol_with_name(s, explicit_name=item_name or names_map.get(s))

    lines = [
        "[포트폴리오 리밸런싱 발생]",
        f"- 계좌 프로필: {prof_label}",
        f"- 리밸런싱 구분: {_clean_emojis(title)}",
    ]
    if summary:
        lines.append(f"- 상세 사유: {_clean_emojis(summary)}")

    if executed_orders:
        sells = [o for o in executed_orders if str(o.get("action", "")).upper() == "SELL"]
        buys = [o for o in executed_orders if str(o.get("action", "")).upper() == "BUY"]
        if sells:
            lines.append("\n[매도 집행]")
            for idx, s in enumerate(sells, 1):
                lines.append(
                    f"{idx}. {_lbl(s.get('symbol'), s.get('name'))}: {s.get('qty')}주 (약 ${float(s.get('amount') or 0):,.2f})"
                )
        if buys:
            lines.append("\n[매수 집행]")
            for idx, b in enumerate(buys, 1):
                lines.append(
                    f"{idx}. {_lbl(b.get('symbol'), b.get('name'))}: {b.get('qty')}주 (약 ${float(b.get('amount') or 0):,.2f})"
                )

    if weights:
        active_w = [(k, float(v)) for k, v in weights.items() if float(v) > 0]
        active_w.sort(key=lambda x: -x[1])
        if active_w:
            lines.append("\n[반영 목표 비중]")
            for k, v in active_w[:10]:
                lines.append(f"- {_lbl(k)}: {v * 100:.1f}%")

    lines.append(f"\n- 발생 시각: {now_kst}")
    return "\n".join(lines)


async def notify_rebalance_event(
    *,
    title: str,
    summary: str = "",
    weights: Optional[Dict[str, float]] = None,
    executed_orders: Optional[List[Dict[str, Any]]] = None,
    symbol_names: Optional[Dict[str, str]] = None,
    profile: Optional[str] = None,
    event_ts: Optional[float] = None,
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> Tuple[bool, str]:
    """포트폴리오에 실제 리밸런싱이 발생(집행/목표비중 반영)했을 때 텔레그램 알림을 발송한다."""
    effective_token, effective_chat_id = token, chat_id
    if not effective_token or not effective_chat_id:
        env_token, env_chat_id = get_telegram_config()
        effective_token = effective_token or env_token
        effective_chat_id = effective_chat_id or env_chat_id

    if not effective_token or not effective_chat_id:
        logger.debug("텔레그램 미설정으로 리밸런싱 알림 생략 (title=%s)", title)
        return False, "텔레그램 토큰 또는 Chat ID 미설정"

    def _build_and_send() -> Tuple[bool, str]:
        msg = format_rebalance_event_telegram_message(
            title=title,
            summary=summary,
            weights=weights,
            executed_orders=executed_orders,
            symbol_names=symbol_names,
            profile=profile,
            event_ts=event_ts,
        )
        return send_telegram_message_with_result(
            effective_token,
            effective_chat_id,
            msg,
            parse_mode="",
        )

    return await asyncio.to_thread(_build_and_send)


def format_llm_credit_alert_telegram_message(
    *,
    alert_kind: str,
    model: str,
    task_type: str = "",
    profile: Optional[str] = None,
    detail: str = "",
    event_ts: Optional[float] = None,
) -> str:
    """Gemini 402 크레딧 소진 또는 주간 예산 서킷브레이커 발동 시 이모지 없는 운영 경보 메시지 생성."""
    now_kst = datetime.fromtimestamp(event_ts or time.time(), tz=KST).strftime("%Y-%m-%d %H:%M KST")
    prof_label = (profile or getattr(settings, "PROFILE_NAME", "") or "default").upper()

    if alert_kind == "budget_exceeded":
        header = "[시스템 경보] LLM 주간/일일 예산 서킷브레이커 발동"
        action_guide = "유료 Gemini 호출이 자동 차단되어 로컬/규칙 폴백으로 전환되었습니다. 예산 한도(LLM_WEEKLY_COST_USD_LIMIT)를 확인하세요."
    else:
        header = "[시스템 경보] Gemini API 크레딧 소진 (402)"
        action_guide = "Google AI Studio(https://ai.studio/projects)에서 선불 크레딧 충전 또는 빌링 한도를 확인하세요. (엔진은 폴백 모드로 계속 동작 중)"

    clean_detail = " ".join(str(detail or "").split())
    if len(clean_detail) > 220:
        clean_detail = clean_detail[:220] + "..."

    lines = [
        header,
        f"- 프로필: {prof_label}",
        f"- 모델: {model or 'unknown'}",
    ]
    if task_type:
        lines.append(f"- 작업: {task_type}")
    if clean_detail:
        lines.append(f"- 상세: {clean_detail}")
    lines.extend([
        f"- 조치: {action_guide}",
        f"- 시각: {now_kst}",
    ])
    return "\n".join(lines)


async def notify_llm_credit_alert_if_needed(
    *,
    alert_kind: str,
    model: str,
    task_type: str = "",
    profile: Optional[str] = None,
    detail: str = "",
    cooldown_sec: Optional[int] = None,
    db_path: Optional[str] = None,
    token: Optional[str] = None,
    chat_id: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Tuple[bool, str]:
    """Gemini 크레딧 소진(402/Spending Cap) 또는 예산 초과 시 공유 DB 쿨다운을 적용해 텔레그램 경보를 발송한다."""
    if not getattr(settings, "LLM_CREDIT_ALERT_TELEGRAM_ENABLED", True):
        return False, "LLM 크레딧 텔레그램 알림 비활성화됨"

    effective_token, effective_chat_id = token, chat_id
    if not effective_token or not effective_chat_id:
        env_token, env_chat_id = get_telegram_config()
        effective_token = effective_token or env_token
        effective_chat_id = effective_chat_id or env_chat_id

    if not effective_token or not effective_chat_id:
        logger.debug("텔레그램 미설정으로 LLM 크레딧 경보 생략 (kind=%s)", alert_kind)
        return False, "텔레그램 토큰 또는 Chat ID 미설정"

    cd = int(
        cooldown_sec
        if cooldown_sec is not None
        else getattr(settings, "LLM_CREDIT_ALERT_COOLDOWN_SEC", 21600)
    )
    now = float(now_ts if now_ts is not None else time.time())
    state_key = f"llm_credit_alert_last_sent:{alert_kind}"

    # 1) 프로세스 내 메모리 쿨다운 확인
    mem_last = _LAST_LLM_CREDIT_ALERT_SENT.get(alert_kind)
    if mem_last is not None and (now - mem_last) < cd:
        return False, f"최근 {int((now - mem_last) / 60)}분 전 발송됨 (메모리 쿨다운)"

    # 2) 다중 데몬 공용 SQLite(jarvis_intel.db) 쿨다운 확인
    try:
        from core.intel import db as intel_db

        await intel_db.init_intel_db(db_path)
        conn = await intel_db.get_intel_connection(db_path)
        try:
            raw_last = await intel_db.get_daemon_state(conn, state_key)
            if raw_last:
                db_last = float(raw_last)
                if (now - db_last) < cd:
                    _LAST_LLM_CREDIT_ALERT_SENT[alert_kind] = db_last
                    return False, f"최근 {int((now - db_last) / 60)}분 전 발송됨 (공유 DB 쿨다운)"
        finally:
            await conn.close()
    except Exception as db_err:
        logger.debug(f"LLM 크레딧 알림 공유 DB 쿨다운 조회 실패(무시): {db_err}")

    msg = format_llm_credit_alert_telegram_message(
        alert_kind=alert_kind,
        model=model,
        task_type=task_type,
        profile=profile,
        detail=detail,
        event_ts=now,
    )
    ok, desc = await asyncio.to_thread(
        send_telegram_message_with_result,
        effective_token,
        effective_chat_id,
        msg,
        parse_mode="",
    )
    if ok:
        _LAST_LLM_CREDIT_ALERT_SENT[alert_kind] = now
        try:
            from core.intel import db as intel_db

            await intel_db.init_intel_db(db_path)
            conn = await intel_db.get_intel_connection(db_path)
            try:
                await intel_db.set_daemon_state(conn, state_key, str(now))
            finally:
                await conn.close()
        except Exception as db_err:
            logger.debug(f"LLM 크레딧 알림 시각 기록 실패(무시): {db_err}")
    return ok, desc



