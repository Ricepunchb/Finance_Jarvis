# core/war_room/db.py
"""미래전략실(Strategic War Room) 공유 DB 스키마 및 Repository.

기존 공유 인텔리전스 DB(`data/jarvis_intel.db`) 내에 미래전략실 전용 테이블을
추가하여 멀티 계좌 프로필(isa, real, mock, meritz)이 동일한 거시 진단, 7대 쇼크,
유튜브 팩트체크, 이벤트 캘린더, 예측 성적표를 공유하도록 한다.
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

import aiosqlite

from core.intel import db as intel_db

WAR_ROOM_SCHEMA_SQL = """
-- 1. 거시경제 및 시장 스트레스 지표 시계열 (최신 스냅샷 + 이력)
CREATE TABLE IF NOT EXISTS war_room_macro_metrics (
    series_id TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    name TEXT NOT NULL,
    region TEXT NOT NULL,                   -- 'US' | 'KR' | 'GLOBAL'
    category TEXT NOT NULL,                 -- 'GROWTH' | 'INFLATION' | 'LIQUIDITY' | 'CREDIT' | 'LABOR' | 'MARKET' | 'EARNINGS'
    horizon TEXT NOT NULL,                  -- 'LEADING' | 'COINCIDENT' | 'LAGGING'
    source TEXT NOT NULL,                   -- 'yfinance' | 'fred_csv' | 'fred_api' | 'bok_ecos' | 'customs' | 'dart' | 'sec'
    source_tier INTEGER NOT NULL DEFAULT 0,
    value REAL NOT NULL,
    prev_value REAL,
    change_pct REAL,
    z_score REAL,
    unit TEXT DEFAULT '',
    signal TEXT NOT NULL DEFAULT 'NEUTRAL', -- 'POSITIVE' | 'NEUTRAL' | 'WARNING' | 'DANGER'
    note TEXT DEFAULT '',
    extra_json TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (series_id, as_of_date)
);
CREATE INDEX IF NOT EXISTS idx_wr_macro_updated
    ON war_room_macro_metrics(series_id, updated_at DESC);

-- 2. 글로벌 7대 쇼크 타임라인 & 나비효과
CREATE TABLE IF NOT EXISTS war_room_shock_events (
    event_id TEXT PRIMARY KEY,
    domain TEXT NOT NULL,                   -- GEOPOLITICS | SANCTIONS_TRADE | POLITICS_POLICY | CYBER_OUTAGE | CORPORATE_SCANDAL | SYSTEMIC_CREDIT | FORCE_MAJEURE
    title TEXT NOT NULL,
    summary TEXT,
    source TEXT NOT NULL,
    source_tier INTEGER NOT NULL DEFAULT 1,
    url TEXT,
    published_at REAL NOT NULL,
    severity_score INTEGER NOT NULL DEFAULT 50,
    market_z_score REAL NOT NULL DEFAULT 0.0,
    verdict TEXT NOT NULL DEFAULT 'UNVERIFIED',
    verdict_reason TEXT,
    butterfly_json TEXT,                    -- 2차·3차 나비효과 단계 리스트 JSON
    affected_sectors_json TEXT,
    affected_symbols_json TEXT,
    raw_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wr_shock_pub
    ON war_room_shock_events(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_wr_shock_domain
    ON war_room_shock_events(domain, published_at DESC);

-- 3. 유튜브 모니터링 화이트리스트 채널 관리 (기본 프리셋 + 사용자 커스텀)
CREATE TABLE IF NOT EXISTS war_room_youtube_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_key TEXT UNIQUE NOT NULL,       -- canonical channel_id ('UC...') 또는 '@handle'
    channel_id TEXT,                        -- 해석된 YouTube UC... ID
    handle TEXT,                            -- '@markets' 등
    name TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT 'GLOBAL',  -- 'GLOBAL' | 'US' | 'KR'
    role TEXT NOT NULL DEFAULT 'narrative', -- 'primary'(1차 원문) | 'narrative'(내러티브 검증 대상)
    source_tier INTEGER NOT NULL DEFAULT 3,
    is_preset INTEGER NOT NULL DEFAULT 0,   -- 1: 기본 프리셋, 0: 사용자 추가
    enabled INTEGER NOT NULL DEFAULT 1,
    notes TEXT DEFAULT '',
    last_checked_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- 4. 유튜브 영상별 주장 추출 & 팩트체크 결과
CREATE TABLE IF NOT EXISTS war_room_youtube_claims (
    video_id TEXT PRIMARY KEY,
    channel_key TEXT NOT NULL,
    channel_name TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at REAL NOT NULL,
    transcript_source TEXT DEFAULT 'rss_desc', -- 'transcript' | 'rss_desc'
    claim_summary TEXT,
    cited_metrics_json TEXT,
    hype_score INTEGER NOT NULL DEFAULT 50,    -- 0~100 (선동·감정 과열도)
    crowd_stance TEXT DEFAULT 'NEUTRAL',       -- 'FEAR' | 'NEUTRAL' | 'GREED'
    verdict TEXT NOT NULL DEFAULT 'UNVERIFIED',
    verdict_reason TEXT,
    counter_data_json TEXT,                    -- 반박/뒷받침 하드 데이터 근거
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wr_yt_claims_pub
    ON war_room_youtube_claims(published_at DESC);

CREATE TABLE IF NOT EXISTS war_room_transcript_attempts (
    video_id TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL,
    last_try REAL NOT NULL
);

-- 5. 이벤트 캘린더 (FOMC, 금통위, CPI, 고용, 주요 실적 D-Day 및 3대 시나리오)
CREATE TABLE IF NOT EXISTS war_room_calendar_events (
    event_key TEXT PRIMARY KEY,
    event_date TEXT NOT NULL,               -- 'YYYY-MM-DD'
    event_time_kst TEXT DEFAULT '',         -- '21:30 KST' 등
    region TEXT NOT NULL DEFAULT 'US',      -- 'US' | 'KR' | 'GLOBAL'
    category TEXT NOT NULL,                 -- 'CENTRAL_BANK' | 'INFLATION' | 'LABOR' | 'GROWTH' | 'EARNINGS'
    title TEXT NOT NULL,
    importance TEXT NOT NULL DEFAULT 'HIGH',-- 'HIGH' | 'MEDIUM'
    consensus_value TEXT DEFAULT '',
    previous_value TEXT DEFAULT '',
    actual_value TEXT DEFAULT '',
    scenarios_json TEXT,                    -- {"hot": "...", "inline": "...", "cool": "..."}
    source TEXT DEFAULT 'schedule',
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wr_cal_date
    ON war_room_calendar_events(event_date ASC);

-- 6. 미래전략실 종합 전략 브리핑 스냅샷 (모드 1 서비스 + 모드 2/3 추후 확장 계약 포함)
CREATE TABLE IF NOT EXISTS war_room_briefings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    trigger_type TEXT NOT NULL DEFAULT 'SCHEDULED', -- 'SCHEDULED' | 'MANUAL' | 'DEFCON_SHIFT'
    integration_mode TEXT NOT NULL DEFAULT 'advisory',
    defcon_level INTEGER NOT NULL DEFAULT 4,        -- 5(순항) ~ 1(비상)
    current_regime TEXT NOT NULL,                   -- GOLDILOCKS | REFLATION | STAGFLATION | DEFLATION
    predicted_regime TEXT NOT NULL,
    transition_probability REAL NOT NULL DEFAULT 0.5,
    growth_score REAL NOT NULL DEFAULT 0.0,
    inflation_score REAL NOT NULL DEFAULT 0.0,
    liquidity_score REAL NOT NULL DEFAULT 0.0,
    credit_stress_score REAL NOT NULL DEFAULT 0.0,
    hard_data_health REAL NOT NULL DEFAULT 50.0,
    crowd_hype_temp REAL NOT NULL DEFAULT 50.0,     -- 0(극단 공포) ~ 100(극단 탐욕)
    hype_divergence_label TEXT DEFAULT 'FACT_ALIGNED',
    headline TEXT NOT NULL,
    executive_summary TEXT NOT NULL,
    outlook_summary TEXT NOT NULL,
    butterfly_impacts_json TEXT,
    blocked_sectors_json TEXT,                      -- Future Phase (모드 3) 확장 예약 필드
    guidance_json TEXT,                             -- Future Phase (모드 2) 확장 예약 필드
    regime_detail_json TEXT,
    model_used TEXT DEFAULT 'rule_based',
    telegram_sent INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_wr_briefings_created
    ON war_room_briefings(created_at DESC);

-- 7. 미래전략실 예측 성적표 (30일 / 90일 후 자동 채점 및 오답노트)
CREATE TABLE IF NOT EXISTS war_room_forecast_scorecard (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    briefing_id INTEGER,
    forecast_date TEXT NOT NULL,            -- 'YYYY-MM-DD'
    horizon_days INTEGER NOT NULL DEFAULT 30, -- 30 | 90
    evaluate_after_date TEXT NOT NULL,      -- 'YYYY-MM-DD'
    predicted_regime TEXT NOT NULL,
    predicted_direction TEXT NOT NULL,      -- 'RISK_ON' | 'NEUTRAL' | 'DEFENSIVE'
    predicted_defcon INTEGER NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.5,
    thesis_summary TEXT NOT NULL,
    baseline_spy REAL,
    baseline_kospi REAL,
    baseline_us10y REAL,
    baseline_vix REAL,
    status TEXT NOT NULL DEFAULT 'PENDING', -- 'PENDING' | 'EVALUATED'
    evaluated_at REAL,
    actual_spy_return_pct REAL,
    actual_kospi_return_pct REAL,
    actual_regime TEXT,
    hit_score REAL,                         -- 0.0 (오판) | 0.5 (부분적중) | 1.0 (적중)
    postmortem_note TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wr_scorecard_status
    ON war_room_forecast_scorecard(status, evaluate_after_date ASC);

-- 8. 모드 2·3 섀도 검증(Shadow Mode) 감사 원장 (1주일 검증 후 실서비스 승격 판단용)
CREATE TABLE IF NOT EXISTS war_room_shadow_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    profile TEXT NOT NULL,                  -- 'isa' | 'real' | 'mock' | 'meritz'
    integration_mode TEXT NOT NULL,         -- 'shadow' | 'context' | 'guarded'
    stage TEXT NOT NULL,                    -- 'MODE2_REBALANCE' | 'MODE2_DISCOVERY' | 'MODE2_SHIFT' | 'MODE3_SIGNAL' | 'MODE3_EXIT' | 'MODE3_US_3SLEEVE'
    rule_name TEXT NOT NULL,
    symbol TEXT DEFAULT '',
    market TEXT DEFAULT 'KR',               -- 'KR' | 'US' | 'PORTFOLIO'
    baseline_action TEXT NOT NULL,
    war_room_action TEXT NOT NULL,
    ref_price REAL,
    defcon_level INTEGER,
    regime TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    eval_status TEXT NOT NULL DEFAULT 'PENDING', -- 'PENDING' | 'EVALUATED'
    eval_after_ts REAL,
    forward_return_pct REAL,
    value_add_label TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_wr_shadow_created
    ON war_room_shadow_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wr_shadow_profile_rule
    ON war_room_shadow_log(profile, rule_name, symbol, created_at DESC);
"""

# 확정된 유튜브 모니터링 기본 프리셋 (Bloomberg, CNBC, 한국경제TV, 매일경제TV + 연준 공식)
DEFAULT_YOUTUBE_PRESETS: List[Dict[str, Any]] = [
    {
        "channel_key": "@markets",
        "channel_id": "UCIALMKvObZNtJ6AmdCLP7Lg",
        "handle": "@markets",
        "name": "Bloomberg Television",
        "region": "GLOBAL",
        "role": "primary",
        "source_tier": 1,
        "notes": "글로벌 거시경제·채권·외환·원자재 1차 공식 방송 프리셋",
    },
    {
        "channel_key": "@CNBCtelevision",
        "channel_id": "UCrp_UI8XtuYfpiqluWLD7Lw",
        "handle": "@CNBCtelevision",
        "name": "CNBC Television",
        "region": "US",
        "role": "primary",
        "source_tier": 1,
        "notes": "미국 증시·실적·연준 위원 인터뷰 1차 방송 프리셋",
    },
    {
        "channel_key": "@hkwowtv",
        "channel_id": "UCF8AeLlUbEpKju6v1H6p8Eg",
        "handle": "@hkwowtv",
        "name": "한국경제TV",
        "region": "KR",
        "role": "narrative",
        "source_tier": 3,
        "notes": "국내 증시·시황 여론 및 내러티브 검증 프리셋",
    },
    {
        "channel_key": "@MKeconomy_TV",
        "channel_id": "UCnfwIKyFYRuqZzzKBDt6JOA",
        "handle": "@MKeconomy_TV",
        "name": "매일경제TV",
        "region": "KR",
        "role": "narrative",
        "source_tier": 3,
        "notes": "국내 거시·산업 뉴스 및 내러티브 검증 프리셋",
    },
    {
        "channel_key": "@federalreserve",
        "channel_id": "UCAzhpt9DmG6PnHXjmJTvRGQ",
        "handle": "@federalreserve",
        "name": "Federal Reserve (미국 연준 공식)",
        "region": "US",
        "role": "primary",
        "source_tier": 0,
        "notes": "FOMC 기자회견·연준 공식 브리핑 1차 원문 채널",
    },
]


async def init_war_room_db(db_path: Optional[str] = None) -> None:
    """공유 intel DB에 미래전략실 테이블을 생성하고 기본 유튜브 프리셋을 시드한다."""
    await intel_db.init_intel_db(db_path)
    conn = await intel_db.get_intel_connection(db_path)
    try:
        await conn.executescript(WAR_ROOM_SCHEMA_SQL)
        now = time.time()
        for preset in DEFAULT_YOUTUBE_PRESETS:
            await conn.execute(
                """
                INSERT OR IGNORE INTO war_room_youtube_channels
                    (channel_key, channel_id, handle, name, region, role, source_tier, is_preset, enabled, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?)
                """,
                (
                    preset["channel_key"],
                    preset["channel_id"],
                    preset["handle"],
                    preset["name"],
                    preset["region"],
                    preset["role"],
                    preset["source_tier"],
                    preset["notes"],
                    now,
                    now,
                ),
            )
        await conn.commit()
    finally:
        await conn.close()


# --- Macro Metrics CRUD ---

async def upsert_macro_metrics(conn: aiosqlite.Connection, metrics: List[Dict[str, Any]]) -> int:
    if not metrics:
        return 0
    import math

    now = time.time()
    count = 0
    for m in metrics:
        try:
            val_f = float(m["value"])
            if not math.isfinite(val_f):
                continue
        except (TypeError, ValueError, KeyError):
            continue
        as_of = str(m.get("as_of_date") or time.strftime("%Y-%m-%d"))
        await conn.execute(
            """
            INSERT INTO war_room_macro_metrics (
                series_id, as_of_date, name, region, category, horizon, source, source_tier,
                value, prev_value, change_pct, z_score, unit, signal, note, extra_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(series_id, as_of_date) DO UPDATE SET
                name=excluded.name,
                region=excluded.region,
                category=excluded.category,
                horizon=excluded.horizon,
                source=excluded.source,
                source_tier=excluded.source_tier,
                value=excluded.value,
                prev_value=excluded.prev_value,
                change_pct=excluded.change_pct,
                z_score=excluded.z_score,
                unit=excluded.unit,
                signal=excluded.signal,
                note=excluded.note,
                extra_json=excluded.extra_json,
                updated_at=excluded.updated_at
            """,
            (
                m["series_id"],
                as_of,
                m["name"],
                m.get("region", "US"),
                m.get("category", "MARKET"),
                m.get("horizon", "COINCIDENT"),
                m.get("source", "yfinance"),
                int(m.get("source_tier", 0)),
                val_f,
                m.get("prev_value"),
                m.get("change_pct"),
                m.get("z_score"),
                m.get("unit", ""),
                m.get("signal", "NEUTRAL"),
                m.get("note", ""),
                json.dumps(m.get("extra") or {}, ensure_ascii=False),
                now,
            ),
        )
        count += 1
    await conn.commit()
    return count


async def get_latest_macro_metrics(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    """series_id별 가장 최신 관측치 1건씩 반환한다."""
    cur = await conn.execute(
        """
        SELECT m.*
        FROM war_room_macro_metrics m
        INNER JOIN (
            SELECT series_id, MAX(as_of_date) AS max_date
            FROM war_room_macro_metrics
            GROUP BY series_id
        ) latest
        ON m.series_id = latest.series_id AND m.as_of_date = latest.max_date
        ORDER BY m.horizon ASC, m.region ASC, m.category ASC, m.series_id ASC
        """
    )
    rows = []
    for r in await cur.fetchall():
        d = dict(r)
        try:
            d["extra"] = json.loads(d.get("extra_json") or "{}")
        except Exception:
            d["extra"] = {}
        rows.append(d)
    return rows


# --- Shock Events CRUD ---

async def upsert_shock_events(conn: aiosqlite.Connection, events: List[Dict[str, Any]]) -> int:
    if not events:
        return 0
    now = time.time()
    count = 0
    for ev in events:
        await conn.execute(
            """
            INSERT INTO war_room_shock_events (
                event_id, domain, title, summary, source, source_tier, url, published_at,
                severity_score, market_z_score, verdict, verdict_reason,
                butterfly_json, affected_sectors_json, affected_symbols_json, raw_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                severity_score=excluded.severity_score,
                market_z_score=excluded.market_z_score,
                verdict=excluded.verdict,
                verdict_reason=excluded.verdict_reason,
                butterfly_json=excluded.butterfly_json,
                affected_sectors_json=excluded.affected_sectors_json,
                affected_symbols_json=excluded.affected_symbols_json,
                updated_at=excluded.updated_at
            """,
            (
                ev["event_id"],
                ev["domain"],
                ev["title"],
                ev.get("summary", ""),
                ev.get("source", ""),
                int(ev.get("source_tier", 1)),
                ev.get("url", ""),
                float(ev.get("published_at") or now),
                int(ev.get("severity_score", 50)),
                float(ev.get("market_z_score", 0.0)),
                ev.get("verdict", "UNVERIFIED"),
                ev.get("verdict_reason", ""),
                json.dumps(ev.get("butterfly_chain") or [], ensure_ascii=False),
                json.dumps(ev.get("affected_sectors") or [], ensure_ascii=False),
                json.dumps(ev.get("affected_symbols") or [], ensure_ascii=False),
                json.dumps(ev.get("raw_json") or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        count += 1
    await conn.commit()
    return count


async def get_existing_shock_event_state(
    conn: aiosqlite.Connection, *, lookback_days: int = 14
) -> Dict[str, Dict[str, Any]]:
    """이미 저장된 쇼크 이벤트의 (verdict, market_z_score, title, domain, published_at) 맵을 반환해 중복 재처리를 방지한다."""
    cutoff = time.time() - lookback_days * 86400
    cur = await conn.execute(
        "SELECT event_id, domain, title, verdict, market_z_score, published_at "
        "FROM war_room_shock_events WHERE published_at >= ?",
        (cutoff,),
    )
    return {r["event_id"]: dict(r) for r in await cur.fetchall()}


async def list_shock_events(
    conn: aiosqlite.Connection,
    *,
    domain: Optional[str] = None,
    limit: int = 50,
    lookback_days: int = 14,
) -> List[Dict[str, Any]]:
    cutoff = time.time() - lookback_days * 86400
    params: List[Any] = [cutoff]
    where = "WHERE published_at >= ?"
    if domain and domain != "ALL":
        where += " AND domain = ?"
        params.append(domain)
    params.append(limit)
    cur = await conn.execute(
        f"SELECT * FROM war_room_shock_events {where} ORDER BY published_at DESC, severity_score DESC LIMIT ?",
        params,
    )
    out = []
    for r in await cur.fetchall():
        d = dict(r)
        for col, key in (
            ("butterfly_json", "butterfly_chain"),
            ("affected_sectors_json", "affected_sectors"),
            ("affected_symbols_json", "affected_symbols"),
        ):
            try:
                d[key] = json.loads(d.get(col) or "[]")
            except Exception:
                d[key] = []
        out.append(d)
    return out


# --- YouTube Channels & Claims CRUD ---

async def list_youtube_channels(
    conn: aiosqlite.Connection, *, only_enabled: bool = False
) -> List[Dict[str, Any]]:
    where = "WHERE enabled = 1" if only_enabled else ""
    cur = await conn.execute(
        f"SELECT * FROM war_room_youtube_channels {where} ORDER BY is_preset DESC, id ASC"
    )
    return [dict(r) for r in await cur.fetchall()]


async def add_youtube_channel(
    conn: aiosqlite.Connection,
    *,
    channel_key: str,
    name: str,
    channel_id: str = "",
    handle: str = "",
    region: str = "KR",
    role: str = "narrative",
    notes: str = "",
) -> int:
    now = time.time()
    tier = 1 if role == "primary" else 3
    cur = await conn.execute(
        """
        INSERT INTO war_room_youtube_channels (
            channel_key, channel_id, handle, name, region, role, source_tier, is_preset, enabled, notes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?, ?)
        ON CONFLICT(channel_key) DO UPDATE SET
            name=excluded.name,
            channel_id=CASE WHEN excluded.channel_id != '' THEN excluded.channel_id ELSE war_room_youtube_channels.channel_id END,
            handle=CASE WHEN excluded.handle != '' THEN excluded.handle ELSE war_room_youtube_channels.handle END,
            region=excluded.region,
            role=excluded.role,
            source_tier=excluded.source_tier,
            enabled=1,
            notes=excluded.notes,
            updated_at=excluded.updated_at
        """,
        (channel_key.strip(), channel_id.strip(), handle.strip(), name.strip(), region, role, tier, notes.strip(), now, now),
    )
    await conn.commit()
    return int(cur.lastrowid or 0)


async def update_youtube_channel_resolved_id(
    conn: aiosqlite.Connection, channel_key: str, channel_id: str
) -> None:
    await conn.execute(
        "UPDATE war_room_youtube_channels SET channel_id = ?, last_checked_at = ?, updated_at = ? WHERE channel_key = ?",
        (channel_id, time.time(), time.time(), channel_key),
    )
    await conn.commit()


async def toggle_youtube_channel(conn: aiosqlite.Connection, channel_id_pk: int, enabled: bool) -> None:
    await conn.execute(
        "UPDATE war_room_youtube_channels SET enabled = ?, updated_at = ? WHERE id = ?",
        (1 if enabled else 0, time.time(), channel_id_pk),
    )
    await conn.commit()


async def delete_youtube_channel(conn: aiosqlite.Connection, channel_id_pk: int) -> bool:
    """사용자가 추가한 커스텀 채널을 삭제한다 (프리셋은 삭제 대신 비활성화 권장)."""
    cur = await conn.execute(
        "DELETE FROM war_room_youtube_channels WHERE id = ? AND is_preset = 0",
        (channel_id_pk,),
    )
    await conn.commit()
    return (cur.rowcount or 0) > 0


async def upsert_youtube_claims(conn: aiosqlite.Connection, claims: List[Dict[str, Any]]) -> int:
    if not claims:
        return 0
    now = time.time()
    count = 0
    for c in claims:
        await conn.execute(
            """
            INSERT INTO war_room_youtube_claims (
                video_id, channel_key, channel_name, title, url, published_at,
                transcript_source, claim_summary, cited_metrics_json, hype_score,
                crowd_stance, verdict, verdict_reason, counter_data_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(video_id) DO UPDATE SET
                transcript_source=excluded.transcript_source,
                claim_summary=excluded.claim_summary,
                cited_metrics_json=excluded.cited_metrics_json,
                hype_score=excluded.hype_score,
                crowd_stance=excluded.crowd_stance,
                verdict=excluded.verdict,
                verdict_reason=excluded.verdict_reason,
                counter_data_json=CASE WHEN excluded.counter_data_json='{}'
                    THEN war_room_youtube_claims.counter_data_json ELSE excluded.counter_data_json END
            WHERE war_room_youtube_claims.transcript_source<>'transcript'
               OR excluded.transcript_source='transcript'
            """,
            (
                c["video_id"],
                c["channel_key"],
                c["channel_name"],
                c["title"],
                c["url"],
                float(c.get("published_at") or now),
                c.get("transcript_source", "rss_desc"),
                c.get("claim_summary", ""),
                json.dumps(c.get("cited_metrics") or [], ensure_ascii=False),
                int(c.get("hype_score", 50)),
                c.get("crowd_stance", "NEUTRAL"),
                c.get("verdict", "UNVERIFIED"),
                c.get("verdict_reason", ""),
                json.dumps(c.get("counter_data") or {}, ensure_ascii=False),
                now,
            ),
        )
        count += 1
    await conn.commit()
    return count


async def get_existing_youtube_video_ids(
    conn: aiosqlite.Connection, *, lookback_days: int = 30
) -> set[str]:
    """이미 수집·검증된 유튜브 video_id 집합을 반환하여 자막 재요청 및 중복 처리를 원천 차단한다."""
    cutoff = time.time() - lookback_days * 86400
    cur = await conn.execute(
        "SELECT video_id FROM war_room_youtube_claims WHERE published_at >= ?",
        (cutoff,),
    )
    return {str(r["video_id"]) for r in await cur.fetchall()}


async def list_youtube_claims(
    conn: aiosqlite.Connection, *, limit: int = 30, lookback_days: int = 14
) -> List[Dict[str, Any]]:
    cutoff = time.time() - lookback_days * 86400
    cur = await conn.execute(
        "SELECT * FROM war_room_youtube_claims WHERE published_at >= ? ORDER BY published_at DESC LIMIT ?",
        (cutoff, limit),
    )
    out = []
    for r in await cur.fetchall():
        d = dict(r)
        try:
            d["cited_metrics"] = json.loads(d.get("cited_metrics_json") or "[]")
        except Exception:
            d["cited_metrics"] = []
        try:
            d["counter_data"] = json.loads(d.get("counter_data_json") or "{}")
        except Exception:
            d["counter_data"] = {}
        out.append(d)
    return out


# --- Calendar Events CRUD ---

async def upsert_calendar_events(conn: aiosqlite.Connection, events: List[Dict[str, Any]]) -> int:
    if not events:
        return 0
    now = time.time()
    count = 0
    for ev in events:
        legacy_key = ev.get("legacy_event_key")
        if legacy_key and legacy_key != ev["event_key"]:
            await conn.execute(
                """
                UPDATE war_room_calendar_events AS old
                SET event_key = ?
                WHERE old.event_key = ? AND old.title = ? AND old.source = 'finnhub'
                    AND NOT EXISTS (SELECT 1 FROM war_room_calendar_events WHERE event_key = ?)
                """,
                (ev["event_key"], legacy_key, ev["title"], ev["event_key"]),
            )
        await conn.execute(
            """
            INSERT INTO war_room_calendar_events (
                event_key, event_date, event_time_kst, region, category, title, importance,
                consensus_value, previous_value, actual_value, scenarios_json, source, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_key) DO UPDATE SET
                event_date=excluded.event_date,
                event_time_kst=excluded.event_time_kst,
                category=excluded.category,
                importance=excluded.importance,
                consensus_value=CASE WHEN excluded.consensus_value != '' THEN excluded.consensus_value ELSE war_room_calendar_events.consensus_value END,
                previous_value=CASE WHEN excluded.previous_value != '' THEN excluded.previous_value ELSE war_room_calendar_events.previous_value END,
                actual_value=CASE WHEN excluded.actual_value != '' THEN excluded.actual_value ELSE war_room_calendar_events.actual_value END,
                scenarios_json=excluded.scenarios_json,
                updated_at=excluded.updated_at
            """,
            (
                ev["event_key"],
                ev["event_date"],
                ev.get("event_time_kst", ""),
                ev.get("region", "US"),
                ev.get("category", "CENTRAL_BANK"),
                ev["title"],
                ev.get("importance", "HIGH"),
                str(ev.get("consensus_value") or ""),
                str(ev.get("previous_value") or ""),
                str(ev.get("actual_value") or ""),
                json.dumps(ev.get("scenarios") or {}, ensure_ascii=False),
                ev.get("source", "schedule"),
                now,
            ),
        )
        count += 1
    await conn.commit()
    return count


async def list_calendar_events(
    conn: aiosqlite.Connection,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 80,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if start_date:
        clauses.append("event_date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("event_date <= ?")
        params.append(end_date)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    cur = await conn.execute(
        f"SELECT * FROM war_room_calendar_events {where} ORDER BY event_date ASC, importance ASC LIMIT ?",
        params,
    )
    out = []
    for r in await cur.fetchall():
        d = dict(r)
        try:
            d["scenarios"] = json.loads(d.get("scenarios_json") or "{}")
        except Exception:
            d["scenarios"] = {}
        out.append(d)
    return out


# --- Briefings CRUD ---

async def save_briefing(conn: aiosqlite.Connection, briefing: Dict[str, Any]) -> int:
    now = float(briefing.get("created_at") or time.time())
    cur = await conn.execute(
        """
        INSERT INTO war_room_briefings (
            created_at, trigger_type, integration_mode, defcon_level,
            current_regime, predicted_regime, transition_probability,
            growth_score, inflation_score, liquidity_score, credit_stress_score,
            hard_data_health, crowd_hype_temp, hype_divergence_label,
            headline, executive_summary, outlook_summary,
            butterfly_impacts_json, blocked_sectors_json, guidance_json,
            regime_detail_json, model_used, telegram_sent
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now,
            briefing.get("trigger_type", "SCHEDULED"),
            briefing.get("integration_mode", "advisory"),
            int(briefing.get("defcon_level", 4)),
            briefing.get("current_regime", "GOLDILOCKS"),
            briefing.get("predicted_regime", "GOLDILOCKS"),
            float(briefing.get("transition_probability", 0.5)),
            float(briefing.get("growth_score", 0.0)),
            float(briefing.get("inflation_score", 0.0)),
            float(briefing.get("liquidity_score", 0.0)),
            float(briefing.get("credit_stress_score", 0.0)),
            float(briefing.get("hard_data_health", 50.0)),
            float(briefing.get("crowd_hype_temp", 50.0)),
            briefing.get("hype_divergence_label", "FACT_ALIGNED"),
            briefing.get("headline", ""),
            briefing.get("executive_summary", ""),
            briefing.get("outlook_summary", ""),
            json.dumps(briefing.get("butterfly_impacts") or [], ensure_ascii=False),
            json.dumps(briefing.get("blocked_sectors") or [], ensure_ascii=False),
            json.dumps(briefing.get("guidance") or {}, ensure_ascii=False),
            json.dumps(briefing.get("regime_detail") or {}, ensure_ascii=False),
            briefing.get("model_used", "rule_based"),
            1 if briefing.get("telegram_sent") else 0,
        ),
    )
    await conn.commit()
    return int(cur.lastrowid or 0)


async def get_latest_briefing(conn: aiosqlite.Connection) -> Optional[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM war_room_briefings ORDER BY created_at DESC LIMIT 1")
    row = await cur.fetchone()
    if not row:
        return None
    return _hydrate_briefing(dict(row))


async def list_briefings(conn: aiosqlite.Connection, limit: int = 20) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT * FROM war_room_briefings ORDER BY created_at DESC LIMIT ?", (limit,)
    )
    return [_hydrate_briefing(dict(r)) for r in await cur.fetchall()]


def _hydrate_briefing(d: Dict[str, Any]) -> Dict[str, Any]:
    for col, key, default in (
        ("butterfly_impacts_json", "butterfly_impacts", []),
        ("blocked_sectors_json", "blocked_sectors", []),
        ("guidance_json", "guidance", {}),
        ("regime_detail_json", "regime_detail", {}),
    ):
        try:
            d[key] = json.loads(d.get(col) or json.dumps(default))
        except Exception:
            d[key] = default
    return d


# --- Forecast Scorecard CRUD ---

async def record_forecast(conn: aiosqlite.Connection, record: Dict[str, Any]) -> int:
    now = time.time()
    cur = await conn.execute(
        """
        INSERT INTO war_room_forecast_scorecard (
            briefing_id, forecast_date, horizon_days, evaluate_after_date,
            predicted_regime, predicted_direction, predicted_defcon, confidence,
            thesis_summary, baseline_spy, baseline_kospi, baseline_us10y, baseline_vix,
            status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
        """,
        (
            record.get("briefing_id"),
            record["forecast_date"],
            int(record.get("horizon_days", 30)),
            record["evaluate_after_date"],
            record["predicted_regime"],
            record["predicted_direction"],
            int(record.get("predicted_defcon", 4)),
            float(record.get("confidence", 0.5)),
            record.get("thesis_summary", ""),
            record.get("baseline_spy"),
            record.get("baseline_kospi"),
            record.get("baseline_us10y"),
            record.get("baseline_vix"),
            now,
        ),
    )
    await conn.commit()
    return int(cur.lastrowid or 0)


async def list_forecasts(
    conn: aiosqlite.Connection, *, status: Optional[str] = None, limit: int = 50
) -> List[Dict[str, Any]]:
    if status:
        cur = await conn.execute(
            "SELECT * FROM war_room_forecast_scorecard WHERE status = ? ORDER BY forecast_date DESC, id DESC LIMIT ?",
            (status, limit),
        )
    else:
        cur = await conn.execute(
            "SELECT * FROM war_room_forecast_scorecard ORDER BY forecast_date DESC, id DESC LIMIT ?",
            (limit,),
        )
    return [dict(r) for r in await cur.fetchall()]


async def update_forecast_evaluation(
    conn: aiosqlite.Connection,
    forecast_id: int,
    *,
    actual_spy_return_pct: Optional[float],
    actual_kospi_return_pct: Optional[float],
    actual_regime: str,
    hit_score: float,
    postmortem_note: str,
) -> None:
    await conn.execute(
        """
        UPDATE war_room_forecast_scorecard
        SET status = 'EVALUATED',
            evaluated_at = ?,
            actual_spy_return_pct = ?,
            actual_kospi_return_pct = ?,
            actual_regime = ?,
            hit_score = ?,
            postmortem_note = ?
        WHERE id = ?
        """,
        (
            time.time(),
            actual_spy_return_pct,
            actual_kospi_return_pct,
            actual_regime,
            float(hit_score),
            postmortem_note,
            forecast_id,
        ),
    )
    await conn.commit()


# --- Shadow Audit Log CRUD ---

async def record_shadow_event(
    conn: aiosqlite.Connection,
    entry: Dict[str, Any],
    *,
    dedupe_window_sec: float = 1800.0,
) -> Optional[int]:
    """모드 2·3 섀도 가상 개입(또는 활성 개입) 이력을 기록한다 (동일 프로필·룰·종목 30분 내 중복 억제)."""
    now = float(entry.get("created_at") or time.time())
    profile = str(entry.get("profile") or "default")
    rule_name = str(entry.get("rule_name") or "UNKNOWN")
    symbol = str(entry.get("symbol") or "").upper()

    cur = await conn.execute(
        """
        SELECT id FROM war_room_shadow_log
        WHERE profile = ? AND rule_name = ? AND symbol = ? AND created_at >= ?
        ORDER BY created_at DESC LIMIT 1
        """,
        (profile, rule_name, symbol, now - dedupe_window_sec),
    )
    if await cur.fetchone():
        return None

    raw_ref = entry.get("ref_price")
    ref_price: Optional[float] = None
    if raw_ref is not None:
        try:
            rf = float(raw_ref)
            if rf > 0 and rf == rf and rf != float("inf"):
                ref_price = rf
        except (TypeError, ValueError):
            ref_price = None

    has_price_target = ref_price is not None and symbol not in ("", "PORTFOLIO")
    eval_status = "PENDING" if has_price_target else "INFO_ONLY"
    eval_after = float(entry.get("eval_after_ts") or (now + 7 * 86400)) if has_price_target else None
    cur = await conn.execute(
        """
        INSERT INTO war_room_shadow_log (
            created_at, profile, integration_mode, stage, rule_name, symbol, market,
            baseline_action, war_room_action, ref_price, defcon_level, regime, reason,
            eval_status, eval_after_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now,
            profile,
            str(entry.get("integration_mode") or "shadow"),
            str(entry.get("stage") or "MODE3_SIGNAL"),
            rule_name,
            symbol,
            str(entry.get("market") or "KR"),
            str(entry.get("baseline_action") or ""),
            str(entry.get("war_room_action") or ""),
            ref_price,
            entry.get("defcon_level"),
            str(entry.get("regime") or ""),
            str(entry.get("reason") or ""),
            eval_status,
            eval_after,
        ),
    )
    await conn.commit()
    return int(cur.lastrowid or 0)


async def list_shadow_events(
    conn: aiosqlite.Connection,
    *,
    profile: Optional[str] = None,
    limit: int = 100,
    lookback_days: int = 14,
) -> List[Dict[str, Any]]:
    cutoff = time.time() - lookback_days * 86400
    params: List[Any] = [cutoff]
    where = "WHERE created_at >= ?"
    if profile and profile != "ALL":
        where += " AND profile = ?"
        params.append(profile)
    params.append(limit)
    cur = await conn.execute(
        f"SELECT * FROM war_room_shadow_log {where} ORDER BY created_at DESC LIMIT ?",
        params,
    )
    return [dict(r) for r in await cur.fetchall()]


async def update_shadow_evaluation(
    conn: aiosqlite.Connection,
    event_id: int,
    *,
    forward_return_pct: float,
    value_add_label: str,
) -> None:
    await conn.execute(
        """
        UPDATE war_room_shadow_log
        SET eval_status = 'EVALUATED',
            forward_return_pct = ?,
            value_add_label = ?
        WHERE id = ?
        """,
        (round(float(forward_return_pct), 2), value_add_label, event_id),
    )
    await conn.commit()
