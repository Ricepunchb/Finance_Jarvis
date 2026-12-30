"""장기 전략 구조 개선 검증 테스트:
1. 방어 자산(채권·금 등) 주식 벤치마크 상대강도 제외 및 스윙 손절·목표미만 청산 차단
2. 청산 대기(target=0) 종목 DRIFT 트리거 배제 및 통합 윈도우 쿨다운 정합성
3. 후속 승인 리밸런싱 덮어쓰기 시 kr_sell_shadow 제거 사유(exit_type) 역추적 복원
4. 위험 제외(risk_excluded_liquidation) vs 단순 교체(excluded_liquidation) 실행 긴급도 분리
5. AI 리밸런싱 최소 보유기간(min_hold_days) 가드레일 (THESIS_BREAK·손실우회·미보유 예외 포함)
"""
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import numpy as np
import pandas as pd
import pytest

from core import (
    ai_rebalance_guard,
    db,
    execution,
    flow_signals,
    kr_sell_shadow,
    portfolio_scheduler,
    signal_engine,
)
from core.config import settings


def _make_ohlcv(closes, volumes=None):
    n = len(closes)
    vols = volumes if volumes is not None else [100_000.0] * n
    return pd.DataFrame({
        "date": pd.date_range("2026-11-01", periods=n, freq="B"),
        "open": closes,
        "high": [c * 1.005 for c in closes],
        "low": [c * 0.995 for c in closes],
        "close": closes,
        "volume": vols,
    })


def _mock_risk():
    risk = MagicMock()
    risk.onboarding_notional_today = AsyncMock(return_value=0.0)
    risk.clamp_qty_to_notional = MagicMock(side_effect=lambda q, p, **kw: q)
    risk.clamp_buy_qty_to_position_cap = MagicMock(side_effect=lambda q, p, v, eq: q)
    return risk


def test_defensive_asset_omits_equity_benchmark_relative_strength():
    # 방어 자산은 횡보(약보합), 주식 벤치마크는 급등하는 리스크온 시나리오
    asset_closes = [22_000.0] * 25 + [21_950.0, 21_900.0, 21_920.0, 21_910.0, 21_900.0]
    bench_closes = [100.0] * 25 + [102.0, 104.0, 106.0, 108.0, 110.0]
    df = _make_ohlcv(asset_closes)
    bench_df = _make_ohlcv(bench_closes)

    eq_sig = flow_signals.compute_ohlcv_flow_signal(df, benchmark_df=bench_df, is_defensive=False)
    def_sig = flow_signals.compute_ohlcv_flow_signal(df, benchmark_df=bench_df, is_defensive=True)
    def_no_bench = flow_signals.compute_ohlcv_flow_signal(df, benchmark_df=None, is_defensive=True)

    assert "rel_strength" in eq_sig["components"]
    assert eq_sig["components"]["rel_strength"] < -0.5
    assert "rel_strength" not in def_sig["components"]
    assert def_sig["score"] == pytest.approx(def_no_bench["score"])
    assert def_sig["score"] > eq_sig["score"]


def test_defensive_asset_swing_sell_preserves_target_and_blocks_loss_liquidation():
    risk = _mock_risk()
    strong_sell = {"direction": "SELL", "strength": 0.85, "is_uptrend": False, "is_downtrend": True}

    async def run():
        # 1) 목표 비중(16%) 이하(15.2%)인 방어 자산: 강한 SELL 시그널에도 스윙 청산 금지
        underweight_sell = await signal_engine.decide(
            symbol="411060",
            current_weight=0.152,
            target_weight=0.16,
            band=0.07,
            tech_signal=strong_sell,
            intraday_signal=strong_sell,
            sentiment_signal=None,
            flow_signal=strong_sell,
            is_defensive=True,
            price=21_800.0,
            current_position_qty=17.0,
            current_position_value=370_600.0,
            total_equity=2_440_000.0,
            risk=risk,
            accumulation_mode=False,
            avg_price=22_347.0,
        )
        # 2) 목표 초과(20% > 16%)이지만 손실 구간(price < avg*0.99): 스윙 손절 금지
        overweight_loss = await signal_engine.decide(
            symbol="411060",
            current_weight=0.20,
            target_weight=0.16,
            band=0.07,
            tech_signal=strong_sell,
            intraday_signal=strong_sell,
            sentiment_signal=None,
            flow_signal=strong_sell,
            is_defensive=True,
            price=21_500.0,
            current_position_qty=22.0,
            current_position_value=473_000.0,
            total_equity=2_365_000.0,
            risk=risk,
            accumulation_mode=False,
            avg_price=22_347.0,
        )
        # 3) 목표 초과(22% > 16%) + 수익 구간: 초과분(6%) 범위 내에서만 부분 축소 허용
        overweight_profit = await signal_engine.decide(
            symbol="411060",
            current_weight=0.22,
            target_weight=0.16,
            band=0.07,
            tech_signal=strong_sell,
            intraday_signal=strong_sell,
            sentiment_signal=None,
            flow_signal=strong_sell,
            is_defensive=True,
            price=24_000.0,
            current_position_qty=22.0,
            current_position_value=528_000.0,
            total_equity=2_400_000.0,
            risk=risk,
            accumulation_mode=False,
            avg_price=22_000.0,
        )
        # 4) AI 제외(target=0): 방어 자산이라도 정상 청산
        excluded_sell = await signal_engine.decide(
            symbol="411060",
            current_weight=0.15,
            target_weight=0.0,
            band=0.07,
            tech_signal=strong_sell,
            intraday_signal=strong_sell,
            sentiment_signal=None,
            flow_signal=strong_sell,
            is_defensive=True,
            price=21_800.0,
            current_position_qty=17.0,
            current_position_value=370_600.0,
            total_equity=2_440_000.0,
            risk=risk,
            accumulation_mode=False,
            avg_price=22_347.0,
        )
        return underweight_sell, overweight_loss, overweight_profit, excluded_sell

    underweight_sell, overweight_loss, overweight_profit, excluded_sell = asyncio.run(run())
    assert underweight_sell is None
    assert overweight_loss is None
    assert overweight_profit is not None
    assert overweight_profit.side == "sell"
    assert overweight_profit.reason == "swing_signal"
    # 초과 금액 = (0.22 - 0.16) * 2,400,000 = 144,000 -> 최대 6주 이하 (목표비중 16주 미만 침범 금지)
    assert 1 <= overweight_profit.qty <= 6
    assert excluded_sell is not None and excluded_sell.qty == 17.0


def test_drift_trigger_ignores_pending_liquidation_zero_target_symbols(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.add_portfolio_symbol(conn, "251970", market="domestic")
            await db.add_portfolio_symbol(conn, "005930", market="domestic")
            await db.upsert_position(conn, "251970", 4.0, 76700.0, "KRW")
            await db.upsert_position(conn, "005930", 5.0, 70000.0, "KRW")
            # 251970은 이미 제외(target=0.0), 005930은 목표 20% 근처 정상 보유
            await conn.execute(
                "INSERT OR REPLACE INTO active_target_weights(symbol, weight, approved_at, source_proposal_id) "
                "VALUES ('251970', 0.0, 1000, 1), ('005930', 0.20, 1000, 2)"
            )
            await conn.commit()

            monkeypatch.setattr(
                portfolio_scheduler.kis_domestic,
                "get_balance",
                AsyncMock(return_value={"summary": {"nass_amt": "2000000"}}),
            )
            monkeypatch.setattr(
                portfolio_scheduler.kis_domestic,
                "get_price",
                AsyncMock(side_effect=lambda _c, sym: {"stck_prpr": "75000" if sym == "251970" else "76000"}),
            )

            sched = portfolio_scheduler.PortfolioScheduler(client=MagicMock())
            # target=0인 251970(15% 보유)은 드리프트 트리거를 일으키지 않아야 한다
            assert await sched._drift_trigger_detail(conn) is None

            # 반면 활성 종목 005930이 크게 벗어나면 정상 트리거
            await db.upsert_position(conn, "005930", 12.0, 70000.0, "KRW")
            detail = await sched._drift_trigger_detail(conn)
            assert detail is not None and "005930" in detail
        finally:
            await conn.close()

    asyncio.run(run())


def test_drift_distinguishes_entry_from_lost_exposure(monkeypatch, initialized_account):
    monkeypatch.setattr(settings, "REBALANCE_BAND_PCT", 0.05)
    monkeypatch.setattr(settings, "AI_REBALANCE_DRIFT_TRIGGER_BUFFER_PCT", 0.05)
    balance = AsyncMock(return_value={"summary": {"nass_amt": "1000000"}})
    monkeypatch.setattr(portfolio_scheduler.kis_domestic, "get_balance", balance)
    monkeypatch.setattr(
        portfolio_scheduler.kis_domestic, "get_price", AsyncMock(return_value={"stck_prpr": "10000"}),
    )

    async def run():
        conn = await db.get_connection()
        try:
            sched = portfolio_scheduler.PortfolioScheduler(client=MagicMock())
            symbol = "005930"
            await db.add_portfolio_symbol(conn, symbol, market="domestic")
            proposal = await db.propose_target_weight(conn, symbol, 0.20, "manual")
            await db.decide_target_weight(conn, proposal, True)

            # 첫 매수 대기, 이어서 4%까지 분할 진입
            assert await sched._drift_trigger_detail(conn) is None
            balance.assert_not_awaited()
            await db.upsert_position(conn, symbol, 4, 10000)
            assert await sched._drift_trigger_detail(conn) is None

            # NO_OP 관측만으로도 목표 밴드 도달 후 이탈을 구분한다.
            await db.log_decision(
                conn, 1, symbol, None, 0.20, None, "N/A", "N/A", "NO_OP", None,
                "hold", context={"current_weight": 0.15},
            )
            detail = await sched._drift_trigger_detail(conn)
            assert detail and symbol in detail

            # 전량 매도 후 재진입하면 이전 보유 기간의 관측값은 무효다.
            await db.upsert_position(conn, symbol, 0, 0)
            assert await sched._drift_trigger_detail(conn) is None
            await db.upsert_position(conn, symbol, 4, 10000)
            assert await sched._drift_trigger_detail(conn) is None
            await db.log_decision(
                conn, 2, symbol, 0.19, 0.20, -0.01, "SELL", "N/A", "SELL", 15, "swing_signal",
            )
            detail = await sched._drift_trigger_detail(conn)
            assert detail and symbol in detail

            # 새 계획 승인 후에는 이미 검토한 저비중으로 다시 기안하지 않는다.
            proposal = await db.propose_target_weight(conn, symbol, 0.20, "manual")
            await db.decide_target_weight(conn, proposal, True)
            assert await sched._drift_trigger_detail(conn) is None

            # 과비중은 관측 이력 없이도 한도를 초과하는 즉시 재검토한다.
            await db.upsert_position(conn, symbol, 30, 10000)
            assert await sched._drift_trigger_detail(conn) is None
            await db.upsert_position(conn, symbol, 31, 10000)
            detail = await sched._drift_trigger_detail(conn)
            assert detail and symbol in detail
        finally:
            await conn.close()

    asyncio.run(run())


def test_cooldown_active_respects_consolidation_mode(monkeypatch):
    async def run():
        async with aiosqlite.connect(":memory:") as conn:
            conn.row_factory = aiosqlite.Row
            await conn.executescript(db.SCHEMA)
            await db.set_state(conn, "ai_rebalance_last_decision_at", str(time.time() - 3600))
            sched = portfolio_scheduler.PortfolioScheduler(client=None)

            monkeypatch.setattr(settings, "AI_REBALANCE_PLAN_CONSOLIDATION_MODE", "immediate")
            assert await sched._cooldown_active(conn) is True

            monkeypatch.setattr(settings, "AI_REBALANCE_PLAN_CONSOLIDATION_MODE", "pre_market_single")
            assert await sched._cooldown_active(conn) is False

    asyncio.run(run())


def test_resolve_removal_info_recovers_exit_type_after_superseding_event():
    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            # Event 1: 251970을 ROTATION으로 제거, 271560 편입
            ev1 = await db.create_rebalance_event(
                conn, trigger_type="DISCOVERY", autonomy_mode="autonomous", prior_snapshot_json="{}"
            )
            await db.finish_rebalance_event(
                conn,
                ev1,
                status="APPROVED",
                symbols_added_json=json.dumps([{"symbol": "271560", "name": "오리온"}]),
                symbols_removed_json=json.dumps([{"symbol": "251970", "exit_type": "ROTATION"}]),
            )
            # Event 2: 후속 승인 이벤트가 251970 weight=0을 다시 기록하지만 symbols_removed에는 다른 종목만 있음
            ev2 = await db.create_rebalance_event(
                conn, trigger_type="DRIFT", autonomy_mode="autonomous", prior_snapshot_json="{}"
            )
            await db.finish_rebalance_event(
                conn,
                ev2,
                status="APPROVED",
                symbols_added_json=json.dumps([{"symbol": "028050", "name": "삼성E&A"}]),
                symbols_removed_json=json.dumps([{"symbol": "105560", "exit_type": "RISK"}]),
            )
            tw2 = await db.propose_target_weight(
                conn, "251970", 0.0, proposed_by="llm", rebalance_event_id=ev2
            )
            await conn.execute(
                "INSERT OR REPLACE INTO active_target_weights(symbol, weight, approved_at, source_proposal_id) "
                "VALUES ('251970', 0.0, 1000, ?)",
                (tw2,),
            )
            await conn.commit()

            info = await kr_sell_shadow.resolve_removal_info(conn, "251970")
            assert info["event_id"] == ev1
            assert info["exit_type"] == "ROTATION"
            assert info["candidates"] == ["271560"]

            # 재편입 이벤트(Event 3)가 중간에 있었으면 오래된 제거 사유를 끌어오지 않는다
            ev3 = await db.create_rebalance_event(
                conn, trigger_type="DISCOVERY", autonomy_mode="autonomous", prior_snapshot_json="{}"
            )
            await db.finish_rebalance_event(
                conn,
                ev3,
                status="APPROVED",
                symbols_added_json=json.dumps([{"symbol": "251970", "name": "펌텍코리아"}]),
            )
            info_after_readd = await kr_sell_shadow.resolve_removal_info(conn, "251970")
            assert info_after_readd["exit_type"] == "UNKNOWN"
        finally:
            await conn.close()

    asyncio.run(run())


def test_execution_urgency_separates_risk_vs_routine_exclusion():
    assert execution.is_emergency_reason("risk_excluded_liquidation") is True
    assert execution.is_emergency_reason("excluded_liquidation") is False

    quote = execution.OrderBookQuote(bid1=73_300.0, ask1=73_500.0, bid1_qty=100, ask1_qty=100)
    risk_plan = execution.plan_domestic_order(
        symbol="084370",
        side="sell",
        reason="risk_excluded_liquidation",
        arrival_price=73_400.0,
        signal_strength=0.3,
        quote=quote,
    )
    routine_plan = execution.plan_domestic_order(
        symbol="251970",
        side="sell",
        reason="excluded_liquidation",
        arrival_price=73_400.0,
        signal_strength=0.3,
        quote=quote,
    )
    assert risk_plan.urgency == "EMERGENCY"
    assert routine_plan.urgency == "PASSIVE_ADAPTIVE"
    assert routine_plan.limit_price == 73_500.0


def test_validate_proposal_minimum_holding_period_guard():
    base_kwargs = dict(
        proposed_weights={"005930": 0.50, "084370": 0.0, "271560": 0.20},
        active_weights={"005930": 0.50, "084370": 0.20},
        adds=["271560"],
        removes=["084370"],
        max_turnover_pct=0.30,
        max_weight_delta_pct=0.20,
        max_symbols_added=2,
        max_symbols_removed=2,
        min_symbol_weight_pct=0.05,
        max_symbol_weight_pct=0.60,
        max_portfolio_symbols=10,
        held_quantities={"005930": 10.0, "084370": 1.0},
        holding_days={"005930": 30.0, "084370": 2.0},
        min_hold_days=5,
        min_hold_loss_bypass_pct=-0.05,
    )

    # 1) 보유 2일차 ROTATION 제외 -> 차단
    res_rot = ai_rebalance_guard.validate_proposal(
        **base_kwargs,
        remove_exit_types={"084370": "ROTATION"},
        position_returns={"084370": -0.004},
    )
    assert not res_rot.ok
    assert "최소 보유기간" in res_rot.reason

    # 2) 보유 2일차 RISK 제외이지만 진입 대비 손실이 경미(-0.4%) -> 정적 과거지표 변심 차단
    res_static_risk = ai_rebalance_guard.validate_proposal(
        **base_kwargs,
        remove_exit_types={"084370": "RISK"},
        position_returns={"084370": -0.004},
    )
    assert not res_static_risk.ok

    # 3) 보유 2일차 RISK 제외 + 진입 대비 -6% 손실 확대 -> 허용
    res_real_loss_risk = ai_rebalance_guard.validate_proposal(
        **base_kwargs,
        remove_exit_types={"084370": "RISK"},
        position_returns={"084370": -0.06},
    )
    assert res_real_loss_risk.ok

    # 4) 보유 2일차 THESIS_BREAK -> 허용
    res_thesis = ai_rebalance_guard.validate_proposal(
        **base_kwargs,
        remove_exit_types={"084370": "THESIS_BREAK"},
        position_returns={"084370": 0.01},
    )
    assert res_thesis.ok

    # 5) 미보유(qty=0) 종목은 보유기간 가드 면제 -> 허용
    res_unheld = ai_rebalance_guard.validate_proposal(
        **{**base_kwargs, "held_quantities": {"005930": 10.0, "084370": 0.0}},
        remove_exit_types={"084370": "ROTATION"},
        position_returns={"084370": 0.0},
    )
    assert res_unheld.ok

    # 6) 보유 6일차(>= 5일) ROTATION 제외 -> 허용
    res_mature = ai_rebalance_guard.validate_proposal(
        **{**base_kwargs, "holding_days": {"005930": 30.0, "084370": 6.0}},
        remove_exit_types={"084370": "ROTATION"},
        position_returns={"084370": -0.01},
    )
    assert res_mature.ok
