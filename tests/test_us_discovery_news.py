import asyncio
import json
import time
from datetime import datetime
from unittest.mock import AsyncMock

from core import db
from core.config import settings
from core.intel import db as intel_db
from core.intel.daemon import IntelMasterDaemon
from core.us_market import discovery, dynamic_universe
from core.us_market.discovery_news import discovery_alerts, news_points


def test_discovery_news_as_of(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "account.db"))
    monkeypatch.setattr(settings, "INTEL_DB_PATH", str(tmp_path / "intel.db"))
    monkeypatch.setattr(settings, "NEWS_LOOKBACK_HOURS", 24)

    async def run():
        await db.init_db()
        await intel_db.init_intel_db()
        account = await db.get_connection()
        shared = await intel_db.get_intel_connection()
        now = time.time()
        try:
            for key in ["last_us_scan_at", "last_discovery_scan_at"]:
                await intel_db.set_daemon_state(shared, key, str(now-20))
            for name, market, age, score in [
                ("fresh", "US", 100, 78), ("older", "US", 200, 99),
                ("weak", "US", 20, 74), ("future", "US", -1, 90),
                ("expired", "US", 90000, 83), ("foreign", "KR", 10, 97),
            ]:
                await shared.execute(
                    "INSERT INTO news_event_nodes(node_id, symbol, market, canonical_title, tokens_json, "
                    "surprise_score, impact_type, created_at, updated_at) VALUES (?, 'META', ?, ?, '[]', ?, '호재', ?, ?)",
                    (name, market, name, score, now-5, now-5),
                )
                await intel_db.bind_alias_to_node(
                    shared, alias_key=name, node_id=name, symbol="META", published_at=now-age,
                )
            await db.record_us_news_alert(
                account, cluster_id="old", symbol="META", title="old", surprise_score=90, impact_type="악재",
                affected_sector="", summary="", source="old", cluster_count=1, published_at=now-90000, sent_at=now-1,
            )
            alerts, status = await discovery_alerts(account, time.time())
            assert status["healthy"]
            assert alerts["META"]["title"] == "fresh"
            assert news_points(alerts["META"]) == 15
            assert not (await discovery_alerts(account, now-10))[0]
            expired, status = await discovery_alerts(account, now+90000)
            assert not status["healthy"] and news_points(expired.get("META")) == 8
            monkeypatch.setattr(settings, "INTEL_DB_PATH", str(tmp_path / "missing.db"))
            assert not (await discovery_alerts(account, time.time()))[1]["healthy"]
            # A legacy four-hour cache must not bypass the fixed reader.
            await db.set_state(account, discovery.STATE_US_DISCOVERY_CACHE, json.dumps({
                "scored_at": now, "candidates": [{"symbol": "OLD"}],
            }))
            monkeypatch.setattr(discovery, "analyze_us_sector_leadership", AsyncMock(return_value=[]))
            monkeypatch.setattr(discovery, "load_us_seed_candidates", lambda: [])
            result = await discovery.score_us_discovery_universe(account)
            assert not result["candidates"] and not result["news_feed"]["healthy"]
        finally:
            await account.close()
            await shared.close()

    asyncio.run(run())


def test_discovery_collection_has_no_alert_subscription(tmp_path, monkeypatch):
    async def run():
        path = str(tmp_path / "intel.db")
        await intel_db.init_intel_db(path)
        daemon = IntelMasterDaemon(intel_db_path=path, lock_path=str(tmp_path / "test.lock"))
        scan = AsyncMock()
        monkeypatch.setattr(daemon, "run_us_news_cycle", scan)
        monkeypatch.setattr(discovery, "load_us_seed_candidates", lambda: [
            {"symbol": "META", "universe_tag": "US_BIG_TECH"},
            {"symbol": "WMT", "universe_tag": "US_RETAIL"},
            {"symbol": "VOO", "universe_tag": "US_CORE_ETF"},
        ])
        await daemon.refresh_discovery_news(["WMT"])
        scan.assert_awaited_once_with(symbols=["META"], send_notifications=False, discovery_only=True)

    asyncio.run(run())


def test_dynamic_discovery_adds_verified_stocks_to_ranking_and_expires_them(tmp_path, monkeypatch):
    intel_path = str(tmp_path / "intel.db")
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "account.db"))
    monkeypatch.setattr(settings, "INTEL_DB_PATH", intel_path)
    monkeypatch.setattr(settings, "US_THREE_SLEEVE_ENABLED", False)
    monkeypatch.setattr(settings, "US_CORE_SGOV_ENABLED", False)
    now = time.time()
    quote = {
        "symbol": "NEWCO", "longName": "Newco Inc.", "quoteType": "EQUITY", "exchange": "NMS",
        "currency": "USD", "marketCap": 400_000_000, "regularMarketPrice": 15,
        "averageDailyVolume3Month": 400_000, "regularMarketVolume": 900_000,
        "regularMarketChangePercent": 4.5, "regularMarketTime": now - 60,
    }
    article = {
        "publisher": "Reuters", "title": "Newco raises its earnings outlook",
        "link": "https://www.reuters.com/markets/newco/", "relatedTickers": ["NEWCO"],
        "providerPublishTime": now - 180,
    }
    monkeypatch.setattr(dynamic_universe, "_screen_movers", lambda: [quote])
    monkeypatch.setattr(dynamic_universe, "_screen_quality_growth", lambda: [])
    monkeypatch.setattr(dynamic_universe, "_equity_details", lambda _: {"sector": "Technology"})
    monkeypatch.setattr(dynamic_universe, "_search_news", lambda _: [article])
    monkeypatch.setattr(dynamic_universe, "fetch_upgrades_downgrades", lambda *_: [])
    monkeypatch.setattr(discovery, "load_us_seed_candidates", lambda: [])
    monkeypatch.setattr(discovery, "analyze_us_sector_leadership", AsyncMock(return_value=[]))
    monkeypatch.setattr(discovery, "discovery_alerts", AsyncMock(return_value=(
        {}, {"healthy": True, "lookback_hours": settings.NEWS_LOOKBACK_HOURS},
    )))

    async def evaluate(item, *_):
        return discovery.USCandidateScoreItem(**item, current_price=15, total_score=88)

    monkeypatch.setattr(discovery, "_evaluate_single_us_candidate", evaluate)

    async def run():
        await db.init_db()
        await intel_db.init_intel_db()
        await dynamic_universe.refresh_dynamic_candidates(intel_path, set())
        account = await db.get_connection()
        shared = await intel_db.get_intel_connection()
        try:
            cached = await discovery.score_us_discovery_universe(account)
            assert [row["symbol"] for row in cached["candidates"]] == ["NEWCO"]
            assert [e["kind"] for e in cached["candidates"][0]["discovery_evidence"]] == ["news", "momentum"]
            assert [row["symbol"] for row in cached["top_new_picks"]] == ["NEWCO"]
            assert (await discovery.propose_us_discovery_portfolio_weights(account)).added_symbols == ["NEWCO"]
            assert not await db.get_active_target_weights(account)

            state = json.loads(await intel_db.get_daemon_state(shared, dynamic_universe.STATE_KEY))
            state["candidates"][0]["expires_at"] = now - 1
            await intel_db.set_daemon_state(shared, dynamic_universe.STATE_KEY, json.dumps(state))
            refreshed = await discovery.score_us_discovery_universe(account)
            assert refreshed["candidates"] == []
        finally:
            await account.close()
            await shared.close()

    asyncio.run(run())


def test_dynamic_discovery_requires_reliable_corroboration_and_an_equity(monkeypatch):
    now = time.time()
    info = {
        "symbol": "NEWCO", "longName": "Newco Inc", "quoteType": "EQUITY", "exchange": "NGM",
        "currency": "USD", "marketCap": 400_000_000, "regularMarketPrice": 15,
        "averageDailyVolume3Month": 400_000,
    }
    reuters = {
        "publisher": "Reuters", "title": "Newco raises outlook", "link": "https://www.reuters.com/story/",
        "providerPublishTime": now - 100, "relatedTickers": ["NEWCO"],
    }
    cnbc = dict(reuters, publisher="CNBC", link="https://www.cnbc.com/story/")
    monkeypatch.setattr(dynamic_universe, "_equity_details", lambda _: info)
    monkeypatch.setattr(dynamic_universe, "_search_news", lambda _: [reuters, cnbc])
    monkeypatch.setattr(dynamic_universe, "fetch_upgrades_downgrades", lambda *_: [])

    async def run():
        assert await dynamic_universe._inspect_candidate("NEWCO", [], {}, now) is None
        cnbc["title"] = "Newco wins a new data-center contract"
        row = await dynamic_universe._inspect_candidate("NEWCO", [], {}, now)
        assert [e["provider"] for e in row["discovery_evidence"]] == ["Reuters", "CNBC"]
        cnbc["link"] = "https://cnbc.com.example.org/story/"
        assert await dynamic_universe._inspect_candidate("NEWCO", [], {}, now) is None
        cnbc["link"] = "https://www.cnbc.com/story/"
        info["quoteType"] = "ETF"
        assert await dynamic_universe._inspect_candidate("NEWCO", [], {}, now) is None

        # 악재 헤드라인 또는 당일 급락(-3% 이하) 종목은 편입 차단
        info["quoteType"] = "EQUITY"
        cnbc["title"] = "Newco earnings disaster triggers hiring freeze"
        assert await dynamic_universe._inspect_candidate("NEWCO", [], {}, now) is None
        cnbc["title"] = "Newco wins a new data-center contract"
        info["regularMarketChangePercent"] = -4.2
        assert await dynamic_universe._inspect_candidate("NEWCO", [], {}, now) is None

        # 당일 급등이 없어도 월가 IB 업그레이드 + 컨센서스 강력매수로 독립 발굴 가능
        info.update(
            regularMarketChangePercent=0.8,
            targetMeanPrice=20.0,
            recommendationMean=1.7,
            numberOfAnalystOpinions=12,
        )
        monkeypatch.setattr(dynamic_universe, "_search_news", lambda _: [])
        report = {"broker": "Goldman Sachs", "title": "[UP] Neutral -> Buy",
                  "date": datetime.fromtimestamp(now, dynamic_universe.NY).strftime("%Y%m%d")}
        monkeypatch.setattr(dynamic_universe, "fetch_upgrades_downgrades", lambda *_: [report])
        row = await dynamic_universe._inspect_candidate("NEWCO", [], {}, now)
        assert row is not None
        assert [e["kind"] for e in row["discovery_evidence"]] == ["research", "consensus"]

        # 급등 + IB 업그레이드 조합 검증 (컨센서스 없이도 통과, MAIN은 제외)
        info.pop("targetMeanPrice", None)
        info.update(quoteType="EQUITY", regularMarketTime=now - 60,
                    regularMarketChangePercent=4, regularMarketVolume=800_000)
        report["title"] = "[MAIN] Buy"
        assert await dynamic_universe._inspect_candidate("NEWCO", [], {}, now) is None
        report["title"] = "[UP] Neutral -> Buy"
        row = await dynamic_universe._inspect_candidate("NEWCO", [], {}, now)
        assert [e["kind"] for e in row["discovery_evidence"]] == ["research", "momentum"]

    asyncio.run(run())


def test_immediate_news_trigger_for_new_dynamic_symbols(tmp_path, monkeypatch):
    async def run():
        path = str(tmp_path / "intel.db")
        await intel_db.init_intel_db(path)
        conn = await intel_db.get_intel_connection(path)
        try:
            await intel_db.set_daemon_state(conn, "last_discovery_scan_at", str(time.time() - 60))
        finally:
            await conn.close()
        daemon = IntelMasterDaemon(intel_db_path=path, lock_path=str(tmp_path / "test.lock"))
        scan = AsyncMock()
        monkeypatch.setattr(daemon, "run_us_news_cycle", scan)
        await daemon.refresh_discovery_news(["WMT"], priority_symbols=["DRI", "WMT", "CCL"])
        scan.assert_awaited_once_with(
            symbols=["CCL", "DRI"],
            send_notifications=False,
            discovery_only=True,
            update_scan_ts=False,
        )

    asyncio.run(run())
