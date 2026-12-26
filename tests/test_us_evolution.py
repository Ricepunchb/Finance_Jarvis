import asyncio
import json
from datetime import datetime, timezone

import pytest
import pandas as pd

from core import db
from core.config import settings
from core.us_market import discovery
from core.us_market.evolution import refresh_evolution, select_additions


def test_grade_priority():
    candidates = [{"symbol": s, "total_score": n} for s, n in
                  [("C", 54), ("B", 55), ("A", 67.5), ("S", 78), ("T", 90)]]
    assert [r["symbol"] for r in select_additions(candidates, set(), 1)] == ["T", "S"]
    assert [r["symbol"] for r in select_additions(candidates, {"T"}, 2)] == ["S", "A"]
    assert [r["symbol"] for r in select_additions(candidates, {"T", "A"}, 4)] == ["S", "B"]


def test_weight_only_schedule(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "US_CORE_SGOV_ENABLED", False)
    monkeypatch.setattr(settings, "US_MANAGED_ALLOCATION", False)  # legacy, without broker snapshots
    monkeypatch.setattr(settings, "PROFILE_NAME", "meritz")
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "test.db"))
    seeds = [{"symbol": s, "exchange": "NASD", "name": s, "sector": "test",
              "universe_tag": "US_BIG_TECH", "current_price": 10, "total_score": 70}
             for s in ["WMT", "META", "VRT", "VST"]]
    monkeypatch.setattr(discovery, "load_us_seed_candidates", lambda: seeds)

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            for s, w in {"WMT": .8, "FBY": .15, "VST": .05}.items():
                proposal = await db.propose_target_weight(conn, s, w, "test")
                await db.decide_target_weight(conn, proposal, True)
            state = dict(enabled=True, k=1, eval_days=7, update_days=14, excluded=["FBY", "VST"])
            await db.set_state(conn, "us_evolution", json.dumps(state))
            start = datetime(2026, 11, 2, 22, tzinfo=timezone.utc).timestamp()

            async def tick(day, healthy=True):
                now = start + day * 86400
                async def spy_bars(symbol, period):
                    return pd.DataFrame({"date": [datetime.fromtimestamp(now, timezone.utc)]})
                monkeypatch.setattr("core.us_market.client.get_us_daily_bars", spy_bars)
                await refresh_evolution(conn, {"scored_at": now, "candidates": seeds, "news_feed": {"healthy": healthy}}, now)
                return await db.get_active_target_weights(conn)

            original = await db.get_active_target_weights(conn)
            assert await tick(-3, healthy=False) == original
            with monkeypatch.context() as scoped:
                async def fail(*args, **kwargs):
                    raise RuntimeError("interrupted")
                scoped.setattr(db, "decide_target_weight", fail)
                with pytest.raises(RuntimeError):
                    await tick(0)
            assert await db.get_active_target_weights(conn) == original
            first = await tick(0)
            assert first["META"] == .08
            assert await tick(0) == await tick(7) == first
            second = await tick(14)
            assert second["VRT"] == .08
            assert second["FBY"] == .15 and second["VST"] == .05
            assert sum(second.values()) == pytest.approx(1)
            assert not await conn.execute_fetchall("SELECT * FROM order_intents")
            history = await conn.execute_fetchall("SELECT decision FROM us_evolution_history ORDER BY scored_at")
            assert len(history) == 4
            assert json.loads(history[0][0])["skipped"] == "stale_news"
        finally:
            await conn.close()
    asyncio.run(run())


def test_evolution_includes_qualified_dynamic_picks_and_blocks_negative(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "US_CORE_SGOV_ENABLED", False)
    monkeypatch.setattr(settings, "US_MANAGED_ALLOCATION", False)  # legacy, without broker snapshots
    monkeypatch.setattr(settings, "PROFILE_NAME", "meritz")
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "DOMESTIC_ONLY", False)
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "test.db"))
    seeds = [
        {"symbol": "WMT", "exchange": "NASD", "name": "Walmart", "sector": "Consumer",
         "universe_tag": "US_VALUE_DIVIDEND", "current_price": 80, "total_score": 60},
    ]
    dyn_good = {
        "symbol": "DRI", "exchange": "NYSE", "name": "Darden", "sector": "Consumer Cyclical",
        "universe_tag": "US_DYNAMIC", "current_price": 180, "total_score": 82,
        "news_impact_type": "호재",
        "discovery_evidence": [{"kind": "research"}, {"kind": "consensus"}],
    }
    dyn_bad = {
        "symbol": "NKE", "exchange": "NYSE", "name": "Nike", "sector": "Consumer Cyclical",
        "universe_tag": "US_DYNAMIC", "current_price": 65, "total_score": 85,
        "news_impact_type": "악재",
        "discovery_evidence": [{"kind": "news"}, {"kind": "news"}],
    }
    monkeypatch.setattr(discovery, "load_us_seed_candidates", lambda: seeds)

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            proposal = await db.propose_target_weight(conn, "WMT", 1.0, "test")
            await db.decide_target_weight(conn, proposal, True)
            state = dict(enabled=True, k=1, eval_days=7, update_days=14, excluded=[])
            await db.set_state(conn, "us_evolution", json.dumps(state))
            now = datetime(2026, 11, 2, 22, tzinfo=timezone.utc).timestamp()

            async def spy_bars(symbol, period):
                return pd.DataFrame({"date": [datetime.fromtimestamp(now, timezone.utc)]})
            monkeypatch.setattr("core.us_market.client.get_us_daily_bars", spy_bars)

            await refresh_evolution(
                conn,
                {"scored_at": now, "candidates": seeds + [dyn_good, dyn_bad], "news_feed": {"healthy": True}},
                now,
            )
            weights = await db.get_active_target_weights(conn)
            assert weights.get("DRI") == 0.08
            assert "NKE" not in weights
            assert sum(weights.values()) == pytest.approx(1.0)
        finally:
            await conn.close()
    asyncio.run(run())
