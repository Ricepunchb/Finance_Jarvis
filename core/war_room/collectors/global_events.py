# core/war_room/collectors/global_events.py
"""글로벌 7대 쇼크 이벤트 레이더 (무인증 공식 RSS + 토픽 피드).

종목에 국한되지 않는 전쟁·지정학, 경제 제재·관세, 정치·정책, 사이버보안·인프라 마비,
기업인 사고·거버넌스 스캔들, 금융 시스템 발작, 자연재해·공급망 쇼크를 수집·분류한다.
"""
from __future__ import annotations

import asyncio
import email.utils
import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import aiohttp

from core.war_room.models import SHOCK_DOMAINS, ShockEventItem

logger = logging.getLogger(__name__)

# 무인증 공식·준공식 RSS 피드 (Tier 0 ~ Tier 2)
OFFICIAL_AND_WIRE_FEEDS: List[Dict[str, Any]] = [
    {"name": "Federal Reserve Press", "url": "https://www.federalreserve.gov/feeds/press_all.xml", "tier": 0, "default_domain": "POLITICS_POLICY"},
    {"name": "CISA Cyber Advisories", "url": "https://www.cisa.gov/cybersecurity-advisories/all.xml", "tier": 0, "default_domain": "CYBER_OUTAGE"},
    {"name": "CNBC Top News", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "tier": 1, "default_domain": None},
    {"name": "CNBC World Economy", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "tier": 1, "default_domain": None},
    {"name": "BBC Business", "url": "https://feeds.bbci.co.uk/news/business/rss.xml", "tier": 1, "default_domain": None},
    {"name": "연합뉴스 경제", "url": "https://www.yna.co.kr/rss/economy.xml", "tier": 1, "default_domain": None},
    {"name": "한국경제 증권·경제", "url": "https://www.hankyung.com/feed/economy", "tier": 2, "default_domain": None},
    {"name": "매일경제 경제", "url": "https://www.mk.co.kr/rss/30100041/", "tier": 2, "default_domain": None},
]

# 7대 도메인 집중 탐색용 Google News RSS 쿼리 (Tier 2)
DOMAIN_GNEWS_QUERIES: List[Tuple[str, str, str]] = [
    ("GEOPOLITICS", "war OR missile OR strait OR oil supply shock OR Taiwan strait", "en-US"),
    ("SANCTIONS_TRADE", "tariff OR sanctions OR export control semiconductor OR trade war", "en-US"),
    ("CYBER_OUTAGE", "cyberattack OR ransomware OR cloud outage OR data breach major", "en-US"),
    ("CORPORATE_SCANDAL", "CEO indicted OR accounting fraud OR SEC probe OR massive recall", "en-US"),
    ("SYSTEMIC_CREDIT", "bank run OR carry trade yen OR Treasury auction tail OR credit crunch", "en-US"),
    ("FORCE_MAJEURE", "Taiwan earthquake TSMC OR hurricane refinery OR supply chain disruption", "en-US"),
    ("POLITICS_POLICY", "기준금리 OR 금통위 OR 관세 OR 지정학 위기 OR 경제 제재", "ko-KR"),
]

# 7대 도메인 분류 키워드 사전
DOMAIN_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "GEOPOLITICS": (
        "war", "missile", "airstrike", "invasion", "hormuz", "red sea", "taiwan strait",
        "middle east", "nato", "nuclear", "ceasefire", "military", "conflict",
        "전쟁", "미사일", "공습", "봉쇄", "호르무즈", "홍해", "대만해협", "지정학", "교전", "휴전",
    ),
    "SANCTIONS_TRADE": (
        "tariff", "sanction", "export control", "embargo", "trade war", "entity list",
        "customs", "semiconductor ban", "import duty", "subsidy", "ira ", "chips act",
        "관세", "제재", "수출통제", "수출 금지", "무역전쟁", "보복관세", "상호관세", "보조금",
    ),
    "CYBER_OUTAGE": (
        "hack", "hacked", "hacking", "ransomware", "cyberattack", "cyber", "breach",
        "outage", "crowdstrike", "zero-day", "ddos", "cisa", "malware",
        "해킹", "랜섬웨어", "사이버 공격", "정보유출", "전산 마비", "클라우드 장애", "통신 장애",
    ),
    "CORPORATE_SCANDAL": (
        "scandal", "fraud", "indicted", "arrested", "resigns", "fired", "sec probe",
        "doj ", "antitrust", "whistleblower", "recall", "short seller", "lawsuit",
        "횡령", "배임", "분식회계", "기소", "구속", "오너 리스크", "리콜", "공매도 리포트", "압수수색", "사임",
    ),
    "SYSTEMIC_CREDIT": (
        "bank run", "default", "bankruptcy", "liquidity crunch", "carry trade", "margin call",
        "credit stress", "bond vigilante", "yield surge", "treasury auction", "insolvency",
        "뱅크런", "엔캐리", "신용경색", "부도", "디폴트", "부동산 pf", "유동성 위기", "국채 입찰", "마진콜",
    ),
    "FORCE_MAJEURE": (
        "earthquake", "hurricane", "typhoon", "tsunami", "pandemic", "drought", "wildfire",
        "port strike", "blackout", "grid failure", "factory fire",
        "지진", "허리케인", "태풍", "화재", "파업", "전력난", "대정전", "전염병", "공급망 마비",
    ),
    "POLITICS_POLICY": (
        "fomc", "federal reserve", "powell", "rate cut", "rate hike", "interest rate",
        "executive order", "white house", "treasury", "election", "impeach", "regulation", "tax ",
        "기준금리", "연준", "파월", "금통위", "행정명령", "대통령", "규제", "세제", "탄핵", "총선", "대선",
    ),
}

# 높은 심각도 가중 키워드
HIGH_SEVERITY_TRIGGERS: Tuple[str, ...] = (
    "emergency", "breaking", "invasion", "default", "bank run", "shutdown", "ban",
    "indicted", "arrested", "massive", "plunge", "surge", "blockade", "earthquake",
    "긴급", "속보", "전면", "봉쇄", "마비", "구속", "부도", "폭락", "급등", "제재", "관세",
)


def _strip_html(text: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:500]


def _parse_pub_date(raw: Optional[str]) -> float:
    if not raw:
        return time.time()
    try:
        dt = email.utils.parsedate_to_datetime(raw.strip())
        return dt.timestamp()
    except Exception:
        pass
    try:
        # ISO-8601 fallback (Atom)
        iso = raw.strip().replace("Z", "+00:00")
        from datetime import datetime
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return time.time()


_AMBIGUOUS_KW_REGEX: Dict[str, re.Pattern[str]] = {
    "관세": re.compile(r"관세(?!청)"),
    "부도": re.compile(r"(?:^|[\s,.'\"(\[·])부도(?=$|[\s,.'\")\]·위기설발생처리직면는은이가의를로에])"),
    "war": re.compile(r"\bwar\b", re.IGNORECASE),
    "ban": re.compile(r"\bban\b", re.IGNORECASE),
    "ira ": re.compile(r"\bira\b", re.IGNORECASE),
    "tax ": re.compile(r"\btax\b", re.IGNORECASE),
    "doj ": re.compile(r"\bdoj\b", re.IGNORECASE),
}


def _keyword_matches(kw: str, haystack: str) -> bool:
    pat = _AMBIGUOUS_KW_REGEX.get(kw)
    if pat is not None:
        return bool(pat.search(haystack))
    return kw in haystack


def classify_shock_domain(title: str, summary: str = "", default_domain: Optional[str] = None) -> Optional[str]:
    """제목과 요약에서 7대 쇼크 도메인을 결정론적으로 분류한다."""
    haystack = f"{title} {summary}".lower()
    best_domain: Optional[str] = None
    best_hits = 0
    for domain, kws in DOMAIN_KEYWORDS.items():
        hits = sum(1 for kw in kws if _keyword_matches(kw, haystack))
        if hits > best_hits:
            best_hits = hits
            best_domain = domain
    if best_hits >= 1:
        return best_domain
    return default_domain


def estimate_initial_severity(title: str, summary: str, source_tier: int, domain: str) -> int:
    haystack = f"{title} {summary}".lower()
    base = 45
    if source_tier == 0:
        base += 15
    elif source_tier == 1:
        base += 8
    if domain in ("GEOPOLITICS", "SYSTEMIC_CREDIT", "SANCTIONS_TRADE"):
        base += 10
    elif domain in ("CYBER_OUTAGE", "FORCE_MAJEURE"):
        base += 6
    trigger_hits = sum(1 for w in HIGH_SEVERITY_TRIGGERS if _keyword_matches(w, haystack))
    base += min(24, trigger_hits * 8)
    return max(20, min(95, base))


def _make_event_id(domain: str, title: str) -> str:
    norm = re.sub(r"[^a-z0-9가-힣]+", "", title.lower())[:90]
    digest = hashlib.sha256(f"{domain}:{norm}".encode("utf-8")).hexdigest()[:16]
    return f"shock:{digest}"


def _parse_rss_xml(xml_text: str, source_name: str, tier: int, default_domain: Optional[str], limit: int = 12) -> List[ShockEventItem]:
    items: List[ShockEventItem] = []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return []

    # RSS 2.0 (<item>) + Atom (<entry>) 모두 지원
    entries = root.findall(".//item")
    is_atom = False
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        is_atom = True

    cutoff = time.time() - 7 * 86400
    for node in entries[: limit * 2]:
        if is_atom:
            title = (node.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
            summary = _strip_html(
                node.findtext("{http://www.w3.org/2005/Atom}summary")
                or node.findtext("{http://www.w3.org/2005/Atom}content")
                or ""
            )
            link_el = node.find("{http://www.w3.org/2005/Atom}link")
            url = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            pub_raw = (
                node.findtext("{http://www.w3.org/2005/Atom}published")
                or node.findtext("{http://www.w3.org/2005/Atom}updated")
            )
        else:
            title = (node.findtext("title") or "").strip()
            summary = _strip_html(node.findtext("description") or "")
            url = (node.findtext("link") or "").strip()
            pub_raw = node.findtext("pubDate")

        if not title:
            continue
        pub_ts = _parse_pub_date(pub_raw)
        if pub_ts < cutoff:
            continue

        domain = classify_shock_domain(title, summary, default_domain=default_domain)
        if not domain or domain not in SHOCK_DOMAINS:
            continue

        sev = estimate_initial_severity(title, summary, tier, domain)
        items.append(
            ShockEventItem(
                event_id=_make_event_id(domain, title),
                domain=domain,
                title=title,
                summary=summary,
                source=source_name,
                source_tier=tier,
                url=url,
                published_at=pub_ts,
                severity_score=sev,
            )
        )
        if len(items) >= limit:
            break
    return items


async def _fetch_feed(
    session: aiohttp.ClientSession,
    name: str,
    url: str,
    tier: int,
    default_domain: Optional[str],
    limit: int = 8,
) -> List[ShockEventItem]:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinanceJarvis-WarRoom/1.0)"}
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                return []
            xml_text = await resp.text(errors="ignore")
            return _parse_rss_xml(xml_text, name, tier, default_domain, limit=limit)
    except Exception as e:
        logger.debug(f"[war_room] RSS '{name}' 조회 스킵: {e}")
        return []


_DEDUPE_STOPWORDS = {
    "the", "and", "for", "with", "that", "from", "this", "into", "over", "after",
    "says", "said", "amid", "news", "update", "report", "reports", "today", "market",
    "관련", "속보", "오늘", "미국", "한국", "시장", "전망", "발표",
}


def _title_tokens(title: str) -> set[str]:
    words = re.findall(r"[a-z]{3,}|[가-힣]{2,}", (title or "").lower())
    return {w for w in words if w not in _DEDUPE_STOPWORDS}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def deduplicate_shock_events(
    events: List[ShockEventItem],
    *,
    similarity_threshold: float = 0.50,
    time_window_hours: float = 24.0,
) -> List[ShockEventItem]:
    """2단계 쇼크 이벤트 중복 제거: 정확 ID 일치 + 동일 도메인 24시간 내 제목 유사도 병합.

    다수 언론사가 동일 사건을 보도한 경우 출처 신뢰도가 더 높은(source_tier가 낮은) 기사를
    대표 사건으로 유지한다.
    """
    # 1단계: 정확 ID 중복 제거 (낮은 source_tier 우선)
    by_id: Dict[str, ShockEventItem] = {}
    for ev in events:
        existing = by_id.get(ev.event_id)
        if existing is None or ev.source_tier < existing.source_tier:
            by_id[ev.event_id] = ev

    # 2단계: 신뢰도 높은 순(Tier 0 -> 1 -> 2) · 심각도 높은 순으로 정렬 후 유사 사건 병합
    ordered = sorted(
        by_id.values(),
        key=lambda e: (e.source_tier, -e.severity_score, -e.published_at),
    )
    kept: List[ShockEventItem] = []
    kept_tokens: List[set[str]] = []

    for cand in ordered:
        c_toks = _title_tokens(cand.title)
        is_dup = False
        for prev, p_toks in zip(kept, kept_tokens):
            if prev.domain != cand.domain:
                continue
            if abs(prev.published_at - cand.published_at) > time_window_hours * 3600.0:
                continue
            if _jaccard(c_toks, p_toks) >= similarity_threshold:
                is_dup = True
                break
        if not is_dup:
            kept.append(cand)
            kept_tokens.append(c_toks)

    kept.sort(key=lambda e: (e.severity_score, e.published_at), reverse=True)
    return kept


async def collect_global_shock_events(max_events: int = 45) -> List[ShockEventItem]:
    """공식·통신사 RSS 및 7대 토픽 RSS에서 글로벌 쇼크 이벤트를 수집·2단계 중복 제거한다."""
    tasks = []
    async with aiohttp.ClientSession() as session:
        for feed in OFFICIAL_AND_WIRE_FEEDS:
            tasks.append(
                _fetch_feed(session, feed["name"], feed["url"], feed["tier"], feed["default_domain"], limit=8)
            )
        for domain, query, lang in DOMAIN_GNEWS_QUERIES:
            hl = "ko" if lang == "ko-KR" else "en-US"
            gl = "KR" if lang == "ko-KR" else "US"
            ceid = "KR:ko" if lang == "ko-KR" else "US:en"
            url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl={hl}&gl={gl}&ceid={ceid}"
            tasks.append(_fetch_feed(session, f"GoogleNews ({domain})", url, 2, domain, limit=6))

        results = await asyncio.gather(*tasks, return_exceptions=True)

    raw_events: List[ShockEventItem] = []
    for res in results:
        if isinstance(res, list):
            raw_events.extend(res)

    return deduplicate_shock_events(raw_events)[:max_events]
