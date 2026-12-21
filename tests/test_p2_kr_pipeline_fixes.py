"""Phase 2 (P1) 국장 시그널/수급/스케줄러/정산/중복제거 회귀 테스트."""
import asyncio
from datetime import datetime, timedelta
import json
import time
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from core import db, intraday, reconciliation
from core.config import settings
from core.flow_signals import compute_kis_flow_signal
from core.intel import db as intel_db
from core.intel.event_deduper import EventDeduper, build_url_alias_key
from core.market_regime import fetch_domestic_market_regime
from core.portfolio_scheduler import PortfolioScheduler

KST = ZoneInfo("Asia/Seoul")


def test_intraday_filters_afterhours_flat_and_partial_first_bucket():
    rows = []
    # Previous evening NXT phantom bar (19:30, volume=0, flat)
    rows.append({
        "stck_bsop_date": "20261217", "stck_cntg_hour": "193000",
        "stck_oprc": "10000", "stck_hgpr": "10000", "stck_lwpr": "10000", "stck_prpr": "10000", "cntg_vol": "0",
    })
    # Truncated 09:30 bucket (09:45..09:59) + complete 10:00 bucket (10:00..10:29) + partial 10:30 bucket (10:30..10:35)
    for m in range(45, 60):
        rows.append({
            "stck_bsop_date": "20261218", "stck_cntg_hour": f"09{m:02d}00",
            "stck_oprc": "10000", "stck_hgpr": "10100", "stck_lwpr": "9900", "stck_prpr": "10050", "cntg_vol": "10",
        })
    for m in range(0, 30):
        rows.append({
            "stck_bsop_date": "20261218", "stck_cntg_hour": f"10{m:02d}00",
            "stck_oprc": "10050", "stck_hgpr": "10200", "stck_lwpr": "10000", "stck_prpr": "10150", "cntg_vol": "20",
        })
    for m in range(30, 36):
        rows.append({
            "stck_bsop_date": "20261218", "stck_cntg_hour": f"10{m:02d}00",
            "stck_oprc": "10150", "stck_hgpr": "10160", "stck_lwpr": "10140", "stck_prpr": "10150", "cntg_vol": "5",
        })

    df1 = intraday._domestic_rows_to_1min_df(rows)
    assert all(df1["date"].dt.hour < 16)
    df30 = intraday._resample_to_30min(df1, drop_partial_first=True)
    # Only the complete 10:00 bucket remains
    assert len(df30) == 1
    assert df30.iloc[0]["date"].strftime("%H:%M") == "10:00"
    assert df30.iloc[0]["volume"] == 600


def test_kis_flow_skips_unfinalized_zero_row():
    investor_rows = [
        {"frgn_ntby_qty": "0", "orgn_ntby_qty": "0", "prsn_ntby_qty": "0"},
        {"frgn_ntby_qty": "1000", "orgn_ntby_qty": "500", "prsn_ntby_qty": "-1500"},
    ]
    res = compute_kis_flow_signal(investor_rows=investor_rows)
    assert res["direction"] == "BUY"
    assert res["strength"] > 0.90


def test_market_regime_parses_kis_output1_program_net(monkeypatch):
    monkeypatch.setattr(settings, "MARKET_REGIME_ENABLED", True)
    monkeypatch.setattr(settings, "ENABLE_KIS_FLOW_API", True)

    async def _run():
        sample_output1 = [
            {"invr_cls_code": "8888", "invr_cls_name": "기 관", "all_ntby_amt": "157768"},
            {"invr_cls_code": "9100", "invr_cls_name": "외국인", "all_ntby_amt": "287648"},
            {"invr_cls_code": "8000", "invr_cls_name": "개 인", "all_ntby_amt": "17953"},
        ]
        df = pd.DataFrame({
            "date": pd.date_range("2026-10-01", periods=30, freq="B"),
            "close": [100.0 + i * 0.5 for i in range(30)],
        })
        with patch("core.kis_domestic.get_price", new=AsyncMock(return_value={"prdy_ctrt": "0.5"})), \
             patch("core.kis_domestic.get_market_program_today", new=AsyncMock(return_value=sample_output1)):
            reg = await fetch_domestic_market_regime(client=object(), benchmark_df=df)
        assert reg.market_program_net == pytest.approx(157768.0 + 287648.0)

    asyncio.run(_run())


def test_scheduler_news_trigger_reads_noop_context_json(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "sched.db"))
    monkeypatch.setattr(settings, "AI_REBALANCE_NEWS_TRIGGER_STRENGTH", 0.70)

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            p = await db.propose_target_weight(conn, "068270", 0.2, proposed_by="user")
            await db.decide_target_weight(conn, p, True)
            ctx = json.dumps({"sentiment_signal": {"direction": "SELL", "strength": 0.752}})
            await conn.execute(
                "INSERT INTO decision_log (ts, cycle_id, symbol, current_weight, target_weight, drift, "
                "tech_signal, sentiment_signal, action, qty, reason, context_json) "
                "VALUES (?, 1, '068270', 0.2, 0.2, 0.0, 'HOLD', 'N/A', 'NO_OP', 0, 'news_veto', ?)",
                (time.time(), ctx),
            )
            await conn.commit()
            sched = PortfolioScheduler(client=None)
            detail = await sched._news_event_trigger_detail(conn)
            assert detail is not None
            assert "068270" in detail and "SELL" in detail
        finally:
            await conn.close()

    asyncio.run(_run())


def test_reconciliation_ages_stale_partially_filled(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "recon.db"))

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            old_ts = time.time() - 72 * 3600
            cid = await db.new_cycle(conn)
            iid = await db.create_order_intent(conn, cid, "086450", "buy", 10.0, "limit", 25000.0, "swing_signal")
            await conn.execute(
                "UPDATE order_intents SET status='PARTIALLY_FILLED', kis_order_no='99999', created_at=? WHERE intent_id=?",
                (old_ts, iid),
            )
            await db.record_rest_fill(conn, iid, 4.0, 25000.0)
            await db.upsert_position(conn, "086450", 4.0, 25000.0)
            await conn.commit()

            with patch("core.kis_domestic.get_daily_ccld", new=AsyncMock(return_value=[])):
                await reconciliation.reconcile_unresolved_intents(object(), conn)

            cur = await conn.execute("SELECT status FROM order_intents WHERE intent_id=?", (iid,))
            row = await cur.fetchone()
            assert row["status"] == "PARTIALLY_FILLED"
            assert await (await conn.execute("SELECT 1 FROM ledger_holds WHERE detail='broker record missing'")).fetchone()
            cur_f = await conn.execute("SELECT SUM(qty) AS sq FROM fills WHERE intent_id=?", (iid,))
            assert float((await cur_f.fetchone())["sq"]) == 4.0
        finally:
            await conn.close()

    asyncio.run(_run())


def test_event_deduper_url_alias_scoped_by_symbol(tmp_path):
    intel_path = str(tmp_path / "dedup.db")

    async def _run():
        await intel_db.init_intel_db(intel_path)
        conn = await intel_db.get_intel_connection(intel_path)
        try:
            deduper = EventDeduper()
            shared_url = "https://n.news.naver.com/article/001/123456"
            ak_posco = build_url_alias_key(shared_url, symbol="005490")
            ak_sec = build_url_alias_key(shared_url, symbol="005930")
            assert ak_posco != ak_sec

            await deduper.register_node(
                conn, alias_key=ak_posco, symbol="005490", market="KR",
                title="포스코-삼성 공동 발표", sentiment_direction="SELL", sentiment_score=-0.8,
            )
            m_sec = await deduper.resolve_or_bind(
                conn, alias_key=ak_sec, symbol="005930", market="KR",
                title="포스코-삼성 공동 발표",
            )
            assert m_sec.matched is False
        finally:
            await conn.close()

    asyncio.run(_run())
