# core/intel/daemon.py
"""독립 마스터 인텔리전스 데몬 (`intel-master`).

역할:
1. 모든 계좌 프로필 DB(`data/jarvis_*.db`)에서 모니터링/보유 종목 합집합을 수집한다.
2. 미국장 글로벌 뉴스(30분 주기) 및 국내 종목 뉴스(30분 주기)를 단일 프로세스에서
   수집 → EventDeduper(2단계 중복 제거·노드 병합) → Tier 1/2 분석 → `data/jarvis_intel.db` 저장.
3. 75점 미만 미장 뉴스도 사건 노드로 영속화하여 30분 주기 무한 재분석을 원천 차단한다.
4. `InstanceLock(settings.INTEL_LOCK_PATH)`로 단일 마스터 인스턴스만 실행되도록 보장한다.

실행:
  INTEL_ROLE=master uv run python -m core.intel.daemon
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core.config import settings
from core.intel import db as intel_db
from core.intel.event_deduper import (
    EventDeduper,
    build_cluster_alias_key,
    build_url_alias_key,
)
from core.intel.usage_tracker import UsageTracker
from core.lock import InstanceLock

logger = logging.getLogger(__name__)

# 과거 하드코딩 기본 종목은 제거: 실제 포트폴리오 등록 종목 및 us_news_watchlist 기준으로만 모니터링한다.
US_CORE_SYMBOLS: Tuple[str, ...] = ()


def discover_union_symbols(data_dir: Optional[Path] = None) -> Tuple[List[str], List[str]]:
    """모든 계좌 프로필 DB(`data/jarvis_*.db`)에서 US/KR 활성 뉴스 모니터링 및 포트폴리오 종목 합집합을 수집한다."""
    root_dir = data_dir or Path(settings.DB_PATH).parent
    us_symbols: Set[str] = set(US_CORE_SYMBOLS)
    kr_symbols: Set[str] = set()

    if not root_dir.exists():
        return sorted(us_symbols), sorted(kr_symbols)

    for db_file in sorted(root_dir.glob("jarvis_*.db")):
        if db_file.name == Path(settings.INTEL_DB_PATH).name:
            continue
        try:
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=2.0)
            cur = conn.cursor()
            tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

            # 1) 뉴스 모니터링 전용 테이블(us_news_watchlist) 우선 사용 (미존재 레거시 DB만 us_watchlist 폴백)
            if "us_news_watchlist" in tables:
                for (sym,) in cur.execute("SELECT symbol FROM us_news_watchlist WHERE enabled = 1").fetchall():
                    if sym:
                        us_symbols.add(str(sym).strip().upper())
            elif "us_watchlist" in tables:
                for (sym,) in cur.execute("SELECT symbol FROM us_watchlist WHERE alert_enabled = 1").fetchall():
                    if sym:
                        us_symbols.add(str(sym).strip().upper())

            # 2) 포트폴리오 등록 활성 종목은 무조건 자동 포함
            if "portfolio_symbols" in tables:
                for sym, market in cur.execute(
                    "SELECT symbol, market FROM portfolio_symbols WHERE enabled = 1"
                ).fetchall():
                    if not sym:
                        continue
                    clean = str(sym).strip().upper()
                    if str(market or "domestic").lower() == "overseas":
                        us_symbols.add(clean)
                    else:
                        kr_symbols.add(clean)
            elif "target_weights" in tables:
                cols = {r[1] for r in cur.execute("PRAGMA table_info(target_weights)").fetchall()}
                if "status" in cols and "weight" in cols:
                    from core.utils.symbol_mapper import is_overseas_symbol
                    for (sym,) in cur.execute(
                        "SELECT symbol FROM target_weights WHERE status = 'APPROVED' AND weight > 0"
                    ).fetchall():
                        if sym:
                            clean = str(sym).strip().upper()
                            if is_overseas_symbol(clean):
                                us_symbols.add(clean)
                            else:
                                kr_symbols.add(clean)
            conn.close()
        except Exception as e:
            logger.debug(f"프로필 DB '{db_file.name}' 종목 수집 생략: {e}")

    # 3) SINGLE_STOCK / THEMATIC ETF 기초자산·앵커 종목을 모니터링 대상에 자동 확장 (네트워크 호출 없음)
    try:
        from core.news.etf_mapper import load_etf_map
        from core.utils.symbol_mapper import is_overseas_symbol
        etf_map = load_etf_map()
        for sym in list(us_symbols) + list(kr_symbols):
            prof = etf_map.get(sym)
            if not isinstance(prof, dict):
                continue
            targets: List[str] = []
            if prof.get("type") == "SINGLE_STOCK" and prof.get("underlying"):
                targets.append(str(prof["underlying"]).strip().upper())
            elif prof.get("type") == "THEMATIC" and prof.get("anchors"):
                targets.extend(str(a).strip().upper() for a in prof["anchors"] if a)
            for tgt in targets:
                if not tgt or "." in tgt or tgt.endswith("XXX"):
                    continue
                if is_overseas_symbol(tgt):
                    us_symbols.add(tgt)
                else:
                    kr_symbols.add(tgt)
    except Exception as e:
        logger.debug(f"ETF 기초자산/앵커 뉴스 확장 생략: {e}")

    return sorted(us_symbols), sorted(kr_symbols)


class IntelMasterDaemon:
    """중앙 마스터 인텔리전스 수집·중복제거·분석 데몬."""

    def __init__(
        self,
        *,
        us_interval_sec: int = 1800,
        kr_interval_sec: int = 1800,
        intel_db_path: Optional[str] = None,
        lock_path: Optional[str] = None,
        deduper: Optional[EventDeduper] = None,
        usage_tracker: Optional[UsageTracker] = None,
    ) -> None:
        self.us_interval_sec = us_interval_sec
        self.kr_interval_sec = kr_interval_sec
        self.intel_db_path = intel_db_path or settings.INTEL_DB_PATH
        self.lock = InstanceLock(lock_path or settings.INTEL_LOCK_PATH)
        self.deduper = deduper or EventDeduper()
        self.tracker = usage_tracker or UsageTracker(db_path=self.intel_db_path)
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run_us_news_cycle(
        self,
        *,
        symbols: Optional[List[str]] = None,
        threshold: int = 75,
        send_notifications: bool = True,
        discovery_only: bool = False,
        update_scan_ts: bool = True,
    ) -> Dict[str, Any]:
        """미국장 뉴스 수집 → 2단계 EventDeduper → 신규 사건만 분석 → 공유 DB 영속화."""
        from core.us_market.client import get_us_quote
        from core.us_market.notifier import notify_news_surprise_if_needed
        from core.us_market.surprise import (
            NewsArticle,
            analyze_news_surprise,
            cluster_news_articles,
            fetch_latest_us_news,
        )

        if symbols is None:
            symbols, _ = discover_union_symbols()

        monitored_set = {str(s).strip().upper() for s in symbols if s and str(s).strip()}
        if not monitored_set:
            return {
                "symbols": 0,
                "clusters": 0,
                "skipped_exact": 0,
                "skipped_similar": 0,
                "analyzed_new": 0,
                "alerted": 0,
            }

        llm = None
        try:
            from core.llm.factory import get_llm_provider
            llm = get_llm_provider()
        except Exception as e:
            logger.info(f"[intel-master] LLM 미연결(휴리스틱 모드): {e}")

        all_articles: List[NewsArticle] = []
        price_changes: Dict[str, float] = {}
        for sym in symbols:
            try:
                arts, quote = await asyncio.gather(
                    asyncio.to_thread(fetch_latest_us_news, sym, 8),
                    get_us_quote(sym),
                    return_exceptions=True,
                )
                if isinstance(arts, list):
                    all_articles.extend(arts)
                if isinstance(quote, dict) and quote.get("change_pct") is not None:
                    price_changes[sym] = float(quote["change_pct"])
            except Exception as e:
                logger.warning(f"[intel-master] '{sym}' US 뉴스 수집 오류: {e}")
            await asyncio.sleep(0.1)

        if discovery_only:
            now = time.time()
            cutoff = now - settings.NEWS_LOOKBACK_HOURS * 3600
            all_articles = [a for a in all_articles if cutoff < a.published_at <= now]

        clusters = cluster_news_articles(all_articles, similarity_threshold=0.38, time_window_hours=6.0)
        clusters.sort(
            key=lambda c: (c.count > 1, abs(price_changes.get(c.symbol, 0.0)) >= 2.0),
            reverse=True,
        )

        skipped_exact = 0
        skipped_similar = 0
        analyzed_new = 0
        alerted_count = 0

        await intel_db.init_intel_db(self.intel_db_path)
        conn = await intel_db.get_intel_connection(self.intel_db_path)
        try:
            for cl in clusters:
                alias_key = build_cluster_alias_key(cl.cluster_id)
                match = await self.deduper.resolve_or_bind(
                    conn,
                    alias_key=alias_key,
                    symbol=cl.symbol,
                    market="US",
                    title=cl.anchor.title,
                    source=", ".join(cl.sources[:3]),
                    published_at=cl.anchor.published_at,
                )
                if match.matched:
                    if match.match_type == "exact_alias":
                        skipped_exact += 1
                    else:
                        skipped_similar += 1
                    continue

                analysis = await analyze_news_surprise(
                    cluster=cl,
                    llm_provider=llm,
                    current_price_change_pct=price_changes.get(cl.symbol),
                    summary_threshold=threshold,
                )
                analyzed_new += 1

                is_alert = False
                # 모니터링 중인 종목의 서프라이즈 뉴스일 때만 텔레그램 발송
                if (
                    analysis.surprise_score >= threshold
                    and send_notifications
                    and not discovery_only
                    and cl.symbol.strip().upper() in monitored_set
                ):
                    ok, _ = await notify_news_surprise_if_needed(
                        symbol=cl.symbol,
                        analysis=analysis,
                        sources=cl.sources,
                        cluster_count=cl.count,
                        published_ts=cl.anchor.published_at,
                        threshold=threshold,
                        monitored_symbols=monitored_set,
                    )
                    is_alert = bool(ok)
                    if is_alert:
                        alerted_count += 1

                # 75점 미만 포함 전량 노드로 저장하여 30분 주기 재분석을 원천 차단
                extra_aliases = [
                    build_url_alias_key(a.url, symbol=cl.symbol) for a in cl.articles if getattr(a, "url", "")
                ]
                sentiment_dir = (
                    "BUY" if analysis.impact_type == "호재"
                    else "SELL" if analysis.impact_type == "악재"
                    else "HOLD"
                )
                sentiment_val = (
                    (analysis.surprise_score / 100.0) if sentiment_dir == "BUY"
                    else -(analysis.surprise_score / 100.0) if sentiment_dir == "SELL"
                    else 0.0
                )
                await self.deduper.register_node(
                    conn,
                    alias_key=alias_key,
                    symbol=cl.symbol,
                    market="US",
                    title=cl.anchor.title,
                    source=", ".join(cl.sources[:3]),
                    published_at=cl.anchor.published_at,
                    surprise_score=analysis.surprise_score,
                    sentiment_direction=sentiment_dir,
                    sentiment_score=sentiment_val,
                    sentiment_reasoning=analysis.rationale,
                    impact_type=analysis.impact_type,
                    affected_sector=analysis.affected_sector_theme,
                    summary_ko="\n".join(analysis.summary_sentences),
                    alerted=is_alert,
                    model_used=getattr(settings, "GEMINI_FAST_MODEL", "heuristic"),
                    extra_alias_keys=extra_aliases,
                )

            scan_key = "last_discovery_scan_at" if discovery_only else "last_us_scan_at"
            if all_articles and update_scan_ts:
                await intel_db.set_daemon_state(conn, scan_key, str(time.time()))
        finally:
            await conn.close()

        summary = {
            "symbols": len(symbols),
            "clusters": len(clusters),
            "skipped_exact": skipped_exact,
            "skipped_similar": skipped_similar,
            "analyzed_new": analyzed_new,
            "alerted": alerted_count,
        }
        logger.info(f"[intel-master] US 뉴스 사이클 완료: {summary}")
        return summary

    async def refresh_discovery_news(
        self,
        monitored: List[str],
        *,
        priority_symbols: Optional[List[str]] = None,
    ) -> None:
        """Collect unmonitored discovery stocks separately, without expanding alert subscriptions."""
        from core.us_market.discovery import load_us_seed_candidates, US_DISCOVERY_CACHE_TTL_SEC
        from core.us_market.dynamic_universe import read_dynamic_candidates

        conn = await intel_db.get_intel_connection(self.intel_db_path)
        try:
            previous = float(await intel_db.get_daemon_state(conn, "last_discovery_scan_at") or 0)
            now = time.time()
            full_due = (now - previous) >= US_DISCOVERY_CACHE_TTL_SEC
            dynamic = await read_dynamic_candidates(now, conn) if full_due else {}
        finally:
            await conn.close()

        if not full_due:
            monitored_set = {s.strip().upper() for s in monitored if s}
            priority_extra = sorted(
                {s.strip().upper() for s in (priority_symbols or []) if s} - monitored_set
            )
            if priority_extra:
                logger.info(
                    "[intel-master] 신규 동적 발굴 후보 %d개 즉시 뉴스 분석 트리거: %s",
                    len(priority_extra), ",".join(priority_extra),
                )
                await self.run_us_news_cycle(
                    symbols=priority_extra,
                    send_notifications=False,
                    discovery_only=True,
                    update_scan_ts=False,
                )
            return

        candidates = {row["symbol"] for row in load_us_seed_candidates()
                      if row["universe_tag"] != "US_CORE_ETF"}
        candidates.update(dynamic)
        extra = sorted(candidates.difference(monitored))
        if extra:
            await self.run_us_news_cycle(symbols=extra, send_notifications=False, discovery_only=True)
        elif candidates:
            conn = await intel_db.get_intel_connection(self.intel_db_path)
            try:
                await intel_db.set_daemon_state(conn, "last_discovery_scan_at", str(time.time()))
            finally:
                await conn.close()

    async def run_kr_news_cycle(
        self,
        *,
        symbols: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """국내 보유/관심 종목 뉴스 수집 → EventDeduper → 신규 기사만 분석 → 공유 DB 저장."""
        from core.news.naver_finance import fetch_recent_news
        from core.news.sentiment import MAX_NEWS_LOOKBACK_HOURS, _dedupe_articles, _signed_score

        if symbols is None:
            _, symbols = discover_union_symbols()
        if not symbols:
            return {"symbols": 0, "skipped": 0, "analyzed_new": 0}

        llm = None
        try:
            from core.llm.factory import get_llm_provider
            llm = get_llm_provider()
        except Exception as e:
            logger.info(f"[intel-master] KR 뉴스 LLM 미연결: {e}")
            return {"symbols": len(symbols), "skipped": 0, "analyzed_new": 0}

        skipped = 0
        analyzed_new = 0
        await intel_db.init_intel_db(self.intel_db_path)
        conn = await intel_db.get_intel_connection(self.intel_db_path)
        try:
            for sym in symbols:
                try:
                    articles = await asyncio.to_thread(
                        fetch_recent_news, sym, settings.NEWS_MAX_ARTICLES_PER_SYMBOL
                    )
                    if not articles:
                        continue
                    for art in _dedupe_articles(articles):
                        pub_at = art.get("published_at")
                        age_hours = (time.time() - pub_at) / 3600.0 if pub_at is not None else 0.0
                        alias_key = build_url_alias_key(art["url"], symbol=sym)

                        match = await self.deduper.resolve_or_bind(
                            conn,
                            alias_key=alias_key,
                            symbol=sym,
                            market="KR",
                            title=art["title"],
                            source=art.get("source"),
                            published_at=pub_at,
                        )
                        if match.matched:
                            skipped += 1
                            continue

                        if pub_at is not None and age_hours > MAX_NEWS_LOOKBACK_HOURS:
                            direction, score, reasoning = "HOLD", 0.0, f"72시간 초과 중립 캐싱 ({int(age_hours)}h)"
                        else:
                            res = await llm.analyze_news(sym, art["title"], art.get("summary", ""))
                            if isinstance(res, dict) and res.get("_error"):
                                logger.warning(f"[intel-master] KR '{sym}' 뉴스 분석 일시 실패 — 캐싱 생략(재시도 허용): {res['_error']}")
                                continue
                            direction = res.get("direction", "HOLD")
                            score = _signed_score(res)
                            reasoning = res.get("reasoning", "")
                            analyzed_new += 1

                        await self.deduper.register_node(
                            conn,
                            alias_key=alias_key,
                            symbol=sym,
                            market="KR",
                            title=art["title"],
                            source=art.get("source"),
                            published_at=pub_at,
                            sentiment_direction=direction,
                            sentiment_score=score,
                            sentiment_reasoning=reasoning,
                            model_used=getattr(settings, "GEMINI_FAST_MODEL", "gemini"),
                        )
                except Exception as e:
                    logger.warning(f"[intel-master] KR '{sym}' 뉴스 처리 오류: {e}")

            await intel_db.set_daemon_state(conn, "last_kr_scan_at", str(time.time()))
        finally:
            await conn.close()

        summary = {"symbols": len(symbols), "skipped": skipped, "analyzed_new": analyzed_new}
        logger.info(f"[intel-master] KR 뉴스 사이클 완료: {summary}")
        return summary

    async def run_war_room_tick(self) -> Dict[str, Any]:
        """미래전략실(War Room) 정기 스캔 틱 — 거시(6h)/이벤트·유튜브(1h) 주기에 도달했을 때만 실행."""
        if not getattr(settings, "WAR_ROOM_ENABLED", True):
            return {"status": "disabled"}

        from core.war_room import db as wr_db
        from core.war_room.service import (
            run_event_and_youtube_cycle,
            run_full_war_room_scan,
            run_macro_cycle,
        )

        await wr_db.init_war_room_db(self.intel_db_path)
        now = time.time()
        macro_interval = int(getattr(settings, "WAR_ROOM_MACRO_INTERVAL_SEC", 21600))
        event_interval = int(getattr(settings, "WAR_ROOM_EVENT_INTERVAL_SEC", 3600))

        conn = await intel_db.get_intel_connection(self.intel_db_path)
        try:
            last_macro = float((await intel_db.get_daemon_state(conn, "war_room_last_macro_at")) or 0.0)
            last_event = float((await intel_db.get_daemon_state(conn, "war_room_last_event_at")) or 0.0)
            last_briefing = float((await intel_db.get_daemon_state(conn, "war_room_last_briefing_at")) or 0.0)
        finally:
            await conn.close()

        macro_due = (now - last_macro) >= macro_interval
        event_due = (now - last_event) >= event_interval
        briefing_due = (now - last_briefing) >= macro_interval

        if briefing_due or (macro_due and event_due):
            res = await run_full_war_room_scan(
                db_path=self.intel_db_path,
                trigger_type="SCHEDULED",
                use_llm=True,
                send_telegram=False,
            )
            logger.info(
                f"[intel-master] 미래전략실 전체 브리핑 갱신 완료: "
                f"DEFCON {res['defcon_level']}, {res['current_regime']} -> {res['predicted_regime']}"
            )
            return {"status": "full_scan", **res}

        if macro_due:
            res = await run_macro_cycle(db_path=self.intel_db_path)
            logger.info(f"[intel-master] 미래전략실 거시 사이클 완료: metrics={res['metrics_saved']}")
            return {"status": "macro_only", **res}

        if event_due:
            res = await run_event_and_youtube_cycle(db_path=self.intel_db_path)
            logger.info(
                f"[intel-master] 미래전략실 이벤트·유튜브 사이클 완료: "
                f"shocks={res['shocks_saved']}, yt={res['youtube_claims_saved']}"
            )
            return {"status": "events_only", **res}

        return {"status": "skipped_cooldown"}

    async def run_forever(self) -> None:
        """단일 락을 획득하고 US/KR 인텔리전스 수집 루프를 상시 실행한다."""
        from core.us_market.discovery import load_us_seed_candidates
        from core.us_market.dynamic_universe import refresh_dynamic_candidates

        from core.war_room import db as wr_db

        self.lock.acquire()
        await intel_db.init_intel_db(self.intel_db_path)
        if settings.WAR_ROOM_ENABLED:
            await wr_db.init_war_room_db(self.intel_db_path)

        conn = await intel_db.get_intel_connection(self.intel_db_path)
        try:
            await intel_db.set_daemon_state(conn, "pid", str(os.getpid()))
            await intel_db.set_daemon_state(conn, "pipeline_revision", "20261220.1")
            await intel_db.set_daemon_state(conn, "started_at", str(time.time()))
        finally:
            await conn.close()

        logger.info(f"🧠 intel-master 데몬 기동 완료 (PID={os.getpid()}, DB={self.intel_db_path})")
        try:
            while not self._stop_event.is_set():
                try:
                    us_syms, kr_syms = discover_union_symbols()
                    await self.run_us_news_cycle(symbols=us_syms, send_notifications=True)
                    await self.run_kr_news_cycle(symbols=kr_syms)
                    added_dynamic: List[str] = []
                    try:
                        excluded = {row["symbol"] for row in load_us_seed_candidates()}
                        added_dynamic = await refresh_dynamic_candidates(self.intel_db_path, excluded) or []
                    except Exception:
                        logger.exception("[intel-master] 미국 동적 발굴 후보 갱신 오류")
                    try:
                        await self.refresh_discovery_news(us_syms, priority_symbols=added_dynamic)
                    except Exception:
                        logger.exception("[intel-master] 미국 신규 발굴 후보 뉴스 수집 오류")
                    try:
                        await self.run_war_room_tick()
                    except Exception:
                        logger.exception("[intel-master] 미래전략실 틱 예외 (뉴스 루프 영향 없음)")
                    conn = await intel_db.get_intel_connection(self.intel_db_path)
                    try:
                        await intel_db.set_daemon_state(conn, "heartbeat_at", str(time.time()))
                    finally:
                        await conn.close()
                except Exception:
                    logger.exception("[intel-master] 주기 실행 중 예외 — 다음 사이클로 계속")

                sleep_sec = min(self.us_interval_sec, self.kr_interval_sec)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_sec)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.lock.release()
            logger.info("🧠 intel-master 데몬 정상 종료")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    daemon = IntelMasterDaemon()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, daemon.request_stop)
        except NotImplementedError:
            pass

    try:
        loop.run_until_complete(daemon.run_forever())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
