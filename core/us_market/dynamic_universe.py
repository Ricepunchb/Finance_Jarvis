"""Find new US equity candidates from public news and market-wide screening."""

import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import date, datetime, time as wall_time
from math import isfinite
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiosqlite
import yfinance as yf

from core.fundamentals.yfinance_client import fetch_upgrades_downgrades
from core.intel import db as intel_db

logger = logging.getLogger(__name__)

US_DYNAMIC_TAG = "US_DYNAMIC"
STATE_KEY = "us_dynamic_discovery"
DAY = 86400
REFRESH_INTERVAL = 4 * 3600
CANDIDATE_TTL = 5 * DAY
MAX_CANDIDATES = 15
MAX_PER_SOURCE = 8
MIN_PRICE = 5
MIN_MARKET_CAP = 300_000_000
MIN_AVG_VOLUME = 200_000
MIN_GAIN = 3
MAX_DROP_PCT = -3.0
MIN_RELATIVE_VOLUME = 1.5
MIN_CONSENSUS_UPSIDE_PCT = 18.0
MAX_CONSENSUS_RECOMM_MEAN = 2.1
MIN_ANALYST_OPINIONS = 5
NEWS_QUERIES = ("earnings", "stock market", "upgrade", "guidance", "AI semiconductor")
NEGATIVE_HEADLINE_RE = re.compile(
    r"\b("
    r"disaster|plunge[sd]?|tumble[sd]?|crash(?:es|ed)?|slump[sd]?|tank[sd]?|sink[sd]?|sank|"
    r"drop[sd]?|dropped|fall[sd]?|fell|miss(?:es|ed)?|downgrade[sd]?|"
    r"cuts?\s+(?:outlook|guidance|forecast|target|price\s+target|rating)|"
    r"slash(?:es|ed)?|lower(?:s|ed)?\s+(?:outlook|guidance|forecast|target)|"
    r"warn(?:s|ed|ing)?|layoff[sd]?|hiring\s+freeze|freeze\s+hiring|"
    r"probe|investigation|lawsuit|sued|recall|bankruptcy|default|fraud|sec\s+charges?|"
    r"weak\s+(?:outlook|guidance|demand|earnings|sales|results)|"
    r"disappoint(?:s|ed|ing)?|loss\s+widens?|sell-?off|sell\s+rating|underperform|underweight"
    r")\b",
    re.I,
)
NY = ZoneInfo("America/New_York")
EXCHANGES = {"NMS": "NASD", "NGM": "NASD", "NCM": "NASD", "NYQ": "NYSE", "ASE": "AMEX"}
SECTOR_ETFS = {
    "Technology": "XLK", "Industrials": "XLI", "Healthcare": "XLV",
    "Financial Services": "XLF", "Communication Services": "XLC",
    "Consumer Cyclical": "XLY", "Utilities": "XLU", "Consumer Defensive": "XLP",
    "Energy": "XLE", "Basic Materials": "XLB", "Real Estate": "XLRE",
}
NEWS_PUBLISHERS = {
    "reuters": "reuters.com", "bloomberg": "bloomberg.com", "cnbc": "cnbc.com",
    "the wall street journal": "wsj.com", "financial times": "ft.com",
    "barron's": "barrons.com", "barrons.com": "barrons.com", "associated press": "apnews.com",
    "afp": "afp.com", "investor's business daily": "investors.com", "mt newswires": "mtnewswires.com",
    "yahoo finance": "finance.yahoo.com",
}
RESEARCH_FIRMS = {
    "b of a securities", "bofa securities", "bank of america", "barclays",
    "citigroup", "deutsche bank", "goldman sachs", "jefferies", "jp morgan",
    "j.p. morgan", "jpmorgan", "morgan stanley", "ubs", "wells fargo",
}


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if isfinite(number) else 0.0


def _screen_movers():
    query = yf.EquityQuery
    filters = query("and", [
        query("eq", ["region", "us"]),
        query("gte", ["intradaymarketcap", MIN_MARKET_CAP]),
        query("gte", ["intradayprice", MIN_PRICE]),
        query("gte", ["avgdailyvol3m", MIN_AVG_VOLUME]),
        query("gte", ["percentchange", MIN_GAIN]),
    ])
    return yf.screen(filters, size=40, sortField="percentchange", sortAsc=False)["quotes"]


def _screen_quality_growth():
    query = yf.EquityQuery
    filters = query("and", [
        query("eq", ["region", "us"]),
        query("gte", ["intradaymarketcap", 5_000_000_000]),
        query("gte", ["intradayprice", 10]),
        query("gte", ["avgdailyvol3m", 500_000]),
        query("gt", ["percentchange", MAX_DROP_PCT]),
        query("btwn", ["peratio.lasttwelvemonths", 5, 35]),
        query("gte", ["quarterlyrevenuegrowth.quarterly", 10]),
    ])
    return yf.screen(filters, size=40, sortField="dayvolume", sortAsc=False)["quotes"]


def _is_negative_headline(title: str) -> bool:
    return bool(NEGATIVE_HEADLINE_RE.search(title or ""))


def _search_news(query):
    return yf.Search(query, max_results=0, news_count=20, timeout=8).news


async def _fetch(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as exc:
        logger.warning("미국 동적 발굴 소스 조회 실패 (%s): %s", fn.__name__, exc)
        return None


def _trusted_articles(articles, now):
    for article in articles:
        publisher = (article.get("publisher") or "").strip()
        domain = NEWS_PUBLISHERS.get(publisher.casefold())
        title = (article.get("title") or "").strip()
        link = article.get("link") or ""
        published_at = _number(article.get("providerPublishTime"))
        if not domain or not title or not 0 <= now - published_at <= 3 * DAY:
            continue
        try:
            parsed = urlsplit(link)
            host = parsed.hostname or ""
        except ValueError:
            continue
        if parsed.scheme != "https" or not (
            host == domain or host.endswith(f".{domain}") or host == "finance.yahoo.com"
        ):
            continue
        yield article.get("relatedTickers") or [], {
            "kind": "news", "provider": publisher, "title": title,
            "url": link, "published_at": published_at,
        }


def _equity_details(symbol):
    return yf.Ticker(symbol).get_info()


def _market_evidence(quote, now):
    gain = _number(quote.get("regularMarketChangePercent"))
    avg_volume = _number(quote.get("averageDailyVolume3Month"))
    traded_at = _number(quote.get("regularMarketTime"))
    if not avg_volume or not 0 <= now - traded_at <= 3 * DAY or gain < MIN_GAIN:
        return None
    ratio = _number(quote.get("regularMarketVolume")) / avg_volume
    if ratio < MIN_RELATIVE_VOLUME:
        return None
    return {
        "kind": "momentum", "provider": "Yahoo Finance",
        "title": f"정규장 {gain:+.1f}% · 3개월 평균 거래량 대비 {ratio:.1f}배",
        "published_at": traded_at,
    }


def _research_evidence(reports, now):
    for report in reports:
        firm = report["broker"]
        title = report["title"]
        if firm.casefold() not in RESEARCH_FIRMS or not title.startswith(("[UP]", "[INIT]")):
            continue
        if not re.search(r"\b(buy|outperform|overweight|positive|add)\b", title.split(" -> ")[-1], re.I):
            continue
        try:
            published = datetime.combine(date.fromisoformat(report["date"]), wall_time.min, NY).timestamp()
        except ValueError:
            continue
        if 0 <= now - published < CANDIDATE_TTL:
            return {"kind": "research", "provider": firm, "title": title, "published_at": published}
    return None


def _consensus_evidence(market, now):
    price = _number(market.get("regularMarketPrice") or market.get("currentPrice"))
    target = _number(market.get("targetMeanPrice"))
    recomm = _number(market.get("recommendationMean"))
    analysts = int(_number(market.get("numberOfAnalystOpinions")))
    if price <= 0 or target <= 0 or recomm <= 0 or analysts < MIN_ANALYST_OPINIONS:
        return None
    upside = (target - price) / price * 100.0
    if upside < MIN_CONSENSUS_UPSIDE_PCT or recomm > MAX_CONSENSUS_RECOMM_MEAN:
        return None
    return {
        "kind": "consensus",
        "provider": "Wall Street Consensus",
        "title": f"목표가 괴리율 +{upside:.1f}% · 애널리스트 {analysts}명 (평점 {recomm:.2f})",
        "published_at": now,
    }


async def _negative_intel_symbols(conn, now):
    try:
        rows = await conn.execute_fetchall(
            """
            SELECT DISTINCT symbol FROM news_event_nodes
            WHERE market = 'US' AND impact_type = '악재' AND surprise_score >= 60
              AND created_at > ? AND created_at <= ?
            """,
            (now - DAY, now),
        )
        return {str(r["symbol"]).strip().upper() for r in rows if r["symbol"]}
    except (sqlite3.Error, ValueError, KeyError):
        return set()


async def _inspect_candidate(symbol, articles, quote, now, blocked_negative=None):
    if blocked_negative and symbol in blocked_negative:
        return None
    info = await _fetch(_equity_details, symbol) or {}
    market = {**info, **quote}
    exchange = EXCHANGES.get(market.get("exchange"))
    change_pct = _number(market.get("regularMarketChangePercent"))
    if (market.get("symbol") != symbol or market.get("quoteType") != "EQUITY" or not exchange
            or market.get("currency") != "USD" or _number(market.get("marketCap")) < MIN_MARKET_CAP
            or _number(market.get("regularMarketPrice")) < MIN_PRICE
            or _number(market.get("averageDailyVolume3Month")) < MIN_AVG_VOLUME
            or change_pct <= MAX_DROP_PCT):
        return None

    name = market.get("longName") or market.get("shortName") or symbol
    name_words = re.findall(r"[a-z0-9]+", name.casefold())
    if name_words[:1] == ["the"]:
        name_words = name_words[1:]
    if len(name_words) > 1 and name_words[1] in {"inc", "corp", "ltd", "plc", "corporation", "limited"}:
        name_words = name_words[:1]
    company = " ".join(name_words[:2])
    # Use the headline to verify Yahoo's ticker tags on market roundups.
    ticker_title = re.compile(rf"(?:\${symbol}\b|\((?:[A-Z]+:\s*)?{symbol}\))")
    tagged_articles = await _fetch(_search_news, symbol) or []
    news = {}
    seen_titles = set()
    seen_urls = set()
    for article in [*articles, *(e for symbols, e in _trusted_articles(tagged_articles, now) if symbol in symbols)]:
        title = " ".join(re.findall(r"[a-z0-9]+", article["title"].casefold()))
        if not (ticker_title.search(article["title"]) or (len(company) >= 4 and f" {company} " in f" {title} ")):
            continue
        if _is_negative_headline(article["title"]):
            return None
        publisher = NEWS_PUBLISHERS[article["provider"].casefold()]
        url = article["url"].split("?", 1)[0]
        if publisher not in news and title not in seen_titles and url not in seen_urls:
            news[publisher] = article
            seen_titles.add(title)
            seen_urls.add(url)

    momentum = _market_evidence(market, now)
    reports = await _fetch(fetch_upgrades_downgrades, symbol, 12) or []
    research = _research_evidence(reports, now)
    consensus = _consensus_evidence(market, now)

    evidence = list(news.values())
    if research:
        evidence.append(research)
    if consensus:
        evidence.append(consensus)

    qualified = (
        len(news) >= 2
        or bool(momentum and evidence)
        or bool(research and (news or consensus))
    )
    if not qualified:
        return None
    if momentum:
        evidence.append(momentum)
    sector = info.get("sector") or "기타"
    non_momentum_ts = [item["published_at"] for item in evidence if item["kind"] != "momentum"]
    return {
        "symbol": symbol, "name": name, "sector": sector,
        "sector_etf": SECTOR_ETFS.get(sector, "SPY"), "exchange": exchange,
        "universe_tag": US_DYNAMIC_TAG, "discovery_evidence": evidence,
        "expires_at": (max(non_momentum_ts) if non_momentum_ts else now) + CANDIDATE_TTL,
    }


def _live_candidates(state, now):
    return {row["symbol"]: row for row in state.get("candidates", []) if row["expires_at"] > now}


async def _read_state(conn):
    return json.loads(await intel_db.get_daemon_state(conn, STATE_KEY) or "{}")


async def read_dynamic_candidates(now, conn=None):
    if conn is not None:
        return _live_candidates(await _read_state(conn), now)

    path = intel_db.resolve_intel_db_path().resolve()
    if not path.is_file():
        return {}
    try:
        async with aiosqlite.connect(path.as_uri() + "?mode=ro", uri=True) as shared:
            shared.row_factory = aiosqlite.Row
            return _live_candidates(await _read_state(shared), now)
    except (sqlite3.Error, OSError, ValueError):
        logger.warning("미국 동적 발굴 목록 조회 실패", exc_info=True)
        return {}


async def refresh_dynamic_candidates(db_path, excluded, *, force: bool = False):
    """Update the shared candidate pool from the single intel daemon.

    Returns newly added symbol list so the daemon can trigger immediate news analysis.
    """
    now = time.time()
    conn = await intel_db.get_intel_connection(db_path)
    try:
        state = await _read_state(conn)
        if not force and now - state.get("checked_at", 0) < REFRESH_INTERVAL:
            return []

        screen_tasks = [_fetch(_screen_movers), _fetch(_screen_quality_growth)]
        news_tasks = [_fetch(_search_news, q) for q in NEWS_QUERIES]
        fetched = await asyncio.gather(*screen_tasks, *news_tasks)
        movers, quality_growth = fetched[0], fetched[1]
        news_batches = fetched[2:]
        if movers is None and quality_growth is None and all(b is None for b in news_batches):
            return []

        now = time.time()
        blocked_negative = await _negative_intel_symbols(conn, now)

        all_raw_news = [item for batch in news_batches if batch for item in batch]
        articles_by_symbol = {}
        for related, article in _trusted_articles(all_raw_news, now):
            for symbol in related:
                if symbol not in excluded and symbol not in blocked_negative and re.fullmatch(r"[A-Z]{1,5}", symbol):
                    articles_by_symbol.setdefault(symbol, []).append(article)

        mover_quotes = {
            q["symbol"]: q for q in movers or [] if re.fullmatch(r"[A-Z]{1,5}", q.get("symbol", ""))
            and q["symbol"] not in excluded and q["symbol"] not in blocked_negative
            and q.get("quoteType") == "EQUITY" and _market_evidence(q, now)
        }
        quality_quotes = {
            q["symbol"]: q for q in quality_growth or [] if re.fullmatch(r"[A-Z]{1,5}", q.get("symbol", ""))
            and q["symbol"] not in excluded and q["symbol"] not in blocked_negative
            and q.get("quoteType") == "EQUITY"
            and _number(q.get("regularMarketChangePercent")) > MAX_DROP_PCT
        }
        quotes_by_symbol = {**quality_quotes, **mover_quotes}

        news_leads = sorted(articles_by_symbol, key=lambda s: -len({e["provider"] for e in articles_by_symbol[s]}))
        symbols = list(dict.fromkeys([
            *news_leads[:MAX_PER_SOURCE],
            *list(mover_quotes)[:MAX_PER_SOURCE],
            *list(quality_quotes)[:MAX_PER_SOURCE],
        ]))

        previous_live = _live_candidates(state, now)
        # 기존 유지 후보라도 최근 AI 악재 판정을 받았거나 악재 헤드라인이 포함돼 있으면 정리
        found = {
            sym: row for sym, row in previous_live.items()
            if sym not in blocked_negative
            and not any(_is_negative_headline(e.get("title", "")) for e in row.get("discovery_evidence", []) if e.get("kind") == "news")
        }
        for i in range(0, len(symbols), 4):
            batch = symbols[i:i + 4]
            rows = await asyncio.gather(*(
                _inspect_candidate(
                    symbol,
                    articles_by_symbol.get(symbol, []),
                    quotes_by_symbol.get(symbol, {}),
                    now,
                    blocked_negative=blocked_negative,
                )
                for symbol in batch
            ), return_exceptions=True)
            for symbol, row in zip(batch, rows):
                if isinstance(row, Exception):
                    logger.warning("미국 동적 발굴 후보 검증 실패 (%s): %s", symbol, row)
                elif row and row["expires_at"] >= found.get(symbol, {}).get("expires_at", 0):
                    found[symbol] = row

        retained = sorted(
            (row for symbol, row in found.items() if symbol not in excluded),
            key=lambda row: (-row["expires_at"], row["symbol"]),
        )[:MAX_CANDIDATES]
        added_symbols = [row["symbol"] for row in retained if row["symbol"] not in previous_live]
        await intel_db.set_daemon_state(conn, STATE_KEY, json.dumps({
            "checked_at": time.time(), "candidates": retained,
        }, ensure_ascii=False))
        logger.info(
            "미국 동적 발굴 후보 %d개 반영 (신규 %d개: %s, 검토 %d개)",
            len(retained), len(added_symbols), ",".join(added_symbols) or "-", len(symbols),
        )
        return added_symbols
    finally:
        await conn.close()
