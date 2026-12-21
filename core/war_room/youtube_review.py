"""자료 부족과 의견을 구분한다. 과거 영상의 사실 여부를 오늘의 국면으로 추정하지 않는다."""
import asyncio
import importlib.util
import time

from core.war_room.collectors.youtube_monitor import _try_fetch_transcript_sync, extract_claim_signals


def review_reason(claim: dict) -> str:
    if claim.get("transcript_source") != "transcript":
        if claim.get("cited_metrics"):
            return "지표 언급 · 자막과 발표 시점의 수치 대조 필요"
        return "제목·설명만 수집 · 확인할 지표 미식별"
    if not claim.get("cited_metrics"):
        return "자막에서 대조할 지표 미식별 · 의견으로 보관"
    return "자막에 지표 언급 · 기준일과 수치 확인 필요"


async def retry_missing_transcripts(conn, *, now=None, limit=4):
    """최근 14일 대상. 지표 언급 우선, 영상당 최대 두 번, 24시간 간격."""
    if importlib.util.find_spec("youtube_transcript_api") is None:
        return []
    now = time.time() if now is None else now
    cur = await conn.execute("""
        SELECT c.*, ch.role AS channel_role
        FROM war_room_youtube_claims c
        JOIN war_room_youtube_channels ch ON ch.channel_key=c.channel_key AND ch.enabled=1
        LEFT JOIN war_room_transcript_attempts a USING(video_id)
        WHERE c.verdict='UNVERIFIED' AND c.transcript_source='rss_desc'
          AND c.published_at BETWEEN ? AND ? AND c.created_at <= ?
          AND COALESCE(a.attempts,0)<2 AND COALESCE(a.last_try,0)<=?
        ORDER BY (c.cited_metrics_json<>'[]') DESC, c.published_at DESC LIMIT ?
    """, (now - 14*86400, now, now - 3600, now - 86400, limit))
    enriched = []
    for row in await cur.fetchall():
        claim = dict(row)
        video_id = claim["video_id"]
        reserved = await conn.execute("""
            INSERT INTO war_room_transcript_attempts VALUES (?,1,?)
            ON CONFLICT(video_id) DO UPDATE SET attempts=attempts+1,last_try=excluded.last_try
            WHERE attempts<2 AND last_try<=?
        """, (video_id, now, now - 86400))
        await conn.commit()
        if not reserved.rowcount:
            continue
        try:
            text = await asyncio.wait_for(asyncio.to_thread(_try_fetch_transcript_sync, video_id), 10)
        except TimeoutError:
            continue
        if text:
            claim.update(extract_claim_signals(claim["title"], text, claim["channel_role"]))
            claim["transcript_source"] = "transcript"
            claim["verdict_reason"] = review_reason(claim)
            enriched.append(claim)
    return enriched
