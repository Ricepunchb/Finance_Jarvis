"""Agile 종목 발굴 ↔ 저주파 리밸런싱 비결합(Decoupling) 검증 테스트.

검증 범위:
1. 주말/휴장일 KRX 거래일 정규화 (`last_krx_trading_day`)
2. 다일 숙성도 순수 도메인 (`discovery_conviction`) — 1일 반짝 vs 2일+ 지속, 콜드스타트
3. `discovery_score_history` UPSERT 및 보관기간 자동 정리 (`db.record_discovery_scores`)
4. 비대칭 2-트랙 정책 (`rebalance_policy`) — 만석 보류, 미숙성 보류, 여유슬롯+숙성 허용, DEFENSE 우회
5. 방어 트랙 실행이 주간 정기 타이머(`ai_rebalance_last_scheduled_run_at`)를 밀지 않음
6. 보수적 B안: DEFENSE 트랙 호출 시 `candidate_pool=[]` 및 `max_symbols_added=0`
"""
import asyncio
from datetime import date, datetime
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import (
    db,
    discovery,
    discovery_conviction as conv,
    portfolio_agent,
    portfolio_scheduler,
    rebalance_policy as rp,
)
from core.config import settings
from core.utils.krx_calendar import KST, last_krx_trading_day


def test_last_krx_trading_day_normalizes_weekend_and_holiday():
    # 2026-12-18(금) 정상 거래일, 12-19(토)·12-20(일)은 직전 금요일로 귀속
    assert last_krx_trading_day(date(2026, 12, 18)) == date(2026, 12, 18)
    assert last_krx_trading_day(date(2026, 12, 19)) == date(2026, 12, 18)
    assert last_krx_trading_day(date(2026, 12, 20)) == date(2026, 12, 18)
    # 2026-12-25(성탄절 휴장) -> 2026-12-24(목)
    assert last_krx_trading_day(date(2026, 12, 25)) == date(2026, 12, 24)
    assert last_krx_trading_day(date(2026, 12, 26)) == date(2026, 12, 24)


def test_conviction_separates_flash_hype_from_persistent_leader():
    cfg = conv.ConvictionConfig(
        window_days=5,
        half_life_days=2.5,
        min_appearance_days=2,
        min_valid_score=0.35,
        unmatured_floor=0.65,
    )
    history = [
        # 최신 거래일(2026-12-21): 반짝 종목 FLASH(0.65) vs 지속 종목 LEAD(0.54)
        {"symbol": "FLASH", "scored_date": "2026-12-21", "score": 0.65},
        {"symbol": "LEAD", "scored_date": "2026-12-21", "score": 0.54},
        # 직전 거래일(2026-12-18): LEAD만 존재
        {"symbol": "LEAD", "scored_date": "2026-12-18", "score": 0.52},
        # 그 전 거래일(2026-12-17): LEAD만 존재
        {"symbol": "LEAD", "scored_date": "2026-12-17", "score": 0.50},
    ]
    cmap = conv.compute_conviction_map(history, config=cfg)

    assert cmap["FLASH"].is_matured is False
    assert cmap["FLASH"].appearance_days == 1
    assert cmap["FLASH"].streak_days == 1
    assert cmap["FLASH"].cold_start is False

    assert cmap["LEAD"].is_matured is True
    assert cmap["LEAD"].appearance_days == 3
    assert cmap["LEAD"].streak_days == 3
    assert cmap["LEAD"].score_trend == pytest.approx(0.02)

    entries = [
        {"symbol": "FLASH", "score": 0.65, "name": "반짝"},
        {"symbol": "LEAD", "score": 0.54, "name": "지속"},
        {"symbol": "NEWBY", "score": 0.60, "name": "신규1일차"},
    ]
    enriched = conv.apply_conviction_to_entries(entries, cmap, config=cfg)
    by_sym = {e["symbol"]: e for e in enriched}

    # 원본 entries는 변형되지 않아야 함
    assert entries[0]["score"] == 0.65
    # 숙성된 LEAD가 미숙성 FLASH보다 근소한 차이 이상 또는 숙성 상태/랭크에서 확실히 우위
    assert by_sym["LEAD"]["is_matured"] is True
    assert by_sym["FLASH"]["is_matured"] is False
    assert by_sym["NEWBY"]["is_matured"] is False
    assert by_sym["LEAD"]["score"] > by_sym["NEWBY"]["score"]
    # FLASH(0.65 * (0.65 + 0.35*0.5) = 0.5363) vs LEAD(~0.5236): is_matured 게이트가 단독 트리거 차단
    assert by_sym["FLASH"]["persistence_score"] == pytest.approx(0.65 * 0.825, abs=1e-3)
    assert by_sym["FLASH"]["raw_score"] == 0.65


def test_conviction_cold_start_graceful_fallback():
    cfg = conv.ConvictionConfig(window_days=5, min_appearance_days=2)
    # 이력이 1거래일뿐이면 cold_start=True로 후보가 모두 죽지 않게 보호
    one_day = [{"symbol": "AAA", "scored_date": "2026-12-21", "score": 0.55}]
    cmap = conv.compute_conviction_map(one_day, config=cfg)
    assert cmap["AAA"].cold_start is True
    assert cmap["AAA"].is_matured is True
    assert cmap["AAA"].persistence_score == pytest.approx(0.55)

    # 이력이 완전히 비어 있어도 안전 폴백
    empty_enriched = conv.apply_conviction_to_entries(
        [{"symbol": "AAA", "score": 0.55}], {}, config=cfg
    )
    assert empty_enriched[0]["is_matured"] is True
    assert empty_enriched[0]["score"] == pytest.approx(0.55)


def test_db_record_discovery_scores_upserts_and_prunes():
    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            # 오래된 기록(40일 전)과 같은 거래일 중복 스캔 테스트
            await db.record_discovery_scores(
                conn,
                [{"symbol": "OLD", "score": 0.50, "angle": "value"}],
                scored_date="2026-11-01",
                retention_days=30,
            )
            await db.record_discovery_scores(
                conn,
                [{"symbol": "AAA", "score": 0.42, "angle": "early", "last_close": 10000}],
                scored_date="2026-12-21",
                retention_days=30,
                recorded_at=100.0,
            )
            # 같은 거래일(2026-12-21) 오후 재스캔 -> 행 수 늘지 않고 최신 점수로 UPSERT
            await db.record_discovery_scores(
                conn,
                [{"symbol": "AAA", "score": 0.58, "angle": "momentum", "last_close": 10500}],
                scored_date="2026-12-21",
                retention_days=30,
                recorded_at=200.0,
            )
            rows = await db.load_discovery_score_history(conn, lookback_dates=10)
            assert len(rows) == 1
            assert rows[0]["symbol"] == "AAA"
            assert rows[0]["score"] == pytest.approx(0.58)
            assert rows[0]["angle"] == "momentum"
            assert rows[0]["last_close"] == pytest.approx(10500.0)
        finally:
            await conn.close()

    asyncio.run(run())


def test_rebalance_policy_two_track_and_capacity_gate():
    full_cap = rp.PortfolioCapacity(
        active_symbol_count=8, max_symbols=8, cash_ratio=0.10, min_slot_weight=0.05
    )
    low_cash_cap = rp.PortfolioCapacity(
        active_symbol_count=6, max_symbols=8, cash_ratio=0.02, min_slot_weight=0.05
    )
    open_cap = rp.PortfolioCapacity(
        active_symbol_count=6, max_symbols=8, cash_ratio=0.15, min_slot_weight=0.05
    )

    # 만석 계좌에서는 DISCOVERY 단독 트리거 보류
    g_full = rp.evaluate_trigger_gate(
        kind="DISCOVERY",
        consolidation_mode="weekly_pre_market",
        capacity=full_cap,
        require_open_slot_for_discovery=True,
        has_matured_candidate=True,
    )
    assert g_full.allowed is False
    assert g_full.track == "OPPORTUNITY"

    # 빈 슬롯이어도 가용 현금이 부족하면 퇴출이 필요하므로 보류
    g_cash = rp.evaluate_trigger_gate(
        kind="DISCOVERY",
        consolidation_mode="weekly_pre_market",
        capacity=low_cash_cap,
        require_open_slot_for_discovery=True,
        has_matured_candidate=True,
    )
    assert g_cash.allowed is False

    # 여유 슬롯+현금이 있어도 미숙성(1일) 후보만 있으면 보류
    g_unmat = rp.evaluate_trigger_gate(
        kind="DISCOVERY",
        consolidation_mode="weekly_pre_market",
        capacity=open_cap,
        require_open_slot_for_discovery=True,
        has_matured_candidate=False,
    )
    assert g_unmat.allowed is False

    # 여유 슬롯 + 가용 현금 + 숙성 후보 -> 허용
    g_ok = rp.evaluate_trigger_gate(
        kind="DISCOVERY",
        consolidation_mode="weekly_pre_market",
        capacity=open_cap,
        require_open_slot_for_discovery=True,
        has_matured_candidate=True,
    )
    assert g_ok.allowed is True

    # DEFENSE 트랙은 만석 여부·주간 모드와 무관하게 허용
    for def_kind in ("WAR_ROOM_SHIFT", "NEWS_EVENT", "DRIFT"):
        g_def = rp.evaluate_trigger_gate(
            kind=def_kind,
            consolidation_mode="weekly_pre_market",
            capacity=full_cap,
            has_matured_candidate=False,
        )
        assert g_def.allowed is True
        assert g_def.track == "DEFENSE"
        assert rp.should_expose_discovery_candidates(def_kind, hide_on_defense=True) is False

    assert rp.should_expose_discovery_candidates("SCHEDULED", hide_on_defense=True) is True
    assert rp.should_expose_discovery_candidates("DISCOVERY", hide_on_defense=True) is True


def test_scheduler_weekly_pre_market_allows_defense_without_pushing_schedule(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "AI_REBALANCE_PLAN_CONSOLIDATION_MODE", "weekly_pre_market")
    monkeypatch.setattr(settings, "AI_REBALANCE_PERIODIC_INTERVAL_DAYS", 7)

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            sched = portfolio_scheduler.PortfolioScheduler(client=MagicMock())
            # 2일 전에 정기 리밸런싱이 이미 돌았어도, 거래일 장 전(08:30 KST)이면
            # _within_consolidation_window 자체는 DEFENSE 대응을 위해 열려 있어야 한다.
            two_days_ago = datetime(2026, 12, 19, 8, 30, tzinfo=KST).timestamp()
            await db.set_state(conn, "ai_rebalance_consolidated_at", str(two_days_ago))
            await db.set_state(conn, "ai_rebalance_last_scheduled_run_at", str(two_days_ago))

            mon_pre = datetime(2026, 12, 21, 8, 30, tzinfo=KST)
            assert await sched._within_consolidation_window(conn, now=mon_pre) is True

            # 같은 날 이미 한 번 실행되었으면 중복 차단
            await db.set_state(conn, "ai_rebalance_consolidated_day", "2026-12-21")
            assert await sched._within_consolidation_window(conn, now=mon_pre) is False

            # _periodic_due는 7일 - 0.5일(6.5일) 미만이면 False, 이상이면 True
            assert rp.is_periodic_due(
                now_ts=two_days_ago + 6.0 * 86400,
                last_scheduled_ts=two_days_ago,
                interval_days=7,
                margin_days=0.5,
            ) is False
            assert rp.is_periodic_due(
                now_ts=two_days_ago + 6.6 * 86400,
                last_scheduled_ts=two_days_ago,
                interval_days=7,
                margin_days=0.5,
            ) is True

            # DISCOVERY 트리거가 만석 계좌에서는 차단되고, 빈 슬롯+숙성 후보일 때만 통과하는지 통합 검증
            await db.set_state(conn, "ai_rebalance_consolidated_day", "")
            await db.add_candidate_symbol(conn, "028050", name="삼성E&A", universe_tag="KOSPI_LARGE_CAP")
            await db.record_discovery_scores(
                conn, [{"symbol": "028050", "score": 0.55}], scored_date="2026-12-18"
            )
            await db.record_discovery_scores(
                conn, [{"symbol": "028050", "score": 0.58}], scored_date="2026-12-21"
            )
            await db.set_state(
                conn,
                discovery.STATE_SCORED_CACHE,
                json.dumps({"scored_at": time.time(), "entries": [{"symbol": "028050", "name": "삼성E&A", "score": 0.58}]}),
            )
            await conn.execute(
                "INSERT OR REPLACE INTO active_target_weights(symbol, weight, approved_at, source_proposal_id) "
                "VALUES ('005930', 0.25, 1000, 1), ('000660', 0.25, 1000, 2), "
                "('035420', 0.25, 1000, 3), ('051910', 0.25, 1000, 4)"
            )
            await conn.commit()

            # 총자산 1,000,000원 -> min_position_value 기준 4종목 만석 시나리오
            monkeypatch.setattr(settings, "AI_REBALANCE_MIN_POSITION_VALUE_KRW", 250_000.0)
            monkeypatch.setattr(settings, "AI_REBALANCE_MIN_PORTFOLIO_SYMBOLS_FLOOR", 4)
            monkeypatch.setattr(
                portfolio_scheduler.kis_domestic,
                "get_balance",
                AsyncMock(return_value={"summary": {"nass_amt": "1000000", "dnca_tot_amt": "200000"}}),
            )
            assert await sched._discovery_trigger_detail(conn, mark_triggered=False) is None

            # 총자산 2,000,000원(8슬롯, 활성 4종목, 현금 40%) -> 여유 슬롯 + 숙성 후보로 허용
            monkeypatch.setattr(
                portfolio_scheduler.kis_domestic,
                "get_balance",
                AsyncMock(return_value={"summary": {"nass_amt": "2000000", "dnca_tot_amt": "800000"}}),
            )
            res = await sched._discovery_trigger_detail(conn, mark_triggered=False)
            assert res is not None and "028050" in res[0]
        finally:
            await conn.close()

    asyncio.run(run())


def test_defense_track_option_b_hides_candidates_and_blocks_adds(monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")
    # The unchanged 50% fixture must be within the test account's position cap.
    monkeypatch.setattr(settings, "MAX_POSITION_PCT", 0.50)
    monkeypatch.setattr(settings, "AI_REBALANCE_DEFENSE_HIDE_CANDIDATES", True)

    captured = {}

    class FakeProvider:
        async def propose_portfolio_changes(self, **kwargs):
            captured.update(kwargs)
            return {
                "adds": [],
                "removes": [],
                "weights": {"005930": 0.50},
                "rationale": "defense hold",
            }

    screen_mock = AsyncMock(return_value=[{"symbol": "028050", "name": "삼성E&A", "score": 0.9}])
    monkeypatch.setattr(portfolio_agent, "get_llm_provider", lambda: FakeProvider())
    monkeypatch.setattr(portfolio_agent.discovery, "screen_candidates", screen_mock)
    monkeypatch.setattr(portfolio_agent.macro, "get_fear_greed_context", AsyncMock(return_value="FG 40"))

    async def run():
        await db.init_db()
        conn = await db.get_connection()
        try:
            await db.add_portfolio_symbol(conn, "005930", market="domestic")
            await db.upsert_position(conn, "005930", 5.0, 70000.0, "KRW")
            await conn.execute(
                "INSERT OR REPLACE INTO active_target_weights(symbol, weight, approved_at, source_proposal_id) "
                "VALUES ('005930', 0.50, 1000, 1)"
            )
            await conn.commit()

            fake_client = MagicMock()
            monkeypatch.setattr(
                portfolio_agent.kis_domestic,
                "get_balance",
                AsyncMock(return_value={"summary": {"nass_amt": "1000000"}, "holdings": []}),
            )
            monkeypatch.setattr(
                portfolio_agent.kis_domestic,
                "get_daily_chart",
                AsyncMock(return_value=[]),
            )
            monkeypatch.setattr(
                portfolio_agent.quant_metrics,
                "fetch_benchmark_return_series",
                AsyncMock(return_value=None),
            )

            res = await portfolio_agent.propose_rebalance(
                conn, client=fake_client, trigger_type="NEWS_EVENT", trigger_detail="악재 발생"
            )
            assert res["status"] == "PROPOSED"
            assert captured["candidate_pool"] == []
            assert captured["max_symbols_added"] == 0
            assert "DEFENSE" in (captured.get("macro_context") or "")
            screen_mock.assert_not_awaited()
        finally:
            await conn.close()

    asyncio.run(run())
