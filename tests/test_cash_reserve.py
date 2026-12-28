"""선언적 현금 확보(Cash Reserve) 도메인 · DB · 실행 · 리밸런싱 · API 통합 테스트."""
import asyncio
from datetime import date
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient
import pytest

from core import (
    ai_rebalance_guard,
    cash_reserve as cr,
    db,
    execution,
    portfolio_scheduler,
)
from core.config import settings
from core.us_market import rebalance as us_rebalance
from core.utils.krx_calendar import add_krx_trading_days, count_krx_trading_days
from core.utils.us_calendar import add_us_trading_days, count_us_trading_days


def test_krx_and_us_trading_day_helpers():
    # 2026-12-24(목) + 1거래일 -> 12-25 성탄절·주말 건너뛰고 12-28(월)
    assert add_krx_trading_days(date(2026, 12, 24), 1) == date(2026, 12, 28)
    assert add_krx_trading_days(date(2026, 12, 28), 2) == date(2026, 12, 30)
    # 12-30(수) + 2거래일 -> 12-31 폐장일, 1-1 신정, 주말 건너뛰고 1-4(월=1일차), 1-5(화=2일차)
    assert add_krx_trading_days(date(2026, 12, 30), 2) == date(2027, 1, 5)
    assert count_krx_trading_days(date(2026, 12, 24), date(2026, 12, 28)) == 1
    assert count_krx_trading_days(date(2026, 12, 28), date(2026, 12, 28)) == 0
    assert count_krx_trading_days(date(2026, 12, 29), date(2026, 12, 28)) == -1

    # 미국: 2026-12-24(목) + 1거래일 -> 12-25 성탄절·주말 건너뛰고 12-28(월)
    assert add_us_trading_days(date(2026, 12, 24), 1) == date(2026, 12, 28)
    assert count_us_trading_days(date(2026, 12, 24), date(2026, 12, 28)) == 1


def test_reserve_budget_fsm_prevents_double_sell_after_external_withdrawal():
    active_plan = cr.CashReservePlan(
        id=1, market="domestic", currency="KRW", target_cash_amount=1_000_000.0,
        sell_by_date="2027-01-04", withdraw_date="2027-01-06", status="ACTIVE", created_at=100.0,
    )
    # 정산 30만 + 미체결 매도 20만 -> 부족액 50만, 신규 매수 차단(free_buy_cash=0)
    b1 = cr.compute_reserve_budget(
        total_equity=3_000_000.0, settled_cash=300_000.0, d0_cash=300_000.0,
        pending_sell_notional=200_000.0, plan=active_plan,
    )
    assert b1.shortfall == pytest.approx(500_000.0)
    assert b1.free_buy_cash == 0.0
    assert b1.is_fulfilled is False
    assert b1.max_invested_weight == pytest.approx(0.6667)

    # 매도 체결 완료(정산 105만) -> is_fulfilled=True, 잉여금 5만만 매수 허용
    b2 = cr.compute_reserve_budget(
        total_equity=3_000_000.0, settled_cash=1_050_000.0, d0_cash=50_000.0,
        pending_sell_notional=0.0, plan=active_plan,
    )
    assert b2.shortfall == 0.0
    assert b2.is_fulfilled is True
    assert b2.free_buy_cash == pytest.approx(50_000.0)

    # FULFILLED 상태에서 사용자가 외부 출금해 현금이 5만으로 줄어도 절대 추가 매도(shortfall>0)로 회귀하지 않는다!
    fulfilled_plan = cr.CashReservePlan(
        id=1, market="domestic", currency="KRW", target_cash_amount=1_000_000.0,
        sell_by_date="2027-01-04", withdraw_date="2027-01-06", status="FULFILLED", created_at=100.0, fulfilled_at=200.0,
    )
    b3 = cr.compute_reserve_budget(
        total_equity=2_000_000.0, settled_cash=50_000.0, d0_cash=50_000.0,
        pending_sell_notional=0.0, plan=fulfilled_plan,
    )
    assert b3.shortfall == 0.0
    assert b3.is_fulfilled is True
    assert b3.free_buy_cash == 0.0
    assert cr.external_withdrawal_suspected(plan=fulfilled_plan, settled_cash=50_000.0) is True


def test_plan_reserve_sells_phases_and_manual_exclusion():
    candidates = [
        cr.HoldingCandidate("064400", "LG씨엔에스", 3, 104_000, 96_000, 0.14, 0.04, "BUY", 0.5, False, False, False, "AGENT"),
        cr.HoldingCandidate("035420", "NAVER", 2, 156_000, 160_000, 0.11, 0.07, "SELL", 0.55, False, False, False, "AGENT"),
        cr.HoldingCandidate("365780", "ACE 국고채10년", 5, 88_000, 86_000, 0.33, 0.30, "BUY", 0.4, True, True, False, "AGENT"),
        cr.HoldingCandidate("028050", "삼성E&A", 2, 69_000, 72_500, 0.05, 0.05, "HOLD", 0.1, False, False, False, "AGENT"),
        cr.HoldingCandidate("MANUAL1", "수동보호", 5, 50_000, 40_000, 0.10, 0.05, "SELL", 0.9, False, False, False, "MANUAL"),
    ]
    # 1) OPPORTUNISTIC: SELL 시그널(NAVER) 및 수익 과비중(LG씨엔에스/국고채) 우선, MANUAL 절대 제외
    opp = cr.plan_reserve_sells(candidates, shortfall=500_000, phase="OPPORTUNISTIC", opportunistic_cycle_ratio=0.5)
    assert opp
    assert all(o.symbol != "MANUAL1" for o in opp)
    assert all(o.reason == "cash_reserve_liquidation" for o in opp)
    assert opp[0].symbol == "035420"  # SELL_SIGNAL 최우선

    # 2) FINAL_DEADLINE: 손실 종목까지 허용하되 cash_reserve_urgent 사유 + 최소 손실/ETF 우선
    urg = cr.plan_reserve_sells(candidates, shortfall=900_000, phase="FINAL_DEADLINE")
    assert urg
    assert all(o.symbol != "MANUAL1" for o in urg)
    assert all(o.reason == "cash_reserve_urgent" for o in urg)
    assert sum(o.est_proceeds for o in urg) >= 900_000
    assert urg[0].symbol == "365780"  # 거래세 0% 방어 ETF(수익권) 최우선

    # 3) 미국 SGOV 현금파킹 ETF 최우선 매도
    us_cands = [
        cr.HoldingCandidate("NVDA", "NVDA", 5, 130.0, 110.0, 0.30, 0.25, "BUY", 0.6, False, False, False, "AGENT", "NASD"),
        cr.HoldingCandidate("SGOV", "SGOV", 10, 100.5, 100.2, 0.40, 0.35, "HOLD", 0.1, True, True, True, "AGENT", "NYSE"),
    ]
    us_orders = cr.plan_reserve_sells(us_cands, shortfall=300.0, phase="OPPORTUNISTIC", opportunistic_cycle_ratio=1.0)
    assert us_orders and us_orders[0].symbol == "SGOV"


def test_execution_urgency_split_for_cash_reserve():
    assert execution.is_emergency_reason("cash_reserve_urgent") is True
    assert execution.is_emergency_reason("cash_reserve_liquidation") is False

    quote = execution.OrderBookQuote(bid1=100_000.0, ask1=100_500.0, bid1_qty=10, ask1_qty=10)
    p_normal = execution.plan_domestic_order(
        symbol="064400", side="sell", reason="cash_reserve_liquidation",
        arrival_price=100_000.0, signal_strength=0.3, quote=quote,
    )
    p_urgent = execution.plan_domestic_order(
        symbol="064400", side="sell", reason="cash_reserve_urgent",
        arrival_price=100_000.0, signal_strength=0.3, quote=quote,
    )
    assert p_normal.urgency == "PASSIVE_ADAPTIVE"
    assert p_urgent.urgency == "EMERGENCY"


def test_db_single_active_plan_and_pending_sell_notional():
    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            pid = await db.create_cash_reserve_plan(
                conn, market="domestic", currency="KRW",
                target_cash_amount=500_000.0, sell_by_date="2027-01-04", withdraw_date="2027-01-06",
            )
            with pytest.raises(ValueError):
                await db.create_cash_reserve_plan(
                    conn, market="domestic", currency="KRW",
                    target_cash_amount=300_000.0, sell_by_date="2027-01-05", withdraw_date="2027-01-07",
                )

            # 부분 체결 매도 주문 잔여분(10 - 4 = 6주 × 50,000 = 300,000)만 집계
            cid = await db.new_cycle(conn)
            iid = await db.create_order_intent(conn, cid, "005930", "sell", 10, "limit", 50_000, "cash_reserve_liquidation")
            await db.update_order_intent(conn, iid, status="PARTIALLY_FILLED", kis_order_no="12345")
            await db.record_rest_fill(conn, iid, 4, 50_000)
            assert await db.get_pending_sell_notional(conn, "domestic") == pytest.approx(300_000.0)

            assert await db.mark_cash_reserve_fulfilled(conn, pid) is True
            assert (await db.get_active_cash_reserve_plan(conn, "domestic"))["status"] == "FULFILLED"
            assert await db.close_cash_reserve_plan(conn, pid, "COMPLETED") is True
            assert await db.get_active_cash_reserve_plan(conn, "domestic") is None
        finally:
            await conn.close()

    asyncio.run(run())


def test_ai_rebalance_guard_respects_max_total_weight_pct():
    res_block = ai_rebalance_guard.validate_proposal(
        proposed_weights={"005930": 0.45, "365780": 0.40},
        active_weights={"005930": 0.45, "365780": 0.40},
        adds=[], removes=[],
        max_turnover_pct=0.30, max_weight_delta_pct=0.20,
        max_symbols_added=2, max_symbols_removed=2,
        min_symbol_weight_pct=0.05, max_symbol_weight_pct=0.60,
        max_portfolio_symbols=10,
        max_total_weight_pct=0.72,  # 30% 현금 유보 (+2% 허용오차)
    )
    assert not res_block.ok
    assert "현금 유보" in res_block.reason

    res_ok = ai_rebalance_guard.validate_proposal(
        proposed_weights={"005930": 0.35, "365780": 0.35},
        active_weights={"005930": 0.45, "365780": 0.40},
        adds=[], removes=[],
        max_turnover_pct=0.30, max_weight_delta_pct=0.20,
        max_symbols_added=2, max_symbols_removed=2,
        min_symbol_weight_pct=0.05, max_symbol_weight_pct=0.60,
        max_portfolio_symbols=10,
        max_total_weight_pct=0.72,
    )
    assert res_ok.ok


def test_us_rebalancer_blocks_buys_and_sgov_parking_during_active_reserve(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "US_PARK_IDLE_CASH_IN_SGOV", True)

    nvda = us_rebalance.USPositionStatus(
        symbol="NVDA", name="NVDA", exchange="NASD", qty=5, avg_price=100.0,
        current_price=120.0, eval_value_usd=600.0, pnl_pct=20.0,
        current_weight=0.30, target_weight=0.50, drift_pct=-0.20, status="DEFICIT",
    )
    sgov = us_rebalance.USPositionStatus(
        symbol="SGOV", name="SGOV", exchange="NYSE", qty=12, avg_price=100.0,
        current_price=100.0, eval_value_usd=1200.0, pnl_pct=0.0,
        current_weight=0.60, target_weight=0.50, drift_pct=0.10, status="OVERWEIGHT",
    )
    fake_drift = {
        "total_equity_usd": 2000.0,
        "available_usd": 200.0,
        "inflow_detected_usd": 0.0,
        "band_pct": 0.05,
        "positions": [nvda, sgov],
        "excess_positions": [sgov],
        "deficit_positions": [nvda],
        "target_weight_warning": None,
        "managed": False,
        "cash_reserve_plan": {"status": "ACTIVE", "target_cash_amount": 500.0, "currency": "USD"},
    }
    plan = us_rebalance.build_us_rebalance_plan(fake_drift)
    assert all(it.action != "BUY" for it in plan.items)


def test_cash_reserve_fastapi_endpoints_crud_and_preview(monkeypatch):
    import api.main as api_main

    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(
        api_main.kis_domestic,
        "get_balance",
        AsyncMock(return_value={
            "summary": {"nass_amt": "2000000", "dnca_tot_amt": "200000", "prvs_rcdl_excc_amt": "200000"},
            "holdings": [
                {"pdno": "064400", "prdt_name": "LG씨엔에스", "hldg_qty": "5", "pchs_avg_pric": "95000", "prpr": "104000", "evlu_amt": "520000"},
                {"pdno": "365780", "prdt_name": "ACE 국고채10년", "hldg_qty": "10", "pchs_avg_pric": "86000", "prpr": "88000", "evlu_amt": "880000"},
            ],
        }),
    )

    asyncio.run(db.init_db())
    client = TestClient(api_main.app)

    # Preview (no DB mutation)
    prev = client.get("/cash-reserve/preview", params={"target_cash_amount": 600_000, "days_horizon": 5})
    assert prev.status_code == 200
    pdata = prev.json()
    assert pdata["budget"]["shortfall"] == pytest.approx(400_000)
    assert pdata["plans_by_phase"]["FINAL_DEADLINE"]

    # Create
    res_create = client.post("/cash-reserve", json={"target_cash_amount": 600_000, "days_horizon": 5, "note": "테스트"})
    assert res_create.status_code == 200
    pid = res_create.json()["id"]
    assert res_create.json()["status"] == "ACTIVE"

    # Duplicate rejected with 409
    res_dup = client.post("/cash-reserve", json={"target_cash_amount": 300_000, "days_horizon": 3})
    assert res_dup.status_code == 409

    # Status shows active plan
    res_get = client.get("/cash-reserve")
    assert res_get.status_code == 200
    assert res_get.json()["active_plan"]["id"] == pid

    # Cancel releases lock
    res_cancel = client.post(f"/cash-reserve/{pid}/cancel")
    assert res_cancel.status_code == 200
    assert res_cancel.json()["status"] == "CANCELLED"
    assert res_cancel.json()["manual_check_required"] is False
    assert res_cancel.json()["open_orders"]["found"] == 0
    assert client.get("/cash-reserve").json()["active_plan"] is None


def test_reserve_status_transitions():
    assert cr.can_transition_reserve_status("ACTIVE", "FULFILLED") is True
    assert cr.can_transition_reserve_status("ACTIVE", "CANCELLED") is True
    assert cr.can_transition_reserve_status("ACTIVE", "COMPLETED") is False
    assert cr.can_transition_reserve_status("FULFILLED", "COMPLETED") is True
    assert cr.can_transition_reserve_status("FULFILLED", "CANCELLED") is True
    assert cr.can_transition_reserve_status("FULFILLED", "ACTIVE") is False
    for closed in ("COMPLETED", "CANCELLED"):
        for target in ("ACTIVE", "FULFILLED", "COMPLETED", "CANCELLED"):
            assert cr.can_transition_reserve_status(closed, target) is False
    assert cr.can_transition_reserve_status("UNKNOWN", "CANCELLED") is False


def _seed_intent(conn, *, intent_id, cycle_id, symbol, market, side, qty, price, reason, status, odno, created_at=None, exchange_code=None):
    now_ts = created_at or time.time()
    return conn.execute(
        """
        INSERT INTO order_intents(
            intent_id, cycle_id, symbol, market, side, qty, order_type, price,
            reason, status, kis_order_no, client_match_key, created_at, updated_at, exchange_code
        ) VALUES (?, ?, ?, ?, ?, ?, 'limit', ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            intent_id, cycle_id, symbol, market, side, qty, price,
            reason, status, odno, f"cmk-{intent_id}", now_ts, now_ts, exchange_code,
        ),
    )


def test_cancel_open_orders_domestic_selective_and_ledger(monkeypatch):
    from core import kis_domestic, order_manager
    from core.kis_common import KisApiError

    async def _run(ledger_enabled: bool):
        monkeypatch.setattr(settings, "ORDER_LEDGER_ENABLED", ledger_enabled)
        monkeypatch.setattr(settings, "BROKER", "kis")
        await db.init_db()
        conn = await db.get_connection()
        try:
            await conn.execute("DELETE FROM order_events")
            await conn.execute("DELETE FROM order_intents")
            await conn.commit()
            cid = await db.new_cycle(conn)
            await _seed_intent(
                conn, intent_id="i-cr-ok", cycle_id=cid, symbol="005930",
                market="domestic", side="sell", qty=5, price=70000,
                reason="cash_reserve_liquidation", status="SUBMITTED", odno="000101",
            )
            await _seed_intent(
                conn, intent_id="i-cr-closed", cycle_id=cid, symbol="000660",
                market="domestic", side="sell", qty=2, price=150000,
                reason="cash_reserve_urgent", status="SUBMITTED", odno="000102",
            )
            await _seed_intent(
                conn, intent_id="i-cr-fail", cycle_id=cid, symbol="035420",
                market="domestic", side="sell", qty=1, price=200000,
                reason="cash_reserve_liquidation", status="PARTIALLY_FILLED", odno="000103",
            )
            await _seed_intent(
                conn, intent_id="i-normal", cycle_id=cid, symbol="365780",
                market="domestic", side="sell", qty=10, price=88000,
                reason="REBALANCE_TRIM", status="SUBMITTED", odno="000199",
            )
            await conn.commit()

            monkeypatch.setattr(
                kis_domestic,
                "get_cancelable_orders",
                AsyncMock(return_value=[
                    {"odno": "000101", "pdno": "005930", "ord_gno_brno": "91252", "psbl_qty": "5", "excg_id_dvsn_cd": "KRX"},
                    {"odno": "000103", "pdno": "035420", "ord_gno_brno": "91252", "psbl_qty": "1", "excg_id_dvsn_cd": "KRX"},
                    {"odno": "000199", "pdno": "365780", "ord_gno_brno": "91252", "psbl_qty": "10", "excg_id_dvsn_cd": "KRX"},
                ]),
            )

            async def _fake_cancel(client, symbol, orgno, odno, *, excg_id_dvsn_cd="KRX"):
                if odno == "000103":
                    raise KisApiError("ERR", "장 마감 취소 불가", raw={})
                return {"ODNO": "900101"}

            cancel_mock = AsyncMock(side_effect=_fake_cancel)
            monkeypatch.setattr(kis_domestic, "cancel_order", cancel_mock)

            res = await order_manager.cancel_open_orders_by_reasons(
                MagicMock(), conn, market="domestic", reasons=cr.RESERVE_SELL_REASONS, is_meritz=False,
            )
            assert res["found"] == 3
            assert [x["intent_id"] for x in res["cancelled"]] == ["i-cr-ok"]
            assert [x["intent_id"] for x in res["already_closed"]] == ["i-cr-closed"]
            assert [x["intent_id"] for x in res["failed"]] == ["i-cr-fail"]
            assert res["broker_query_error"] is None
            # 일반 리밸런싱 주문(000199)은 취소 호출되지 않아야 함
            called_odnos = [call.args[3] for call in cancel_mock.await_args_list]
            assert "000199" not in called_odnos

            cur = await conn.execute("SELECT intent_id, status FROM order_intents")
            statuses = {r["intent_id"]: r["status"] for r in await cur.fetchall()}
            assert statuses["i-normal"] == "SUBMITTED"
            assert statuses["i-cr-closed"] == "SUBMITTED"
            if ledger_enabled:
                assert statuses["i-cr-ok"] == "UNKNOWN"
                cur_ev = await conn.execute(
                    "SELECT kind, order_no FROM order_events WHERE intent_id='i-cr-ok'"
                )
                evs = [dict(r) for r in await cur_ev.fetchall()]
                assert any(e["kind"] == "CANCEL_ACK" and e["order_no"] == "900101" for e in evs)
            else:
                assert statuses["i-cr-ok"] == "CANCELLED"
        finally:
            await conn.close()

    asyncio.run(_run(False))
    asyncio.run(_run(True))


def test_cancel_open_orders_overseas_selective(monkeypatch):
    from core import meritz_overseas, order_manager
    from core.ledger.model import trading_day
    from core.meritz_client import MeritzApiError

    async def _run():
        monkeypatch.setattr(settings, "ORDER_LEDGER_ENABLED", False)
        monkeypatch.setattr(settings, "BROKER", "meritz")
        monkeypatch.setattr(settings, "SHADOW_MODE", False)
        await db.init_db()
        conn = await db.get_connection()
        try:
            ts = time.time()
            day = trading_day(ts, "overseas")
            cid = await db.new_cycle(conn)
            await _seed_intent(
                conn, intent_id="u-ok", cycle_id=cid, symbol="SGOV",
                market="overseas", side="sell", qty=3, price=100.5,
                reason="cash_reserve_urgent", status="SUBMITTED", odno="5001",
                created_at=ts, exchange_code="AMEX",
            )
            await _seed_intent(
                conn, intent_id="u-closed", cycle_id=cid, symbol="AAPL",
                market="overseas", side="sell", qty=1, price=200.0,
                reason="cash_reserve_liquidation", status="SUBMITTED", odno="5002",
                created_at=ts, exchange_code="NASD",
            )
            await _seed_intent(
                conn, intent_id="u-fail", cycle_id=cid, symbol="MSFT",
                market="overseas", side="sell", qty=1, price=420.0,
                reason="cash_reserve_liquidation", status="SUBMITTED", odno="5003",
                created_at=ts, exchange_code="NASD",
            )
            await _seed_intent(
                conn, intent_id="u-normal", cycle_id=cid, symbol="NVDA",
                market="overseas", side="sell", qty=1, price=130.0,
                reason="REBALANCE_TRIM", status="SUBMITTED", odno="5099",
                created_at=ts, exchange_code="NASD",
            )
            await conn.commit()

            monkeypatch.setattr(
                meritz_overseas,
                "get_ccnl",
                AsyncMock(return_value=[
                    {"odno": "5001", "pdno": "SGOV", "ord_dt": day, "nccs_qty": "3", "orgl_oder_no": ""},
                    {"odno": "5003", "pdno": "MSFT", "ord_dt": day, "nccs_qty": "1", "orgl_oder_no": ""},
                    {"odno": "5099", "pdno": "NVDA", "ord_dt": day, "nccs_qty": "1", "orgl_oder_no": ""},
                ]),
            )

            async def _fake_us_cancel(client, excg, sym, odno, qty, price=0.0, oder_date="", shadow=None):
                if odno == "5003":
                    raise MeritzApiError(rsp_cd="E01", message="취소 거절", raw={})
                return {"ODNO": "C5001"}

            cancel_mock = AsyncMock(side_effect=_fake_us_cancel)
            monkeypatch.setattr(meritz_overseas, "cancel_order", cancel_mock)

            res = await order_manager.cancel_open_orders_by_reasons(
                MagicMock(), conn, market="overseas", reasons=cr.RESERVE_SELL_REASONS, is_meritz=True,
            )
            assert res["found"] == 3
            assert [x["intent_id"] for x in res["cancelled"]] == ["u-ok"]
            assert [x["intent_id"] for x in res["already_closed"]] == ["u-closed"]
            assert [x["intent_id"] for x in res["failed"]] == ["u-fail"]
            assert res["broker_query_error"] is None
            assert all(call.args[3] != "5099" for call in cancel_mock.await_args_list)
        finally:
            await conn.close()

    asyncio.run(_run())


def test_cash_reserve_cancel_and_complete_api_contracts(monkeypatch):
    import api.main as api_main
    from core.kis_common import KisApiError

    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "ORDER_LEDGER_ENABLED", False)
    monkeypatch.setattr(api_main.engine, "is_meritz", False, raising=False)
    monkeypatch.setattr(api_main.engine, "client", MagicMock(), raising=False)
    monkeypatch.setattr(
        api_main.kis_domestic,
        "get_balance",
        AsyncMock(return_value={
            "summary": {"nass_amt": "2000000", "dnca_tot_amt": "200000", "prvs_rcdl_excc_amt": "200000"},
            "holdings": [
                {"pdno": "064400", "prdt_name": "LG씨엔에스", "hldg_qty": "5", "pchs_avg_pric": "95000", "prpr": "104000", "evlu_amt": "520000"},
            ],
        }),
    )

    asyncio.run(db.init_db())
    client = TestClient(api_main.app)

    # 1) 없는 ID -> 404
    assert client.post("/cash-reserve/99999/complete").status_code == 404
    assert client.post("/cash-reserve/99999/cancel").status_code == 404

    # 2) ACTIVE 계획에 /complete -> 409
    pid = client.post("/cash-reserve", json={"target_cash_amount": 600_000, "days_horizon": 5}).json()["id"]
    assert client.post(f"/cash-reserve/{pid}/complete").status_code == 409

    # 3) FULFILLED 전환 후 /complete -> 200, 재호출 -> 409
    async def _fulfill(plan_id):
        conn = await db.get_connection()
        try:
            await db.mark_cash_reserve_fulfilled(conn, plan_id)
        finally:
            await conn.close()

    asyncio.run(_fulfill(pid))
    assert client.post(f"/cash-reserve/{pid}/complete").status_code == 200
    assert client.post(f"/cash-reserve/{pid}/complete").status_code == 409

    # 4) ACTIVE 계획 + 현금확보 미체결 1건 + 일반 매도 1건 -> GET 노출 & /cancel 선택 취소
    pid2 = client.post("/cash-reserve", json={"target_cash_amount": 600_000, "days_horizon": 5}).json()["id"]

    async def _seed_orders():
        conn = await db.get_connection()
        try:
            await conn.execute("DELETE FROM order_events")
            await conn.execute("DELETE FROM order_intents")
            await conn.commit()
            cid = await db.new_cycle(conn)
            await _seed_intent(
                conn, intent_id="api-cr-1", cycle_id=cid, symbol="064400",
                market="domestic", side="sell", qty=2, price=104000,
                reason="cash_reserve_liquidation", status="SUBMITTED", odno="007001",
            )
            await _seed_intent(
                conn, intent_id="api-norm-1", cycle_id=cid, symbol="005930",
                market="domestic", side="sell", qty=1, price=70000,
                reason="REBALANCE_TRIM", status="SUBMITTED", odno="007099",
            )
            await conn.commit()
        finally:
            await conn.close()

    asyncio.run(_seed_orders())
    status_data = client.get("/cash-reserve").json()
    assert [o["intent_id"] for o in status_data["open_reserve_orders"]] == ["api-cr-1"]

    monkeypatch.setattr(
        api_main.kis_domestic,
        "get_cancelable_orders",
        AsyncMock(return_value=[
            {"odno": "007001", "pdno": "064400", "ord_gno_brno": "91252", "psbl_qty": "2", "excg_id_dvsn_cd": "KRX"},
            {"odno": "007099", "pdno": "005930", "ord_gno_brno": "91252", "psbl_qty": "1", "excg_id_dvsn_cd": "KRX"},
        ]),
    )
    cancel_mock = AsyncMock(return_value={"ODNO": "907001"})
    monkeypatch.setattr(api_main.kis_domestic, "cancel_order", cancel_mock)

    res_cancel = client.post(f"/cash-reserve/{pid2}/cancel")
    assert res_cancel.status_code == 200
    body = res_cancel.json()
    assert body["status"] == "CANCELLED"
    assert body["manual_check_required"] is False
    assert [x["intent_id"] for x in body["open_orders"]["cancelled"]] == ["api-cr-1"]
    assert all(call.args[3] != "007099" for call in cancel_mock.await_args_list)
    assert client.post(f"/cash-reserve/{pid2}/cancel").status_code == 409

    # 5) 브로커 취소 실패 시에도 DB는 CANCELLED 유지 + manual_check_required=True
    pid3 = client.post("/cash-reserve", json={"target_cash_amount": 600_000, "days_horizon": 5}).json()["id"]

    async def _seed_fail_order():
        conn = await db.get_connection()
        try:
            await conn.execute("DELETE FROM order_events")
            await conn.execute("DELETE FROM order_intents")
            await conn.commit()
            cid = await db.new_cycle(conn)
            await _seed_intent(
                conn, intent_id="api-cr-fail", cycle_id=cid, symbol="064400",
                market="domestic", side="sell", qty=1, price=104000,
                reason="cash_reserve_urgent", status="SUBMITTED", odno="007002",
            )
            await conn.commit()
        finally:
            await conn.close()

    asyncio.run(_seed_fail_order())
    monkeypatch.setattr(
        api_main.kis_domestic,
        "get_cancelable_orders",
        AsyncMock(return_value=[
            {"odno": "007002", "pdno": "064400", "ord_gno_brno": "91252", "psbl_qty": "1", "excg_id_dvsn_cd": "KRX"},
        ]),
    )
    monkeypatch.setattr(
        api_main.kis_domestic,
        "cancel_order",
        AsyncMock(side_effect=KisApiError("ERR", "통신 오류", raw={})),
    )
    res_fail = client.post(f"/cash-reserve/{pid3}/cancel")
    assert res_fail.status_code == 200
    fbody = res_fail.json()
    assert fbody["status"] == "CANCELLED"
    assert fbody["manual_check_required"] is True
    assert len(fbody["open_orders"]["failed"]) == 1
    assert client.get("/cash-reserve").json()["active_plan"] is None


def test_engine_cash_reserve_pass_aborts_when_cancelled_mid_cycle(monkeypatch):
    from core import engine as engine_mod

    async def _run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            pid = await db.create_cash_reserve_plan(
                conn,
                market="domestic",
                currency="KRW",
                target_cash_amount=600_000.0,
                sell_by_date="2027-01-05",
                withdraw_date="2027-01-07",
                status="ACTIVE",
            )
            await db.close_cash_reserve_plan(conn, pid, "CANCELLED")

            eng = engine_mod.TradingEngine()
            eng.conn = conn
            eng.is_meritz = False
            eng.client = MagicMock()
            eng.risk = MagicMock()
            eng.risk.is_kill_switch_active = AsyncMock(return_value=False)
            eng.risk.get_max_order_notional = MagicMock(return_value=None)
            eng._cycle_reserve_plan = cr.CashReservePlan(
                id=pid, market="domestic", currency="KRW", target_cash_amount=600_000.0,
                sell_by_date="2027-01-05", withdraw_date="2027-01-07",
                status="ACTIVE", created_at=time.time(),
            )
            eng._cycle_reserve_budget = cr.ReserveBudget(
                total_equity=2_000_000.0, settled_cash=200_000.0, d0_cash=200_000.0,
                pending_sell_notional=0.0, reserved_cash=600_000.0, shortfall=400_000.0,
                free_buy_cash=0.0, investable_equity=1_400_000.0, max_invested_weight=0.7,
                is_fulfilled=False,
            )
            eng._cycle_reserve_candidates = [
                cr.HoldingCandidate(
                    symbol="064400", name="LG씨엔에스", qty=5, price=104_000, avg_price=95_000,
                    current_weight=0.26, target_weight=0.10, combined_dir="SELL",
                )
            ]
            send_mock = AsyncMock()
            monkeypatch.setattr(engine_mod, "guarded_send", send_mock)
            monkeypatch.setattr(engine_mod, "_is_krx_open_now", lambda: True)
            monkeypatch.setattr(
                engine_mod.kis_domestic,
                "get_sellable_qty",
                AsyncMock(return_value={"ord_psbl_qty": "5"}),
            )
            cid = await db.new_cycle(conn)
            await eng._run_cash_reserve_pass(
                cycle_id=cid,
                total_equity=2_000_000.0,
                holdings_by_symbol={"064400": {"hldg_qty": "5", "ord_psbl_qty": "5"}},
            )
            assert send_mock.await_count == 0
        finally:
            await conn.close()

    asyncio.run(_run())


def test_overseas_cash_reserve_pass_sgov_backfill_usd_cap_and_pending_deduction(monkeypatch):
    from core import engine as engine_mod

    async def _run():
        monkeypatch.setattr(settings, "BROKER", "meritz")
        monkeypatch.setattr(settings, "SHADOW_MODE", True)
        monkeypatch.setattr(settings, "EXECUTION_MODE", "active")
        monkeypatch.setattr(settings, "MAX_ORDER_NOTIONAL_USD", 500.0)
        monkeypatch.setattr(settings, "MAX_ORDER_NOTIONAL_KRW", 1_000_000.0)
        await db.init_db()
        conn = await db.get_connection()
        try:
            pid = await db.create_cash_reserve_plan(
                conn,
                market="overseas",
                currency="USD",
                target_cash_amount=600.0,
                sell_by_date="2027-01-05",
                withdraw_date="2027-01-06",
                status="ACTIVE",
            )
            eng = engine_mod.TradingEngine()
            eng.conn = conn
            eng.is_meritz = True
            eng.client = MagicMock()
            eng.risk = engine_mod.RiskManager(conn)
            eng.risk.is_kill_switch_active = AsyncMock(return_value=False)
            eng._cycle_reserve_plan = cr.CashReservePlan(
                id=pid, market="overseas", currency="USD", target_cash_amount=600.0,
                sell_by_date="2027-01-05", withdraw_date="2027-01-06",
                status="ACTIVE", created_at=time.time(),
            )
            eng._cycle_reserve_budget = cr.ReserveBudget(
                total_equity=2_000.0, settled_cash=100.0, d0_cash=100.0,
                pending_sell_notional=0.0, reserved_cash=600.0, shortfall=500.0,
                free_buy_cash=0.0, investable_equity=1_400.0, max_invested_weight=0.7,
                is_fulfilled=False,
            )
            # SGOV는 조기 return으로 _cycle_reserve_candidates에서 빠졌다고 가정 -> 보충되어야 함
            eng._cycle_reserve_candidates = []
            send_mock = AsyncMock(return_value={"ODNO": "SHADOW_US_1"})
            monkeypatch.setattr(engine_mod, "guarded_send", send_mock)
            monkeypatch.setattr(engine_mod, "_is_us_market_open_now", lambda: True)

            cid = await db.new_cycle(conn)
            await eng._run_cash_reserve_pass(
                cycle_id=cid,
                total_equity=2_000.0,
                holdings_by_symbol={
                    "SGOV": {
                        "cblc_qty13": "10",
                        "ord_psbl_qty1": "10",
                        "ovrs_now_pric1": "100.0",
                        "avg_unpr3": "100.0",
                        "ovrs_excg_cd": "AMEX",
                    }
                },
                active_weights={"SGOV": 0.4},
            )
            assert send_mock.await_count == 1
            # OPPORTUNISTIC 단계 분할 매도 + USD 상한($500) 이내로 정상 주문
            sent_qty = send_mock.await_args.args[7]
            assert 1 <= sent_qty <= 5

            # 동일 사이클에 PENDING 매도가 이미 부족액을 해소하면 재차 호출 시 추가 매도 0건
            cid2 = await db.new_cycle(conn)
            await _seed_intent(
                conn, intent_id="pending-us-sell", cycle_id=cid2, symbol="AAPL",
                market="overseas", side="sell", qty=5, price=100.0,
                reason="REBALANCE_TRIM", status="PENDING", odno="P9001",
            )
            await conn.commit()
            assert await db.get_pending_sell_notional(conn, market="overseas") == pytest.approx(500.0)
            send_mock.reset_mock()
            await eng._run_cash_reserve_pass(
                cycle_id=cid2,
                total_equity=2_000.0,
                holdings_by_symbol={
                    "SGOV": {
                        "cblc_qty13": "10",
                        "ord_psbl_qty1": "10",
                        "ovrs_now_pric1": "100.0",
                        "avg_unpr3": "100.0",
                        "ovrs_excg_cd": "AMEX",
                    }
                },
                active_weights={"SGOV": 0.4},
            )
            assert send_mock.await_count == 0
        finally:
            await conn.close()

    asyncio.run(_run())


def test_phase1_guard_capacity_fail_closed_and_meritz_symbol_norm():
    from core import ai_rebalance_guard, meritz_overseas, rebalance_policy

    # 1) 암묵 weights=0 제거 차단 + 입력 dict 비변이
    active = {"AAA": 0.08, "BBB": 0.50}
    proposed = {"AAA": 0.001, "BBB": 0.50}
    res_hold = ai_rebalance_guard.validate_proposal(
        proposed,
        active,
        adds=[],
        removes=[],
        min_symbol_weight_pct=0.05,
        max_symbol_weight_pct=0.60,
        max_turnover_pct=0.50,
        max_weight_delta_pct=0.20,
        max_portfolio_symbols=5,
        max_symbols_added=1,
        max_symbols_removed=1,
        holding_days={"AAA": 1.0},
        min_hold_days=5,
    )
    assert res_hold.ok is False
    assert "최소 보유기간" in res_hold.reason
    assert proposed["AAA"] == pytest.approx(0.001)  # 비변이 확인

    res_cap = ai_rebalance_guard.validate_proposal(
        {"AAA": 0.0, "BBB": 0.0},
        {"AAA": 0.08, "BBB": 0.08},
        adds=[],
        removes=[],
        min_symbol_weight_pct=0.05,
        max_symbol_weight_pct=0.60,
        max_turnover_pct=0.50,
        max_weight_delta_pct=0.20,
        max_portfolio_symbols=5,
        max_symbols_added=1,
        max_symbols_removed=1,
    )
    assert res_cap.ok is False
    assert "제외 종목 수 상한" in res_cap.reason

    # 2) capacity=None -> DISCOVERY fail-closed
    gate = rebalance_policy.evaluate_trigger_gate(
        kind="DISCOVERY",
        consolidation_mode="weekly_pre_market",
        capacity=None,
        require_open_slot_for_discovery=True,
        has_matured_candidate=True,
    )
    assert gate.allowed is False

    # 3) BRK.B 보존, AAPL.US 접미사 제거
    assert meritz_overseas._normalize_overseas_symbol("BRK.B") == "BRK.B"
    assert meritz_overseas._normalize_overseas_symbol("BF.B") == "BF.B"
    assert meritz_overseas._normalize_overseas_symbol("AAPL.US") == "AAPL"
    assert meritz_overseas._normalize_overseas_symbol("MSFT.NASD") == "MSFT"
