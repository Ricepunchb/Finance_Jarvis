# core/war_room/collectors/youtube_monitor.py
"""유튜브 화이트리스트 채널 모니터링 수집기 (YouTube Data API 키 불필요).

- 기본 프리셋(Bloomberg, CNBC, 한국경제TV, 매일경제TV, 연준 공식) + 사용자 등록 채널을 감시한다.
- `@handle` 또는 유튜브 URL이 등록된 경우 채널 HTML에서 canonical `channel_id` (`UC...`)를 자동 해석한다.
- 공식 무료 Atom RSS (`https://www.youtube.com/feeds/videos.xml?channel_id=...`)로 최신 영상을 감지하고,
  `youtube-transcript-api`가 설치되어 있으면 자막 원문을, 없으면 RSS 제목+설명문을 추출해 팩트체커로 넘긴다.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

logger = logging.getLogger(__name__)

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_YT_NS = "{http://www.youtube.com/xml/schemas/2015}"
_MEDIA_NS = "{http://search.yahoo.com/mrss/}"

# Hype/선동 키워드 (0~100 감정 과열도 측정용)
_FEAR_HYPE_KEYWORDS: Tuple[str, ...] = (
    "폭락", "대폭락", "붕괴", "파산", "침체 확정", "긴급", "무조건 팔", "도망", "리먼", "대공황", "지옥", "끝났다",
    "crash", "collapse", "panic", "recession is here", "sell everything", "disaster", "bloodbath", "meltdown", "warning!",
)
_GREED_HYPE_KEYWORDS: Tuple[str, ...] = (
    "폭등", "대폭등", "무조건 사", "지금 안 사면", "인생역전", "10배", "불장", "역대급 기회", "풀매수",
    "skyrocket", "to the moon", "buy now", "unstoppable", "boom", "10x", "massive rally", "all-in",
)
_METRIC_MENTION_PATTERNS: List[Tuple[str, str]] = [
    (r"(cpi|소비자물가|인플레|물가)", "CPI/인플레이션"),
    (r"(pce|근원\s*물가)", "Core PCE"),
    (r"(금리|연준|fomc|파월|fed|rate cut|rate hike)", "기준금리/연준"),
    (r"(고용|실업률|실업수당|nfp|payroll|jobs)", "고용/실업률"),
    (r"(환율|달러|원달러|엔화|엔캐리|yen|dxy)", "환율/달러/엔캐리"),
    (r"(유가|원유|wti|중동|전쟁|호르무즈|oil|war)", "유가/지정학"),
    (r"(관세|제재|수출|반도체|tariff|sanction)", "관세/제재/수출"),
    (r"(실적|어닝|가이던스|earnings|guidance|eps)", "기업 실적/가이던스"),
    (r"(국채|채권|스프레드|유동성|yield|treasury|credit)", "국채금리/신용"),
]


_ALLOWED_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}


def parse_youtube_input(raw_input: str) -> Tuple[str, str, str]:
    """사용자가 입력한 유튜브 URL / @핸들 / UC... 채널ID를 안전하게 (channel_key, channel_id, handle)로 정규화한다.

    SSRF 방어: http(s) URL 입력 시 반드시 youtube.com 공식 도메인만 허용하며 타 도메인/내부 IP는 거부한다.
    """
    from urllib.parse import urlparse

    s = (raw_input or "").strip()
    if not s or len(s) > 300:
        return "", "", ""

    # URL 입력인 경우 호스트 화이트리스트 엄격 검증 (SSRF 차단)
    if "://" in s or s.lower().startswith(("javascript:", "data:", "file:")):
        parsed = urlparse(s)
        if parsed.scheme not in ("http", "https"):
            return "", "", ""
        host = (parsed.hostname or "").lower()
        if host not in _ALLOWED_YT_HOSTS:
            return "", "", ""
        path = (parsed.path or "").strip("/")
        m_uc = re.search(r"(UC[A-Za-z0-9_-]{20,26})", path)
        if m_uc:
            cid = m_uc.group(1)
            return cid, cid, ""
        m_handle = re.search(r"(@[A-Za-z0-9._-]+)", path)
        if m_handle:
            handle = m_handle.group(1)
            return handle, "", handle
        return "", "", ""

    # 1. 직접 UC... 채널 ID 입력
    m_uc = re.fullmatch(r"(UC[A-Za-z0-9_-]{20,26})", s)
    if m_uc:
        cid = m_uc.group(1)
        return cid, cid, ""

    # 2. @handle 직접 입력
    m_handle = re.fullmatch(r"(@[A-Za-z0-9._-]{2,80})", s)
    if m_handle:
        handle = m_handle.group(1)
        return handle, "", handle

    # 3. bare handle 처리 (안전 문자만 허용)
    if re.fullmatch(r"[A-Za-z0-9._-]{2,80}", s):
        handle = f"@{s}"
        return handle, "", handle

    return "", "", ""


async def resolve_channel_id_from_handle(session: aiohttp.ClientSession, handle_or_url: str) -> Optional[str]:
    """유튜브 `@handle` 페이지에서 canonical `channel_id` (`UC...`)를 안전하게 추출한다 (SSRF 방어)."""
    ch_key, cid, handle = parse_youtube_input(handle_or_url)
    if cid:
        return cid
    if not handle:
        return None
    url = f"https://www.youtube.com/{handle}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
    }
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                return None
            html_text = await resp.text(errors="ignore")
            for pattern in (
                r'<link\s+rel=["\']canonical["\']\s+href=["\']https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{20,26})["\']',
                r'<meta\s+itemprop=["\']channelId["\']\s+content=["\'](UC[A-Za-z0-9_-]{20,26})["\']',
                r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{20,26})"',
                r'"browseId"\s*:\s*"(UC[A-Za-z0-9_-]{20,26})"',
            ):
                m = re.search(pattern, html_text)
                if m:
                    return m.group(1)
    except Exception as e:
        logger.debug(f"[war_room] YouTube 핸들 '{handle_or_url}' channel_id 해석 실패: {e}")
    return None


def _try_fetch_transcript_sync(video_id: str) -> Optional[str]:
    """youtube-transcript-api가 설치된 환경이면 자막 텍스트를 경량 추출한다 (없으면 None)."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore
    except ImportError:
        return None
    try:
        import requests

        class TranscriptSession(requests.Session):
            def request(self, method, url, **kwargs):
                kwargs["timeout"] = (3, 5)
                return super().request(method, url, **kwargs)

        with TranscriptSession() as session:
            api = YouTubeTranscriptApi(http_client=session)
            snippets = api.fetch(video_id, languages=["ko", "en"])
            text = " ".join(s.text for s in snippets)
        return re.sub(r"\s+", " ", text).strip()[:2500] or None
    except Exception:
        return None


def extract_claim_signals(title: str, body_text: str, role: str = "narrative") -> Dict[str, Any]:
    """영상 제목과 자막/설명에서 [인용 지표], [선동 과열도(Hype Score)], [군중 스탠스]를 구조화 추출한다."""
    combined = f"{title} {body_text}"
    lower = combined.lower()

    cited_metrics: List[str] = []
    for pat, label in _METRIC_MENTION_PATTERNS:
        if re.search(pat, lower):
            cited_metrics.append(label)

    fear_hits = sum(1 for kw in _FEAR_HYPE_KEYWORDS if kw in lower)
    greed_hits = sum(1 for kw in _GREED_HYPE_KEYWORDS if kw in lower)
    exclamations = title.count("!") + title.count("?") + (1 if re.search(r"[🔥🚨⚠️💥😱]", title) else 0)

    # 1차 공식 방송(primary)은 기본적으로 선동 가산점을 낮게 부여
    base_hype = 25 if role == "primary" else 40
    hype_score = min(98, base_hype + (fear_hits + greed_hits) * 16 + exclamations * 7)

    if fear_hits > greed_hits and fear_hits >= 1:
        stance = "FEAR"
    elif greed_hits > fear_hits and greed_hits >= 1:
        stance = "GREED"
    else:
        stance = "NEUTRAL"

    clean_body = re.sub(r"https?://\S+", "", body_text or "")
    clean_body = re.sub(r"\s+", " ", clean_body).strip()
    snippet = clean_body[:220] if clean_body else title
    claim_summary = f"{title}" + (f" — {snippet}" if snippet and snippet != title else "")

    return {
        "claim_summary": claim_summary[:340],
        "cited_metrics": cited_metrics[:6],
        "hype_score": int(hype_score),
        "crowd_stance": stance,
    }


async def fetch_channel_videos(
    session: aiohttp.ClientSession,
    channel: Dict[str, Any],
    max_videos: int = 4,
    lookback_days: int = 7,
    known_video_ids: Optional[set[str]] = None,
) -> Tuple[Optional[str], List[Dict[str, Any]], int]:
    """단일 화이트리스트 유튜브 채널의 최신 영상을 Atom RSS로 수집한다 (기처리 video_id 즉시 스킵)."""
    cid = (channel.get("channel_id") or "").strip()
    resolved_new_cid: Optional[str] = None
    if not cid:
        target = channel.get("handle") or channel.get("channel_key") or ""
        cid = (await resolve_channel_id_from_handle(session, target)) or ""
        if cid:
            resolved_new_cid = cid
    if not cid:
        return None, [], 0

    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
    try:
        async with session.get(
            rss_url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; FinanceJarvis-WarRoom/1.0)"},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as resp:
            if resp.status != 200:
                return resolved_new_cid, [], 0
            xml_text = await resp.text(errors="ignore")
    except Exception as e:
        logger.debug(f"[war_room] YouTube RSS '{channel.get('name')}' 실패: {e}")
        return resolved_new_cid, [], 0

    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return resolved_new_cid, [], 0

    cutoff = time.time() - lookback_days * 86400
    known = known_video_ids or set()
    videos: List[Dict[str, Any]] = []
    skipped_existing = 0
    # 채널당 최신 max_videos개 윈도우만 검사해 이미 처리한 영상 이후 과거 백로그를 매시간 끝없이 파고들지 않게 차단
    for entry in root.findall(f"{_ATOM_NS}entry")[:max_videos]:
        vid = (entry.findtext(f"{_YT_NS}videoId") or "").strip()
        title = (entry.findtext(f"{_ATOM_NS}title") or "").strip()
        pub_raw = (entry.findtext(f"{_ATOM_NS}published") or "").strip()
        if not vid or not title:
            continue
        if vid in known:
            skipped_existing += 1
            continue
        try:
            pub_ts = datetime.fromisoformat(pub_raw.replace("Z", "+00:00")).timestamp()
        except Exception:
            pub_ts = time.time()
        if pub_ts < cutoff:
            continue

        desc = ""
        mg = entry.find(f"{_MEDIA_NS}group")
        if mg is not None:
            desc = (mg.findtext(f"{_MEDIA_NS}description") or "").strip()

        try:
            transcript = await asyncio.wait_for(asyncio.to_thread(_try_fetch_transcript_sync, vid), 10)
        except TimeoutError:
            transcript = None
        body_text = transcript or desc
        sig = extract_claim_signals(title, body_text, role=channel.get("role", "narrative"))

        videos.append(
            {
                "video_id": vid,
                "channel_key": channel["channel_key"],
                "channel_name": channel["name"],
                "channel_role": channel.get("role", "narrative"),
                "source_tier": int(channel.get("source_tier", 3)),
                "title": title,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "published_at": pub_ts,
                "transcript_source": "transcript" if transcript else "rss_desc",
                **sig,
            }
        )
        if len(videos) >= max_videos:
            break

    return resolved_new_cid, videos, skipped_existing


async def collect_youtube_whitelist_claims(
    channels: List[Dict[str, Any]],
    max_videos_per_channel: int = 4,
    known_video_ids: Optional[set[str]] = None,
) -> Tuple[Dict[str, str], List[Dict[str, Any]], int]:
    """활성화된 모든 화이트리스트 유튜브 채널에서 신규 영상 주장만 수집한다 (기처리 video_id 스킵)."""
    if not channels:
        return {}, [], 0
    resolved_ids: Dict[str, str] = {}
    all_claims: List[Dict[str, Any]] = []
    total_skipped = 0
    async with aiohttp.ClientSession() as session:
        tasks = [
            fetch_channel_videos(
                session, ch, max_videos=max_videos_per_channel, known_video_ids=known_video_ids
            )
            for ch in channels
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for ch, res in zip(channels, results):
            if not isinstance(res, tuple) or len(res) < 3:
                continue
            new_cid, vids, skipped = res
            total_skipped += skipped
            if new_cid:
                resolved_ids[ch["channel_key"]] = new_cid
            all_claims.extend(vids)
    all_claims.sort(key=lambda x: x.get("published_at", 0.0), reverse=True)
    return resolved_ids, all_claims, total_skipped
