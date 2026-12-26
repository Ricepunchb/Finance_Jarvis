# core/db.py
"""SQLite 기반 영속성 계층.

Redis 대신 SQLite를 쓰는 이유: 개인 단일 프로세스 시스템에서는 별도로 떠 있어야 하는
서버(자체가 장애점이 됨) 없이 파일 기반 ACID를 보장하는 쪽이 더 견고하다. 크래시 후
재기동 시 order_intents/positions 상태를 신뢰할 수 있어야 하므로, 모든 쓰기는 커밋을
명시적으로 기다린다 (버퍼링된 채로 죽으면 reconciliation의 전제가 깨진다).
"""
from datetime import datetime, timedelta
import json
import logging
import math
from pathlib import Path
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiosqlite

from core.config import settings
from core.ledger.schema import SCHEMA as LEDGER_SCHEMA, ensure_order_source

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolio_symbols (
    symbol TEXT PRIMARY KEY,
    market TEXT NOT NULL DEFAULT 'domestic',   -- 'domestic' | 'overseas'
    exchange TEXT,                              -- overseas일 때만: NASD/NYSE/AMEX 등 (OVRS_EXCG_CD)
    added_at REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);

-- append-only: 모든 제안/승인/거부 이력을 영구 보존 (audit trail)
CREATE TABLE IF NOT EXISTS target_weights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    weight REAL NOT NULL,
    status TEXT NOT NULL,       -- PROPOSED | APPROVED | REJECTED
    proposed_by TEXT NOT NULL,  -- 'manual' | 'llm'
    rationale TEXT,
    proposed_at REAL NOT NULL,
    decided_at REAL
);

-- 파생(materialized) 테이블: 엔진은 오직 이 테이블만 읽는다. 승인 안 된 종목은 여기 없음
-- -> "미승인 종목은 절대 매매하지 않는다"가 단순 조회 하나로 보장된다.
CREATE TABLE IF NOT EXISTS active_target_weights (
    symbol TEXT PRIMARY KEY,
    weight REAL NOT NULL,
    approved_at REAL NOT NULL,
    source_proposal_id INTEGER NOT NULL
);

-- KIS 잔고조회 결과로 주기적으로 강제 재동기화되는 ground truth 포지션
CREATE TABLE IF NOT EXISTS positions (
    symbol TEXT PRIMARY KEY,
    qty REAL NOT NULL DEFAULT 0,
    avg_price REAL NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'KRW',
    last_synced_at REAL NOT NULL
);

-- 엔진의 루프 1회 통과를 식별 (order_intents의 (symbol, cycle_id) UNIQUE 제약의 기준)
CREATE TABLE IF NOT EXISTS cycles (
    cycle_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS order_intents (
    intent_id TEXT PRIMARY KEY,
    cycle_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL DEFAULT 'domestic',
    side TEXT NOT NULL,             -- buy | sell
    qty REAL NOT NULL,
    order_type TEXT NOT NULL,       -- limit | market
    price REAL,
    status TEXT NOT NULL,           -- PENDING | SUBMITTED | FILLED | PARTIALLY_FILLED | REJECTED | CANCELLED | NOT_SUBMITTED | UNKNOWN
    kis_order_no TEXT,
    client_match_key TEXT NOT NULL,
    reason TEXT,
    arrival_price REAL,
    execution_style TEXT,
    revise_count INTEGER NOT NULL DEFAULT 0,
    exchange_code TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (symbol, cycle_id)
);

CREATE TABLE IF NOT EXISTS fills (
    fill_id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL REFERENCES order_intents(intent_id),
    qty REAL NOT NULL,
    price REAL NOT NULL,
    filled_at REAL NOT NULL,
    source TEXT NOT NULL            -- WS | REST_POLL
);

-- 주문 시점 원가를 보존한다. 체결 후 잔고 동기화로 원가가 사라져도 손실을 계산한다.
CREATE TABLE IF NOT EXISTS sell_context (
    intent_id TEXT PRIMARY KEY REFERENCES order_intents(intent_id),
    basis REAL NOT NULL,
    partial_exit INTEGER NOT NULL
);

-- 싱글턴 key-value: run flag, kill-switch, heartbeat, 락 정보, 일일손실 누적 등
CREATE TABLE IF NOT EXISTS engine_state (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS decision_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    ts REAL NOT NULL,
    current_weight REAL,
    target_weight REAL,
    drift REAL,
    tech_signal TEXT,
    sentiment_signal TEXT,
    action TEXT NOT NULL,           -- NO_OP | BUY | SELL
    qty REAL,
    reason TEXT,
    intent_id TEXT REFERENCES order_intents(intent_id),
    context_json TEXT               -- 원시 입력 스냅샷(JSON, 재현/디버깅용) - 사후 복구 불가하므로 항상 채울 것
);

CREATE INDEX IF NOT EXISTS idx_decision_symbol_cycle ON decision_log(symbol, cycle_id);
CREATE INDEX IF NOT EXISTS idx_intents_symbol_time ON order_intents(symbol, created_at);
CREATE INDEX IF NOT EXISTS idx_fills_intent ON fills(intent_id);

-- 30분봉 캐시(국내는 1분봉을 리샘플링, 해외는 KIS가 30분봉을 직접 반환) — 매 사이클
-- KIS를 다시 때리지 않도록 재사용한다.
CREATE TABLE IF NOT EXISTS intraday_bars (
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,        -- 'domestic' | 'overseas'
    bar_start REAL NOT NULL,     -- epoch seconds, 30분 버킷 시작 시각 (KST 09:00 앵커)
    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
    volume REAL NOT NULL,
    PRIMARY KEY (symbol, market, bar_start)
);

-- 펀더멘털 밸류에이션 입력값 캐시. 분기 단위로만 바뀌는 데이터라 사이클마다 재조회하지 않는다.
CREATE TABLE IF NOT EXISTS fundamentals_cache (
    symbol TEXT PRIMARY KEY,
    per REAL, pbr REAL, per_percentile REAL, pbr_percentile REAL,
    target_price_mean REAL, target_gap_pct REAL, recomm_mean REAL,
    w52_position_pct REAL,
    roe REAL, debt_ratio REAL,
    raw_json TEXT,
    fetched_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS news_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    source TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    published_at REAL,
    raw_text TEXT,
    fetched_at REAL NOT NULL,
    sentiment_score REAL,
    sentiment_reasoning TEXT
);

-- AI 포트폴리오 에이전트: 리밸런싱 제안 1건 = 비중변경(+추후 종목추가/제외)을 묶은 이벤트.
-- target_weights 행들이 이 이벤트를 rebalance_event_id로 역참조해 어느 제안에서 나왔는지 추적한다.
CREATE TABLE IF NOT EXISTS rebalance_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_type TEXT NOT NULL,        -- 'MANUAL' | 'SCHEDULED' | 'DISCOVERY' | 'DRIFT' | 'NEWS_EVENT' | 'ROLLBACK'
    trigger_detail TEXT,
    autonomy_mode TEXT NOT NULL,       -- 'approval_gated' | 'full_auto' (실행 시점 스냅샷)
    status TEXT NOT NULL,              -- RUNNING | PROPOSED | APPROVED | REJECTED | AUTO_APPLIED | BLOCKED | FAILED | SKIPPED
    rationale TEXT,
    symbols_added TEXT,                -- JSON [{symbol, name, rationale}]
    symbols_removed TEXT,              -- JSON [{symbol, rationale}]
    prior_snapshot_json TEXT NOT NULL, -- 실행 직전 {symbol: weight} + 종목 세트
    proposed_snapshot_json TEXT,       -- 제안된 사후 상태 (검증 실패 시 NULL)
    context_json TEXT,                 -- LLM 입출력 전체 스냅샷 (decision_log와 동일하게 항상 채울 것)
    error TEXT,
    created_at REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT,                   -- 'human' | 'circuit_breaker' | 'auto'
    effective_at REAL,
    superseded_by_event_id INTEGER,
    ever_executable INTEGER NOT NULL DEFAULT 0,
    discarded_reason TEXT
);

-- 종목 발굴 후보 풀. LLM은 이 안에서만 신규 편입을 제안할 수 있다 (환각 티커 방지) —
-- 여기 들어오는 시점에 이미 KIS 실재성 검증을 통과한 것만 담긴다.
CREATE TABLE IF NOT EXISTS candidate_universe (
    symbol TEXT PRIMARY KEY,
    market TEXT NOT NULL DEFAULT 'domestic',
    exchange TEXT,
    name TEXT,
    universe_tag TEXT NOT NULL,        -- 'KOSPI_LARGE_CAP' | 'MANUAL_WATCHLIST' | 'DYNAMIC' 등
    validated_at REAL,
    added_at REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    sources_json TEXT,                 -- 동적 후보: {source: evidence} (어느 발굴 소스가 왜 잡았는지)
    last_seen_at REAL,
    expires_at REAL                    -- NULL이면 만료 없음 (시드/수동 후보)
);

-- KIS 종목 마스터 파일(kospi/kosdaq_code.mst)의 필요한 컬럼만. 하루 1회 전체 교체.
CREATE TABLE IF NOT EXISTS stock_master (
    symbol TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    market TEXT NOT NULL,              -- 'KOSPI' | 'KOSDAQ'
    sector_code TEXT,                  -- 지수업종 대분류
    market_cap_eok REAL,               -- 전일기준 시가총액(억원)
    roe REAL,
    is_excluded INTEGER NOT NULL,      -- 보통주 외/거래정지/정리매매/관리/시장경고/SPAC/ETP 중 하나라도 해당
    refreshed_at REAL NOT NULL
);

-- KIS 테마 마스터 파일(theme_code.mst). 종목 하나가 여러 테마에 속한다.
CREATE TABLE IF NOT EXISTS stock_theme (
    theme_code TEXT NOT NULL,
    theme_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    PRIMARY KEY (theme_code, symbol)
);
CREATE INDEX IF NOT EXISTS idx_stock_theme_symbol ON stock_theme(symbol);

-- 종목별 편입 논거. 나중에 "왜 이 종목을 뺐는지" 판단할 근거로 재사용한다.
CREATE TABLE IF NOT EXISTS symbol_thesis (
    symbol TEXT PRIMARY KEY,
    added_reason TEXT,
    added_by TEXT NOT NULL,            -- 'manual' | 'llm'
    thesis_json TEXT,
    source_event_id INTEGER,           -- rebalance_events.id, 수동 추가는 NULL
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- 분석 대시보드용 일봉 종가 캐시. 과거 일자는 불변이라 한 번 받으면 다시 조회하지 않는다.
-- date는 거래소 현지 거래일(국내 KST, 해외 미국 현지일) 'YYYY-MM-DD'.
CREATE TABLE IF NOT EXISTS daily_bars (
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,              -- 'domestic' | 'overseas'
    date TEXT NOT NULL,
    close REAL NOT NULL,
    PRIMARY KEY (symbol, market, date)
);

-- 백테스팅용 전체 OHLCV 일봉 캐시. 과거 일봉 지표(RSI/MACD/BB/ATR) 재현용.
CREATE TABLE IF NOT EXISTS backtest_bars (
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,              -- 'domestic' | 'overseas'
    date TEXT NOT NULL,                -- 'YYYY-MM-DD'
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    PRIMARY KEY (symbol, market, date)
);
CREATE INDEX IF NOT EXISTS idx_backtest_bars_date ON backtest_bars(date);

-- AI 종목 발굴 및 뉴스/리포트 분석 묶음 (발굴 갱신 1회 = 1묶음)
CREATE TABLE IF NOT EXISTS insight_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_type TEXT NOT NULL,          -- 'SCHEDULED' | 'MANUAL'
    status TEXT NOT NULL,                -- RUNNING | DONE | PARTIAL | FAILED
    started_at REAL NOT NULL,
    finished_at REAL,
    window_start REAL,                   -- 보유종목 뉴스 집계 구간 시작
    counts_json TEXT,                    -- {broker_report, new_report, market_headline, holding_news, candidate, shortlist}
    refresh_summary_json TEXT,           -- 발굴 summary 스냅샷
    digest_json TEXT,                    -- LLM 다이제스트 (headline, themes, notable_symbols, risks, holdings_watch)
    digest_error TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_insight_batches_started ON insight_batches(started_at DESC);

-- 묶음 안의 개별 항목 (리포트/헤드라인/보유뉴스/발굴후보)
CREATE TABLE IF NOT EXISTS insight_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES insight_batches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                  -- broker_report | market_headline | holding_news | candidate
    symbol TEXT,
    name TEXT,
    title TEXT,
    source TEXT,
    url TEXT,
    published_at REAL,
    ref_id TEXT,                         -- broker_report: research_id
    is_new INTEGER NOT NULL DEFAULT 0,   -- 이 묶음에서 처음 본 항목
    payload_json TEXT                    -- 상세 데이터 JSON
);
CREATE INDEX IF NOT EXISTS idx_insight_items_batch ON insight_items(batch_id, kind);
CREATE INDEX IF NOT EXISTS idx_insight_items_symbol ON insight_items(symbol);

-- 증권사 리포트 본문 및 LLM 분석 캐시
CREATE TABLE IF NOT EXISTS research_reports (
    research_id INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL,
    name TEXT,
    broker TEXT,
    title TEXT,
    write_date TEXT,
    read_count INTEGER,
    opinion TEXT,
    target_price REAL,
    price_at_write REAL,
    content_text TEXT,
    attach_url TEXT,
    end_url TEXT,
    analysis_json TEXT,                  -- {stance, summary, key_points, catalysts, risks}
    analyzed_at REAL,
    fetched_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_research_reports_symbol ON research_reports(symbol);
CREATE INDEX IF NOT EXISTS idx_research_reports_date ON research_reports(write_date DESC);

-- 배당 및 ETF 분배금 이력 (현금배당, ETF분배금, 주식배당)
CREATE TABLE IF NOT EXISTS dividends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL DEFAULT 'domestic',     -- 'domestic' | 'overseas'
    dividend_type TEXT NOT NULL DEFAULT 'CASH',  -- 'CASH' | 'ETF_DIST' | 'STOCK'
    record_date TEXT,                            -- 배당기준일 (YYYY-MM-DD)
    payment_date TEXT NOT NULL,                  -- 실제 지급/입금일 (YYYY-MM-DD)
    qty REAL NOT NULL DEFAULT 0,                 -- 배당 당시 보유 수량
    dps REAL,                                    -- 주당 배당금 (Dividend Per Share)
    gross_amount REAL NOT NULL,                  -- 세전 배당금액
    tax_amount REAL NOT NULL DEFAULT 0,          -- 배당소득세 등 원천징수 세금
    net_amount REAL NOT NULL,                    -- 세후 실수령액
    currency TEXT NOT NULL DEFAULT 'KRW',        -- KRW | USD
    fx_rate REAL NOT NULL DEFAULT 1.0,           -- 지급일 기준 환율
    net_amount_krw REAL NOT NULL,                -- KRW 환산 세후 실수령액
    source TEXT NOT NULL DEFAULT 'MANUAL',       -- 'AUTO_KIS' | 'MANUAL' | 'CSV'
    kis_mgmt_no TEXT,                            -- KIS 중복 방지 식별 키
    notes TEXT,                                  -- 메모
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dividends_symbol ON dividends(symbol);
CREATE INDEX IF NOT EXISTS idx_dividends_payment_date ON dividends(payment_date);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dividends_kis_mgmt ON dividends(kis_mgmt_no) WHERE kis_mgmt_no IS NOT NULL;

-- 미국장 전용 모니터링 및 보유 포지션 관리 테이블
CREATE TABLE IF NOT EXISTS us_watchlist (
    symbol TEXT PRIMARY KEY,
    name TEXT,
    sector TEXT,
    avg_entry_price REAL,             -- 사용자 보유 평단가 ($), 미보유 시 NULL
    held_qty REAL DEFAULT 0,          -- 사용자 보유 수량, 미보유 시 0
    target_weight REAL,               -- 목표 비중 (선택)
    alert_enabled INTEGER NOT NULL DEFAULT 1,
    peak_price REAL,                  -- 진입 이후 관측된 최고가 ($) - 트레일링 익절용
    notes TEXT,                       -- 메모/투자아이디어
    last_alert_key TEXT,              -- 최근 발송된 알림 시그널 키 (중복 발송 방지용)
    last_alert_ts REAL,               -- 최근 알림 발송 시각 (epoch seconds)
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- 미국장 30분 단위 시그널 판정 이력 (매 사이클 기록)
CREATE TABLE IF NOT EXISTS us_signal_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    ts REAL NOT NULL,                 -- 판정 시각 (epoch seconds)
    price REAL NOT NULL,              -- 당시 주가 ($)
    change_pct REAL,                  -- 당일 등락률 (%)
    daily_signal TEXT,                -- BUY/SELL/HOLD 및 점수
    intraday_signal TEXT,             -- 30분봉 BUY/SELL/HOLD 및 점수
    combined_action TEXT NOT NULL,    -- BUY | SELL | HOLD
    strength REAL NOT NULL,           -- 시그널 강도 (0.0 ~ 1.0)
    exit_trigger TEXT,                -- STOP_LOSS | TRAILING_TP | NONE
    reason TEXT,                      -- 한국어 판정 요약 근거
    indicators_json TEXT              -- 원시 기술 지표 스냅샷 JSON
);
CREATE INDEX IF NOT EXISTS idx_us_signal_history_symbol_ts ON us_signal_history(symbol, ts DESC);
CREATE INDEX IF NOT EXISTS idx_us_signal_history_ts ON us_signal_history(ts DESC);

-- 미국장 글로벌 뉴스 서프라이즈 알림 이력 테이블
CREATE TABLE IF NOT EXISTS us_news_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    title TEXT NOT NULL,
    surprise_score INTEGER NOT NULL,
    impact_type TEXT NOT NULL,         -- 호재 | 악재 | 중립
    affected_sector TEXT NOT NULL,     -- 영향 섹터 및 테마
    summary TEXT NOT NULL,             -- 최대 세 문장 요약
    source TEXT NOT NULL,              -- 언론사 및 대표 출처
    cluster_count INTEGER DEFAULT 1,   -- 묶인 동일 사건 기사 수
    published_at REAL,                 -- 기사 발행 시각
    sent_at REAL NOT NULL,             -- 텔레그램 발송 시각
    raw_data JSON                      -- 전체 분석 결과 JSON
);
CREATE INDEX IF NOT EXISTS idx_us_news_alerts_cluster ON us_news_alerts(cluster_id);
CREATE INDEX IF NOT EXISTS idx_us_news_alerts_sent_at ON us_news_alerts(sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_us_news_alerts_symbol ON us_news_alerts(symbol, sent_at DESC);

-- 미국장 글로벌 뉴스 모니터링 전용 종목 테이블
-- 포트폴리오 활성 해외 종목은 자동 등록(source='portfolio')되며, 수동 추가 종목(source='manual')은 개별 삭제 가능
CREATE TABLE IF NOT EXISTS us_news_watchlist (
    symbol TEXT PRIMARY KEY,
    name TEXT,
    source TEXT NOT NULL DEFAULT 'manual', -- 'portfolio' | 'manual'
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

-- P0-4: 자동 주문 실행 품질 텔레메트리 (결정 시세·시세 나이·접수 시세·부분체결·최종 비용)
CREATE TABLE IF NOT EXISTS execution_telemetry (
    intent_id TEXT PRIMARY KEY REFERENCES order_intents(intent_id),
    decision_price REAL,
    decision_quote_ts REAL,
    quote_age_sec REAL,
    ack_price REAL,
    ack_ts REAL,
    partial_fill_count INTEGER NOT NULL DEFAULT 0,
    final_fee REAL NOT NULL DEFAULT 0,
    final_tax REAL NOT NULL DEFAULT 0,
    net_amount REAL,
    exchange_code TEXT,
    updated_at REAL NOT NULL
);

-- P1-3: 종목별 수동 개입·처분 담당자·재진입 허용 정책 (VST/OZEM/FBY 등 명시 제어)
CREATE TABLE IF NOT EXISTS symbol_override_policies (
    symbol TEXT PRIMARY KEY,
    market TEXT NOT NULL DEFAULT 'domestic',
    disposal_owner TEXT NOT NULL DEFAULT 'AGENT',           -- 'AGENT' | 'MANUAL'
    allow_new_buy INTEGER NOT NULL DEFAULT 1,
    allow_reentry_after_manual_sell INTEGER NOT NULL DEFAULT 0, -- 기본 False(재진입 보류)
    expires_at REAL,
    reason TEXT,
    updated_at REAL NOT NULL
);

-- P1-5: 외부 현금흐름 원장 (입출금·배당·이자·비용) 및 일일 순자산 스냅샷 (GIPS TWR용)
CREATE TABLE IF NOT EXISTS cash_flows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    market TEXT NOT NULL,
    flow_date TEXT NOT NULL,
    flow_type TEXT NOT NULL,           -- 'DEPOSIT' | 'WITHDRAWAL' | 'DIVIDEND' | 'INTEREST' | 'FEE' | 'TAX'
    amount REAL NOT NULL,              -- 유입 양수, 유출/비용 음수(또는 유형별 부호)
    currency TEXT NOT NULL DEFAULT 'KRW',
    source TEXT NOT NULL DEFAULT 'manual',
    verified INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cash_flows_market_date ON cash_flows(market, flow_date);

CREATE TABLE IF NOT EXISTS daily_nav_snapshots (
    market TEXT NOT NULL,
    trading_day TEXT NOT NULL,
    cash_balance REAL NOT NULL,
    holdings_value REAL NOT NULL,
    nav REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'KRW',
    reconciled_with_broker INTEGER NOT NULL DEFAULT 0,
    recorded_at REAL NOT NULL,
    PRIMARY KEY (market, trading_day)
);

-- 거래일 단위 종목 발굴 점수 이력 (다일 숙성 버퍼 / 1일 하입 감쇠용)
CREATE TABLE IF NOT EXISTS discovery_score_history (
    symbol TEXT NOT NULL,
    scored_date TEXT NOT NULL,
    score REAL NOT NULL,
    angle TEXT,
    angle_label TEXT,
    raw_components_json TEXT,
    last_close REAL,
    recorded_at REAL NOT NULL,
    PRIMARY KEY (symbol, scored_date)
);
CREATE INDEX IF NOT EXISTS idx_dsh_date ON discovery_score_history(scored_date);
""" + LEDGER_SCHEMA


async def get_connection() -> aiosqlite.Connection:
    Path(settings.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(settings.DB_PATH)
    try:
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        conn.row_factory = aiosqlite.Row
        return conn
    except BaseException:
        await conn.close()
        raise


async def init_db() -> None:
    conn = await get_connection()
    try:
        await conn.executescript(SCHEMA)
        await _migrate_add_missing_columns(conn)
        await sync_us_news_watchlist_with_portfolio(conn)
        await conn.commit()
    finally:
        await conn.close()


async def _migrate_add_missing_columns(conn: aiosqlite.Connection) -> None:
    """CREATE TABLE IF NOT EXISTS는 이미 존재하는 테이블의 컬럼을 추가해주지 않으므로,
    기존 DB 파일에 새로 추가된 컬럼을 놓치지 않도록 가벼운 마이그레이션을 직접 처리한다."""
    await ensure_order_source(conn)
    cur = await conn.execute("PRAGMA table_info(decision_log)")
    columns = {row["name"] for row in await cur.fetchall()}
    if "context_json" not in columns:
        await conn.execute("ALTER TABLE decision_log ADD COLUMN context_json TEXT")

    cur = await conn.execute("PRAGMA table_info(portfolio_symbols)")
    columns = {row["name"] for row in await cur.fetchall()}
    if "exchange" not in columns:
        await conn.execute("ALTER TABLE portfolio_symbols ADD COLUMN exchange TEXT")

    cur = await conn.execute("PRAGMA table_info(positions)")
    columns = {row["name"] for row in await cur.fetchall()}
    if "entry_avg_price" not in columns:
        await conn.execute("ALTER TABLE positions ADD COLUMN entry_avg_price REAL")
    if "peak_price_since_entry" not in columns:
        await conn.execute("ALTER TABLE positions ADD COLUMN peak_price_since_entry REAL")
    if "entry_opened_at" not in columns:
        await conn.execute("ALTER TABLE positions ADD COLUMN entry_opened_at REAL")
    if "partial_tp_taken" not in columns:
        await conn.execute("ALTER TABLE positions ADD COLUMN partial_tp_taken INTEGER DEFAULT 0")
    # WS와 REST 어느 쪽에서 먼저 기록해도 첫 체결과 같은 트랜잭션에서 한 번만 갱신한다.
    await conn.execute("""
        CREATE TRIGGER IF NOT EXISTS partial_exit_on_fill AFTER INSERT ON fills
        WHEN EXISTS (SELECT 1 FROM sell_context WHERE intent_id=NEW.intent_id AND partial_exit=1)
         AND NOT EXISTS (SELECT 1 FROM fills WHERE intent_id=NEW.intent_id AND fill_id<>NEW.fill_id)
        BEGIN
            UPDATE positions SET peak_price_since_entry=NEW.price, partial_tp_taken=1
            WHERE qty>0 AND symbol=(SELECT symbol FROM order_intents WHERE intent_id=NEW.intent_id)
              AND entry_opened_at <= (SELECT created_at FROM order_intents WHERE intent_id=NEW.intent_id);
        END
    """)


    cur = await conn.execute("PRAGMA table_info(target_weights)")
    columns = {row["name"] for row in await cur.fetchall()}
    if "rebalance_event_id" not in columns:
        await conn.execute("ALTER TABLE target_weights ADD COLUMN rebalance_event_id INTEGER")

    cur = await conn.execute("PRAGMA table_info(portfolio_symbols)")
    columns = {row["name"] for row in await cur.fetchall()}
    if "disabled_at" not in columns:
        await conn.execute("ALTER TABLE portfolio_symbols ADD COLUMN disabled_at REAL")
    if "disabled_by_event_id" not in columns:
        await conn.execute("ALTER TABLE portfolio_symbols ADD COLUMN disabled_by_event_id INTEGER")
    if "winding_down_at" not in columns:
        await conn.execute("ALTER TABLE portfolio_symbols ADD COLUMN winding_down_at REAL")
    if "winddown_sell_started_at" not in columns:
        await conn.execute("ALTER TABLE portfolio_symbols ADD COLUMN winddown_sell_started_at REAL")

    cur = await conn.execute("PRAGMA table_info(candidate_universe)")
    columns = {row["name"] for row in await cur.fetchall()}
    for col, col_type in (("sources_json", "TEXT"), ("last_seen_at", "REAL"), ("expires_at", "REAL")):
        if col not in columns:
            await conn.execute(f"ALTER TABLE candidate_universe ADD COLUMN {col} {col_type}")

    cur = await conn.execute("PRAGMA table_info(us_watchlist)")
    columns = {row["name"] for row in await cur.fetchall()}
    if "last_alert_key" not in columns:
        await conn.execute("ALTER TABLE us_watchlist ADD COLUMN last_alert_key TEXT")
    if "last_alert_ts" not in columns:
        await conn.execute("ALTER TABLE us_watchlist ADD COLUMN last_alert_ts REAL")

    cur = await conn.execute("PRAGMA table_info(order_intents)")
    columns = {row["name"] for row in await cur.fetchall()}
    if "arrival_price" not in columns:
        await conn.execute("ALTER TABLE order_intents ADD COLUMN arrival_price REAL")
    if "execution_style" not in columns:
        await conn.execute("ALTER TABLE order_intents ADD COLUMN execution_style TEXT")
    if "revise_count" not in columns:
        await conn.execute("ALTER TABLE order_intents ADD COLUMN revise_count INTEGER NOT NULL DEFAULT 0")
    if "exchange_code" not in columns:
        await conn.execute("ALTER TABLE order_intents ADD COLUMN exchange_code TEXT")

    cur = await conn.execute("PRAGMA table_info(rebalance_events)")
    reb_cols = {row["name"] for row in await cur.fetchall()}
    if "effective_at" not in reb_cols:
        await conn.execute("ALTER TABLE rebalance_events ADD COLUMN effective_at REAL")
    if "superseded_by_event_id" not in reb_cols:
        await conn.execute("ALTER TABLE rebalance_events ADD COLUMN superseded_by_event_id INTEGER")
    if "ever_executable" not in reb_cols:
        await conn.execute("ALTER TABLE rebalance_events ADD COLUMN ever_executable INTEGER NOT NULL DEFAULT 0")
    if "discarded_reason" not in reb_cols:
        await conn.execute("ALTER TABLE rebalance_events ADD COLUMN discarded_reason TEXT")


# --- engine_state (singleton key-value) ---

async def set_state(conn: aiosqlite.Connection, key: str, value: str, *, commit: bool = True) -> None:
    await conn.execute(
        "INSERT INTO engine_state(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    if commit:
        await conn.commit()


async def get_state(conn: aiosqlite.Connection, key: str) -> Optional[str]:
    cur = await conn.execute("SELECT value FROM engine_state WHERE key = ?", (key,))
    row = await cur.fetchone()
    return row["value"] if row else None


# --- portfolio_symbols ---

async def add_portfolio_symbol(
    conn: aiosqlite.Connection, symbol: str, market: str = "domestic", exchange: Optional[str] = None,
    *, commit: bool = True,
) -> None:
    now = time.time()
    clean_sym = symbol.strip().upper() if str(market or "").lower() == "overseas" else symbol.strip()
    if settings.US_CORE_SGOV_ENABLED and market == "overseas":
        from core.us_market.strategy import core_sgov_allowed
        if not core_sgov_allowed(clean_sym):
            raise ValueError(f"Core/SGOV 편입 불가 {clean_sym}")
    await conn.execute(
        "INSERT INTO portfolio_symbols(symbol, market, exchange, added_at, enabled) VALUES (?, ?, ?, ?, 1) "
        "ON CONFLICT(symbol) DO UPDATE SET enabled = 1, market = excluded.market, exchange = excluded.exchange, "
        "disabled_at = NULL, winding_down_at = NULL, winddown_sell_started_at = NULL",
        (clean_sym, market, exchange, now),
    )
    if str(market or "").lower() == "overseas":
        # 해외 포트폴리오 편입 종목은 글로벌 뉴스 모니터링 목록에 무조건 자동 등록한다.
        await conn.execute(
            """
            INSERT INTO us_news_watchlist (symbol, name, source, enabled, created_at, updated_at)
            VALUES (?, ?, 'portfolio', 1, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                source = 'portfolio',
                enabled = 1,
                updated_at = excluded.updated_at
            """,
            (clean_sym, clean_sym, now, now),
        )
    if commit:
        await conn.commit()


async def start_symbol_winddown(conn: aiosqlite.Connection, symbol: str, *, commit: bool = True) -> bool:
    """사용자가 포트폴리오에서 종목을 삭제했지만 보유분이 남아있을 때 "정리 대기"로 표시한다.
    즉시 청산이 아니다 — 엔진은 신규매수를 멈추고, 매도 신호가 오거나 기한(WINDDOWN_MAX_DAYS)이
    지나면 전량 매도한다. 이미 정리 대기 중이면 시작 시각을 유지한다(기한 연장 방지)."""
    cur = await conn.execute(
        "UPDATE portfolio_symbols SET winding_down_at = COALESCE(winding_down_at, ?) "
        "WHERE symbol = ? AND enabled = 1", (time.time(), symbol),
    )
    if commit:
        await conn.commit()
    return cur.rowcount > 0


async def mark_winddown_sell_started(conn: aiosqlite.Connection, symbol: str) -> None:
    """첫 정리 매도가 나가면 표시한다 — 1회 주문 한도로 분할 매도되는 동안 신호가 HOLD로
    돌아서도 잔여분이 남지 않고 끝까지 청산되도록 한다."""
    await conn.execute(
        "UPDATE portfolio_symbols SET winddown_sell_started_at = COALESCE(winddown_sell_started_at, ?) "
        "WHERE symbol = ? AND winding_down_at IS NOT NULL", (time.time(), symbol),
    )
    await conn.commit()


async def is_active_weight_from_proposer(
    conn: aiosqlite.Connection, symbol: str, proposed_by: str,
) -> bool:
    """현재 active_target_weights에 등록된 종목이 특정 proposer(예: system_3sleeve)에 의한 것인지 확인."""
    cur = await conn.execute(
        "SELECT 1 FROM active_target_weights a "
        "JOIN target_weights t ON a.source_proposal_id = t.id "
        "WHERE a.symbol = ? AND t.proposed_by = ? LIMIT 1",
        (symbol, proposed_by),
    )
    return (await cur.fetchone()) is not None


async def finish_symbol_removal(
    conn: aiosqlite.Connection, symbol: str, *, zero_since: Optional[float] = None, commit: bool = True,
) -> bool:
    """포트폴리오에서 완전히 제거: 비활성화 + 목표비중 삭제. 이력(target_weights/decision_log)은 보존."""
    if zero_since is not None:
        # 잔고 조회 이후 새 승인·주문·체결이 있었다면 다음 사이클의 잔고로 다시 판단한다.
        cur = await conn.execute(
            "DELETE FROM active_target_weights WHERE symbol=? AND weight=0 AND approved_at<=? "
            "AND NOT EXISTS (SELECT 1 FROM order_intents WHERE symbol=? AND market='domestic' "
            "AND (status IN ('PENDING','SUBMITTED','PARTIALLY_FILLED','UNKNOWN') OR updated_at>=?))",
            (symbol, zero_since, symbol, zero_since),
        )
        if not cur.rowcount:
            if commit:
                await conn.commit()
            return False
    else:
        await conn.execute("DELETE FROM active_target_weights WHERE symbol = ?", (symbol,))
    await conn.execute(
        "UPDATE portfolio_symbols SET enabled = 0, disabled_at = ?, winding_down_at = NULL, "
        "winddown_sell_started_at = NULL WHERE symbol = ?", (time.time(), symbol),
    )
    # 포트폴리오 자동 등록으로 추가된 뉴스 모니터링 항목도 함께 정리 (수동 추가 항목은 유지)
    await conn.execute(
        "DELETE FROM us_news_watchlist WHERE symbol = ? AND source = 'portfolio'",
        (symbol.strip().upper(),),
    )
    if commit:
        await conn.commit()
    return True


async def list_recently_removed_symbols(conn: aiosqlite.Connection, within_days: int) -> List[str]:
    """최근 within_days일 안에 포트폴리오에서 제거(비활성화)된 종목코드. 삭제한 종목이 발굴
    후보로 되살아나 AI가 다시 편입 제안하는 것을 막는 데 쓴다. 재등록하면 disabled_at이
    NULL로 돌아가므로 다시 담은 종목은 포함되지 않는다."""
    cutoff = time.time() - within_days * 86400
    cur = await conn.execute(
        "SELECT symbol FROM portfolio_symbols WHERE enabled = 0 AND disabled_at IS NOT NULL AND disabled_at >= ?",
        (cutoff,),
    )
    return [row["symbol"] for row in await cur.fetchall()]


async def list_portfolio_symbols(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM portfolio_symbols WHERE enabled = 1")
    rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def get_portfolio_symbol_info(conn: aiosqlite.Connection) -> Dict[str, Dict[str, Any]]:
    """symbol -> {"market": ..., "exchange": ...}. 사이클에서 국내/해외 처리 경로를 나누는 데 사용."""
    rows = await list_portfolio_symbols(conn)
    return {
        row["symbol"]: {
            "market": row["market"], "exchange": row["exchange"],
            "winding_down_at": row["winding_down_at"], "winddown_sell_started_at": row["winddown_sell_started_at"],
        }
        for row in rows
    }


async def get_recent_decisions(conn: aiosqlite.Connection, limit: int = 50) -> List[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM decision_log ORDER BY id DESC LIMIT ?", (limit,))
    rows = await cur.fetchall()
    return [dict(row) for row in rows]


# --- intraday_bars ---

async def get_cached_intraday_bars(
    conn: aiosqlite.Connection, symbol: str, market: str, since_ts: float
) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT * FROM intraday_bars WHERE symbol = ? AND market = ? AND bar_start >= ? "
        "ORDER BY bar_start ASC",
        (symbol, market, since_ts),
    )
    rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def save_intraday_bars(
    conn: aiosqlite.Connection, symbol: str, market: str, bars: List[Dict[str, Any]]
) -> None:
    for bar in bars:
        await conn.execute(
            "INSERT INTO intraday_bars(symbol, market, bar_start, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, market, bar_start) DO UPDATE SET open=excluded.open, "
            "high=excluded.high, low=excluded.low, close=excluded.close, volume=excluded.volume",
            (symbol, market, bar["bar_start"], bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]),
        )
    await conn.commit()


# --- fundamentals_cache ---

async def get_cached_valuation(
    conn: aiosqlite.Connection, symbol: str, max_age_hours: float
) -> Optional[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM fundamentals_cache WHERE symbol = ?", (symbol,))
    row = await cur.fetchone()
    if row is None:
        return None
    if (time.time() - row["fetched_at"]) > max_age_hours * 3600:
        return None
    return dict(row)


async def cache_valuation(conn: aiosqlite.Connection, symbol: str, **fields: Any) -> None:
    cols = list(fields.keys()) + ["fetched_at"]
    values = list(fields.values()) + [time.time()]
    placeholders = ", ".join("?" for _ in cols)
    update_clause = ", ".join(f"{c}=excluded.{c}" for c in cols)
    await conn.execute(
        f"INSERT INTO fundamentals_cache(symbol, {', '.join(cols)}) VALUES (?, {placeholders}) "
        f"ON CONFLICT(symbol) DO UPDATE SET {update_clause}",
        (symbol, *values),
    )
    await conn.commit()


# --- news_cache ---

def _news_title_tokens(title: str) -> set:
    import re
    return set(re.findall(r"[\w가-힣]+", title.lower()))


def _news_titles_similar(a: str, b: str, threshold: float = 0.65) -> bool:
    ta, tb = _news_title_tokens(a), _news_title_tokens(b)
    if len(ta) < 3 or len(tb) < 3:
        return False
    return len(ta & tb) / len(ta | tb) >= threshold


async def get_cached_news_sentiment(
    conn: aiosqlite.Connection,
    url: str,
    title: Optional[str] = None,
    symbol: Optional[str] = None,
    published_at: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    # 1. 현재 계좌 DB 정확한 URL 조회 (종목이 주어진 경우 동일 종목 기사만 매칭해 다종목 기사 오염 차단)
    if symbol:
        cur = await conn.execute(
            "SELECT sentiment_score, sentiment_reasoning FROM news_cache WHERE url = ? AND symbol = ? "
            "AND sentiment_score IS NOT NULL",
            (url, symbol),
        )
    else:
        cur = await conn.execute(
            "SELECT sentiment_score, sentiment_reasoning FROM news_cache WHERE url = ? "
            "AND sentiment_score IS NOT NULL",
            (url,),
        )
    row = await cur.fetchone()
    if row:
        return dict(row)

    # 2. 다른 계좌(피어 프로필) DB 정확한 URL 교차 확인
    db_dir = Path(settings.DB_PATH).parent
    try:
        for peer_path in db_dir.glob("jarvis_*.db"):
            if peer_path.name == "jarvis_intel.db" or peer_path.resolve() == Path(settings.DB_PATH).resolve():
                continue
            try:
                async with aiosqlite.connect(peer_path) as peer_conn:
                    peer_conn.row_factory = aiosqlite.Row
                    if symbol:
                        p_cur = await peer_conn.execute(
                            "SELECT symbol, source, url, published_at, raw_text, sentiment_score, sentiment_reasoning "
                            "FROM news_cache WHERE url = ? AND symbol = ? AND sentiment_score IS NOT NULL",
                            (url, symbol),
                        )
                    else:
                        p_cur = await peer_conn.execute(
                            "SELECT symbol, source, url, published_at, raw_text, sentiment_score, sentiment_reasoning "
                            "FROM news_cache WHERE url = ? AND sentiment_score IS NOT NULL",
                            (url,),
                        )
                    p_row = await p_cur.fetchone()
                    if p_row:
                        p_dict = dict(p_row)
                        await conn.execute(
                            "INSERT INTO news_cache(symbol, source, url, published_at, raw_text, fetched_at, "
                            "sentiment_score, sentiment_reasoning) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(url) DO UPDATE SET sentiment_score=excluded.sentiment_score, "
                            "sentiment_reasoning=excluded.sentiment_reasoning",
                            (
                                p_dict["symbol"], p_dict["source"], p_dict["url"], p_dict["published_at"],
                                p_dict.get("raw_text"), time.time(), p_dict["sentiment_score"], p_dict["sentiment_reasoning"],
                            ),
                        )
                        await conn.commit()
                        return {"sentiment_score": p_dict["sentiment_score"], "sentiment_reasoning": p_dict["sentiment_reasoning"]}
            except Exception:
                continue
    except Exception:
        pass

    # 3. URL이 다르더라도 동일 종목 + 유사 제목(동일 사건 다수 언론사 보도) 캐시 확인 (Gemini API 낭비 방지)
    if title and symbol:
        lookback_ts = (published_at or time.time()) - 48 * 3600
        # 3-1. 현재 DB에서 최근 48시간 내 동일 종목 기사 비교
        try:
            cur = await conn.execute(
                "SELECT source, published_at, raw_text, sentiment_score, sentiment_reasoning "
                "FROM news_cache WHERE symbol = ? AND sentiment_score IS NOT NULL "
                "AND published_at >= ? ORDER BY published_at DESC LIMIT 30",
                (symbol, lookback_ts),
            )
            for r in await cur.fetchall():
                c_title = r["raw_text"] or ""
                if _news_titles_similar(title, c_title):
                    reasoning = f"[유사보도 재사용: {c_title[:25]}...] " + (r["sentiment_reasoning"] or "")
                    await conn.execute(
                        "INSERT INTO news_cache(symbol, source, url, published_at, raw_text, fetched_at, "
                        "sentiment_score, sentiment_reasoning) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(url) DO UPDATE SET sentiment_score=excluded.sentiment_score, "
                        "sentiment_reasoning=excluded.sentiment_reasoning",
                        (symbol, r["source"], url, published_at or r["published_at"], title, time.time(), r["sentiment_score"], reasoning),
                    )
                    await conn.commit()
                    return {"sentiment_score": r["sentiment_score"], "sentiment_reasoning": reasoning}
        except Exception:
            pass

        # 3-2. 피어 DB에서 동일 종목 유사 제목 기사 비교
        try:
            for peer_path in db_dir.glob("jarvis_*.db"):
                if peer_path.name == "jarvis_intel.db" or peer_path.resolve() == Path(settings.DB_PATH).resolve():
                    continue
                try:
                    async with aiosqlite.connect(peer_path) as peer_conn:
                        peer_conn.row_factory = aiosqlite.Row
                        p_cur = await peer_conn.execute(
                            "SELECT source, published_at, raw_text, sentiment_score, sentiment_reasoning "
                            "FROM news_cache WHERE symbol = ? AND sentiment_score IS NOT NULL "
                            "AND published_at >= ? ORDER BY published_at DESC LIMIT 30",
                            (symbol, lookback_ts),
                        )
                        for r in await p_cur.fetchall():
                            c_title = r["raw_text"] or ""
                            if _news_titles_similar(title, c_title):
                                reasoning = f"[피어 유사보도 재사용: {c_title[:25]}...] " + (r["sentiment_reasoning"] or "")
                                await conn.execute(
                                    "INSERT INTO news_cache(symbol, source, url, published_at, raw_text, fetched_at, "
                                    "sentiment_score, sentiment_reasoning) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                                    "ON CONFLICT(url) DO UPDATE SET sentiment_score=excluded.sentiment_score, "
                                    "sentiment_reasoning=excluded.sentiment_reasoning",
                                    (symbol, r["source"], url, published_at or r["published_at"], title, time.time(), r["sentiment_score"], reasoning),
                                )
                                await conn.commit()
                                return {"sentiment_score": r["sentiment_score"], "sentiment_reasoning": reasoning}
                except Exception:
                    continue
        except Exception:
            pass

    return None


async def cache_news_sentiment(
    conn: aiosqlite.Connection, symbol: str, source: str, url: str, published_at: Optional[float],
    raw_text: str, sentiment_score: float, sentiment_reasoning: str,
) -> None:
    await conn.execute(
        "INSERT INTO news_cache(symbol, source, url, published_at, raw_text, fetched_at, "
        "sentiment_score, sentiment_reasoning) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(url) DO UPDATE SET sentiment_score=excluded.sentiment_score, "
        "sentiment_reasoning=excluded.sentiment_reasoning",
        (symbol, source, url, published_at, raw_text, time.time(), sentiment_score, sentiment_reasoning),
    )
    await conn.commit()


# --- active_target_weights (엔진의 유일한 읽기 경로) ---

async def get_active_target_weights(conn: aiosqlite.Connection) -> Dict[str, float]:
    cur = await conn.execute("SELECT symbol, weight FROM active_target_weights")
    rows = await cur.fetchall()
    return {row["symbol"]: row["weight"] for row in rows}


async def propose_target_weight(
    conn: aiosqlite.Connection,
    symbol: str,
    weight: float,
    proposed_by: str,
    rationale: str = "",
    rebalance_event_id: Optional[int] = None,
    *, commit: bool = True,
) -> int:
    cur = await conn.execute(
        "INSERT INTO target_weights(symbol, weight, status, proposed_by, rationale, proposed_at, "
        "rebalance_event_id) VALUES (?, ?, 'PROPOSED', ?, ?, ?, ?)",
        (symbol, weight, proposed_by, rationale, time.time(), rebalance_event_id),
    )
    if commit:
        await conn.commit()
    return cur.lastrowid


async def get_pending_weight_proposals(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT * FROM target_weights WHERE status = 'PROPOSED' ORDER BY proposed_at DESC"
    )
    rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def decide_target_weight(conn: aiosqlite.Connection, proposal_id: int, approve: bool, *, commit: bool = True) -> None:
    cur = await conn.execute(
        "UPDATE target_weights SET status = ?, decided_at = ? WHERE id = ? "
        "AND status = 'PROPOSED' AND rebalance_event_id IS NULL",
        ("APPROVED" if approve else "REJECTED", time.time(), proposal_id),
    )
    if cur.rowcount != 1:
        await conn.rollback()
        raise ValueError("대기 중인 단독 제안만 처리할 수 있습니다. AI 제안은 이벤트 전체를 승인하세요.")
    try:
        if approve:
            await _activate_weights(conn, "id", proposal_id)
            if commit and settings.US_CORE_SGOV_ENABLED:
                from core.us_market.allocation import check_weights
                check_weights(await get_active_target_weights(conn))
        if commit:
            await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


async def _activate_weights(conn, column: str, value: int) -> None:
    assert column in ("id", "rebalance_event_id")
    if settings.US_CORE_SGOV_ENABLED:
        from core.us_market.strategy import core_sgov_allowed
        rows = await conn.execute_fetchall(
            f"SELECT symbol FROM target_weights WHERE {column}=? AND status='APPROVED' AND weight>0",
            (value,))
        for (symbol,) in rows:
            if not core_sgov_allowed(symbol):
                raise ValueError(f"Core/SGOV 편입 불가 {symbol}")
    await conn.execute(
        "INSERT INTO active_target_weights(symbol, weight, approved_at, source_proposal_id) "
        f"SELECT symbol, weight, decided_at, id FROM target_weights WHERE {column}=? AND status='APPROVED' "
        "ON CONFLICT(symbol) DO UPDATE SET weight=excluded.weight, "
        "approved_at=excluded.approved_at, source_proposal_id=excluded.source_proposal_id",
        (value,),
    )


# --- rebalance_events (AI 포트폴리오 에이전트 감사로그) ---

async def create_rebalance_event(
    conn: aiosqlite.Connection,
    trigger_type: str,
    autonomy_mode: str,
    prior_snapshot_json: str,
    trigger_detail: str = "",
) -> int:
    cur = await conn.execute(
        "INSERT INTO rebalance_events(trigger_type, trigger_detail, autonomy_mode, status, "
        "prior_snapshot_json, created_at) VALUES (?, ?, ?, 'RUNNING', ?, ?)",
        (trigger_type, trigger_detail, autonomy_mode, prior_snapshot_json, time.time()),
    )
    await conn.commit()
    return cur.lastrowid


async def finish_rebalance_event(
    conn: aiosqlite.Connection,
    event_id: int,
    status: str,
    proposed_snapshot_json: Optional[str] = None,
    rationale: Optional[str] = None,
    context_json: Optional[str] = None,
    error: Optional[str] = None,
    symbols_added_json: Optional[str] = None,
    symbols_removed_json: Optional[str] = None,
) -> None:
    await conn.execute(
        "UPDATE rebalance_events SET status = ?, proposed_snapshot_json = COALESCE(?, proposed_snapshot_json), "
        "rationale = COALESCE(?, rationale), context_json = COALESCE(?, context_json), "
        "error = COALESCE(?, error), symbols_added = COALESCE(?, symbols_added), "
        "symbols_removed = COALESCE(?, symbols_removed) WHERE id = ?",
        (status, proposed_snapshot_json, rationale, context_json, error,
         symbols_added_json, symbols_removed_json, event_id),
    )
    await conn.commit()


async def get_rebalance_event(conn: aiosqlite.Connection, event_id: int) -> Optional[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM rebalance_events WHERE id = ?", (event_id,))
    row = await cur.fetchone()
    return dict(row) if row else None


async def list_rebalance_events(conn: aiosqlite.Connection, limit: int = 50) -> List[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM rebalance_events ORDER BY id DESC LIMIT ?", (limit,))
    rows = await cur.fetchall()
    return [dict(row) for row in rows]


class RebalanceConflict(ValueError):
    """제안 이후 포트폴리오 또는 주문 상태가 변경되어 재평가가 필요하다."""


def next_executable_at(ts: float, market: str = "domestic") -> float:
    """제안/승인 시각 ts 기준으로 해당 계획이 실제로 실행 가능한 최초 정규장 시각(epoch)을 계산한다."""
    if market == "overseas":
        from core.utils.us_calendar import is_us_trading_day, regular_close
        tz = ZoneInfo("America/New_York")
        dt = datetime.fromtimestamp(ts, tz)
        day = dt.date()
        open_t = dt.replace(hour=9, minute=30, second=0, microsecond=0)
        close_clock = regular_close(day)
        close_t = dt.replace(hour=close_clock.hour, minute=close_clock.minute, second=0, microsecond=0)
        if is_us_trading_day(day):
            if open_t <= dt < close_t:
                return ts
            if dt < open_t:
                return open_t.timestamp()
        day = day + timedelta(days=1)
        while not is_us_trading_day(day):
            day += timedelta(days=1)
        return datetime(day.year, day.month, day.day, 9, 30, tzinfo=tz).timestamp()

    from core.utils.krx_calendar import is_krx_trading_day
    tz = ZoneInfo("Asia/Seoul")
    dt = datetime.fromtimestamp(ts, tz)
    day = dt.date()
    open_t = dt.replace(hour=9, minute=0, second=0, microsecond=0)
    close_t = dt.replace(hour=15, minute=30, second=0, microsecond=0)
    if is_krx_trading_day(day):
        if open_t <= dt < close_t:
            return ts
        if dt < open_t:
            return open_t.timestamp()
    day = day + timedelta(days=1)
    while not is_krx_trading_day(day):
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, 9, 0, tzinfo=tz).timestamp()


async def mark_active_rebalance_executable(conn: aiosqlite.Connection, now: Optional[float] = None) -> int:
    """정규장 사이클 실행 시 effective_at에 도달한 최신 유효 계획을 ever_executable=1로 기록한다."""
    ts = time.time() if now is None else now
    cur = await conn.execute(
        "UPDATE rebalance_events SET ever_executable=1 "
        "WHERE status IN ('APPROVED', 'AUTO_APPLIED') "
        "AND superseded_by_event_id IS NULL "
        "AND ever_executable=0 AND (effective_at IS NULL OR effective_at <= ?)",
        (ts,),
    )
    if cur.rowcount:
        await conn.commit()
    return int(cur.rowcount)


async def apply_rebalance_event(
    conn: aiosqlite.Connection, event_id: int, approve: bool, decided_by: str, *, client=None,
) -> None:
    """개별 요청 전용 연결에서 검증 후 종목·논거·비중·이벤트를 한 번에 확정한다."""
    from core import rebalance_check

    event = await get_rebalance_event(conn, event_id)
    if event is None:
        raise ValueError(f"rebalance_event {event_id}를 찾을 수 없음")
    if event["status"] != "PROPOSED":
        raise RebalanceConflict("이미 처리되었거나 승인할 수 없는 제안입니다.")

    # 네트워크 조회 중에는 DB 쓰기 잠금을 잡지 않는다.
    checked_at = time.time()
    conflict = None
    exits = set()
    if approve and settings.BROKER.lower() != "meritz":
        cur = await conn.execute(
            "SELECT symbol FROM target_weights WHERE rebalance_event_id=? AND weight<=0", (event_id,)
        )
        exits = {row["symbol"] for row in await cur.fetchall()}
        if exits:
            conflict = await rebalance_check.check_broker(conn, event, exits, client)

    await conn.execute("BEGIN IMMEDIATE")
    try:
        current = await get_rebalance_event(conn, event_id)
        if current != event:
            raise RebalanceConflict("검증 중 제안이 변경되었습니다.")
        cur = await conn.execute(
            "SELECT symbol,weight,status FROM target_weights WHERE rebalance_event_id=?", (event_id,)
        )
        rows = await cur.fetchall()
        if approve:
            proposed = json.loads(event["proposed_snapshot_json"] or "{}").get("weights")
            if (not rows or any(r["status"] != "PROPOSED" for r in rows)
                    or proposed != {r["symbol"]: r["weight"] for r in rows}):
                conflict = "승인 대상 비중이 원래 제안과 다릅니다."
            elif not conflict and exits:
                conflict = await rebalance_check.check_local(conn, event, exits, checked_at)

        applied = approve and not conflict
        now = time.time()
        if applied:
            for add in json.loads(event["symbols_added"] or "[]"):
                await add_portfolio_symbol(conn, add["symbol"], market="domestic", commit=False)
                await upsert_symbol_thesis(
                    conn, add["symbol"], added_reason=add.get("rationale", ""), added_by="llm",
                    source_event_id=event_id, commit=False,
                )
        await conn.execute(
            "UPDATE target_weights SET status=?, decided_at=? "
            "WHERE rebalance_event_id=? AND status='PROPOSED'",
            ("APPROVED" if applied else "REJECTED", now, event_id),
        )
        if applied:
            await _activate_weights(conn, "rebalance_event_id", event_id)
            if settings.US_CORE_SGOV_ENABLED:
                from core.us_market.allocation import check_weights
                check_weights(await get_active_target_weights(conn))
            mkt = "overseas" if settings.BROKER.lower() == "meritz" else "domestic"
            eff_at = next_executable_at(now, mkt)
            ever_exec = 1 if eff_at <= now else 0
            # 이전 유효 계획 중 아직 실행 가능 시각(effective_at)이 오지 않아 한 번도 실행 기회를
            # 얻지 못한 계획은 superseded_before_session으로 폐기 표시(학습 표본 분리)
            await conn.execute(
                "UPDATE rebalance_events "
                "SET superseded_by_event_id=?, "
                "    ever_executable=CASE WHEN COALESCE(effective_at, 0) > ? THEN 0 ELSE 1 END, "
                "    discarded_reason=CASE WHEN COALESCE(effective_at, 0) > ? "
                "         THEN 'superseded_before_session' ELSE discarded_reason END "
                "WHERE id<>? AND status IN ('APPROVED','AUTO_APPLIED') AND superseded_by_event_id IS NULL",
                (event_id, now, now, event_id),
            )
        else:
            eff_at = None
            ever_exec = 0
        status = "BLOCKED" if conflict else ("APPROVED" if applied else "REJECTED")
        discard_reason = (
            "conflict_blocked" if conflict else (None if applied else "rejected")
        )
        await conn.execute(
            "UPDATE rebalance_events SET status=?, decided_at=?, decided_by=?, error=?, "
            "effective_at=?, ever_executable=?, discarded_reason=? WHERE id=?",
            (status, now, decided_by, conflict, eff_at, ever_exec, discard_reason, event_id),
        )
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    if conflict:
        raise RebalanceConflict(conflict)

    if approve:
        try:
            from core.us_market.notifier import notify_rebalance_event
            active_w = await get_active_target_weights(conn)
            trig = event.get("trigger_type") or "REBALANCE"
            detail = event.get("trigger_detail") or event.get("summary") or f"리밸런싱 이벤트 #{event_id} 반영 ({decided_by})"
            await notify_rebalance_event(
                title=f"포트폴리오 리밸런싱 반영 ({trig})",
                summary=str(detail),
                weights=active_w,
            )
        except Exception:
            pass


# --- candidate_universe / symbol_thesis (AI 포트폴리오 에이전트 종목 발굴) ---

async def add_candidate_symbol(
    conn: aiosqlite.Connection, symbol: str, name: str, universe_tag: str,
    market: str = "domestic", exchange: Optional[str] = None,
) -> None:
    """시드/수동 후보. 이미 동적 후보로 들어와 있던 종목이면 만료 없는 영구 후보로 승격한다."""
    now = time.time()
    await conn.execute(
        "INSERT INTO candidate_universe(symbol, market, exchange, name, universe_tag, validated_at, "
        "added_at, enabled) VALUES (?, ?, ?, ?, ?, ?, ?, 1) "
        "ON CONFLICT(symbol) DO UPDATE SET name=excluded.name, validated_at=excluded.validated_at, enabled=1, "
        "universe_tag=CASE WHEN candidate_universe.universe_tag = 'DYNAMIC' THEN excluded.universe_tag "
        "ELSE candidate_universe.universe_tag END, expires_at=NULL",
        (symbol, market, exchange, name, universe_tag, now, now),
    )
    await conn.commit()


async def upsert_dynamic_candidate(
    conn: aiosqlite.Connection, symbol: str, name: str, sources_json: str, expires_at: float,
) -> None:
    """동적 발굴 후보. 시드/수동 후보(expires_at IS NULL)와 겹치면 태그/만료는 건드리지 않고
    발굴 근거(sources_json)만 갱신한다 — 영구 후보가 동적 후보로 강등되어 만료되면 안 된다."""
    now = time.time()
    await conn.execute(
        "INSERT INTO candidate_universe(symbol, market, name, universe_tag, validated_at, added_at, enabled, "
        "sources_json, last_seen_at, expires_at) VALUES (?, 'domestic', ?, 'DYNAMIC', ?, ?, 1, ?, ?, ?) "
        "ON CONFLICT(symbol) DO UPDATE SET sources_json=excluded.sources_json, last_seen_at=excluded.last_seen_at, "
        "enabled=CASE WHEN candidate_universe.expires_at IS NULL THEN candidate_universe.enabled ELSE 1 END, "
        "expires_at=CASE WHEN candidate_universe.expires_at IS NULL THEN NULL ELSE excluded.expires_at END",
        (symbol, name, now, now, sources_json, now, expires_at),
    )
    await conn.commit()


async def disable_expired_candidates(conn: aiosqlite.Connection, now: float) -> int:
    cur = await conn.execute(
        "UPDATE candidate_universe SET enabled = 0 WHERE enabled = 1 AND expires_at IS NOT NULL AND expires_at < ?",
        (now,),
    )
    await conn.commit()
    return cur.rowcount


async def trim_dynamic_candidates(conn: aiosqlite.Connection, keep: int) -> int:
    """활성 동적 후보를 최근에 다시 잡힌 순으로 keep개만 남긴다 — 점수 계산 비용(종목당 KIS 여러 번)이
    TTL 기간 동안 누적되는 후보 수에 비례해 끝없이 늘지 않게 하기 위함."""
    cur = await conn.execute(
        "UPDATE candidate_universe SET enabled = 0 WHERE symbol IN ("
        "  SELECT symbol FROM candidate_universe WHERE enabled = 1 AND expires_at IS NOT NULL "
        "  ORDER BY last_seen_at DESC LIMIT -1 OFFSET ?)",
        (keep,),
    )
    await conn.commit()
    return cur.rowcount


async def disable_candidate_symbol(conn: aiosqlite.Connection, symbol: str) -> bool:
    """사람이 직접 뺀 후보. expires_at을 NULL로 만들어 다음 동적 갱신이 다시 켜지 않게 한다
    (다시 넣으려면 수동 추가)."""
    cur = await conn.execute(
        "UPDATE candidate_universe SET enabled = 0, expires_at = NULL WHERE symbol = ? AND enabled = 1", (symbol,)
    )
    await conn.commit()
    return cur.rowcount > 0


async def list_candidate_universe(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM candidate_universe WHERE enabled = 1")
    rows = await cur.fetchall()
    return [dict(row) for row in rows]


# --- stock_master / stock_theme (KIS 마스터 파일) ---

async def replace_stock_master(
    conn: aiosqlite.Connection, stocks: List[Dict[str, Any]], themes: List[Dict[str, str]],
) -> None:
    now = time.time()
    await conn.execute("DELETE FROM stock_master")
    await conn.executemany(
        "INSERT OR REPLACE INTO stock_master(symbol, name, market, sector_code, market_cap_eok, roe, "
        "is_excluded, refreshed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(s["symbol"], s["name"], s["market"], s["sector_code"], s["market_cap_eok"], s["roe"],
          1 if s["is_excluded"] else 0, now) for s in stocks],
    )
    if themes:
        await conn.execute("DELETE FROM stock_theme")
        await conn.executemany(
            "INSERT OR IGNORE INTO stock_theme(theme_code, theme_name, symbol) VALUES (?, ?, ?)",
            [(t["theme_code"], t["theme_name"], t["symbol"]) for t in themes],
        )
    await conn.commit()


async def get_stock_master_refreshed_at(conn: aiosqlite.Connection) -> Optional[float]:
    cur = await conn.execute("SELECT MAX(refreshed_at) AS ts FROM stock_master")
    row = await cur.fetchone()
    return row["ts"] if row else None


async def get_stock_master(conn: aiosqlite.Connection) -> Dict[str, Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM stock_master")
    return {row["symbol"]: dict(row) for row in await cur.fetchall()}


async def get_theme_memberships(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    cur = await conn.execute("SELECT theme_code, theme_name, symbol FROM stock_theme")
    return [dict(row) for row in await cur.fetchall()]


async def upsert_symbol_thesis(
    conn: aiosqlite.Connection, symbol: str, added_reason: str, added_by: str,
    thesis_json: Optional[str] = None, source_event_id: Optional[int] = None, *, commit: bool = True,
) -> None:
    now = time.time()
    await conn.execute(
        "INSERT INTO symbol_thesis(symbol, added_reason, added_by, thesis_json, source_event_id, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(symbol) DO UPDATE SET added_reason=excluded.added_reason, added_by=excluded.added_by, "
        "thesis_json=excluded.thesis_json, source_event_id=excluded.source_event_id, updated_at=excluded.updated_at",
        (symbol, added_reason, added_by, thesis_json, source_event_id, now, now),
    )
    if commit:
        await conn.commit()


async def get_symbol_thesis(conn: aiosqlite.Connection, symbol: str) -> Optional[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM symbol_thesis WHERE symbol = ?", (symbol,))
    row = await cur.fetchone()
    return dict(row) if row else None


# --- positions ---

async def upsert_position(
    conn: aiosqlite.Connection, symbol: str, qty: float, avg_price: float, currency: str = "KRW", *, commit: bool = True
) -> None:
    """KIS 잔고조회로 포지션을 덮어쓰는 유일한 지점. 트레일링 익절의 "진입 후 고점" 상태를
    여기서 관리한다 — 0->양수 전환은 새 진입(초기화), 양수->0 전환은 완전청산(초기화), 그
    사이(추가매수/부분매도)는 절대 건드리지 않는다(추가매수 한다고 고점이 리셋되면 트레일링
    보호가 무의미해진다)."""
    cur = await conn.execute("SELECT qty FROM positions WHERE symbol = ?", (symbol,))
    row = await cur.fetchone()
    prev_qty = float(row["qty"]) if row else 0.0

    if prev_qty <= 0 and qty > 0:
        entry_avg_price, peak_price, entry_opened_at, partial_tp_taken = avg_price, avg_price, time.time(), 0
    elif qty <= 0:
        entry_avg_price = peak_price = entry_opened_at = None
        partial_tp_taken = 0
    else:
        cur = await conn.execute(
            "SELECT entry_avg_price, peak_price_since_entry, entry_opened_at, partial_tp_taken FROM positions WHERE symbol = ?",
            (symbol,),
        )
        existing = await cur.fetchone()
        entry_avg_price = existing["entry_avg_price"] if existing else avg_price
        peak_price = existing["peak_price_since_entry"] if existing else avg_price
        entry_opened_at = existing["entry_opened_at"] if existing else time.time()
        partial_tp_taken = int(existing["partial_tp_taken"] or 0) if existing else 0

    await conn.execute(
        "INSERT INTO positions(symbol, qty, avg_price, currency, last_synced_at, "
        "entry_avg_price, peak_price_since_entry, entry_opened_at, partial_tp_taken) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(symbol) DO UPDATE SET qty=excluded.qty, avg_price=excluded.avg_price, "
        "currency=excluded.currency, last_synced_at=excluded.last_synced_at, "
        "entry_avg_price=excluded.entry_avg_price, peak_price_since_entry=excluded.peak_price_since_entry, "
        "entry_opened_at=excluded.entry_opened_at, partial_tp_taken=excluded.partial_tp_taken",
        (symbol, qty, avg_price, currency, time.time(), entry_avg_price, peak_price, entry_opened_at, partial_tp_taken),
    )
    if commit:
        await conn.commit()


async def sync_positions_from_balance(conn, held, overseas):
    from core.ledger.store import writer
    async with writer(conn) as c:
        await apply_positions(c, held, overseas)


async def apply_positions(
    conn: aiosqlite.Connection, held: Dict[str, Tuple[float, float, str]], overseas: bool
) -> None:
    """브로커 잔고(ground truth)로 positions를 동기화한다. held: symbol -> (qty, avg_price, currency).

    전량 매도한 종목은 잔고 응답에서 아예 사라지므로, "응답에 있는 종목만 upsert"하면 청산이
    영영 반영되지 않는다(qty/진입가/고점이 남아 재진입 시 옛 고점이 이월됨). 그래서 같은 시장
    (국내=KRW, 해외=그 외 통화)의 기존 qty>0 행 중 응답에 없는 종목은 qty=0으로 내려
    upsert_position의 "완전청산 -> 진입 상태 초기화" 분기를 태운다.
    이것은 "보유 사실"만 다룬다 — 관심/제외 여부(active_target_weights)와는 무관하다."""
    for symbol, (qty, avg_price, currency) in held.items():
        if not symbol or not math.isfinite(qty) or qty < 0 or not math.isfinite(avg_price) or avg_price < 0:
            raise ValueError("잘못된 잔고 행")
        await upsert_position(conn, symbol, qty, avg_price, currency=currency, commit=False)
    cur = await conn.execute("SELECT symbol, currency FROM positions WHERE qty > 0")
    for row in await cur.fetchall():
        if row["symbol"] in held or (row["currency"] != "KRW") != overseas:
            continue
        await upsert_position(conn, row["symbol"], 0.0, 0.0, currency=row["currency"], commit=False)


async def update_position_peak(conn: aiosqlite.Connection, symbol: str, current_price: float) -> None:
    """실시간가는 잔고 동기화 시점이 아니라 종목별 가격조회 시점에만 있으므로 별도 호출."""
    await conn.execute(
        "UPDATE positions SET peak_price_since_entry = MAX(COALESCE(peak_price_since_entry, 0), ?) "
        "WHERE symbol = ? AND qty > 0",
        (current_price, symbol),
    )
    await conn.commit()


async def reset_position_peak(
    conn: aiosqlite.Connection, symbol: str, current_price: float, *, mark_partial_tp: bool = True
) -> None:
    """상승 추세 50% 분할 트레일링 익절(Scale-Out) 직후 잔여 물량이 다음 사이클에 즉시
    연쇄 청산되지 않도록 기준 고점을 현재가로 재설정하고 1차 분할익절 이력을 기록한다."""
    if mark_partial_tp:
        await conn.execute(
            "UPDATE positions SET peak_price_since_entry = ?, partial_tp_taken = 1 WHERE symbol = ? AND qty > 0",
            (current_price, symbol),
        )
    else:
        await conn.execute(
            "UPDATE positions SET peak_price_since_entry = ? WHERE symbol = ? AND qty > 0",
            (current_price, symbol),
        )
    await conn.commit()


async def get_position(conn: aiosqlite.Connection, symbol: str) -> Optional[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM positions WHERE symbol = ?", (symbol,))
    row = await cur.fetchone()
    return dict(row) if row else None


async def get_positions(conn: aiosqlite.Connection) -> Dict[str, Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM positions")
    rows = await cur.fetchall()
    return {row["symbol"]: dict(row) for row in rows}


# --- cycles ---

async def new_cycle(conn: aiosqlite.Connection) -> int:
    cur = await conn.execute("INSERT INTO cycles(started_at) VALUES (?)", (time.time(),))
    await conn.commit()
    return cur.lastrowid


# --- order_intents ---

def make_client_match_key(symbol: str, side: str, qty: float, price: Optional[float]) -> str:
    price_part = f"{price:.2f}" if price is not None else "MKT"
    return f"{symbol}:{side}:{qty}:{price_part}"


class StaleTargetError(ValueError):
    """사이클 도중 비중이 변경된 주문."""


async def create_order_intent(
    conn: aiosqlite.Connection,
    cycle_id: int,
    symbol: str,
    side: str,
    qty: float,
    order_type: str,
    price: Optional[float],
    reason: str,
    market: str = "domestic",
    *,
    arrival_price: Optional[float] = None,
    execution_style: Optional[str] = None,
    expected_target: Optional[float] = None,
    sell_basis: float = 0.0,
    partial_exit: bool = False,
    exchange_code: Optional[str] = None,
    decision_quote_ts: Optional[float] = None,
) -> str:
    """주문 요청을 KIS에 보내기 *전에* 반드시 호출해 커밋까지 완료해야 한다.

    (symbol, cycle_id) UNIQUE 제약이 이중주문 방지의 최후 방어선이므로, 이 INSERT가
    실패(IntegrityError)하면 이미 이번 사이클에 이 종목에 대한 intent가 있다는 뜻 —
    호출자는 그 예외를 잡아 주문을 보내지 말아야 한다.
    """
    intent_id = str(uuid.uuid4())
    now = time.time()
    eff_arrival = arrival_price if arrival_price and arrival_price > 0 else (price if price and price > 0 else None)
    eff_excg = (exchange_code or ("KRX" if market == "domestic" else "")).strip().upper() or None
    client_match_key = make_client_match_key(symbol, side, qty, price)
    cur = await conn.execute(
        "INSERT INTO order_intents(intent_id, cycle_id, symbol, market, side, qty, order_type, "
        "price, status, kis_order_no, client_match_key, reason, arrival_price, execution_style, "
        "revise_count, exchange_code, created_at, updated_at) "
        "SELECT ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', NULL, ?, ?, ?, ?, 0, ?, ?, ? "
        "WHERE (? IS NULL OR COALESCE((SELECT weight FROM active_target_weights WHERE symbol=?), 0)=?) "
        "AND NOT EXISTS (SELECT 1 FROM order_intents WHERE symbol=? AND market=? "
        "AND (status IN ('PENDING','UNKNOWN','PARTIALLY_FILLED') OR (status='SUBMITTED' AND (kis_order_no IS NULL OR ?)))) "
        "AND NOT EXISTS (SELECT 1 FROM ledger_holds WHERE market=? AND symbol=? AND ?)",
        (intent_id, cycle_id, symbol, market, side, qty, order_type, price,
         client_match_key, reason, eff_arrival, execution_style, eff_excg, now, now,
         expected_target, symbol, expected_target, symbol, market, settings.ORDER_LEDGER_ENABLED,
         market, symbol, settings.ORDER_LEDGER_ENABLED),
    )
    if cur.rowcount and side == "sell":
        await conn.execute(
            "INSERT INTO sell_context VALUES (?,COALESCE(NULLIF(?,0),"
            "(SELECT avg_price FROM positions WHERE symbol=?),0),?)",
            (intent_id, sell_basis, symbol, int(partial_exit)),
        )
    if cur.rowcount:
        quote_age = max(0.0, now - decision_quote_ts) if decision_quote_ts else None
        await conn.execute(
            "INSERT OR IGNORE INTO execution_telemetry("
            "intent_id, decision_price, decision_quote_ts, quote_age_sec, exchange_code, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (intent_id, eff_arrival, decision_quote_ts or now, quote_age, eff_excg, now),
        )
    await conn.commit()
    if not cur.rowcount:
        raise StaleTargetError(f"{symbol} 목표 변경·미확정 주문·원장 대조 보류 확인 필요")
    return intent_id


async def record_execution_telemetry(
    conn: aiosqlite.Connection,
    intent_id: str,
    *,
    decision_price: Optional[float] = None,
    decision_quote_ts: Optional[float] = None,
    quote_age_sec: Optional[float] = None,
    ack_price: Optional[float] = None,
    ack_ts: Optional[float] = None,
    partial_fill_count: Optional[int] = None,
    final_fee: Optional[float] = None,
    final_tax: Optional[float] = None,
    net_amount: Optional[float] = None,
    exchange_code: Optional[str] = None,
    commit: bool = True,
) -> None:
    """실행 품질 텔레메트리를 의도별로 기록/보강한다."""
    now = time.time()
    await conn.execute(
        "INSERT INTO execution_telemetry("
        "intent_id, decision_price, decision_quote_ts, quote_age_sec, ack_price, ack_ts, "
        "partial_fill_count, final_fee, final_tax, net_amount, exchange_code, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, COALESCE(?, 0), COALESCE(?, 0), COALESCE(?, 0), ?, ?, ?) "
        "ON CONFLICT(intent_id) DO UPDATE SET "
        "decision_price = COALESCE(excluded.decision_price, execution_telemetry.decision_price), "
        "decision_quote_ts = COALESCE(excluded.decision_quote_ts, execution_telemetry.decision_quote_ts), "
        "quote_age_sec = COALESCE(excluded.quote_age_sec, execution_telemetry.quote_age_sec), "
        "ack_price = COALESCE(excluded.ack_price, execution_telemetry.ack_price), "
        "ack_ts = COALESCE(excluded.ack_ts, execution_telemetry.ack_ts), "
        "partial_fill_count = CASE WHEN ? IS NOT NULL THEN ? ELSE execution_telemetry.partial_fill_count END, "
        "final_fee = CASE WHEN ? IS NOT NULL THEN ? ELSE execution_telemetry.final_fee END, "
        "final_tax = CASE WHEN ? IS NOT NULL THEN ? ELSE execution_telemetry.final_tax END, "
        "net_amount = COALESCE(excluded.net_amount, execution_telemetry.net_amount), "
        "exchange_code = COALESCE(excluded.exchange_code, execution_telemetry.exchange_code), "
        "updated_at = excluded.updated_at",
        (
            intent_id, decision_price, decision_quote_ts, quote_age_sec, ack_price, ack_ts,
            partial_fill_count, final_fee, final_tax, net_amount, exchange_code, now,
            partial_fill_count, partial_fill_count,
            final_fee, final_fee,
            final_tax, final_tax,
        ),
    )
    if commit:
        await conn.commit()


# --- P1-3: 종목별 수동 개입·처분·재진입 정책 ---

async def get_symbol_override_policy(
    conn: aiosqlite.Connection, symbol: str, *, now: Optional[float] = None
) -> Optional[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT * FROM symbol_override_policies WHERE symbol = ?",
        (symbol.strip().upper(),),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    d = dict(row)
    ts = time.time() if now is None else now
    if d.get("expires_at") is not None and float(d["expires_at"]) <= ts:
        return None
    return d


async def list_symbol_override_policies(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM symbol_override_policies ORDER BY updated_at DESC")
    return [dict(r) for r in await cur.fetchall()]


async def upsert_symbol_override_policy(
    conn: aiosqlite.Connection,
    symbol: str,
    *,
    market: str = "domestic",
    disposal_owner: str = "AGENT",
    allow_new_buy: bool = True,
    allow_reentry_after_manual_sell: bool = False,
    expires_at: Optional[float] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    owner = disposal_owner.strip().upper()
    if owner not in ("AGENT", "MANUAL"):
        raise ValueError(f"disposal_owner는 AGENT 또는 MANUAL이어야 합니다: {disposal_owner}")
    now = time.time()
    await conn.execute(
        "INSERT INTO symbol_override_policies("
        "symbol, market, disposal_owner, allow_new_buy, allow_reentry_after_manual_sell, "
        "expires_at, reason, updated_at) VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(symbol) DO UPDATE SET "
        "market=excluded.market, disposal_owner=excluded.disposal_owner, "
        "allow_new_buy=excluded.allow_new_buy, "
        "allow_reentry_after_manual_sell=excluded.allow_reentry_after_manual_sell, "
        "expires_at=excluded.expires_at, reason=excluded.reason, updated_at=excluded.updated_at",
        (sym, market, owner, int(bool(allow_new_buy)), int(bool(allow_reentry_after_manual_sell)),
         expires_at, reason, now),
    )
    await conn.commit()
    return await get_symbol_override_policy(conn, sym) or {}


async def delete_symbol_override_policy(conn: aiosqlite.Connection, symbol: str) -> None:
    await conn.execute("DELETE FROM symbol_override_policies WHERE symbol = ?", (symbol.strip().upper(),))
    await conn.commit()


async def check_buy_blocked_by_override_policy(
    conn: aiosqlite.Connection, symbol: str, *, market: str = "domestic", now: Optional[float] = None
) -> Optional[str]:
    """수동 개입 정책 또는 계좌주 수동 매도 후 재진입 보류 규칙으로 신규 매수가 차단되는지 검사한다.
    반환: 차단 사유 문자열(None이면 매수 허용).
    기본 규칙: 계좌주 수동 매도(attribution='MANUAL_OWNER')가 관측된 종목은
    명시적으로 allow_reentry_after_manual_sell=True가 설정되지 않는 한 재진입을 보류한다.
    """
    sym = symbol.strip().upper()
    if settings.US_CORE_SGOV_ENABLED and market == "overseas":
        from core.us_market.strategy import core_sgov_allowed
        if not core_sgov_allowed(sym):
            return "Core/SGOV 매수 제한"
    policy = await get_symbol_override_policy(conn, sym, now=now)
    if policy is not None:
        if not bool(policy.get("allow_new_buy", 1)):
            return f"override_policy:allow_new_buy=False ({policy.get('reason') or ''})"
        if bool(policy.get("allow_reentry_after_manual_sell", 0)):
            return None

    # 계좌주 수동 매도 체결이 있고, 그 이후 보유 잔고가 0이며 명시적 재진입 허용이 없으면 재진입 차단
    cur = await conn.execute(
        "SELECT o.trading_day, o.order_no FROM broker_orders o "
        "LEFT JOIN broker_order_meta bm USING(market,trading_day,order_no) "
        "LEFT JOIN positions p ON UPPER(p.symbol)=UPPER(o.symbol) "
        "WHERE o.market=? AND UPPER(o.symbol)=? AND o.intent_id IS NULL "
        "AND COALESCE(bm.attribution,'MANUAL_OWNER')='MANUAL_OWNER' "
        "AND o.side='sell' AND o.executed>0 AND COALESCE(p.qty,0)<=0 "
        "ORDER BY o.observed DESC LIMIT 1",
        (market, sym),
    )
    manual_sell = await cur.fetchone()
    if manual_sell is not None:
        return (
            f"manual_sell_reentry_hold: 계좌주 수동 매도({manual_sell['trading_day']}/{manual_sell['order_no']}) 후 "
            f"자동 재진입 보류(allow_reentry_after_manual_sell=False)"
        )
    return None


# --- P1-5: 외부 현금흐름 & 일일 NAV 스냅샷 & 기초 명세 체크포인트 ---

async def record_cash_flow(
    conn: aiosqlite.Connection,
    market: str,
    flow_date: str,
    flow_type: str,
    amount: float,
    *,
    currency: Optional[str] = None,
    source: str = "manual",
    verified: bool = False,
    note: str = "",
) -> int:
    cur_code = currency or ("USD" if market == "overseas" else "KRW")
    cur = await conn.execute(
        "INSERT INTO cash_flows(market,flow_date,flow_type,amount,currency,source,verified,note,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (market, flow_date, flow_type.upper(), float(amount), cur_code, source, int(bool(verified)), note, time.time()),
    )
    await conn.commit()
    return int(cur.lastrowid)


async def list_cash_flows(
    conn: aiosqlite.Connection, market: str, *, start_date: Optional[str] = None, end_date: Optional[str] = None
) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM cash_flows WHERE market=?"
    args: List[Any] = [market]
    if start_date:
        sql += " AND flow_date>=?"
        args.append(start_date)
    if end_date:
        sql += " AND flow_date<=?"
        args.append(end_date)
    sql += " ORDER BY flow_date ASC, id ASC"
    cur = await conn.execute(sql, args)
    return [dict(r) for r in await cur.fetchall()]


async def record_daily_nav_snapshot(
    conn: aiosqlite.Connection,
    market: str,
    trading_day: str,
    cash_balance: float,
    holdings_value: float,
    *,
    currency: Optional[str] = None,
    reconciled_with_broker: bool = False,
) -> None:
    cur_code = currency or ("USD" if market == "overseas" else "KRW")
    nav = float(cash_balance) + float(holdings_value)
    await conn.execute(
        "INSERT OR REPLACE INTO daily_nav_snapshots("
        "market,trading_day,cash_balance,holdings_value,nav,currency,reconciled_with_broker,recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (market, trading_day, float(cash_balance), float(holdings_value), nav,
         cur_code, int(bool(reconciled_with_broker)), time.time()),
    )
    await conn.commit()


async def list_daily_nav_snapshots(
    conn: aiosqlite.Connection, market: str, *, start_date: Optional[str] = None, end_date: Optional[str] = None
) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM daily_nav_snapshots WHERE market=?"
    args: List[Any] = [market]
    if start_date:
        sql += " AND trading_day>=?"
        args.append(start_date)
    if end_date:
        sql += " AND trading_day<=?"
        args.append(end_date)
    sql += " ORDER BY trading_day ASC"
    cur = await conn.execute(sql, args)
    return [dict(r) for r in await cur.fetchall()]


async def record_baseline_statement(
    conn: aiosqlite.Connection,
    market: str,
    statement_date: str,
    symbol: str,
    qty: float,
    *,
    cash_balance: float = 0.0,
    currency: Optional[str] = None,
    source: str = "broker_statement",
    note: str = "",
) -> None:
    cur_code = currency or ("USD" if market == "overseas" else "KRW")
    await conn.execute(
        "INSERT OR REPLACE INTO ledger_baseline_statements("
        "market,statement_date,symbol,qty,cash_balance,currency,source,verified_at,note) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (market, statement_date, symbol, float(qty), float(cash_balance), cur_code, source, time.time(), note),
    )
    await conn.commit()


async def record_order_revision(
    conn: aiosqlite.Connection,
    intent_id: str,
    new_price: float,
    new_order_no: Optional[str] = None,
) -> None:
    """거래소 원자적 정정 성공 후 동일 order_intent의 가격·정정횟수를 갱신한다."""
    await conn.execute(
        "UPDATE order_intents SET price = ?, "
        "kis_order_no = COALESCE(?, kis_order_no), "
        "revise_count = COALESCE(revise_count, 0) + 1, "
        "updated_at = ? WHERE intent_id = ?",
        (new_price, new_order_no, time.time(), intent_id),
    )
    await conn.commit()


async def record_rest_fill(conn: aiosqlite.Connection, intent_id: str, total_qty: float, price: float) -> float:
    """REST 체결내역 기준 누적 체결수량/평균가를 fills에 반영한다. 웹소켓이 놓친 체결을 채우기 위한 것.
    이미 기록된 수량(WS 포함)을 넘는 증분만 넣어 중복 기록을 피하며, 새로 기록된 증분 수량을 반환한다."""
    if not (math.isfinite(total_qty) and math.isfinite(price)) or total_qty <= 0 or price <= 0:
        return 0.0
    cur = await conn.execute(
        "SELECT COALESCE(SUM(qty), 0) AS q, COALESCE(SUM(qty*price), 0) AS amount "
        "FROM fills WHERE intent_id = ?", (intent_id,),
    )
    prior = await cur.fetchone()
    recorded = float(prior["q"])
    if total_qty <= recorded:
        return 0.0
    delta_qty = total_qty - recorded
    # 누적 평단을 증분 체결가로 그대로 쓰면 앞선 부분 체결이 이중 가중된다.
    delta_price = (total_qty * price - float(prior["amount"])) / delta_qty
    if delta_price <= 0:
        logger.warning(
            f"record_rest_fill 누적 체결금액 불일치(intent={intent_id}, delta_price={delta_price:.4f}) — 보고 평단({price}) 재확인 필요"
        )
        raise ValueError("누적 체결금액 역전")
    cur = await conn.execute(
        "INSERT INTO fills(intent_id, qty, price, filled_at, source) "
        "SELECT ?, ?, ?, ?, 'REST_POLL' WHERE "
        "(SELECT COALESCE(SUM(qty), 0) FROM fills WHERE intent_id=?)=?",
        (intent_id, delta_qty, delta_price, time.time(), intent_id, recorded),
    )
    await conn.commit()
    if not cur.rowcount:
        return await record_rest_fill(conn, intent_id, total_qty, price)
    return delta_qty


async def update_order_intent(
    conn: aiosqlite.Connection,
    intent_id: str,
    status: str,
    kis_order_no: Optional[str] = None,
) -> None:
    await conn.execute(
        "UPDATE order_intents SET status = ?, kis_order_no = COALESCE(?, kis_order_no), "
        "updated_at = ? WHERE intent_id = ?",
        (status, kis_order_no, time.time(), intent_id),
    )
    await conn.commit()


async def get_unresolved_intents(conn: aiosqlite.Connection, min_age_sec: float = 0.0) -> List[Dict[str, Any]]:
    """reconciliation 대상: 아직 최종 상태가 아닌 intent들(국장 부분체결 포함). min_age_sec>0이면 방금 낸 주문
    (브로커 체결내역에 아직 안 잡혔을 수 있음)은 제외한다 — 사이클 중 주기 대조용."""
    cur = await conn.execute(
        "SELECT * FROM order_intents WHERE status IN ('PENDING','SUBMITTED','PARTIALLY_FILLED','UNKNOWN') AND created_at <= ?",
        (time.time() - min_age_sec,),
    )
    rows = await cur.fetchall()
    return [dict(row) for row in rows]


# --- decision_log ---

async def log_decision(
    conn: aiosqlite.Connection,
    cycle_id: int,
    symbol: str,
    current_weight: Optional[float],
    target_weight: Optional[float],
    drift: Optional[float],
    tech_signal: str,
    sentiment_signal: str,
    action: str,
    qty: Optional[float],
    reason: str,
    intent_id: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None,
) -> None:
    """context: 재현/디버깅용 원시 스냅샷(원시 tech/sentiment 시그널, 고려한 기사, 가격,
    클램프 전/후 수량 등). 사후에 복구할 수 없는 정보이므로 호출부는 항상 넘겨줄 것."""
    await conn.execute(
        "INSERT INTO decision_log(cycle_id, symbol, ts, current_weight, target_weight, drift, "
        "tech_signal, sentiment_signal, action, qty, reason, intent_id, context_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (cycle_id, symbol, time.time(), current_weight, target_weight, drift,
         tech_signal, sentiment_signal, action, qty, reason, intent_id,
         json.dumps(context, ensure_ascii=False, default=str) if context is not None else None),
    )
    await conn.commit()


# --- analytics (읽기 전용 조회: 분석 대시보드용) ---

async def list_all_portfolio_symbols(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    """비활성(편입 제외된) 종목까지 포함. 과거 체결 종목의 market/exchange를 찾는 데 쓴다."""
    cur = await conn.execute("SELECT * FROM portfolio_symbols")
    return [dict(row) for row in await cur.fetchall()]


async def list_order_intents_since(conn: aiosqlite.Connection, since_ts: float) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT * FROM order_intents WHERE created_at >= ? ORDER BY created_at ASC", (since_ts,)
    )
    return [dict(row) for row in await cur.fetchall()]


async def list_fills_for_intents(conn: aiosqlite.Connection, intent_ids: List[str]) -> List[Dict[str, Any]]:
    if not intent_ids:
        return []
    out: List[Dict[str, Any]] = []
    for i in range(0, len(intent_ids), 500):  # SQLite 변수 개수 제한 회피
        chunk = intent_ids[i:i + 500]
        placeholders = ",".join("?" * len(chunk))
        cur = await conn.execute(
            f"SELECT * FROM priced_fills WHERE intent_id IN ({placeholders}) ORDER BY filled_at ASC", chunk
        )
        out.extend(dict(row) for row in await cur.fetchall())
    return out


async def list_decision_contexts_with_intent(conn: aiosqlite.Connection, since_ts: float) -> List[Dict[str, Any]]:
    """주문으로 이어진 결정(intent_id 있음)의 컨텍스트. fills가 없는 체결의 가격/원가 추정에 쓴다."""
    cur = await conn.execute(
        "SELECT intent_id, ts, context_json FROM decision_log WHERE intent_id IS NOT NULL AND ts >= ?",
        (since_ts,),
    )
    return [dict(row) for row in await cur.fetchall()]


async def list_context_rows(conn: aiosqlite.Connection, since_ts: float) -> List[Dict[str, Any]]:
    """환율(bass_exrt)·총자산(total_equity) 시계열 추출용. 두 값은 decision_log.context_json에만 남는다."""
    cur = await conn.execute(
        "SELECT ts, context_json FROM decision_log "
        "WHERE ts >= ? AND (context_json LIKE '%bass_exrt%' OR context_json LIKE '%total_equity%') "
        "ORDER BY ts ASC",
        (since_ts,),
    )
    return [dict(row) for row in await cur.fetchall()]


async def list_decisions_light(
    conn: aiosqlite.Connection, symbol: Optional[str], since_ts: float, until_ts: float, include_noop: bool
) -> List[Dict[str, Any]]:
    """복기용 결정 목록. context_json은 제외(상세 조회에서만)하고 주문 상태/가격을 조인한다."""
    sql = (
        "SELECT d.id, d.cycle_id, d.symbol, d.ts, d.current_weight, d.target_weight, d.drift, "
        "d.tech_signal, d.sentiment_signal, d.action, d.qty, d.reason, d.intent_id, "
        "oi.status AS intent_status, oi.side AS intent_side, oi.price AS intent_price, oi.market AS market, "
        "json_extract(d.context_json, '$.price') AS ctx_price, "
        "json_extract(d.context_json, '$.price_foreign') AS ctx_price_foreign "
        "FROM decision_log d LEFT JOIN order_intents oi ON oi.intent_id = d.intent_id "
        "WHERE d.ts >= ? AND d.ts <= ?"
    )
    params: List[Any] = [since_ts, until_ts]
    if symbol:
        sql += " AND d.symbol = ?"
        params.append(symbol)
    if not include_noop:
        sql += " AND d.action != 'NO_OP'"
    sql += " ORDER BY d.ts ASC"
    cur = await conn.execute(sql, params)
    return [dict(row) for row in await cur.fetchall()]


async def get_decision(conn: aiosqlite.Connection, decision_id: int) -> Optional[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT d.*, oi.status AS intent_status, oi.price AS intent_price, oi.qty AS intent_qty "
        "FROM decision_log d LEFT JOIN order_intents oi ON oi.intent_id = d.intent_id WHERE d.id = ?",
        (decision_id,),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


async def get_daily_bars(
    conn: aiosqlite.Connection, symbol: str, market: str, since_date: str
) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT date, close FROM daily_bars WHERE symbol = ? AND market = ? AND date >= ? ORDER BY date ASC",
        (symbol, market, since_date),
    )
    return [dict(row) for row in await cur.fetchall()]


async def save_daily_bars(
    conn: aiosqlite.Connection, symbol: str, market: str, bars: List[Dict[str, Any]]
) -> None:
    for bar in bars:
        await conn.execute(
            "INSERT INTO daily_bars(symbol, market, date, close) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(symbol, market, date) DO UPDATE SET close=excluded.close",
            (symbol, market, bar["date"], bar["close"]),
        )
    await conn.commit()


async def list_approved_weight_events(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    """비중 타임라인용: 적용된(APPROVED/AUTO_APPLIED) 리밸런싱 이벤트를 시간순으로."""
    cur = await conn.execute(
        "SELECT * FROM rebalance_events WHERE status IN ('APPROVED','AUTO_APPLIED') ORDER BY COALESCE(decided_at, created_at) ASC"
    )
    return [dict(row) for row in await cur.fetchall()]


async def get_data_start_ts(conn: aiosqlite.Connection) -> Optional[float]:
    """엔진이 처음 사이클을 돈 시각. 그 이전의 보유/가격 변동은 이 DB로 알 수 없다."""
    cur = await conn.execute("SELECT MIN(started_at) AS t FROM cycles")
    row = await cur.fetchone()
    return row["t"] if row and row["t"] is not None else None


async def get_backtest_bars(
    conn: aiosqlite.Connection, symbol: str, market: str, start_date: str, end_date: str
) -> List[Dict[str, Any]]:
    """백테스트용 OHLCV 일봉 조회. date 오름차순 정렬."""
    cur = await conn.execute(
        "SELECT symbol, market, date, open, high, low, close, volume "
        "FROM backtest_bars "
        "WHERE symbol = ? AND market = ? AND date >= ? AND date <= ? "
        "ORDER BY date ASC",
        (symbol, market, start_date, end_date),
    )
    return [dict(row) for row in await cur.fetchall()]


async def save_backtest_bars(
    conn: aiosqlite.Connection, symbol: str, market: str, bars: List[Dict[str, Any]]
) -> None:
    """백테스트용 OHLCV 일봉 일괄 저장."""
    for bar in bars:
        await conn.execute(
            "INSERT INTO backtest_bars(symbol, market, date, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, market, date) DO UPDATE SET "
            "open=excluded.open, high=excluded.high, low=excluded.low, "
            "close=excluded.close, volume=excluded.volume",
            (
                symbol,
                market,
                bar["date"],
                bar["open"],
                bar["high"],
                bar["low"],
                bar["close"],
                bar.get("volume", 0.0),
            ),
        )
    await conn.commit()


# --- insight_batches & insight_items & research_reports ---

async def create_insight_batch(
    conn: aiosqlite.Connection,
    trigger_type: str = "SCHEDULED",
    started_at: Optional[float] = None,
    window_start: Optional[float] = None,
) -> int:
    started_at = started_at or time.time()
    cur = await conn.execute(
        "INSERT INTO insight_batches(trigger_type, status, started_at, window_start) "
        "VALUES (?, 'RUNNING', ?, ?)",
        (trigger_type, started_at, window_start),
    )
    await conn.commit()
    return cur.lastrowid


async def finish_insight_batch(
    conn: aiosqlite.Connection,
    batch_id: int,
    status: str,
    finished_at: Optional[float] = None,
    counts_json: Optional[str] = None,
    refresh_summary_json: Optional[str] = None,
    digest_json: Optional[str] = None,
    digest_error: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    finished_at = finished_at or time.time()
    await conn.execute(
        "UPDATE insight_batches SET status = ?, finished_at = ?, counts_json = ?, "
        "refresh_summary_json = ?, digest_json = ?, digest_error = ?, error = ? "
        "WHERE id = ?",
        (status, finished_at, counts_json, refresh_summary_json, digest_json, digest_error, error, batch_id),
    )
    await conn.commit()


async def add_insight_items(conn: aiosqlite.Connection, items: List[Dict[str, Any]]) -> None:
    if not items:
        return
    rows = [
        (
            item["batch_id"],
            item["kind"],
            item.get("symbol"),
            item.get("name"),
            item.get("title"),
            item.get("source"),
            item.get("url"),
            item.get("published_at"),
            str(item["ref_id"]) if item.get("ref_id") is not None else None,
            1 if item.get("is_new") else 0,
            item.get("payload_json"),
        )
        for item in items
    ]
    await conn.executemany(
        "INSERT INTO insight_items(batch_id, kind, symbol, name, title, source, url, "
        "published_at, ref_id, is_new, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    await conn.commit()


async def list_insight_batches(conn: aiosqlite.Connection, limit: int = 30) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT id, trigger_type, status, started_at, finished_at, window_start, counts_json, "
        "refresh_summary_json, digest_json, digest_error, error "
        "FROM insight_batches ORDER BY started_at DESC LIMIT ?",
        (limit,),
    )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_insight_batch(conn: aiosqlite.Connection, batch_id: int) -> Optional[Dict[str, Any]]:
    cur = await conn.execute("SELECT * FROM insight_batches WHERE id = ?", (batch_id,))
    row = await cur.fetchone()
    return dict(row) if row else None


async def list_insight_items(
    conn: aiosqlite.Connection, batch_id: int, kind: Optional[str] = None
) -> List[Dict[str, Any]]:
    if kind:
        cur = await conn.execute(
            "SELECT * FROM insight_items WHERE batch_id = ? AND kind = ? ORDER BY id ASC",
            (batch_id, kind),
        )
    else:
        cur = await conn.execute(
            "SELECT * FROM insight_items WHERE batch_id = ? ORDER BY id ASC",
            (batch_id,),
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def list_symbol_insights(
    conn: aiosqlite.Connection, symbol: str, limit: int = 50
) -> List[Dict[str, Any]]:
    cur = await conn.execute(
        "SELECT i.*, b.started_at as batch_started_at, b.trigger_type as batch_trigger_type "
        "FROM insight_items i JOIN insight_batches b ON i.batch_id = b.id "
        "WHERE i.symbol = ? ORDER BY i.id DESC LIMIT ?",
        (symbol, limit),
    )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_research_reports(
    conn: aiosqlite.Connection, research_ids: List[int]
) -> Dict[int, Dict[str, Any]]:
    if not research_ids:
        return {}
    placeholders = ", ".join("?" for _ in research_ids)
    cur = await conn.execute(
        f"SELECT * FROM research_reports WHERE research_id IN ({placeholders})",
        research_ids,
    )
    rows = await cur.fetchall()
    return {row["research_id"]: dict(row) for row in rows}


async def upsert_research_reports(conn: aiosqlite.Connection, reports: List[Dict[str, Any]]) -> None:
    if not reports:
        return
    now = time.time()
    for r in reports:
        await conn.execute(
            "INSERT INTO research_reports("
            "research_id, symbol, name, broker, title, write_date, read_count, "
            "opinion, target_price, price_at_write, content_text, attach_url, end_url, fetched_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(research_id) DO UPDATE SET "
            "read_count = excluded.read_count, "
            "opinion = COALESCE(excluded.opinion, research_reports.opinion), "
            "target_price = COALESCE(excluded.target_price, research_reports.target_price), "
            "price_at_write = COALESCE(excluded.price_at_write, research_reports.price_at_write), "
            "content_text = COALESCE(excluded.content_text, research_reports.content_text), "
            "attach_url = COALESCE(excluded.attach_url, research_reports.attach_url), "
            "end_url = COALESCE(excluded.end_url, research_reports.end_url)",
            (
                r["research_id"],
                r.get("symbol") or "",
                r.get("name"),
                r.get("broker"),
                r.get("title"),
                r.get("write_date") or r.get("date"),
                r.get("read_count", 0),
                r.get("opinion"),
                r.get("target_price"),
                r.get("price_at_write"),
                r.get("content_text"),
                r.get("attach_url"),
                r.get("end_url"),
                now,
            ),
        )
    await conn.commit()


async def update_research_report_detail(
    conn: aiosqlite.Connection,
    research_id: int,
    content_text: str,
    opinion: Optional[str] = None,
    target_price: Optional[float] = None,
    price_at_write: Optional[float] = None,
    attach_url: Optional[str] = None,
) -> None:
    await conn.execute(
        "UPDATE research_reports SET "
        "content_text = COALESCE(?, content_text), "
        "opinion = COALESCE(?, opinion), "
        "target_price = COALESCE(?, target_price), "
        "price_at_write = COALESCE(?, price_at_write), "
        "attach_url = COALESCE(?, attach_url) "
        "WHERE research_id = ?",
        (content_text, opinion, target_price, price_at_write, attach_url, research_id),
    )
    await conn.commit()


async def save_report_analysis(
    conn: aiosqlite.Connection,
    research_id: int,
    analysis_json: str,
    analyzed_at: Optional[float] = None,
) -> None:
    analyzed_at = analyzed_at or time.time()
    await conn.execute(
        "UPDATE research_reports SET analysis_json = ?, analyzed_at = ? WHERE research_id = ?",
        (analysis_json, analyzed_at, research_id),
    )
    await conn.commit()


async def get_last_insight_batch_finished_at(conn: aiosqlite.Connection) -> Optional[float]:
    cur = await conn.execute(
        "SELECT finished_at FROM insight_batches WHERE status IN ('DONE', 'PARTIAL') "
        "AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1"
    )
    row = await cur.fetchone()
    return float(row["finished_at"]) if row and row["finished_at"] is not None else None


async def cleanup_old_insights(conn: aiosqlite.Connection, retention_days: int = 365) -> int:
    """1년(retention_days) 지난 인사이트 묶음 및 하위 항목을 정리한다."""
    cutoff = time.time() - retention_days * 86400
    cur = await conn.execute(
        "SELECT id FROM insight_batches WHERE started_at < ?", (cutoff,)
    )
    old_ids = [r["id"] for r in await cur.fetchall()]
    if not old_ids:
        return 0
    placeholders = ", ".join("?" for _ in old_ids)
    await conn.execute(f"DELETE FROM insight_items WHERE batch_id IN ({placeholders})", old_ids)
    await conn.execute(f"DELETE FROM insight_batches WHERE id IN ({placeholders})", old_ids)
    await conn.commit()
    return len(old_ids)



async def get_symbol_semantic_profile(
    conn: aiosqlite.Connection, symbol: str, lookback_days: int = 7
) -> Dict[str, Any]:
    """종목의 최근 뉴스 감성 및 증권사 리포트 LLM 분석 결과를 통합한 정형 시맨틱 프로필을 반환한다."""
    clean_sym = symbol.strip().upper()
    cutoff_ts = time.time() - lookback_days * 86400
    cutoff_date = (datetime.now(tz=ZoneInfo("Asia/Seoul")) - timedelta(days=14)).strftime("%Y%m%d")

    news_rows: List[Dict[str, Any]] = []
    report_rows: List[Dict[str, Any]] = []

    # 1. 공유 인텔리전스 DB(jarvis_intel.db) 최우선 조회 (consumer 계좌의 로컬 news_cache 동결 대응)
    try:
        from core.intel.db import get_intel_connection, resolve_intel_db_path
        intel_path = resolve_intel_db_path()
        if intel_path.exists() and intel_path.stat().st_size > 0:
            intel_conn = await get_intel_connection()
            try:
                cur_n = await intel_conn.execute(
                    "SELECT sentiment_score, sentiment_reasoning, created_at AS fetched_at "
                    "FROM news_event_nodes WHERE symbol = ? AND created_at >= ? "
                    "AND sentiment_score IS NOT NULL "
                    "ORDER BY created_at DESC LIMIT 20",
                    (clean_sym, cutoff_ts),
                )
                news_rows = [dict(r) for r in await cur_n.fetchall()]

                cur_r = await intel_conn.execute(
                    "SELECT broker, title, opinion, target_price, price_at_write, write_date, analysis_json "
                    "FROM shared_research_reports "
                    "WHERE symbol = ? AND REPLACE(write_date, '-', '') >= ? "
                    "ORDER BY REPLACE(write_date, '-', '') DESC LIMIT 5",
                    (clean_sym, cutoff_date),
                )
                report_rows = [dict(r) for r in await cur_r.fetchall()]
            finally:
                await intel_conn.close()
    except Exception:
        pass

    # 2. 뉴스 감성 로컬 폴백 (news_cache)
    if not news_rows:
        cur = await conn.execute(
            "SELECT sentiment_score, sentiment_reasoning, fetched_at "
            "FROM news_cache WHERE symbol = ? AND fetched_at >= ? "
            "ORDER BY fetched_at DESC LIMIT 20",
            (clean_sym, cutoff_ts),
        )
        news_rows = [dict(r) for r in await cur.fetchall()]

    news_scores = [float(r["sentiment_score"]) for r in news_rows if r["sentiment_score"] is not None]
    avg_news_sentiment = (sum(news_scores) / len(news_scores)) if news_scores else None
    latest_news_reasoning = news_rows[0]["sentiment_reasoning"] if news_rows else None

    # 3. 증권사 리포트 로컬 우선/보강 조회 (YYYY-MM-DD 및 YYYYMMDD 포맷 정규화)
    if not report_rows:
        cur = await conn.execute(
            "SELECT broker, title, opinion, target_price, price_at_write, write_date, analysis_json "
            "FROM research_reports WHERE symbol = ? AND REPLACE(write_date, '-', '') >= ? "
            "ORDER BY REPLACE(write_date, '-', '') DESC LIMIT 5",
            (clean_sym, cutoff_date),
        )
        report_rows = [dict(r) for r in await cur.fetchall()]

    latest_stance = None
    latest_summary = None
    target_price = None
    stance_counts = {"POSITIVE": 0, "NEUTRAL": 0, "CAUTION": 0}

    for r in report_rows:
        if target_price is None and r["target_price"]:
            try:
                target_price = float(r["target_price"])
            except (ValueError, TypeError):
                pass
        if r["analysis_json"]:
            try:
                ad = json.loads(r["analysis_json"])
                st = (ad.get("stance") or "").upper()
                mapped_st = "CAUTION" if st == "NEGATIVE" else st
                if mapped_st in stance_counts:
                    stance_counts[mapped_st] += 1
                if latest_stance is None and st:
                    latest_stance = st
                    latest_summary = ad.get("summary")
            except Exception:
                pass

    return {
        "symbol": symbol,
        "news_count": len(news_rows),
        "avg_news_sentiment": avg_news_sentiment,
        "latest_news_reasoning": latest_news_reasoning,
        "report_count": len(report_rows),
        "latest_report_stance": latest_stance,
        "latest_report_summary": latest_summary,
        "report_stance_counts": stance_counts,
        "target_price": target_price,
    }


async def get_latest_insight_digest(
    conn: aiosqlite.Connection, max_age_hours: float = 48.0
) -> Optional[Dict[str, Any]]:
    """가장 최근 완료된 인사이트 배치의 AI 다이제스트 JSON을 신선도(TTL) 검증 후 반환한다."""
    min_ts = time.time() - max(1.0, float(max_age_hours)) * 3600.0
    cur = await conn.execute(
        "SELECT digest_json FROM insight_batches WHERE status IN ('DONE', 'PARTIAL') "
        "AND digest_json IS NOT NULL AND COALESCE(finished_at, started_at) >= ? "
        "ORDER BY started_at DESC LIMIT 1",
        (min_ts,),
    )
    row = await cur.fetchone()
    if not row or not row["digest_json"]:
        return None
    try:
        return json.loads(row["digest_json"])
    except Exception:
        return None


# =========================================================================
# 배당 및 ETF 분배금 관리
# =========================================================================

async def add_dividend(conn: aiosqlite.Connection, data: Dict[str, Any]) -> int:
    """새 배당/분배금 기록을 추가하고 id를 반환한다."""
    now = time.time()
    gross = float(data.get("gross_amount") or 0.0)
    tax = float(data.get("tax_amount") or 0.0)
    net = float(data.get("net_amount") if data.get("net_amount") is not None else (gross - tax))
    fx_rate = float(data.get("fx_rate") or 1.0)
    net_krw = float(data.get("net_amount_krw") if data.get("net_amount_krw") is not None else (net * fx_rate))

    cur = await conn.execute(
        """
        INSERT INTO dividends (
            symbol, market, dividend_type, record_date, payment_date,
            qty, dps, gross_amount, tax_amount, net_amount,
            currency, fx_rate, net_amount_krw, source, kis_mgmt_no,
            notes, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            data["symbol"],
            data.get("market") or "domestic",
            data.get("dividend_type") or "CASH",
            data.get("record_date"),
            data["payment_date"],
            float(data.get("qty") or 0.0),
            float(data["dps"]) if data.get("dps") is not None else None,
            gross,
            tax,
            net,
            data.get("currency") or "KRW",
            fx_rate,
            net_krw,
            data.get("source") or "MANUAL",
            data.get("kis_mgmt_no"),
            data.get("notes"),
            now,
            now,
        ),
    )
    await conn.commit()
    return cur.lastrowid or 0


async def get_dividend(conn: aiosqlite.Connection, dividend_id: int) -> Optional[Dict[str, Any]]:
    """배당 기록 단건 조회."""
    cur = await conn.execute("SELECT * FROM dividends WHERE id = ?", (dividend_id,))
    row = await cur.fetchone()
    return dict(row) if row else None


async def list_dividends(
    conn: aiosqlite.Connection,
    symbol: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """조건에 맞는 배당/분배금 목록을 최신 지급일 순으로 조회."""
    clauses: List[str] = []
    params: List[Any] = []
    if symbol:
        clauses.append("symbol = ?")
        params.append(symbol)
    if start_date:
        clauses.append("payment_date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("payment_date <= ?")
        params.append(end_date)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    query = f"SELECT * FROM dividends {where} ORDER BY payment_date DESC, id DESC"
    cur = await conn.execute(query, params)
    return [dict(r) for r in await cur.fetchall()]


async def update_dividend(conn: aiosqlite.Connection, dividend_id: int, data: Dict[str, Any]) -> bool:
    """배당 기록 수정."""
    now = time.time()
    fields = []
    params = []
    updatable = [
        "symbol", "market", "dividend_type", "record_date", "payment_date",
        "qty", "dps", "gross_amount", "tax_amount", "net_amount",
        "currency", "fx_rate", "net_amount_krw", "notes", "source",
    ]
    for key in updatable:
        if key in data:
            fields.append(f"{key} = ?")
            params.append(data[key])
    if not fields:
        return False
    fields.append("updated_at = ?")
    params.append(now)
    params.append(dividend_id)

    cur = await conn.execute(
        f"UPDATE dividends SET {', '.join(fields)} WHERE id = ?", params
    )
    await conn.commit()
    return cur.rowcount > 0


async def delete_dividend(conn: aiosqlite.Connection, dividend_id: int) -> bool:
    """배당 기록 삭제."""
    cur = await conn.execute("DELETE FROM dividends WHERE id = ?", (dividend_id,))
    await conn.commit()
    return cur.rowcount > 0


async def get_dividend_summary_by_symbol(conn: aiosqlite.Connection) -> Dict[str, Dict[str, Any]]:
    """종목별 배당금 합계(세후, 세전, 세금) 및 건수 집계."""
    cur = await conn.execute(
        """
        SELECT symbol,
               SUM(net_amount_krw) as total_net_krw,
               SUM(gross_amount) as total_gross,
               SUM(tax_amount) as total_tax,
               COUNT(*) as count,
               MAX(payment_date) as last_payment_date
        FROM dividends
        GROUP BY symbol
        """
    )
    rows = await cur.fetchall()
    return {
        r["symbol"]: {
            "total_net_krw": float(r["total_net_krw"] or 0.0),
            "total_gross": float(r["total_gross"] or 0.0),
            "total_tax": float(r["total_tax"] or 0.0),
            "count": int(r["count"]),
            "last_payment_date": r["last_payment_date"],
        }
        for r in rows
    }


async def get_monthly_dividends(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    """월별 배당금 합계(세후, 세전, 세금) 및 건수 집계."""
    cur = await conn.execute(
        """
        SELECT SUBSTR(payment_date, 1, 7) as month,
               SUM(net_amount_krw) as total_net_krw,
               SUM(gross_amount) as total_gross,
               SUM(tax_amount) as total_tax,
               COUNT(*) as count
        FROM dividends
        GROUP BY SUBSTR(payment_date, 1, 7)
        ORDER BY month ASC
        """
    )
    rows = await cur.fetchall()
    return [
        {
            "month": r["month"],
            "total_net_krw": float(r["total_net_krw"] or 0.0),
            "total_gross": float(r["total_gross"] or 0.0),
            "total_tax": float(r["total_tax"] or 0.0),
            "count": int(r["count"]),
        }
        for r in rows
    ]


async def upsert_kis_dividends(conn: aiosqlite.Connection, items: List[Dict[str, Any]]) -> Tuple[int, int]:
    """KIS API 등에서 수집한 배당 목록을 삽입/스킵한다. (inserted_count, skipped_count) 반환."""
    inserted = 0
    skipped = 0
    now = time.time()
    for it in items:
        kis_mgmt_no = it.get("kis_mgmt_no")
        if kis_mgmt_no:
            cur = await conn.execute("SELECT id FROM dividends WHERE kis_mgmt_no = ?", (kis_mgmt_no,))
            if await cur.fetchone():
                skipped += 1
                continue

        gross = float(it.get("gross_amount") or 0.0)
        tax = float(it.get("tax_amount") or 0.0)
        net = float(it.get("net_amount") if it.get("net_amount") is not None else (gross - tax))
        fx_rate = float(it.get("fx_rate") or 1.0)
        net_krw = float(it.get("net_amount_krw") if it.get("net_amount_krw") is not None else (net * fx_rate))

        await conn.execute(
            """
            INSERT INTO dividends (
                symbol, market, dividend_type, record_date, payment_date,
                qty, dps, gross_amount, tax_amount, net_amount,
                currency, fx_rate, net_amount_krw, source, kis_mgmt_no,
                notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                it["symbol"],
                it.get("market") or "domestic",
                it.get("dividend_type") or "CASH",
                it.get("record_date"),
                it["payment_date"],
                float(it.get("qty") or 0.0),
                float(it["dps"]) if it.get("dps") is not None else None,
                gross,
                tax,
                net,
                it.get("currency") or "KRW",
                fx_rate,
                net_krw,
                it.get("source") or "AUTO_KIS",
                kis_mgmt_no,
                it.get("notes"),
                now,
                now,
            ),
        )
        inserted += 1
    await conn.commit()
    return inserted, skipped


# =========================================================================
# 미국장 모니터링 & 시그널 영속성 헬퍼 함수
# =========================================================================

async def list_us_watchlist(conn: aiosqlite.Connection) -> List[Dict[str, Any]]:
    """미국장 모니터링 종목 전체 목록 조회."""
    cur = await conn.execute(
        """
        SELECT symbol, name, sector, avg_entry_price, held_qty, target_weight,
               alert_enabled, peak_price, notes, created_at, updated_at,
               last_alert_key, last_alert_ts
        FROM us_watchlist
        ORDER BY symbol ASC
        """
    )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def get_us_watchlist_item(conn: aiosqlite.Connection, symbol: str) -> Optional[Dict[str, Any]]:
    """미국장 특정 종목 정보 조회."""
    cur = await conn.execute(
        """
        SELECT symbol, name, sector, avg_entry_price, held_qty, target_weight,
               alert_enabled, peak_price, notes, created_at, updated_at,
               last_alert_key, last_alert_ts
        FROM us_watchlist
        WHERE symbol = ?
        """,
        (symbol.strip().upper(),),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


async def upsert_us_watchlist_item(
    conn: aiosqlite.Connection,
    symbol: str,
    name: Optional[str] = None,
    sector: Optional[str] = None,
    avg_entry_price: Optional[float] = None,
    held_qty: Optional[float] = None,
    target_weight: Optional[float] = None,
    alert_enabled: int = 1,
    peak_price: Optional[float] = None,
    notes: Optional[str] = None,
    *, commit: bool = True,
) -> None:
    """미국장 모니터링 종목 추가 또는 갱신."""
    clean_sym = symbol.strip().upper()
    now = time.time()
    existing = await get_us_watchlist_item(conn, clean_sym)

    if existing:
        final_name = name if name is not None else existing.get("name")
        final_sector = sector if sector is not None else existing.get("sector")
        final_price = avg_entry_price if avg_entry_price is not None else existing.get("avg_entry_price")
        final_qty = held_qty if held_qty is not None else existing.get("held_qty", 0.0)
        final_weight = target_weight if target_weight is not None else existing.get("target_weight")
        final_peak = peak_price if peak_price is not None else existing.get("peak_price")
        final_notes = notes if notes is not None else existing.get("notes")

        # 평단가가 새로 입력되었는데 peak_price가 없으면 평단가를 초기 peak로 설정
        if final_price and (final_peak is None or final_peak < final_price):
            final_peak = final_price

        await conn.execute(
            """
            UPDATE us_watchlist
            SET name = ?, sector = ?, avg_entry_price = ?, held_qty = ?,
                target_weight = ?, alert_enabled = ?, peak_price = ?, notes = ?, updated_at = ?
            WHERE symbol = ?
            """,
            (
                final_name, final_sector, final_price, final_qty,
                final_weight, alert_enabled, final_peak, final_notes, now, clean_sym
            ),
        )
    else:
        init_peak = peak_price or avg_entry_price
        await conn.execute(
            """
            INSERT INTO us_watchlist (
                symbol, name, sector, avg_entry_price, held_qty, target_weight,
                alert_enabled, peak_price, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean_sym, name or clean_sym, sector or "US Equity", avg_entry_price,
                held_qty or 0.0, target_weight, alert_enabled, init_peak, notes or "", now, now
            ),
        )
    if commit:
        await conn.commit()


async def delete_us_watchlist_item(conn: aiosqlite.Connection, symbol: str) -> bool:
    """미국장 모니터링 종목 삭제."""
    clean_sym = symbol.strip().upper()
    cur = await conn.execute("DELETE FROM us_watchlist WHERE symbol = ?", (clean_sym,))
    await conn.commit()
    return cur.rowcount > 0


async def update_us_watchlist_peak(conn: aiosqlite.Connection, symbol: str, current_price: float) -> None:
    """트레일링 익절을 위한 포지션 최고가(peak_price) 갱신."""
    clean_sym = symbol.strip().upper()
    cur = await conn.execute(
        "SELECT peak_price, avg_entry_price FROM us_watchlist WHERE symbol = ?", (clean_sym,)
    )
    row = await cur.fetchone()
    if not row:
        return
    cur_peak = row["peak_price"] or row["avg_entry_price"] or 0.0
    if current_price > cur_peak:
        await conn.execute(
            "UPDATE us_watchlist SET peak_price = ?, updated_at = ? WHERE symbol = ?",
            (current_price, time.time(), clean_sym),
        )
        await conn.commit()


async def update_us_watchlist_alert_state(
    conn: aiosqlite.Connection,
    symbol: str,
    alert_key: str,
) -> None:
    """종목의 최근 발송된 알림 시그널 상태 키 및 발송 시각 갱신."""
    clean_sym = symbol.strip().upper()
    now = time.time()
    await conn.execute(
        "UPDATE us_watchlist SET last_alert_key = ?, last_alert_ts = ?, updated_at = ? WHERE symbol = ?",
        (alert_key, now, now, clean_sym),
    )
    await conn.commit()


async def record_us_signal(
    conn: aiosqlite.Connection,
    symbol: str,
    price: float,
    change_pct: Optional[float],
    daily_signal: Optional[str],
    intraday_signal: Optional[str],
    combined_action: str,
    strength: float,
    exit_trigger: Optional[str] = None,
    reason: Optional[str] = None,
    indicators_json: Optional[str] = None,
    ts: Optional[float] = None,
) -> int:
    """30분 단위 시그널 기록 추가."""
    clean_sym = symbol.strip().upper()
    now = ts if ts is not None else time.time()
    cur = await conn.execute(
        """
        INSERT INTO us_signal_history (
            symbol, ts, price, change_pct, daily_signal, intraday_signal,
            combined_action, strength, exit_trigger, reason, indicators_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            clean_sym, now, float(price), change_pct, daily_signal, intraday_signal,
            combined_action, float(strength), exit_trigger or "NONE", reason or "", indicators_json
        ),
    )
    await conn.commit()
    return cur.lastrowid


async def get_latest_us_signals(conn: aiosqlite.Connection) -> Dict[str, Dict[str, Any]]:
    """모든 종목의 가장 최근 30분 시그널 조회 (symbol -> signal dict)."""
    cur = await conn.execute(
        """
        SELECT h.symbol, h.ts, h.price, h.change_pct, h.daily_signal, h.intraday_signal,
               h.combined_action, h.strength, h.exit_trigger, h.reason, h.indicators_json
        FROM us_signal_history h
        INNER JOIN (
            SELECT symbol, MAX(ts) as max_ts
            FROM us_signal_history
            GROUP BY symbol
        ) latest ON h.symbol = latest.symbol AND h.ts = latest.max_ts
        """
    )
    rows = await cur.fetchall()
    return {r["symbol"]: dict(r) for r in rows}


async def list_us_signal_history(
    conn: aiosqlite.Connection,
    symbol: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """30분 시그널 타임라인 이력 조회."""
    if symbol:
        cur = await conn.execute(
            """
            SELECT id, symbol, ts, price, change_pct, daily_signal, intraday_signal,
                   combined_action, strength, exit_trigger, reason, indicators_json
            FROM us_signal_history
            WHERE symbol = ?
            ORDER BY ts DESC
            LIMIT ?
            """,
            (symbol.strip().upper(), limit),
        )
    else:
        cur = await conn.execute(
            """
            SELECT id, symbol, ts, price, change_pct, daily_signal, intraday_signal,
                   combined_action, strength, exit_trigger, reason, indicators_json
            FROM us_signal_history
            ORDER BY ts DESC
            LIMIT ?
            """,
            (limit,),
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def record_us_news_alert(
    conn: aiosqlite.Connection,
    *,
    cluster_id: str,
    symbol: str,
    title: str,
    surprise_score: int,
    impact_type: str,
    affected_sector: str,
    summary: str,
    source: str,
    cluster_count: int = 1,
    published_at: Optional[float] = None,
    sent_at: Optional[float] = None,
    raw_data: Optional[Dict[str, Any]] = None,
) -> int:
    """미국장 뉴스 서프라이즈 알림 이력을 기록한다."""
    cur = await conn.execute(
        """
        INSERT INTO us_news_alerts (
            cluster_id, symbol, title, surprise_score, impact_type,
            affected_sector, summary, source, cluster_count, published_at, sent_at, raw_data
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cluster_id,
            symbol.strip().upper(),
            title.strip(),
            int(surprise_score),
            impact_type.strip(),
            affected_sector.strip(),
            summary.strip(),
            source.strip(),
            int(cluster_count),
            published_at,
            sent_at or time.time(),
            json.dumps(raw_data or {}, ensure_ascii=False),
        ),
    )
    await conn.commit()
    return cur.lastrowid or 0


async def is_us_news_cluster_already_sent(
    conn: aiosqlite.Connection, cluster_id: str, max_age_hours: float = 24.0
) -> bool:
    """해당 뉴스 클러스터(동일 사건)가 최근 max_age_hours 이내에 이미 발송되었는지 확인."""
    min_sent_at = time.time() - (max_age_hours * 3600.0)
    cur = await conn.execute(
        "SELECT 1 FROM us_news_alerts WHERE cluster_id = ? AND sent_at >= ? LIMIT 1",
        (cluster_id, min_sent_at),
    )
    return (await cur.fetchone()) is not None


async def is_us_news_duplicate_or_recent(
    conn: aiosqlite.Connection,
    cluster_id: str,
    symbol: str,
    title: str,
    max_age_hours: float = 24.0,
    cooldown_hours: float = 3.0,
) -> bool:
    """해당 클러스터가 이미 발송되었거나, 동일 종목에 대해 최근 유사 토픽 알림이 발송되었는지 검사."""
    # 1. 동일 cluster_id 검사 (24시간)
    if await is_us_news_cluster_already_sent(conn, cluster_id, max_age_hours=max_age_hours):
        return True

    # 2. 동일 종목 최근 cooldown_hours 이내 발송 내역 검사
    min_sent_at = time.time() - (cooldown_hours * 3600.0)
    cur = await conn.execute(
        "SELECT title FROM us_news_alerts WHERE symbol = ? AND sent_at >= ?",
        (symbol.upper(), min_sent_at),
    )
    rows = await cur.fetchall()
    if not rows:
        return False

    title_words = {w.lower() for w in re.findall(r"\b[A-Za-z]{3,}\b", title)}
    for r in rows:
        past_title = r[0] if isinstance(r, (list, tuple)) else r["title"]
        past_words = {w.lower() for w in re.findall(r"\b[A-Za-z]{3,}\b", past_title)}
        if not title_words or not past_words:
            continue
        common = title_words & past_words
        jaccard = len(common) / len(title_words | past_words)
        if len(common) >= 3 or jaccard >= 0.28:
            return True

    return False


async def list_us_news_alerts(
    conn: aiosqlite.Connection, limit: int = 50, symbol: Optional[str] = None
) -> List[Dict[str, Any]]:
    """최근 발송된 미국장 뉴스 서프라이즈 알림 목록을 반환."""
    if symbol:
        cur = await conn.execute(
            """
            SELECT id, cluster_id, symbol, title, surprise_score, impact_type,
                   affected_sector, summary, source, cluster_count, published_at, sent_at, raw_data
            FROM us_news_alerts
            WHERE symbol = ?
            ORDER BY sent_at DESC
            LIMIT ?
            """,
            (symbol.strip().upper(), limit),
        )
    else:
        cur = await conn.execute(
            """
            SELECT id, cluster_id, symbol, title, surprise_score, impact_type,
                   affected_sector, summary, source, cluster_count, published_at, sent_at, raw_data
            FROM us_news_alerts
            ORDER BY sent_at DESC
            LIMIT ?
            """,
            (limit,),
        )
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


# --- us_news_watchlist (미국장 글로벌 뉴스 모니터링 종목 관리) ---


async def sync_us_news_watchlist_with_portfolio(conn: aiosqlite.Connection) -> List[str]:
    """활성 해외 포트폴리오 종목(portfolio_symbols)을 us_news_watchlist에 무조건 자동 동기화한다.

    - 포트폴리오에 등록(enabled=1, market='overseas')된 종목은 source='portfolio', enabled=1로 자동 등록/승격한다.
    - 포트폴리오에서 제외된 기존 자동등록(source='portfolio') 항목은 정리한다.
    - 사용자가 수동으로 추가한 항목(source='manual')은 그대로 보존한다.
    """
    now = time.time()
    cur = await conn.execute(
        "SELECT symbol FROM portfolio_symbols WHERE enabled = 1 AND lower(market) = 'overseas'"
    )
    portfolio_syms = sorted({str(r["symbol"]).strip().upper() for r in await cur.fetchall() if r["symbol"]})

    # 기존 us_watchlist에 등록된 종목명이 있다면 보강에 활용
    name_map: Dict[str, str] = {}
    try:
        wcur = await conn.execute("SELECT symbol, name FROM us_watchlist")
        for wr in await wcur.fetchall():
            if wr["symbol"] and wr["name"]:
                name_map[str(wr["symbol"]).strip().upper()] = str(wr["name"]).strip()
    except Exception:
        pass

    for sym in portfolio_syms:
        sym_name = name_map.get(sym, "")
        if not sym_name or sym_name.upper() == sym:
            try:
                from core.us_market.notifier import resolve_symbol_name
                sym_name = resolve_symbol_name(sym, allow_network=False) or sym
            except Exception:
                sym_name = sym
        await conn.execute(
            """
            INSERT INTO us_news_watchlist (symbol, name, source, enabled, created_at, updated_at)
            VALUES (?, ?, 'portfolio', 1, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                name = CASE
                    WHEN us_news_watchlist.name IS NULL OR us_news_watchlist.name = '' OR us_news_watchlist.name = us_news_watchlist.symbol
                    THEN excluded.name
                    ELSE us_news_watchlist.name
                END,
                source = 'portfolio',
                enabled = 1,
                updated_at = excluded.updated_at
            """,
            (sym, sym_name, now, now),
        )

    # 포트폴리오에서 제거된 자동등록 항목 정리
    if portfolio_syms:
        placeholders = ",".join("?" for _ in portfolio_syms)
        await conn.execute(
            f"DELETE FROM us_news_watchlist WHERE source = 'portfolio' AND symbol NOT IN ({placeholders})",
            tuple(portfolio_syms),
        )
    else:
        await conn.execute("DELETE FROM us_news_watchlist WHERE source = 'portfolio'")

    await conn.commit()
    return portfolio_syms


async def list_us_news_watchlist(
    conn: aiosqlite.Connection, sync_portfolio: bool = True
) -> List[Dict[str, Any]]:
    """글로벌 뉴스 모니터링 종목 목록을 반환한다 (포트폴리오 종목 자동 동기화 포함)."""
    if sync_portfolio:
        portfolio_syms = set(await sync_us_news_watchlist_with_portfolio(conn))
    else:
        cur_p = await conn.execute(
            "SELECT symbol FROM portfolio_symbols WHERE enabled = 1 AND lower(market) = 'overseas'"
        )
        portfolio_syms = {str(r["symbol"]).strip().upper() for r in await cur_p.fetchall() if r["symbol"]}

    cur = await conn.execute(
        """
        SELECT symbol, name, source, enabled, created_at, updated_at
        FROM us_news_watchlist
        WHERE enabled = 1
        ORDER BY CASE WHEN source = 'portfolio' THEN 0 ELSE 1 END, symbol ASC
        """
    )
    items: List[Dict[str, Any]] = []
    for r in await cur.fetchall():
        d = dict(r)
        sym = str(d["symbol"]).strip().upper()
        in_port = sym in portfolio_syms
        d["symbol"] = sym
        d["in_portfolio"] = in_port
        d["can_delete"] = not in_port
        items.append(d)
    return items


async def upsert_us_news_watchlist_item(
    conn: aiosqlite.Connection,
    symbol: str,
    name: Optional[str] = None,
    source: str = "manual",
    enabled: int = 1,
) -> Dict[str, Any]:
    """글로벌 뉴스 모니터링 종목을 추가하거나 갱신한다."""
    clean_sym = symbol.strip().upper()
    if not clean_sym:
        raise ValueError("유효한 티커 심볼을 입력하세요.")

    now = time.time()
    cur_p = await conn.execute(
        "SELECT 1 FROM portfolio_symbols WHERE symbol = ? AND enabled = 1 AND lower(market) = 'overseas' LIMIT 1",
        (clean_sym,),
    )
    in_portfolio = (await cur_p.fetchone()) is not None
    effective_source = "portfolio" if in_portfolio else source
    effective_name = (name or clean_sym).strip()

    await conn.execute(
        """
        INSERT INTO us_news_watchlist (symbol, name, source, enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol) DO UPDATE SET
            name = CASE WHEN excluded.name IS NOT NULL AND excluded.name != '' THEN excluded.name ELSE us_news_watchlist.name END,
            source = CASE WHEN us_news_watchlist.source = 'portfolio' OR excluded.source = 'portfolio' THEN 'portfolio' ELSE excluded.source END,
            enabled = excluded.enabled,
            updated_at = excluded.updated_at
        """,
        (clean_sym, effective_name, effective_source, int(enabled), now, now),
    )
    await conn.commit()
    return {
        "symbol": clean_sym,
        "name": effective_name,
        "source": effective_source,
        "enabled": int(enabled),
        "in_portfolio": in_portfolio,
        "can_delete": not in_portfolio,
    }


async def delete_us_news_watchlist_item(conn: aiosqlite.Connection, symbol: str) -> Tuple[bool, str]:
    """글로벌 뉴스 모니터링 종목을 삭제한다. 포트폴리오 등록 종목은 자동 유지 대상이므로 삭제를 차단한다."""
    clean_sym = symbol.strip().upper()
    cur_p = await conn.execute(
        "SELECT 1 FROM portfolio_symbols WHERE symbol = ? AND enabled = 1 AND lower(market) = 'overseas' LIMIT 1",
        (clean_sym,),
    )
    if (await cur_p.fetchone()) is not None:
        return False, "PORTFOLIO_LOCKED"

    cur = await conn.execute("DELETE FROM us_news_watchlist WHERE symbol = ?", (clean_sym,))
    await conn.commit()
    if cur.rowcount > 0:
        return True, "DELETED"
    return False, "NOT_FOUND"


async def record_discovery_scores(
    conn: aiosqlite.Connection,
    entries: List[Dict[str, Any]],
    *,
    scored_date: str,
    retention_days: int = 30,
    recorded_at: Optional[float] = None,
) -> int:
    """거래일 정규화(`scored_date='YYYY-MM-DD'`) 단위로 발굴 점수를 UPSERT하고 오래된 이력을 정리한다.

    같은 거래일 내 여러 번(09/12/15/21시) 스캔해도 동일 `(symbol, scored_date)` 행을 덮어써서
    하루 4회 스캔이 4거래일 지속으로 부풀려지는 왜곡을 방지한다.
    """
    from datetime import date, timedelta

    now_ts = float(recorded_at) if recorded_at is not None else time.time()
    count = 0
    for e in entries:
        sym = str(e.get("symbol") or "").strip().upper()
        raw_score = e.get("score")
        if not sym or raw_score is None:
            continue
        try:
            score_val = float(raw_score)
        except (TypeError, ValueError):
            continue
        raw_comp = e.get("raw_components")
        raw_comp_json = json.dumps(raw_comp, ensure_ascii=False, default=str) if isinstance(raw_comp, dict) else None
        last_close = e.get("last_close")
        try:
            last_close_val = float(last_close) if last_close is not None else None
        except (TypeError, ValueError):
            last_close_val = None
        await conn.execute(
            """
            INSERT INTO discovery_score_history
                (symbol, scored_date, score, angle, angle_label, raw_components_json, last_close, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, scored_date) DO UPDATE SET
                score = excluded.score,
                angle = excluded.angle,
                angle_label = excluded.angle_label,
                raw_components_json = excluded.raw_components_json,
                last_close = excluded.last_close,
                recorded_at = excluded.recorded_at
            """,
            (
                sym,
                scored_date,
                score_val,
                str(e.get("angle") or "") or None,
                str(e.get("angle_label") or "") or None,
                raw_comp_json,
                last_close_val,
                now_ts,
            ),
        )
        count += 1

    if retention_days > 0:
        try:
            cutoff_date = (date.fromisoformat(scored_date) - timedelta(days=retention_days)).isoformat()
            await conn.execute("DELETE FROM discovery_score_history WHERE scored_date < ?", (cutoff_date,))
        except ValueError:
            pass

    await conn.commit()
    return count


async def load_discovery_score_history(
    conn: aiosqlite.Connection,
    *,
    lookback_dates: int = 10,
) -> List[Dict[str, Any]]:
    """최근 `lookback_dates`개 관측 거래일의 종목 발굴 점수 이력을 최신순으로 반환한다."""
    limit = max(1, int(lookback_dates))
    cur_dates = await conn.execute(
        "SELECT DISTINCT scored_date FROM discovery_score_history ORDER BY scored_date DESC LIMIT ?",
        (limit,),
    )
    dates = [row[0] for row in await cur_dates.fetchall()]
    if not dates:
        return []
    placeholders = ",".join("?" for _ in dates)
    cur = await conn.execute(
        f"""
        SELECT symbol, scored_date, score, angle, angle_label, raw_components_json, last_close, recorded_at
        FROM discovery_score_history
        WHERE scored_date IN ({placeholders})
        ORDER BY scored_date DESC, symbol ASC
        """,
        dates,
    )
    return [dict(row) for row in await cur.fetchall()]




