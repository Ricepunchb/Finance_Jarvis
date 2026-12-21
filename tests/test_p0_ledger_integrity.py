"""P0 원장·거래소 조회·양방향 EOD 확정/잠정 게이트·실행 텔레메트리 통합 테스트."""
import asyncio
from datetime import datetime
from decimal import Decimal
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import analytics, db, kis_domestic, order_manager, order_safety
from core.config import settings
from core.ledger.model import trading_day, zone
from core.ledger.reconcile import audit_day, audit_eod_bidirectional
from core.us_market.rebalance import USRebalanceItem, USRebalancePlan, execute_us_rebalance_plan
from scripts.reconstruct_ledger import analyze_database


def _run(coro):
    return asyncio.run(coro)


def test_kis_daily_ccld_uses_all_exchange_on_real_and_tracks_pages(monkeypatch):
    monkeypatch.setattr(settings, "IS_MOCK", False)
    calls = []

    class FakeClient:
        async def request(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {
                    "rt_cd": "0",
                    "output1": [{"odno": "001", "pdno": "005930", "excg_id_dvsn_cd": "SOR"}],
                    "ctx_area_fk100": "FK1",
                    "ctx_area_nk100": "NK1",
                    "_resp_headers": {"tr_cont": "M"},
                }
            return {
                "rt_cd": "0",
                "output1": [{"odno": "002", "pdno": "034230", "excg_id_dvsn_cd": "KRX"}],
                "ctx_area_fk100": "",
                "ctx_area_nk100": "",
                "_resp_headers": {"tr_cont": "D"},
            }

    rows = _run(kis_domestic.get_daily_ccld(FakeClient(), "20261218", "20261218", strict=True))
    assert len(rows) == 2
    assert rows.pages == 2
    assert rows.complete is True
    assert rows.exchange_scope == "ALL"
    assert calls[0]["params"]["EXCG_ID_DVSN_CD"] == "ALL"
    assert calls[1]["params"]["EXCG_ID_DVSN_CD"] == "ALL"


def test_kis_cancel_and_revise_validate_exchange_route():
    sent = []

    class FakeClient:
        async def request(self, **kwargs):
            sent.append(kwargs)
            return {"rt_cd": "0", "output": {"ODNO": "00999"}}

    _run(kis_domestic.cancel_order(FakeClient(), "034230", "91252", "001", excg_id_dvsn_cd="SOR"))
    _run(kis_domestic.revise_order(FakeClient(), "034230", "91252", "001", 12000, excg_id_dvsn_cd="NXT"))
    assert sent[0]["data"]["EXCG_ID_DVSN_CD"] == "SOR"
    assert sent[1]["data"]["EXCG_ID_DVSN_CD"] == "NXT"

    with pytest.raises(ValueError):
        _run(kis_domestic.cancel_order(FakeClient(), "034230", "91252", "001", excg_id_dvsn_cd="INVALID"))
    with pytest.raises(ValueError):
        _run(kis_domestic.revise_order(FakeClient(), "034230", "91252", "001", 12000, excg_id_dvsn_cd=""))


def test_order_manager_routes_sor_and_quarantines_unverified_route(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "IS_MOCK", True)

    async def scenario():
        await db.init_db()
        conn = await db.get_connection()
        try:
            now_ts = time.time()
            c1 = await db.new_cycle(conn)
            iid_sor = await db.create_order_intent(
                conn, c1, "034230", "sell", 10, "limit", 12000.0, "test",
            )
            await db.update_order_intent(conn, iid_sor, status="SUBMITTED", kis_order_no="00010")
            await conn.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now_ts - 1500, iid_sor))

            iid_bad = await db.create_order_intent(
                conn, c1, "005930", "buy", 5, "limit", 70000.0, "test",
            )
            await db.update_order_intent(conn, iid_bad, status="SUBMITTED", kis_order_no="00020")
            await conn.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now_ts - 1500, iid_bad))

            iid_missing = await db.create_order_intent(
                conn, c1, "000660", "buy", 3, "limit", 180000.0, "test",
            )
            await db.update_order_intent(conn, iid_missing, status="SUBMITTED", kis_order_no="00030")
            await conn.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now_ts - 1500, iid_missing))
            await conn.commit()

            cancelable = [
                {"odno": "00010", "pdno": "034230", "psbl_qty": "10", "ord_gno_brno": "91252", "excg_id_dvsn_cd": "SOR"},
                {"odno": "00020", "pdno": "005930", "psbl_qty": "5", "ord_gno_brno": "91252", "excg_id_dvsn_cd": "BOGUS"},
            ]
            cancel_mock = AsyncMock(return_value={"ODNO": "00011"})
            with (
                patch.object(order_manager.kis_domestic, "get_cancelable_orders", AsyncMock(return_value=cancelable)),
                patch.object(order_manager.kis_domestic, "cancel_order", cancel_mock),
            ):
                res = await order_manager.manage_open_orders(
                    MagicMock(), conn, is_meritz=False, now_ts=now_ts, stale_cancel_sec=1200,
                )
            assert res["cancelled"] == 1
            assert cancel_mock.await_args.kwargs["excg_id_dvsn_cd"] == "SOR"

            # 거래소 미확인 종목(005930) 및 누락 미체결 종목(000660)은 UNKNOWN + hold 처리되어 재전송 차단
            st_bad = (await (await conn.execute("SELECT status FROM order_intents WHERE intent_id=?", (iid_bad,))).fetchone())[0]
            st_miss = (await (await conn.execute("SELECT status FROM order_intents WHERE intent_id=?", (iid_missing,))).fetchone())[0]
            assert st_bad == "UNKNOWN"
            assert st_miss == "UNKNOWN"
            holds = {
                (r["symbol"], r["reason"])
                for r in await conn.execute_fetchall("SELECT symbol, reason FROM ledger_holds")
            }
            assert ("005930", "UNVERIFIED_ROUTE") in holds
            assert ("000660", "UNVERIFIED_OPEN_ORDER") in holds
        finally:
            await conn.close()

    _run(scenario())


def test_eod_bidirectional_gate_confirmed_vs_provisional_and_attribution(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "PROFILE_NAME", "real")
    monkeypatch.setattr(settings, "IS_MOCK", False)

    async def scenario():
        await db.init_db()
        conn = await db.get_connection()
        try:
            day = trading_day(time.time(), "domestic")
            c1 = await db.new_cycle(conn)
            iid = await db.create_order_intent(conn, c1, "005930", "buy", 10, "limit", 70000.0, "swing_signal")
            await db.update_order_intent(conn, iid, status="SUBMITTED", kis_order_no="000100")

            raw_rows = [{
                "ord_dt": day, "odno": "000100", "pdno": "005930", "sll_buy_dvsn_cd": "02",
                "ord_qty": "10", "tot_ccld_qty": "10", "tot_ccld_amt": "700000",
                "avg_prvs": "70000", "rmn_qty": "0", "excg_id_dvsn_cd": "SOR",
            }]
            await audit_day(
                conn, "domestic", day, raw_rows,
                stage="close", exchange_scope="ALL", pages=1, complete=True,
            )

            # 1. 기초 명세 미등록 상태 -> PROVISIONAL
            eod1 = await audit_eod_bidirectional(conn, "domestic", day)
            assert eod1["status"] == "PROVISIONAL"
            assert "baseline_statement_unverified" in eod1["reasons"]

            # 2. 기초 명세 등록 후 -> 모든 조건 충족 -> CONFIRMED
            await db.record_baseline_statement(conn, "domestic", day, "005930", 0.0, cash_balance=1_000_000.0)
            eod2 = await audit_eod_bidirectional(
                conn, "domestic", day, expected_cash=300_000, actual_cash=300_000
            )
            assert eod2["status"] == "CONFIRMED", eod2["reasons"]
            assert eod2["replay_idempotent"] is True

            # positions 일치 설정 후 analytics 오버뷰도 CONFIRMED & training 허용 확인
            await db.apply_positions(conn, {"005930": (10.0, 70000.0, "KRW")}, False)
            await conn.commit()
            ov = await analytics.build_overview(conn, client=None, days=7, fetch_prices=False)
            assert ov["data_quality"]["status"] == "CONFIRMED"
            assert ov["data_quality"]["eligible_for_training"] is True
            assert ov["data_quality"]["eligible_for_promotion"] is True

            # 3. 동일 주문 금액 변동(조정 발생) -> Conflict + broker_order_adjustments 기록 -> PROVISIONAL
            bad_rows = [{**raw_rows[0], "tot_ccld_amt": "700002"}]
            await audit_day(conn, "domestic", day, bad_rows, stage="close", exchange_scope="ALL", pages=1, complete=True)
            adj = await conn.execute_fetchall("SELECT * FROM broker_order_adjustments WHERE trading_day=?", (day,))
            assert len(adj) == 1
            assert adj[0]["kind"] == "AMOUNT_CORRECTION"

            eod3 = await audit_eod_bidirectional(conn, "domestic", day)
            assert eod3["status"] == "PROVISIONAL"
            ov2 = await analytics.build_overview(conn, client=None, days=7, fetch_prices=False)
            assert ov2["data_quality"]["status"] == "PROVISIONAL"
            assert ov2["data_quality"]["eligible_for_training"] is False
        finally:
            await conn.close()

    _run(scenario())


def test_legacy_manual_override_excluded_from_agent_realized_and_reconstruct_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "PROFILE_NAME", "meritz")

    async def scenario():
        await db.init_db()
        conn = await db.get_connection()
        try:
            c1 = await db.new_cycle(conn)
            # 과거 수동 동기화 기록 시뮬레이션 (미장 11/30 TSLW 4주 케이스)
            iid = await db.create_order_intent(
                conn, c1, "TSLW", "sell", 4.0, "limit", 25.0, "manual_sync_import",
                market="overseas", sell_basis=20.0,
            )
            await db.update_order_intent(conn, iid, status="FILLED", kis_order_no="SYNC_001")
            await db.record_rest_fill(conn, iid, 4.0, 25.0)
            await conn.execute(
                "INSERT INTO intent_attribution_overrides VALUES(?,?,?,?)",
                (iid, "UNCLASSIFIED", "legacy_manual_sync", time.time()),
            )
            await conn.commit()

            today = datetime.now(zone("overseas")).strftime("%Y-%m-%d")
            realized = await analytics.build_realized(conn, today, today)
            assert realized["agent_pnl_krw"] == 0.0
            assert realized["unclassified_pnl_krw"] == pytest.approx(20.0)
            assert realized["data_quality"]["status"] == "PROVISIONAL"
            assert realized["data_quality"]["eligible_for_promotion"] is False
        finally:
            await conn.close()

        # reconstruct_ledger dry-run이 원본 DB를 변경하지 않고 레거시 수동 후보를 탐지하는지 검증
        db_file = tmp_path / "account.db"
        before_bytes = db_file.read_bytes()
        rep = await analyze_database(db_file, market="overseas", apply_changes=False)
        assert db_file.read_bytes() == before_bytes
        assert rep["mode"] == "DRY_RUN"
        assert len(rep["legacy_manual_candidates"]) == 1
        assert rep["legacy_manual_candidates"][0]["symbol"] == "TSLW"

    _run(scenario())


def test_us_rebalance_records_arrival_price_and_execution_telemetry(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    monkeypatch.setattr(settings, "SHADOW_MODE", True)

    async def scenario():
        await db.init_db()
        conn = await db.get_connection()
        try:
            plan = USRebalancePlan(
                trigger_type="MANUAL",
                status="PROPOSED",
                total_equity_usd=5000.0,
                available_usd=2000.0,
                created_at=time.time() - 3.0,
                items=[
                    USRebalanceItem(
                        symbol="SGOV",
                        exchange="AMEX",
                        action="BUY",
                        qty=5,
                        estimated_price=100.5,
                        estimated_amount_usd=502.5,
                        pre_weight=0.0,
                        post_weight=0.10,
                        reason="test_buy",
                    )
                ],
            )
            res = await execute_us_rebalance_plan(conn, plan, client=None, shadow_mode=True)
            assert res["executed_count"] == 1

            intents = await conn.execute_fetchall("SELECT * FROM order_intents WHERE symbol='SGOV'")
            assert len(intents) == 1
            assert intents[0]["arrival_price"] == pytest.approx(100.5)
            assert intents[0]["execution_style"] == "US_REBALANCE_LIMIT"

            tel = await conn.execute_fetchall(
                "SELECT * FROM execution_telemetry WHERE intent_id=?", (intents[0]["intent_id"],)
            )
            assert len(tel) == 1
            assert tel[0]["decision_price"] == pytest.approx(100.5)
            assert tel[0]["quote_age_sec"] >= 2.0

            # 실제(non-SIM) 주문에 대한 build_execution_quality 집계 검증
            c2 = await db.new_cycle(conn)
            live_iid = await db.create_order_intent(
                conn, c2, "VOO", "buy", 2.0, "limit", 500.0, "test",
                market="overseas", arrival_price=500.0, execution_style="US_REBALANCE_LIMIT",
                decision_quote_ts=time.time() - 1.5,
            )
            await db.update_order_intent(conn, live_iid, status="FILLED", kis_order_no="000777")
            await db.record_rest_fill(conn, live_iid, 2.0, 500.25)
            eq = await analytics.build_execution_quality(conn, days=7)
            assert eq["agent"]["filled_orders"] == 1
            assert eq["agent"]["reference_price_coverage"] == pytest.approx(1.0)
            assert eq["agent"]["avg_implementation_shortfall_bps"] == pytest.approx(5.0)
        finally:
            await conn.close()

    _run(scenario())


def test_kis_ws_stores_aes_key_even_when_ack_header_encrypt_is_N():
    """KIS H0STCNI0 구독 응답은 header.encrypt='N'이어도 output에 key/iv가 담긴다."""
    from base64 import b64encode
    import json as _json
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad
    from core.websocket_client import KISWebSocketClient, _DOMESTIC_CCNL_COLUMNS

    received = []

    async def on_fill(row):
        received.append(row)

    async def noop():
        pass

    async def scenario():
        ws = KISWebSocketClient("TESTID", on_fill=on_fill, on_any_message=noop)
        ws._columns_by_tr_id["H0STCNI0"] = _DOMESTIC_CCNL_COLUMNS
        key = "12345678901234567890123456789012"
        iv = "1234567890123456"
        ack = _json.dumps({
            "header": {"tr_id": "H0STCNI0", "tr_key": "TESTID", "encrypt": "N"},
            "body": {"rt_cd": "0", "msg_cd": "OPSP0000", "msg1": "SUBSCRIBE SUCCESS", "output": {"key": key, "iv": iv}},
        })
        await ws._handle_message(ack)
        assert ws._enc_state["H0STCNI0"] == (key, iv)

        fields = [""] * len(_DOMESTIC_CCNL_COLUMNS)
        fields[_DOMESTIC_CCNL_COLUMNS.index("ODER_NO")] = "0005883000"
        fields[_DOMESTIC_CCNL_COLUMNS.index("STCK_SHRN_ISCD")] = "251970"
        fields[_DOMESTIC_CCNL_COLUMNS.index("CNTG_QTY")] = "2"
        fields[_DOMESTIC_CCNL_COLUMNS.index("CNTG_UNPR")] = "73400"
        fields[_DOMESTIC_CCNL_COLUMNS.index("CNTG_YN")] = "2"
        plain = "^".join(fields).encode("utf-8")
        cipher = AES.new(key.encode("utf-8"), AES.MODE_CBC, iv.encode("utf-8"))
        enc_b64 = b64encode(cipher.encrypt(pad(plain, AES.block_size))).decode("ascii")
        await ws._handle_message(f"1|H0STCNI0|001|{enc_b64}")

        assert len(received) == 1
        assert received[0]["ODER_NO"] == "0005883000"
        assert received[0]["STCK_SHRN_ISCD"] == "251970"
        assert received[0]["CNTG_QTY"] == "2"

    _run(scenario())


def test_kis_client_skips_deprecated_hashkey_by_default_and_on_egw00318(monkeypatch):
    from core.kis_client import AsyncKISClient

    async def scenario():
        client = AsyncKISClient()
        monkeypatch.setattr(client, "issue_token", AsyncMock(return_value="TOK"))
        monkeypatch.setattr(client, "_throttle", AsyncMock())

        calls = []

        class _FakeResp:
            def __init__(self, payload):
                self.status = 200
                self.headers = {}
                self._payload = payload

            async def json(self, content_type=None):
                return self._payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            closed = False

            def post(self, url, **kwargs):
                calls.append(("POST", url))
                return _FakeResp({"msg_cd": "EGW00318", "msg1": "deprecated"})

            def request(self, method, url, **kwargs):
                calls.append((method, url, "hashkey" in (kwargs.get("headers") or {})))
                return _FakeResp({"rt_cd": "0", "output": {"ODNO": "001"}})

        client.session = _FakeSession()

        # 1. 기본값(KIS_USE_HASHKEY=False): /uapi/hashkey 호출 0회
        monkeypatch.setattr(settings, "KIS_USE_HASHKEY", False)
        res = await client.request("POST", "/uapi/domestic-stock/v1/trading/order-cash", "TTTC0012U", data={"PDNO": "005930"})
        assert res["rt_cd"] == "0"
        assert len(calls) == 1 and calls[0][2] is False

        # 2. KIS_USE_HASHKEY=True여도 EGW00318 수신 시 재시도 없이 1회 후 즉시 영구 생략
        calls.clear()
        monkeypatch.setattr(settings, "KIS_USE_HASHKEY", True)
        await client.request("POST", "/uapi/domestic-stock/v1/trading/order-cash", "TTTC0012U", data={"PDNO": "005930"})
        await client.request("POST", "/uapi/domestic-stock/v1/trading/order-cash", "TTTC0012U", data={"PDNO": "005930"})
        hashkey_calls = [c for c in calls if "/uapi/hashkey" in c[1]]
        assert len(hashkey_calls) == 1
        assert client._hashkey_deprecated is True

    _run(scenario())
