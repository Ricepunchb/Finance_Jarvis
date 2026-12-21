# tests/test_execution_alpha.py
"""Phase 1: 실행 알파(core/execution.py) 및 미체결 관리(core/order_manager.py) 단위/통합 테스트."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import aiosqlite
import pytest

from core import db, execution, order_manager
from core.kis_common import KisApiError

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")


def _run(coro):
    return asyncio.run(coro)


async def _make_mem_db() -> aiosqlite.Connection:
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await conn.executescript(db.SCHEMA)
    await db._migrate_add_missing_columns(conn)
    await conn.commit()
    return conn


def test_opening_noise_window_filters_entries_but_never_stop_loss():
    kr_open_noise = datetime(2026, 5, 12, 9, 5, tzinfo=KST)
    kr_normal = datetime(2026, 5, 12, 9, 12, tzinfo=KST)

    assert execution.is_in_opening_noise_window("domestic", now_dt=kr_open_noise, kr_avoid_min=10) is True
    assert execution.is_in_opening_noise_window("domestic", now_dt=kr_normal, kr_avoid_min=10) is False

    # 신규 스윙 매수는 개장 5분 시점에 지연됨
    buy_plan = execution.plan_domestic_order(
        symbol="005930",
        side="buy",
        reason="swing_signal",
        arrival_price=70000,
        now_dt=kr_open_noise,
        opening_avoid_min=10,
    )
    assert buy_plan.should_defer is True
    assert "노이즈" in buy_plan.defer_reason

    # 손절은 개장 직후에도 절대 지연되지 않고 즉시 시장가
    sl_plan = execution.plan_domestic_order(
        symbol="005930",
        side="sell",
        reason="STOP_LOSS",
        arrival_price=70000,
        now_dt=kr_open_noise,
        opening_avoid_min=10,
    )
    assert sl_plan.should_defer is False
    assert sl_plan.urgency == "EMERGENCY"
    assert sl_plan.order_type == "market"

    # 미국장 개장 직후(09:35 ET) 신규 매수 지연 vs 09:50 ET 정상 진행
    us_noise = datetime(2026, 5, 12, 9, 35, tzinfo=NY)
    us_normal = datetime(2026, 5, 12, 9, 50, tzinfo=NY)
    assert execution.plan_overseas_order(
        side="buy", reason="swing_signal", arrival_price=150.0, now_dt=us_noise, opening_avoid_min=15
    ).should_defer is True
    assert execution.plan_overseas_order(
        side="buy", reason="swing_signal", arrival_price=150.0, now_dt=us_normal, opening_avoid_min=15
    ).should_defer is False


def test_domestic_aggressive_breakout_vs_passive_chasing():
    normal_dt = datetime(2026, 5, 12, 11, 0, tzinfo=KST)
    now_ts = normal_dt.timestamp()
    quote = execution.OrderBookQuote(bid1=70000, ask1=70100, bid1_qty=500, ask1_qty=400)

    # 1. 강한 돌파 + 매수 체결 우세 + 좁은 스프레드 -> AGGRESSIVE (ask1 즉시 체결)
    ws_bull = {
        "rolling_vwap": 69900.0,
        "volume_imbalance": 0.45,
        "last_minute_epoch": int(now_ts // 60) * 60,
    }
    plan_agg = execution.plan_domestic_order(
        symbol="005930",
        side="buy",
        reason="swing_signal",
        arrival_price=70000,
        signal_strength=0.82,
        quote=quote,
        ws_snapshot=ws_bull,
        now_dt=normal_dt,
        now_ts=now_ts,
    )
    assert plan_agg.urgency == "AGGRESSIVE"
    assert plan_agg.limit_price == 70100.0

    # 2. 단기 VWAP 대비 +1.5% 과열 추격 -> PASSIVE_ADAPTIVE (하향 지정가, 틱 보정 준수)
    ws_overheated = {
        "rolling_vwap": 69000.0,
        "volume_imbalance": 0.10,
        "last_minute_epoch": int(now_ts // 60) * 60,
    }
    plan_pass = execution.plan_domestic_order(
        symbol="005930",
        side="buy",
        reason="swing_signal",
        arrival_price=70100,
        signal_strength=0.60,
        quote=quote,
        ws_snapshot=ws_overheated,
        now_dt=normal_dt,
        now_ts=now_ts,
    )
    assert plan_pass.urgency == "PASSIVE_ADAPTIVE"
    assert plan_pass.limit_price is not None
    assert plan_pass.limit_price < 70100
    assert int(plan_pass.limit_price) % 100 == 0  # 5~20만원 구간 호가단위 100원
    assert plan_pass.expected_saving_bps > 0


def test_stale_or_missing_ws_graceful_fallback():
    normal_dt = datetime(2026, 5, 12, 11, 0, tzinfo=KST)
    now_ts = normal_dt.timestamp()
    stale_ws = {
        "rolling_vwap": 65000.0,
        "volume_imbalance": 0.90,
        "last_minute_epoch": int(now_ts - 600),  # 10분 전 stale
    }
    vwap, imb = execution.extract_fresh_ws_metrics(stale_ws, now_ts=now_ts, max_stale_sec=180)
    assert vwap is None
    assert imb == 0.0

    # WS None + 호가 None 환경(멀티계좌 ENABLE_WEBSOCKET=False)에서도 현재가 폴백 정상 동작
    plan = execution.plan_domestic_order(
        symbol="005930",
        side="buy",
        reason="swing_signal",
        arrival_price=70000,
        quote=None,
        ws_snapshot=None,
        now_dt=normal_dt,
        now_ts=now_ts,
    )
    assert plan.should_defer is False
    assert plan.limit_price == 70000.0


def test_overseas_atr_adaptive_exit_discount_beats_blind_2pct():
    # 저변동 대형주(ATR 1.4%) 트레일링 익절은 -2%가 아닌 약 -0.49% 할인으로 슬리피지 절감
    tp_plan = execution.plan_overseas_order(
        side="sell",
        reason="TRAILING_TAKE_PROFIT",
        arrival_price=100.0,
        atr_pct=0.014,
        is_exit_order=True,
    )
    assert tp_plan.limit_price is not None
    assert 98.8 <= tp_plan.limit_price <= 99.6
    assert tp_plan.expected_saving_bps > 100.0  # 기존 -2%(98.0) 대비 +100bps 이상 절감

    # 고변동 종목 손절(ATR 4%)은 체결 확실성 위해 최대 -2% 캡 적용
    sl_plan = execution.plan_overseas_order(
        side="sell",
        reason="STOP_LOSS",
        arrival_price=100.0,
        atr_pct=0.04,
        is_exit_order=True,
    )
    assert sl_plan.urgency == "EMERGENCY"
    assert sl_plan.limit_price == 98.0


def test_implementation_shortfall_bps_signs():
    # 매수: 기준 100, 체결 99.5 -> -50 bps (유리한 체결 = 알파)
    assert execution.compute_implementation_shortfall_bps("buy", 100.0, 99.5) == pytest.approx(-50.0)
    # 매도: 기준 100, 체결 100.5 -> -50 bps (유리한 체결 = 알파)
    assert execution.compute_implementation_shortfall_bps("sell", 100.0, 100.5) == pytest.approx(-50.0)
    # 매수 불리 체결: 기준 100, 체결 100.3 -> +30 bps
    assert execution.compute_implementation_shortfall_bps("buy", 100.0, 100.3) == pytest.approx(30.0)


def test_order_manager_domestic_atomic_revise_once_and_cancel_on_chase_exceeded():
    async def scenario():
        conn = await _make_mem_db()
        try:
            cycle_id = await db.new_cycle(conn)
            now_ts = time.time()
            intent_id = await db.create_order_intent(
                conn,
                cycle_id,
                "005930",
                "buy",
                10,
                "limit",
                70000.0,
                "swing_signal",
                arrival_price=70100.0,
                execution_style="PASSIVE_ADAPTIVE",
            )
            await db.update_order_intent(conn, intent_id, status="SUBMITTED", kis_order_no="00012345")
            # 생성 시각을 400초 전으로 조정 (revise_after=300 초과, stale=1200 미만)
            await conn.execute("UPDATE order_intents SET created_at = ? WHERE intent_id = ?", (now_ts - 400, intent_id))
            await conn.commit()

            mock_client = MagicMock()
            cancelable = [{"odno": "00012345", "psbl_qty": "10", "ord_gno_brno": "91252"}]
            # 현재 매도1호가 70200원 (이탈폭 +0.286% <= 0.5% 한도) -> 원자적 정정 1회 수행
            ask_resp = {"askp1": "70200", "bidp1": "70100", "askp_rsqn1": "100", "bidp_rsqn1": "100"}

            with (
                patch.object(order_manager.kis_domestic, "get_cancelable_orders", AsyncMock(return_value=cancelable)),
                patch.object(order_manager.kis_domestic, "get_asking_price", AsyncMock(return_value=ask_resp)),
                patch.object(order_manager.kis_domestic, "revise_order", AsyncMock(return_value={"ODNO": "00012346"})) as rev_mock,
            ):
                res1 = await order_manager.manage_open_orders(
                    mock_client, conn, is_meritz=False, now_ts=now_ts,
                    revise_after_sec=300, stale_cancel_sec=1200, max_chase_pct=0.005,
                )
                assert res1["revised"] == 1
                rev_mock.assert_awaited_once()

            row = dict(await (await conn.execute("SELECT * FROM order_intents WHERE intent_id = ?", (intent_id,))).fetchone())
            assert row["price"] == 70200.0
            assert row["revise_count"] == 1
            assert row["kis_order_no"] == "00012346"

            # 이미 revise_count=1이므로 재정정은 금지되고, 추격폭 초과(+1.0%) 시 깔끔히 취소됨
            cancelable2 = [{"odno": "00012346", "psbl_qty": "10", "ord_gno_brno": "91252"}]
            ask_far = {"askp1": "71000", "bidp1": "70900", "askp_rsqn1": "100", "bidp_rsqn1": "100"}
            with (
                patch.object(order_manager.kis_domestic, "get_cancelable_orders", AsyncMock(return_value=cancelable2)),
                patch.object(order_manager.kis_domestic, "get_asking_price", AsyncMock(return_value=ask_far)),
                patch.object(order_manager.kis_domestic, "cancel_order", AsyncMock(return_value={"ODNO": "00012347"})) as cncl_mock,
                patch.object(order_manager.kis_domestic, "revise_order", AsyncMock()) as rev_mock2,
            ):
                res2 = await order_manager.manage_open_orders(
                    mock_client, conn, is_meritz=False, now_ts=now_ts + 60,
                    revise_after_sec=300, stale_cancel_sec=1200, max_chase_pct=0.005,
                )
                assert res2["cancelled"] == 1
                assert res2["revised"] == 0
                rev_mock2.assert_not_awaited()
                cncl_mock.assert_awaited_once()
        finally:
            await conn.close()

    _run(scenario())


def test_order_manager_revise_rejection_never_crashes_or_trips_kill_switch():
    async def scenario():
        conn = await _make_mem_db()
        try:
            cycle_id = await db.new_cycle(conn)
            now_ts = time.time()
            intent_id = await db.create_order_intent(
                conn, cycle_id, "005930", "buy", 5, "limit", 70000.0, "swing_signal",
                execution_style="PASSIVE_ADAPTIVE",
            )
            await db.update_order_intent(conn, intent_id, status="SUBMITTED", kis_order_no="00099999")
            await conn.execute("UPDATE order_intents SET created_at = ? WHERE intent_id = ?", (now_ts - 500, intent_id))
            await conn.commit()

            cancelable = [{"odno": "00099999", "psbl_qty": "5", "ord_gno_brno": "91252"}]
            ask_resp = {"askp1": "70200", "bidp1": "70100"}
            err = KisApiError(msg_cd="APBK0013", msg1="정정가능수량이 없습니다", raw={"rt_cd": "1"})

            with (
                patch.object(order_manager.kis_domestic, "get_cancelable_orders", AsyncMock(return_value=cancelable)),
                patch.object(order_manager.kis_domestic, "get_asking_price", AsyncMock(return_value=ask_resp)),
                patch.object(order_manager.kis_domestic, "revise_order", AsyncMock(side_effect=err)),
            ):
                res = await order_manager.manage_open_orders(
                    MagicMock(), conn, is_meritz=False, now_ts=now_ts,
                    revise_after_sec=300, stale_cancel_sec=1200, max_chase_pct=0.005,
                )
                assert res["revised"] == 0
                assert res["skipped"] == 1
            # 킬스위치가 활성화되지 않아야 함
            assert await db.get_state(conn, "kill_switch_active") != "1"
        finally:
            await conn.close()

    _run(scenario())


def test_order_manager_meritz_shadow_skipped_and_live_stale_cancelled():
    async def scenario():
        conn = await _make_mem_db()
        try:
            await db.add_portfolio_symbol(conn, "NVDA", market="overseas", exchange="NASD")
            cycle_id = await db.new_cycle(conn)
            now_ts = time.time()
            intent_id = await db.create_order_intent(
                conn, cycle_id, "NVDA", "buy", 2, "limit", 120.0, "swing_signal",
                market="overseas", execution_style="PASSIVE_ADAPTIVE",
            )
            await db.update_order_intent(conn, intent_id, status="SUBMITTED", kis_order_no="554433")
            await conn.execute("UPDATE order_intents SET created_at = ? WHERE intent_id = ?", (now_ts - 1500, intent_id))
            await conn.commit()

            # SHADOW_MODE=True일 때는 취소 API 호출 안 함
            with (
                patch.object(order_manager.settings, "SHADOW_MODE", True),
                patch.object(order_manager.meritz_overseas, "cancel_order", AsyncMock()) as m_cncl,
            ):
                res_sh = await order_manager.manage_open_orders(
                    MagicMock(), conn, is_meritz=True, now_ts=now_ts, stale_cancel_sec=1200,
                )
                assert res_sh["cancelled"] == 0
                m_cncl.assert_not_awaited()

            # 실전(SHADOW_MODE=False)에서는 만료 미체결만 안전 취소 (재주문 없음)
            with (
                patch.object(order_manager.settings, "SHADOW_MODE", False),
                patch.object(order_manager.meritz_overseas, "get_ccnl", AsyncMock(return_value=[{
                    "pdno": "NVDA", "odno": "554433", "nccs_qty": "2",
                    "ord_dt": datetime.fromtimestamp(now_ts - 1500, NY).strftime("%Y%m%d"),
                }])),
                patch.object(order_manager.meritz_overseas, "cancel_order", AsyncMock(return_value={"ODNO": "999"})) as m_cncl2,
            ):
                res_live = await order_manager.manage_open_orders(
                    MagicMock(), conn, is_meritz=True, now_ts=now_ts, stale_cancel_sec=1200,
                )
                assert res_live["cancelled"] == 1
                m_cncl2.assert_awaited_once()
        finally:
            await conn.close()

    _run(scenario())
