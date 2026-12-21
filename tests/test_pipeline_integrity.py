"""실제 브로커나 운영 DB를 사용하지 않는 주문·분석 회귀 테스트."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from core import db, order_safety, reconciliation
from core.config import settings
from core.engine import TradingEngine
from core.portfolio_scheduler import PortfolioScheduler
from core.risk import RiskManager
from core.us_market.client import get_us_market_status
from core.utils.us_calendar import NY, is_us_market_open_now
from core.war_room import db as war_db, youtube_review


@asynccontextmanager
async def ledger():
    async with aiosqlite.connect(":memory:") as conn:
        conn.row_factory = aiosqlite.Row
        await conn.executescript(db.SCHEMA)
        await db._migrate_add_missing_columns(conn)
        yield conn


async def status(conn, iid):
    cur = await conn.execute("SELECT status FROM order_intents WHERE intent_id=?", (iid,))
    return (await cur.fetchone())[0]


def test_kill_blocks_send_but_continues_cancellations(monkeypatch):
    async def run():
        async with ledger() as conn:
            iid = await db.create_order_intent(conn, 1, "AAA", "buy", 2, "limit", 10, "test")
            await RiskManager(conn).trip_kill_switch("test")
            send = AsyncMock()
            with pytest.raises(order_safety.TradingHalted):
                await order_safety.guarded_send(conn, iid, send)
            send.assert_not_awaited()
            assert await status(conn, iid) == "NOT_SUBMITTED"
            rows = [dict(pdno="AAA", odno=str(n), psbl_qty=1, ord_gno_brno="0") for n in range(2)]
            cancel = AsyncMock(side_effect=[TimeoutError(), {}])
            monkeypatch.setattr(order_safety.kis_domestic, "cancel_order", cancel)
            monkeypatch.setattr(order_safety.kis_domestic, "get_cancelable_orders",
                                AsyncMock(side_effect=[rows, rows[:1]]))
            result = await order_safety.cancel_outstanding(None, False)
            assert cancel.await_count == 2
            assert result == {"failed": ["0"], "remaining": ["0"]}
    asyncio.run(run())


def test_timeout_blocks_resubmission(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(reconciliation.kis_domestic, "get_daily_ccld", AsyncMock(side_effect=TimeoutError()))
    async def run():
        async with ledger() as conn:
            args = ("AAA", "buy", 10, "limit", 100, "test")
            iid = await db.create_order_intent(conn, 1, *args)
            await reconciliation.reconcile_unresolved_intents(None, conn)
            assert await status(conn, iid) == "PENDING"
            with pytest.raises(db.StaleTargetError):
                await db.create_order_intent(conn, 2, *args)
    asyncio.run(run())


def test_overseas_partial_rest_then_delayed_websocket(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr("core.us_market.notifier.notify_trade_fill", AsyncMock())
    async def run():
        async with ledger() as conn:
            iid = await db.create_order_intent(conn, 1, "AAA", "buy", 10, "limit", 100, "test", "overseas")
            await db.update_order_intent(conn, iid, "PARTIALLY_FILLED", "12")
            await db.record_rest_fill(conn, iid, 5, 100)
            engine = TradingEngine()
            engine.conn, engine.client = conn, None
            await engine._on_fill(dict(ODER_NO="12", CNTG_YN="2", CNTG_QTY=5, CNTG_UNPR=100))
            assert await status(conn, iid) == "PARTIALLY_FILLED"
            cur = await conn.execute("SELECT SUM(qty) FROM fills")
            assert (await cur.fetchone())[0] == 5
            row = dict(odno="12", pdno="AAA", sll_buy_dvsn_cd="02", ft_ord_qty=10,
                       ft_ccld_qty=10, ft_ccld_unpr3=101)
            monkeypatch.setattr(reconciliation.meritz_overseas, "get_ccnl",
                                AsyncMock(return_value=[dict(row, pdno="BBB"), row]))
            await reconciliation.reconcile_unresolved_intents(None, conn)
            assert await status(conn, iid) == "FILLED"
            cur = await conn.execute("SELECT SUM(qty),SUM(qty*price) FROM fills")
            assert tuple(await cur.fetchone()) == (10, 1010)
    asyncio.run(run())


def test_only_confirmed_sell_changes_risk_and_peak(monkeypatch):
    monkeypatch.setattr(settings, "MAX_DAILY_LOSS_PCT", 0.03)
    async def run():
        async with ledger() as conn:
            await db.upsert_position(conn, "AAA", 10, 100)
            iid = await db.create_order_intent(conn, 1, "AAA", "sell", 5, "market", None,
                                               "test", partial_exit=True)
            risk = RiskManager(conn)
            assert not await risk.is_daily_loss_limit_hit(1000)
            assert not (await db.get_position(conn, "AAA"))["partial_tp_taken"]
            await db.record_rest_fill(conn, iid, 2, 90)
            assert not await risk.is_daily_loss_limit_hit(1000)
            assert (await db.get_position(conn, "AAA"))["partial_tp_taken"]
            await db.record_rest_fill(conn, iid, 4, 90)
            assert await risk.is_daily_loss_limit_hit(1000)
    asyncio.run(run())


def test_failed_proposal_does_not_consume_cooldown():
    async def run():
        async with ledger() as conn:
            scheduler = PortfolioScheduler(None)
            await scheduler._mark_decision(conn, {"status": "FAILED"})
            assert not await scheduler._cooldown_active(conn)
            await scheduler._mark_decision(conn, {"status": "PROPOSED"})
            assert await scheduler._cooldown_active(conn)
    asyncio.run(run())


@pytest.mark.parametrize("day,hour,expected", [(23, 14, True), (24, 12, True), (24, 13, False), (25, 10, False)])
def test_us_session_agreement(day, hour, expected):
    dt = datetime(2026, 12, day, hour, tzinfo=NY)
    assert is_us_market_open_now(dt) is expected
    assert get_us_market_status(dt)["is_regular_open"] is expected


def test_bounded_transcript_retry_preserves_unverified(tmp_path, monkeypatch):
    from core.intel.db import get_intel_connection
    monkeypatch.setattr(youtube_review.importlib.util, "find_spec", lambda name: True)
    monkeypatch.setattr(youtube_review, "_try_fetch_transcript_sync", lambda vid: "CPI 물가")
    async def run():
        path = str(tmp_path / "intel.db")
        await war_db.init_war_room_db(path)
        conn = await get_intel_connection(path)
        try:
            import time
            now = time.time() + 7200
            channel = (await war_db.list_youtube_channels(conn, only_enabled=True))[0]
            await war_db.upsert_youtube_claims(conn, [dict(video_id="test", title="경제", url="test",
                channel_key=channel["channel_key"], channel_name="test", counter_data={"VIX": 20})])
            recovered = await youtube_review.retry_missing_transcripts(conn, now=now)
            assert len(recovered) == 1 and recovered[0]["verdict"] == "UNVERIFIED"
            assert not await youtube_review.retry_missing_transcripts(conn, now=now+1)
            await war_db.upsert_youtube_claims(conn, recovered)
            item = (await war_db.list_youtube_claims(conn))[0]
            assert item["transcript_source"] == "transcript"
            assert item["counter_data"] == {"VIX": 20}
            assert item["cited_metrics"]
        finally:
            await conn.close()
    asyncio.run(run())


def test_calendar_reports_missing_key_without_losing_baseline(monkeypatch):
    from core.war_room.collectors import calendar_feed
    monkeypatch.setattr(calendar_feed, "resolve_war_room_api_key", lambda _: "")
    health = {}
    events = asyncio.run(calendar_feed.collect_calendar_events(include_earnings=False, health=health))
    assert events and health["status"] == "missing_key"


def test_news_precedes_discovery(monkeypatch):
    scheduler = PortfolioScheduler(None)
    monkeypatch.setattr(scheduler, "_war_room_shift_trigger_detail", AsyncMock(return_value=None))
    monkeypatch.setattr(scheduler, "_news_event_trigger_detail", AsyncMock(return_value="risk"))
    discovery = AsyncMock()
    monkeypatch.setattr(scheduler, "_discovery_trigger_detail", discovery)
    assert asyncio.run(scheduler._next_trigger(None)).kind == "NEWS_EVENT"
    discovery.assert_not_awaited()


def test_verified_channel_does_not_prove_claim():
    from core.war_room.fact_checker import verify_youtube_claims
    from core.war_room.regime_engine import evaluate_macro_regime
    claims, _, _ = verify_youtube_claims(
        [{"channel_role": "primary", "cited_metrics": ["CPI"]}], [], evaluate_macro_regime([])
    )
    assert claims[0]["verdict"] == "UNVERIFIED"


def test_shadow_evaluation_uses_deadline_not_latest(monkeypatch):
    from datetime import date
    import pandas as pd
    import yfinance
    from core.war_room.scorecard import _fetch_latest_price_for_shadow_sync
    from unittest.mock import MagicMock
    ticker = MagicMock()
    ticker.history.return_value = pd.DataFrame({"Close": [20.0]})
    monkeypatch.setattr(yfinance, "Ticker", lambda _: ticker)
    assert _fetch_latest_price_for_shadow_sync("AAA", "US", date(2026, 12, 11)) == 20
    assert ticker.history.call_args.kwargs["end"] == "2026-12-12"
