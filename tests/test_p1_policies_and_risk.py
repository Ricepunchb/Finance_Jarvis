"""P1 의사결정 생명주기·ISA 유예·정수 오차 필터·수동 재진입 정책·3경로 리플레이·GIPS TWR·MTM/집중 리스크 테스트."""
import asyncio
from datetime import datetime
import json
import time
from zoneinfo import ZoneInfo

import pytest

from core import db, pnl, signal_engine
from core.backtest.replay_experiment import (
    MandatoryDirective,
    ReplayConfig,
    ReplayEvent,
    ReplayPolicyFlags,
    run_ablation_suite,
    run_three_path_comparison,
)
from core.config import settings
from core.exposure_stress import AccountExposureInput, HoldingExposure, analyze_consolidated_exposure
from core.portfolio_scheduler import PortfolioScheduler
from core.risk import RiskManager
from core.us_market.rebalance import USRebalanceItem, USRebalancePlan, execute_us_rebalance_plan

KST = ZoneInfo("Asia/Seoul")


def _run(coro):
    return asyncio.run(coro)


def test_p1_1_weekend_rebalance_superseded_before_session_and_consolidation_window(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")

    async def scenario():
        await db.init_db()
        conn = await db.get_connection()
        try:
            # 토요일(2026-12-19 14:00 KST) 1차 승인, 일요일(2026-12-20 14:00 KST) 2차 승인 시뮬레이션
            sat_ts = datetime(2026, 12, 19, 14, 0, tzinfo=KST).timestamp()
            sun_ts = datetime(2026, 12, 20, 14, 0, tzinfo=KST).timestamp()
            mon_open_ts = datetime(2026, 12, 21, 9, 0, tzinfo=KST).timestamp()

            assert db.next_executable_at(sat_ts, "domestic") == pytest.approx(mon_open_ts)
            assert db.next_executable_at(sun_ts, "domestic") == pytest.approx(mon_open_ts)

            async def _make_event(weights: dict, ts_val: float, prior_weights: dict) -> int:
                ev_id = await db.create_rebalance_event(
                    conn,
                    trigger_type="DISCOVERY",
                    autonomy_mode="approval_gated",
                    prior_snapshot_json=json.dumps({"weights": prior_weights}),
                    trigger_detail="weekend",
                )
                await conn.execute(
                    "UPDATE rebalance_events SET status='PROPOSED', proposed_snapshot_json=?, created_at=? WHERE id=?",
                    (json.dumps({"weights": weights}), ts_val, ev_id),
                )
                for sym, w in weights.items():
                    await db.add_portfolio_symbol(conn, sym, market="domestic", commit=False)
                    await conn.execute(
                        "INSERT INTO target_weights(symbol,weight,status,proposed_by,proposed_at,rebalance_event_id) "
                        "VALUES(?,?,'PROPOSED','llm',?,?)",
                        (sym, w, ts_val, ev_id),
                    )
                await conn.commit()
                return ev_id

            ev1 = await _make_event({"449450": 0.10, "105560": 0.08}, sat_ts, {})
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(db.time, "time", lambda: sat_ts)
                await db.apply_rebalance_event(conn, ev1, True, "auto_apply")

            from unittest.mock import AsyncMock
            from core import rebalance_check
            ev2 = await _make_event({"449450": 0.0, "105560": 0.0}, sun_ts, {"449450": 0.10, "105560": 0.08})
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(db.time, "time", lambda: sun_ts)
                mp.setattr(rebalance_check, "check_broker", AsyncMock(return_value=None))
                await db.apply_rebalance_event(conn, ev2, True, "auto_apply")

            r1 = await db.get_rebalance_event(conn, ev1)
            r2 = await db.get_rebalance_event(conn, ev2)
            assert r1["superseded_by_event_id"] == ev2
            assert r1["ever_executable"] == 0
            assert r1["discarded_reason"] == "superseded_before_session"
            assert r2["superseded_by_event_id"] is None
            assert r2["ever_executable"] == 0

            # 월요일 정규장 개장 후 사이클이 돌면 ev2만 ever_executable=1이 된다
            marked = await db.mark_active_rebalance_executable(conn, now=mon_open_ts + 60)
            assert marked == 1
            assert (await db.get_rebalance_event(conn, ev1))["ever_executable"] == 0
            assert (await db.get_rebalance_event(conn, ev2))["ever_executable"] == 1

            # 스케줄러 통합 윈도우 테스트: 기본 immediate는 항상 True, pre_market_single은 평일 08:00~08:55 KST만 True
            sched = PortfolioScheduler(client=None)
            monkeypatch.setattr(settings, "AI_REBALANCE_PLAN_CONSOLIDATION_MODE", "immediate")
            assert await sched._within_consolidation_window(conn, now=datetime(2026, 12, 19, 14, 0, tzinfo=KST)) is True

            monkeypatch.setattr(settings, "AI_REBALANCE_PLAN_CONSOLIDATION_MODE", "pre_market_single")
            assert await sched._within_consolidation_window(conn, now=datetime(2026, 12, 19, 8, 30, tzinfo=KST)) is False
            assert await sched._within_consolidation_window(conn, now=datetime(2026, 12, 21, 10, 30, tzinfo=KST)) is False
            assert await sched._within_consolidation_window(conn, now=datetime(2026, 12, 21, 8, 30, tzinfo=KST)) is True
        finally:
            await conn.close()

    _run(scenario())


def test_p1_2_isa_dropout_defer_vs_risk_exit_and_integer_lot_error_guard():
    async def scenario():
        await db.init_db()
        conn = await db.get_connection()
        try:
            risk = RiskManager(conn)
            hold_sig = {"direction": "HOLD", "strength": 0.0}
            buy_sig = {"direction": "BUY", "strength": 0.8, "is_uptrend": True, "is_downtrend": False}

            # 1. ISA 후보 탈락(candidate_dropout): 기본 OFF에서는 즉시 청산, ON에서는 유예
            act_default = await signal_engine.decide(
                symbol="028050", current_weight=0.20, target_weight=0.0, band=0.05,
                tech_signal=hold_sig, intraday_signal=None, sentiment_signal=None,
                price=72500.0, current_position_qty=2.0, current_position_value=145000.0,
                total_equity=685253.0, risk=risk, accumulation_mode=True,
                exclusion_reason="candidate_dropout", defer_isa_dropout=False,
            )
            assert act_default is not None and act_default.side == "sell" and act_default.reason == "excluded_liquidation"

            act_defer = await signal_engine.decide(
                symbol="028050", current_weight=0.20, target_weight=0.0, band=0.05,
                tech_signal=hold_sig, intraday_signal=None, sentiment_signal=None,
                price=72500.0, current_position_qty=2.0, current_position_value=145000.0,
                total_equity=685253.0, risk=risk, accumulation_mode=True,
                exclusion_reason="candidate_dropout", defer_isa_dropout=True,
            )
            assert act_defer is None

            # 위험 한도 위반(risk_limit)은 유예 플래그가 켜져 있어도 즉시 매도 허용
            act_risk = await signal_engine.decide(
                symbol="028050", current_weight=0.20, target_weight=0.0, band=0.05,
                tech_signal=hold_sig, intraday_signal=None, sentiment_signal=None,
                price=72500.0, current_position_qty=2.0, current_position_value=145000.0,
                total_equity=685253.0, risk=risk, accumulation_mode=True,
                exclusion_reason="risk_limit", defer_isa_dropout=True,
            )
            assert act_risk is not None and act_risk.side == "sell" and act_risk.reason == "risk_excluded_liquidation"

            # 2. 정수 주식 오차·비용 필터: 보고서 실사례 ISA 028050 (1주 72,500원, 자산 685,253원, 목표 25%)
            # 2주 보유(21.16%, 오차 3.84%) -> 1주 추가 매수 시 3주(31.74%, 오차 6.74%)로 오차가 악화되므로 차단
            assert signal_engine.should_skip_integer_lot_trade(
                side="buy", qty=1.0, price=72500.0,
                current_position_value=145000.0, target_weight=0.25, total_equity=685253.0,
            ) is True

            # 1주 보유(10.58%, 오차 14.42%) -> 1주 추가 매수 시 2주(21.16%, 오차 3.84%)로 오차 대폭 개선 -> 허용
            assert signal_engine.should_skip_integer_lot_trade(
                side="buy", qty=1.0, price=72500.0,
                current_position_value=72500.0, target_weight=0.25, total_equity=685253.0,
            ) is False

            # decide() 통합 검증
            act_osc = await signal_engine.decide(
                symbol="028050", current_weight=145000.0 / 685253.0, target_weight=0.25, band=0.05,
                tech_signal=buy_sig, intraday_signal=None, sentiment_signal=None,
                price=72500.0, current_position_qty=2.0, current_position_value=145000.0,
                total_equity=685253.0, risk=risk, accumulation_mode=True,
                integer_lot_cost_guard=True,
            )
            assert act_osc is None
        finally:
            await conn.close()

    _run(scenario())


def test_p1_3_manual_sell_blocks_reentry_by_default_and_manual_disposal_owner(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "SHADOW_MODE", True)

    async def scenario():
        await db.init_db()
        conn = await db.get_connection()
        try:
            # VST 계좌주 수동 매도 1주 체결, 잔고 0주 상황 재현
            await conn.execute(
                "INSERT INTO broker_orders(market,trading_day,order_no,parent_no,intent_id,symbol,side,"
                "ordered,executed,amount,status,observed) "
                "VALUES('overseas','20261218','M001','',NULL,'VST','sell',1,1,'150.00','FILLED',?)",
                (time.time(),),
            )
            await conn.execute(
                "INSERT INTO broker_order_meta(market,trading_day,order_no,exchange_code,attribution,updated_at) "
                "VALUES('overseas','20261218','M001','NYSE','MANUAL_OWNER',?)",
                (time.time(),),
            )
            await conn.commit()

            # 기본값(allow_reentry_after_manual_sell=False)에 의해 자동 재진입 차단
            block = await db.check_buy_blocked_by_override_policy(conn, "VST", market="overseas")
            assert block is not None and "manual_sell_reentry_hold" in block

            # OZEM은 계좌주 수동 처분(disposal_owner=MANUAL) 정책 등록
            await db.upsert_symbol_override_policy(
                conn, "OZEM", market="overseas", disposal_owner="MANUAL",
                allow_new_buy=False, allow_reentry_after_manual_sell=False, reason="임시 수동 처분",
            )

            plan = USRebalancePlan(
                trigger_type="MANUAL", status="PROPOSED", total_equity_usd=4000.0, available_usd=1000.0,
                items=[
                    USRebalanceItem(
                        symbol="OZEM", exchange="NASD", action="SELL", qty=12,
                        estimated_price=30.0, estimated_amount_usd=360.0,
                        pre_weight=0.09, post_weight=0.0, reason="exclude",
                    ),
                    USRebalanceItem(
                        symbol="VST", exchange="NYSE", action="BUY", qty=1,
                        estimated_price=150.0, estimated_amount_usd=150.0,
                        pre_weight=0.0, post_weight=0.052, reason="rebalance",
                    ),
                ],
            )
            res = await execute_us_rebalance_plan(conn, plan, client=None, shadow_mode=True)
            assert res["executed_count"] == 0
            assert len(res["failed_orders"]) == 2

            # 명시적으로 VST 재진입 허용 시 매수 통과
            await db.upsert_symbol_override_policy(
                conn, "VST", market="overseas", allow_new_buy=True, allow_reentry_after_manual_sell=True,
                reason="사용자 재진입 승인",
            )
            assert await db.check_buy_blocked_by_override_policy(conn, "VST", market="overseas") is None
        finally:
            await conn.close()

    _run(scenario())


def test_p1_4_three_path_parallel_replay_and_ablation():
    dates = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-08", "2026-12-09"]
    prices = {
        "AAA": {"2026-12-01": 100.0, "2026-12-02": 105.0, "2026-12-03": 102.0, "2026-12-08": 112.0, "2026-12-09": 115.0},
        "BBB": {"2026-12-01": 50.0, "2026-12-02": 48.0, "2026-12-03": 52.0, "2026-12-08": 55.0, "2026-12-09": 54.0},
    }
    cfg = ReplayConfig(
        dates=dates,
        prices=prices,
        initial_holdings={"AAA": 10},
        initial_cash=1000.0,
        initial_targets={"AAA": 0.50},
        target_events=[
            # 같은 날 두 번 제안(장 전 통합 시 두 번째만 채택)
            ReplayEvent("2026-12-02", 1.0, {"AAA": 0.0, "BBB": 0.60}, "DISCOVERY", 1),
            ReplayEvent("2026-12-02", 2.0, {"AAA": 0.50, "BBB": 0.30}, "DISCOVERY", 2),
            # 다음날 AAA 탈락
            ReplayEvent("2026-12-03", 3.0, {"AAA": 0.0, "BBB": 0.60}, "DISCOVERY", 3),
            # 차주 월요일 AAA 재진입
            ReplayEvent("2026-12-08", 4.0, {"AAA": 0.50, "BBB": 0.30}, "DISCOVERY", 4),
        ],
        cash_flows={"2026-12-03": 200.0},
        directives=[
            MandatoryDirective("2026-12-09", "BBB", "sell", qty=1, kind="RISK_FORCED_SELL"),
        ],
    )
    run1 = run_three_path_comparison(cfg, ReplayPolicyFlags(est_cost_bps=5.0))
    run2 = run_three_path_comparison(cfg, ReplayPolicyFlags(est_cost_bps=5.0))
    assert run1 == run2  # 완전 결정론

    auto_r = run1["paths"]["CURRENT_AUTO"]
    weekly_r = run1["paths"]["WEEKLY_CONSOLIDATED"]
    assert weekly_r["total_turnover_notional"] < auto_r["total_turnover_notional"]
    assert auto_r["reentry_count"] >= 1

    abl = run_ablation_suite(cfg, est_cost_bps=5.0)
    assert abl["variants"]["only_premarket_consolidate"]["total_turnover_notional"] < abl["variants"]["baseline_current_auto"]["total_turnover_notional"]
    assert abl["variants"]["only_isa_defer_dropout"]["reentry_count"] < abl["variants"]["baseline_current_auto"]["reentry_count"]
    assert abl["variants"]["only_isa_defer_dropout"]["total_turnover_notional"] < abl["variants"]["baseline_current_auto"]["total_turnover_notional"]


def test_p1_5_gips_twr_attribution_mtm_drawdown_and_exposure_stress():
    # 1. GIPS TWR: Day1 1000 -> Day2 입금 +1000 & 운용 +10% (NAV=2100) -> Day3 운용 -10% (NAV=1890)
    # 정확 TWR = (1 + 0.10)*(1 - 0.10) - 1 = -0.01 (-1.0%), MDD = -10.0%
    navs = [
        {"trading_day": "20261201", "nav": 1000.0, "reconciled_with_broker": 1},
        {"trading_day": "20261202", "nav": 2100.0, "reconciled_with_broker": 1},
        {"trading_day": "20261203", "nav": 1890.0, "reconciled_with_broker": 1},
    ]
    flows = [{"flow_date": "2026-12-02", "flow_type": "DEPOSIT", "amount": 1000.0}]
    twr_res = pnl.compute_gips_twr(navs, flows)
    assert twr_res["twr"] == pytest.approx(-0.01)
    assert twr_res["max_drawdown"] == pytest.approx(-0.10)
    assert twr_res["all_reconciled"] is True

    # 2. 손익 기여 항등식 검증
    attr = pnl.decompose_pnl_attribution(
        start_nav=1000.0, end_nav=1890.0, external_cash_flow=1000.0,
        agent_pnl=-150.0, manual_pnl=30.0, cash_interest=5.0, dividend_pnl=15.0, fx_pnl=0.0, fees_and_taxes=10.0,
        tolerance=0.01,
    )
    assert attr["total_account_pnl"] == pytest.approx(-110.0)
    assert attr["residual"] == pytest.approx(0.0)
    assert attr["reconciled"] is True

    # 3. RiskManager CF-adjusted MTM & Peak Drawdown (입금이 낙폭을 왜곡하지 않음)
    async def risk_case():
        await db.init_db()
        conn = await db.get_connection()
        try:
            rm = RiskManager(conn)
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(settings, "MTM_DAILY_LOSS_LIMIT_PCT", 0.04)
                mp.setattr(settings, "PEAK_DRAWDOWN_LIMIT_PCT", 0.08)
                s1 = await rm.evaluate_mtm_and_drawdown(1000.0, prev_eod_nav=1000.0)
                assert s1["daily_mtm_breached"] is False
                # +1000 입금 후 총자산 2000 -> 수익률 0%, 낙폭 0%
                s2 = await rm.evaluate_mtm_and_drawdown(
                    2000.0, external_cash_flow_since_last=1000.0, prev_eod_nav=1000.0, external_cash_flow_today=1000.0
                )
                assert s2["daily_mtm_return"] == pytest.approx(0.0)
                assert s2["drawdown"] == pytest.approx(0.0)
                # 이후 미실현 평가손실 -10% (2000 -> 1800)
                s3 = await rm.evaluate_mtm_and_drawdown(
                    1800.0, external_cash_flow_since_last=0.0, prev_eod_nav=1000.0, external_cash_flow_today=1000.0
                )
                assert s3["drawdown"] == pytest.approx(-0.10)
                assert s3["drawdown_breached"] is True
                assert s3["daily_mtm_breached"] is True
        finally:
            await conn.close()

    _run(risk_case())

    # 4. 통합 노출 및 집중·환율·중복 종목·ETF look-through 스트레스 테스트 (보고서 WMT 41.7% & 028050 사례)
    stress = analyze_consolidated_exposure([
        AccountExposureInput(
            account_name="일반", currency="KRW", nav_local=2_000_000, fx_to_krw=1.0,
            holdings=[HoldingExposure("028050", 400_000, qty=5)],
        ),
        AccountExposureInput(
            account_name="ISA", currency="KRW", nav_local=700_000, fx_to_krw=1.0,
            holdings=[HoldingExposure("028050", 145_000, qty=2)],
        ),
        AccountExposureInput(
            account_name="미장", currency="USD", nav_local=4088.5, fx_to_krw=1400.0,
            holdings=[
                HoldingExposure("WMT", 1704.92, qty=14),
                HoldingExposure("VOO", 1000.0, qty=2, is_etf=True, constituents={"WMT": 0.01, "NVDA": 0.07}),
            ],
        ),
    ])
    us_acc = next(a for a in stress["accounts"] if a["account_name"] == "미장")
    wmt = next(h for h in us_acc["top_holdings"] if h["symbol"] == "WMT")
    assert wmt["weight_in_account"] == pytest.approx(1704.92 / 4088.5, rel=1e-3)
    assert wmt["shocks"]["-10%"]["account_impact_pct"] == pytest.approx(-0.0417, abs=0.001)
    assert wmt["concentration_warning"] is True
    assert any(d["symbol"] == "028050" and d["accounts"] == ["ISA", "일반"] for d in stress["cross_account_duplicates"])
    wmt_cons = next(c for c in stress["consolidated_symbols"] if c["symbol"] == "WMT")
    assert wmt_cons["has_etf_overlap"] is True
    assert stress["fx_stress"]["-10%"]["consolidated_impact_krw"] < 0
