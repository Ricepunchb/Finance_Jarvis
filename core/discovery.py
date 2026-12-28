# core/discovery.py
"""AI 포트폴리오 에이전트의 종목 발굴. LLM은 candidate_universe 테이블 안에서만 신규
편입을 제안할 수 있다 — 이 테이블 밖의 종목코드는 존재하지 않는 것으로 간주한다.
테이블은 시드/수동 후보 + core/discovery_sources.py가 매일 채우는 동적 후보로 구성된다.

국내 종목만 지원한다(Phase 5.1 범위) — 해외는 시장시간/환율/거래소별 API가 달라
스크리닝 비용이 크게 늘어나므로 의도적으로 미룸.
"""
import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import aiosqlite
import pandas as pd

from core import (
    db, discovery_conviction, discovery_signals, indicators, kis_domestic, meritz_overseas, proxy_mapping, quant_metrics,
)
from core.config import settings
from core.fundamentals import yfinance_client
from core.fundamentals.naver_research import fetch_company_research
from core.fundamentals.valuation import get_valuation_signal
from core.kis_client import AsyncKISClient
from core.news.naver_finance import fetch_recent_news
from core.utils import symbol_mapper
from core.utils.krx_calendar import last_krx_trading_day


logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")

CHART_LOOKBACK_DAYS = 90
NEWS_FETCH_COUNT = 50
DEFAULT_SEED_PATH = Path("data/candidate_universe_seed.json")
STATE_SCORED_CACHE = "discovery_scored_json"


@dataclass
class ValidationOutcome:
    ok: bool
    reason: str = ""
    kis_name: Optional[str] = None
    price: Optional[float] = None


async def validate_candidate_symbol(
    client: AsyncKISClient,
    symbol: str,
    market: str = "domestic",
    claimed_name: Optional[str] = None,
    conn: Optional[aiosqlite.Connection] = None,
) -> ValidationOutcome:
    """후보가 candidate_universe에 들어가거나 ADD로 실제 채택되기 전 반드시 통과해야 한다.

    1) KIS 실재성 확인 (존재하지 않는/오타 종목코드 차단) - 가격이 정상 조회되면 실재로 간주
    2) VI(거래정지) 상태 확인 (국내 전용)
    3) LLM이 주장한 종목명과 KIS/마스터 실제 종목명 대조 (환각 방지)
    """
    clean_sym = symbol.strip().upper()
    is_overseas = market == "overseas" or symbol_mapper.is_overseas_symbol(clean_sym)

    if is_overseas:
        # 해외 종목 검증
        try:
            price = 0.0
            kis_name = claimed_name or clean_sym
            for ex in ["NASD", "NYSE", "AMEX"]:
                try:
                    price_info = await meritz_overseas.get_price(client, ex, clean_sym)
                    p = float(price_info.get("last") or price_info.get("ovrs_nmix_prpr") or 0)
                    if p > 0:
                        price = p
                        kis_name = price_info.get("hts_kor_isnm") or claimed_name or clean_sym
                        break
                except Exception:
                    continue

            if price <= 0:
                # KIS 모의투자 해외 시세 일시 오류 시 yfinance 검증
                yf_targets = await asyncio.to_thread(yfinance_client.fetch_analyst_targets, clean_sym)
                if yf_targets and yf_targets.get("last_close"):
                    return ValidationOutcome(
                        True,
                        kis_name=claimed_name or clean_sym,
                        price=float(yf_targets["last_close"]),
                    )
                return ValidationOutcome(False, "해외 시세조회 실패 (존재하지 않는 해외 티커일 가능성)")

            return ValidationOutcome(True, kis_name=kis_name, price=price)
        except Exception as e:
            return ValidationOutcome(False, f"해외 종목 검증 중 예외: {e}")

    try:
        price_info = await kis_domestic.get_price(client, clean_sym)
    except Exception:
        return ValidationOutcome(False, "KIS 시세조회 실패 (존재하지 않는 종목코드일 가능성)")

    price = float(price_info.get("stck_prpr") or 0)
    if price <= 0:
        return ValidationOutcome(False, "현재가 조회 실패 (존재하지 않는 종목코드일 가능성)")

    kis_name = price_info.get("hts_kor_isnm")
    if not kis_name:
        # KIS 현재가 TR에 종목명이 없으면 로컬 stock_master 캐시에서 공식 종목명 조회
        try:
            if conn is not None:
                cur = await conn.execute("SELECT name FROM stock_master WHERE symbol = ?", (clean_sym,))
                row = await cur.fetchone()
                if row and row[0]:
                    kis_name = row[0]
            else:
                conn_local = await db.get_connection()
                try:
                    cur = await conn_local.execute("SELECT name FROM stock_master WHERE symbol = ?", (clean_sym,))
                    row = await cur.fetchone()
                    if row and row[0]:
                        kis_name = row[0]
                finally:
                    await conn_local.close()
        except Exception:
            pass

    try:
        vi_rows = await kis_domestic.get_vi_status(client, clean_sym)
        if vi_rows:
            return ValidationOutcome(False, "VI(거래정지) 발동 중 - 편입 후보에서 제외")
    except Exception:
        logger.exception(f"'{clean_sym}' VI 상태 조회 실패 - 검증은 계속 진행")

    if kis_name and claimed_name and claimed_name.strip():
        claimed = claimed_name.strip()
        if claimed not in kis_name and kis_name not in claimed:
            return ValidationOutcome(
                False,
                f"종목명 불일치 (제안: '{claimed}', 실제: '{kis_name}') - 환각 의심",
            )

    return ValidationOutcome(True, kis_name=kis_name, price=price)


async def seed_candidate_universe(
    conn: aiosqlite.Connection, client: AsyncKISClient, seed_path: Path = DEFAULT_SEED_PATH,
) -> Dict[str, int]:
    """seed_path의 JSON([{"symbol","name","universe_tag"}, ...])을 KIS 검증 후
    candidate_universe에 적재한다. 실재하지 않는 항목은 조용히 버리지 않고 반려 사유를
    로그로 남긴다."""
    if not seed_path.exists():
        return {"added": 0, "rejected": 0, "skipped": 0}

    entries = json.loads(seed_path.read_text(encoding="utf-8"))
    existing = {row["symbol"] for row in await db.list_candidate_universe(conn)}

    added = rejected = skipped = 0
    for entry in entries:
        symbol = entry["symbol"]
        if symbol in existing:
            skipped += 1
            continue
        market = entry.get("market", "domestic")
        outcome = await validate_candidate_symbol(
            client, symbol, market=market, claimed_name=entry.get("name"), conn=conn
        )
        if not outcome.ok:
            logger.warning(f"후보종목 시딩 반려: {symbol} ({entry.get('name', '')}) - {outcome.reason}")
            rejected += 1
            continue
        await db.add_candidate_symbol(
            conn, symbol, name=outcome.kis_name or entry.get("name", ""),
            universe_tag=entry.get("universe_tag", "KOSPI_LARGE_CAP"),
            market=market,
            exchange=entry.get("exchange"),
        )
        added += 1
    return {"added": added, "rejected": rejected, "skipped": skipped}



async def _score_one(
    conn: aiosqlite.Connection,
    client: AsyncKISClient,
    candidate: Dict[str, Any],
    broker_reports: Dict[str, Dict[str, Any]],
    benchmark_returns: Optional[pd.Series],
    start_date: str,
    end_date: str,
) -> Optional[Dict[str, Any]]:
    symbol = candidate["symbol"]
    is_overseas = symbol_mapper.is_overseas_symbol(symbol)
    try:
        if is_overseas:
            chart_rows = []
            for ex in ["NASD", "NYSE", "AMEX"]:
                try:
                    chart_rows = await meritz_overseas.get_daily_chart(client, ex, symbol)
                    if chart_rows:
                        break
                except Exception:
                    continue
            df = indicators.chart_rows_to_dataframe_overseas(chart_rows)
        else:
            chart_rows = await kis_domestic.get_daily_chart(client, symbol, start_date, end_date)
            df = indicators.chart_rows_to_dataframe(chart_rows)
        tech_signal = indicators.compute_technical_signal(df)
    except Exception:
        logger.exception(f"'{symbol}' 스크리닝 시그널 계산 실패 - 이번 스크리닝에서 제외")
        return None

    sources = json.loads(candidate.get("sources_json") or "{}")
    if symbol in broker_reports:
        sources["broker"] = broker_reports[symbol]

    entry: Dict[str, Any] = {
        "symbol": symbol, "name": candidate["name"], "universe_tag": candidate["universe_tag"],
        "tech": tech_signal, "sources": sources,
    }
    from core.config import get_effective_proxy_trading
    if await get_effective_proxy_trading(conn):
        proxy_info = proxy_mapping.get_proxy_etf(symbol)
        if proxy_info:
            entry["proxy_symbol"] = proxy_info["proxy_symbol"]
            entry["proxy_name"] = proxy_info["proxy_name"]
            entry["proxy_type"] = proxy_info.get("type")
            entry["proxy_desc"] = proxy_info.get("description")

    entry.update(quant_metrics.compute_price_based_metrics(df, benchmark_returns))
    entry.update(indicators.compute_technical_detail(df))
    entry.update(discovery_signals.volume_accumulation(df))

    value_strength = 0.0
    valuation = await get_valuation_signal(
        conn, client, symbol, market="overseas" if is_overseas else "domestic"
    )
    if valuation and valuation["direction"] == "BUY":
        value_strength = valuation["strength"]
    cached = await db.get_cached_valuation(conn, symbol, settings.VALUATION_CACHE_TTL_HOURS)
    last_close = float(df["close"].iloc[-1]) if not df.empty else 0.0
    if last_close > 0:
        entry["last_close"] = round(last_close, 2)
    if cached:
        entry["per"], entry["pbr"] = cached.get("per"), cached.get("pbr")
        target = cached.get("target_price_mean")
        if target and last_close > 0:
            entry["target_gap_pct"] = round((target - last_close) / last_close, 3)


    articles = await asyncio.to_thread(fetch_recent_news, symbol, NEWS_FETCH_COUNT)
    entry.update(discovery_signals.news_acceleration(
        [a["published_at"] for a in articles], time.time(), truncated=len(articles) >= NEWS_FETCH_COUNT,
    ))

    if "theme" in sources:
        entry["theme_laggard"] = sources["theme"]
        entry["theme"] = sources["theme"]["theme"]

    early, early_reasons = discovery_signals.early_signal(entry)
    entry["raw_components"] = {
        "tech": round(tech_signal["strength"], 3)
        if tech_signal["direction"] == "BUY"
        else 0.0,
        "value": round(value_strength, 3),
        "early": round(early, 3),
        "broker": round(
            discovery_signals.broker_score(
                (sources.get("broker") or {}).get("reports", [])
            ),
            3,
        ),
    }
    entry["thesis"] = discovery_signals.build_thesis(entry, early_reasons)
    from core.repositories.observations import completed_bars

    entry["_research_bars"] = completed_bars(df, "domestic", time.time())
    entry["_research_features"] = {
        "target_mean_price": (cached or {}).get("target_price_mean"),
        "recommendation_mean": (cached or {}).get("recomm_mean"),
        "news_titles": [a.get("title", "") for a in articles],
        "news_published_at": max(
            (a.get("published_at") or 0 for a in articles), default=None
        ),
    }
    return entry


async def score_candidates(
    conn: aiosqlite.Connection,
    client: AsyncKISClient,
    benchmark_returns: Optional[pd.Series] = None,
    broker_reports: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """candidate_universe 전체(시드+수동+동적)를 점수 매겨 캐시에 저장한다. 모의투자 1req/sec에서
    종목당 KIS 2~4회(일봉 + 밸류에이션 캐시 미스 시 재무비율/2년 일봉)라 수십 종목이면 수 분
    걸린다 — 평소에는 하루 1회 갱신 작업에서만 돌고, screen_candidates는 캐시를 읽는다."""
    from core.config import get_effective_domestic_only
    domestic_only = await get_effective_domestic_only(conn)
    candidates = await db.list_candidate_universe(conn)
    if domestic_only:
        candidates = [
            c for c in candidates
            if c.get("market") != "overseas" and not symbol_mapper.is_overseas_symbol(c["symbol"])
        ]
    if broker_reports is None:
        reports = await asyncio.to_thread(fetch_company_research, 2)
        broker_reports = discovery_signals.group_research_reports(
            reports, settings.DISCOVERY_BROKER_LOOKBACK_DAYS, datetime.now(tz=KST),
        )

    today = datetime.now(tz=KST)
    start_date = (today - timedelta(days=CHART_LOOKBACK_DAYS)).strftime("%Y%m%d")
    end_date = today.strftime("%Y%m%d")

    scored = []
    for c in candidates:
        entry = await _score_one(conn, client, c, broker_reports, benchmark_returns, start_date, end_date)
        if entry is not None:
            scored.append(entry)
    from core.repositories.observations import record_scan

    bars = {e["symbol"]: e.pop("_research_bars", []) for e in scored}
    extra = {e["symbol"]: e.pop("_research_features", {}) for e in scored}
    discovery_signals.finalize_scores(scored, settings.DISCOVERY_WEIGHTS)
    scored_at = time.time()

    await db.set_state(
        conn,
        STATE_SCORED_CACHE,
        json.dumps(
            {"scored_at": scored_at, "entries": scored}, ensure_ascii=False, default=str
        ),
    )
    try:
        await record_scan(
            conn,
            "domestic",
            scored_at,
            [c["symbol"] for c in candidates if c.get("market") != "overseas"
             and not symbol_mapper.is_overseas_symbol(c["symbol"])],
            [{**e, **extra[e["symbol"]]} for e in scored],
            bars,
            {"version": 1, "weights": settings.DISCOVERY_WEIGHTS},
        )
        trading_day_str = last_krx_trading_day(today.date()).isoformat()
        await db.record_discovery_scores(
            conn,
            scored,
            scored_date=trading_day_str,
            retention_days=settings.DISCOVERY_HISTORY_RETENTION_DAYS,
        )
    except Exception:
        logger.warning("발굴 점수 일별 이력 적재 실패 - 캐시 스코어링은 정상 유지", exc_info=True)
    return scored


def _build_conviction_config() -> discovery_conviction.ConvictionConfig:
    return discovery_conviction.ConvictionConfig(
        window_days=settings.DISCOVERY_PERSISTENCE_WINDOW_DAYS,
        min_appearance_days=settings.DISCOVERY_MIN_APPEARANCE_DAYS,
        min_valid_score=settings.DISCOVERY_MIN_VALID_SCORE,
        unmatured_floor=settings.DISCOVERY_UNMATURED_FLOOR,
    )


async def load_conviction_map(
    conn: aiosqlite.Connection,
) -> Dict[str, discovery_conviction.ConvictionSummary]:
    """최근 관측 거래일 이력을 읽어 순수 숙성도 맵을 산출한다."""
    cfg = _build_conviction_config()
    history_rows = await db.load_discovery_score_history(conn, lookback_dates=cfg.window_days + 2)
    return discovery_conviction.compute_conviction_map(history_rows, config=cfg)


async def apply_conviction(
    conn: aiosqlite.Connection,
    entries: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """발굴 후보 목록에 거래일 다일 숙성도를 주입하고 숙성 점수로 교체한 새 목록을 반환한다."""
    cfg = _build_conviction_config()
    conviction_map = await load_conviction_map(conn)
    return discovery_conviction.apply_conviction_to_entries(entries, conviction_map, config=cfg)


async def load_scored_cache(conn: aiosqlite.Connection) -> Optional[Dict[str, Any]]:
    raw = await db.get_state(conn, STATE_SCORED_CACHE)
    return json.loads(raw) if raw else None


MACRO_ROTATION_TAGS = {
    "KR_DEFENSE",
    "KR_ENERGY_COMMODITY",
    "KR_SAFE_HAVEN",
    "KR_DIVIDEND_FINANCE",
}
MACRO_RESERVE_SLOTS = 5


async def screen_candidates(
    conn: aiosqlite.Connection,
    client: AsyncKISClient,
    exclude_symbols: List[str],
    benchmark_returns: Optional[pd.Series] = None,
    max_affordable_price: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """아직 보유하지 않은 후보 중 관점별 할당(저평가/조기신호/모멘텀/증권사)을 지켜 상위
    DISCOVERY_TOP_N개를 LLM 숏리스트로 반환한다. 또한 국면별 로테이션(방산/에너지/국채/
    배당금융) 후보가 PER/리포트 부재로 인해 숏리스트에서 누락되지 않도록 상위 매크로
    후보를 함께 공급한다."""
    from core.config import get_effective_domestic_only
    domestic_only = await get_effective_domestic_only(conn)
    cache = await load_scored_cache(conn)
    fresh = cache is not None and (time.time() - cache["scored_at"]) < settings.DISCOVERY_SHORTLIST_TTL_HOURS * 3600
    if fresh:
        enabled = {c["symbol"] for c in await db.list_candidate_universe(conn)}
        entries = [e for e in cache["entries"] if e["symbol"] in enabled]
    else:
        entries = await score_candidates(conn, client, benchmark_returns=benchmark_returns)

    if domestic_only:
        entries = [e for e in entries if not symbol_mapper.is_overseas_symbol(e["symbol"])]

    try:
        entries = await apply_conviction(conn, entries)
    except Exception:
        logger.debug("발굴 숙성도 적용 실패 - 단기 점수로 폴백", exc_info=True)

    if max_affordable_price is not None and max_affordable_price > 0:
        missing_price_syms = [
            e["symbol"] for e in entries if not e.get("last_close") or float(e.get("last_close") or 0) <= 0
        ]
        if missing_price_syms:
            placeholders = ",".join("?" for _ in missing_price_syms)
            cur = await conn.execute(
                f"SELECT d.symbol, d.close FROM daily_bars d "
                f"INNER JOIN (SELECT symbol, MAX(date) AS max_dt FROM daily_bars "
                f"WHERE symbol IN ({placeholders}) GROUP BY symbol) m "
                f"ON d.symbol = m.symbol AND d.date = m.max_dt",
                missing_price_syms,
            )
            price_map = {row[0]: float(row[1]) for row in await cur.fetchall() if row[1] and row[1] > 0}
            for e in entries:
                if e["symbol"] in price_map and not e.get("last_close"):
                    e["last_close"] = round(price_map[e["symbol"]], 2)
        entries = [
            e for e in entries
            if not e.get("last_close") or float(e["last_close"]) <= max_affordable_price
        ]

    # [모드 2] 미래전략실 탑다운 국면 섹터 순풍/역풍 가중치 반영 (shadow 모드에서는 로그만 기록)
    try:
        from core.war_room.policy import (
            apply_war_room_discovery_tilt,
            load_active_war_room_policy,
            log_war_room_shadow_event,
        )

        wr_policy = await load_active_war_room_policy(profile_type="kr_swing")
        if not wr_policy.is_stale and (wr_policy.is_active_mode2 or wr_policy.is_shadow):
            tilted_entries, tilt_changes = apply_war_room_discovery_tilt(entries, wr_policy)
            if wr_policy.is_active_mode2:
                entries = tilted_entries
            elif wr_policy.is_shadow and tilt_changes:
                top_chg = max(tilt_changes, key=lambda c: abs(c["tilt"]))
                await log_war_room_shadow_event(
                    profile=settings.PROFILE_NAME,
                    integration_mode="shadow",
                    stage="MODE2_DISCOVERY",
                    rule_name="DISCOVERY_SECTOR_TILT",
                    symbol=top_chg["symbol"],
                    market="KR",
                    baseline_action=f"점수 {top_chg['old_score']:.2f}",
                    war_room_action=f"보정 {top_chg['new_score']:.2f} ({top_chg['tilt']:+.2f})",
                    defcon_level=wr_policy.defcon_level,
                    regime=wr_policy.current_regime,
                    reason=f"총 {len(tilt_changes)}종목 국면 섹터 보정 ({', '.join(top_chg['matched'])})",
                )
    except Exception:
        logger.debug("미래전략실 발굴 섹터 보정 생략(폴백)", exc_info=True)

    exclude_set = set(exclude_symbols)
    chosen = discovery_signals.select_with_quota(
        entries, settings.DISCOVERY_TOP_N, settings.DISCOVERY_ANGLE_QUOTA, exclude=exclude_set,
        min_score=settings.DISCOVERY_MIN_SCORE,
    )
    chosen_symbols = {e["symbol"] for e in chosen}

    # 매크로 로테이션 후보(ETF·방산·에너지·채권·금융방어 등) 중 아직 선택되지 않은 상위 종목을 보충
    def _macro_rank_key(e: Dict[str, Any]) -> tuple:
        tech = e.get("tech") or {}
        t_dir = 1 if tech.get("direction") == "BUY" else (0 if tech.get("direction") == "HOLD" else -1)
        t_str = float(tech.get("strength") or 0.0) * t_dir
        sharpe = float(e.get("sharpe") if e.get("sharpe") is not None else -99.0)
        score = float(e.get("score") or 0.0)
        return (score, t_str, sharpe)

    macro_pool = sorted(
        (
            e for e in entries
            if e["symbol"] not in exclude_set
            and e["symbol"] not in chosen_symbols
            and e.get("universe_tag") in MACRO_ROTATION_TAGS
        ),
        key=_macro_rank_key,
        reverse=True,
    )
    # 카테고리(universe_tag)별로 골고루 먼저 1개씩 뽑고 남은 슬롯은 순위순으로 채움
    added_macro = 0
    seen_tags = set()
    for e in macro_pool:
        if added_macro >= MACRO_RESERVE_SLOTS:
            break
        tag = e.get("universe_tag")
        if tag not in seen_tags:
            chosen.append(e)
            chosen_symbols.add(e["symbol"])
            seen_tags.add(tag)
            added_macro += 1
    for e in macro_pool:
        if added_macro >= MACRO_RESERVE_SLOTS:
            break
        if e["symbol"] not in chosen_symbols:
            chosen.append(e)
            chosen_symbols.add(e["symbol"])
            added_macro += 1

    from core.repositories.observations import shortlist

    used = cache if fresh else await load_scored_cache(conn)
    if used:
        await shortlist(
            conn,
            used["scored_at"],
            chosen_symbols,
            [e["symbol"] for e in entries],
            exclude_set,
        )
    return chosen
