# tests/test_kr_sell_improvements.py
"""국장 매도 알고리즘 4가지 개선안 단위/통합 회귀 테스트.

1. 트레일링 무장 상한(6.5%/12%) + 비추세/20일선 이탈 수익 보전 라쳇(Profit-Lock Ratchet)
2. 일봉 is_uptrend에 종가 >= SMA20 조건 결합 (20일선 이탈 시 무조건 매수 가산 해제)
3. 과대비중 강제 축소 상대 상한 (target * 1.8 / target + band + 4%p)
4. 1차 분할 트레일링 익절 후 확정 하락추세 본전 보호 전량 정리(TRAILING_BREAKEVEN_EXIT)
5. 미국장 3-Sleeve 전용 파라미터 완전 격리 검증
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import numpy as np
import pandas as pd

from core import db, exit_guard, indicators, signal_engine


def _mock_risk():
    r = MagicMock()
    r.clamp_qty_to_notional = lambda qty, price, symbol=None: qty
    r.clamp_buy_qty_to_position_cap = lambda qty, price, pos_val, eq: qty
    r.onboarding_notional_today = AsyncMock(return_value=0.0)
    return r


def test_fix1_arm_cap_and_regime_conditional_profit_lock_ratchet():
    # 고ATR(7.5%) 종목도 비추세 무장 기준은 6.5% 상한, 상승추세는 base_arm*1.5(9.75% <= 12.0%)를 넘지 않는다.
    _, flat_arm = exit_guard.trailing_params(atr_pct=0.075, is_uptrend=False)
    _, up_arm = exit_guard.trailing_params(atr_pct=0.075, is_uptrend=True)
    assert abs(flat_arm - 0.065) < 1e-9
    assert abs(up_arm - 0.0975) < 1e-9
    assert up_arm <= 0.12

    # 펌텍코리아(+6.7% 고점, ATR 6.3%)가 20일선 이탈(is_uptrend=False) 후 +1.8%까지 하락 시:
    # peak_gain 6.7% >= 6.5% -> 30% 보전 라쳇(+2.01% = 77,528원)으로 정상 익절 발동!
    dec_pum = exit_guard.evaluate_exit(
        avg_price=76_000.0, peak_price=81_100.0, current_price=77_400.0,
        atr_pct=0.063, is_uptrend=False, has_target_weight=True,
    )
    assert dec_pum is not None
    assert dec_pum.reason == "TRAILING_TAKE_PROFIT"
    assert dec_pum.sell_ratio == 0.5

    # TIGER K방산(+11.0% 고점, ATR 4.3%) 비추세: 45% 보전 라쳇(+4.95%) -> +4.5% 하락 시 즉시 익절 (+0.3% 반납 방지)
    dec_kdef = exit_guard.evaluate_exit(
        avg_price=23_150.0, peak_price=25_700.0, current_price=24_200.0,
        atr_pct=0.043, is_uptrend=False, has_target_weight=True,
    )
    assert dec_kdef is not None
    assert dec_kdef.reason == "TRAILING_TAKE_PROFIT"

    # 포스코인터내셔널(+10.7% 고점, 현재 +9.7% 유지): 라쳇선(+4.8%) 위에서는 조기 청산 금지!
    dec_posco = exit_guard.evaluate_exit(
        avg_price=50_683.0, peak_price=56_100.0, current_price=55_600.0,
        atr_pct=0.036, is_uptrend=False, has_target_weight=True,
    )
    assert dec_posco is None


def test_fix2_is_uptrend_requires_close_above_sma20():
    # 70일 상승 후 최근 4일간 급락해 SMA20 >= SMA60은 유지되지만 종가 < SMA20인 차트 생성
    prices = list(np.linspace(50_000, 82_000, 66)) + [79_000, 77_000, 75_500, 73_500]
    df = pd.DataFrame({
        "date": pd.date_range("2026-09-01", periods=len(prices), freq="B"),
        "open": prices,
        "high": [p * 1.01 for p in prices],
        "low": [p * 0.99 for p in prices],
        "close": prices,
        "volume": [100_000] * len(prices),
    })
    sig = indicators.compute_technical_signal(df)
    assert sig["above_sma20"] is False
    assert sig["is_uptrend"] is False  # 20일선 이탈 즉시 상승추세 우대 해제!


def test_fix3_relative_band_ceiling_triggers_on_ai_weight_cut():
    # 펌텍코리아 케이스: AI가 목표비중을 12%로 내렸고 현재 보유비중 24.5% (2배 초과)
    # 상승추세라도 상대 상한(max(12%*1.8=21.6%, 12%+5%+4%=21.0%) = 21.6%)을 넘어 수익권에서 강제 축소!
    risk = _mock_risk()
    hold_up = {"direction": "HOLD", "strength": 0.0, "is_uptrend": True, "is_downtrend": False}

    async def run():
        return await signal_engine.decide(
            symbol="251970",
            current_weight=0.245,
            target_weight=0.12,
            band=0.05,
            tech_signal=hold_up,
            intraday_signal=None,
            sentiment_signal=None,
            price=78_000.0,
            current_position_qty=8.0,
            current_position_value=624_000.0,
            total_equity=2_547_000.0,
            risk=risk,
            accumulation_mode=False,
            avg_price=76_000.0,
        )

    act = asyncio.run(run())
    assert act is not None
    assert act.side == "sell"
    assert act.reason == "band_ceiling_forced_trim"


def test_fix4_residual_breakeven_exit_after_partial_tp_in_downtrend():
    # 1차 분할 익절(partial_tp_taken=True) 이후:
    # - 하락추세(is_downtrend=True) + 본전 보전선(+0.3%) 이하 -> 잔여 전량 정리(TRAILING_BREAKEVEN_EXIT)
    dec_exit = exit_guard.evaluate_exit(
        avg_price=10_000.0, peak_price=10_100.0, current_price=10_020.0,
        atr_pct=0.03, is_uptrend=False, is_downtrend=True, partial_tp_taken=True,
    )
    assert dec_exit is not None
    assert dec_exit.reason == "TRAILING_BREAKEVEN_EXIT"
    assert dec_exit.sell_ratio == 1.0

    # - 아직 하락추세가 아니면(is_downtrend=False) 잔여 물량 조기 청산 금지
    dec_hold = exit_guard.evaluate_exit(
        avg_price=10_000.0, peak_price=10_100.0, current_price=10_020.0,
        atr_pct=0.03, is_uptrend=False, is_downtrend=False, partial_tp_taken=True,
    )
    assert dec_hold is None

    # - ISA 적립식(accumulation_mode=True)에서는 기계적 본전/손실 청산 배제
    dec_isa = exit_guard.evaluate_exit(
        avg_price=10_000.0, peak_price=10_100.0, current_price=9_950.0,
        atr_pct=0.03, is_uptrend=False, is_downtrend=True, partial_tp_taken=True,
        accumulation_mode=True,
    )
    assert dec_isa is None


def test_db_partial_tp_taken_persistence_and_reset():
    async def run():
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        await conn.executescript(db.SCHEMA)
        await db._migrate_add_missing_columns(conn)
        await db.upsert_position(conn, "251970", 8.0, 76000.0, currency="KRW")
        pos = await db.get_position(conn, "251970")
        assert int(pos["partial_tp_taken"] or 0) == 0

        # 1차 분할 익절 후 peak 리셋 -> partial_tp_taken=1 기록
        await db.reset_position_peak(conn, "251970", 78000.0)
        pos = await db.get_position(conn, "251970")
        assert int(pos["partial_tp_taken"]) == 1
        assert pos["peak_price_since_entry"] == 78000.0

        # 잔고 동기화(부분 매도 후 4주 유지) 시 partial_tp_taken 유지
        await db.upsert_position(conn, "251970", 4.0, 76000.0, currency="KRW")
        pos = await db.get_position(conn, "251970")
        assert int(pos["partial_tp_taken"]) == 1

        # 전량 청산(0주) 후 재진입 시 partial_tp_taken=0 초기화
        await db.upsert_position(conn, "251970", 0.0, 0.0, currency="KRW")
        await db.upsert_position(conn, "251970", 5.0, 74000.0, currency="KRW")
        pos = await db.get_position(conn, "251970")
        assert int(pos["partial_tp_taken"]) == 0
        await conn.close()

    asyncio.run(run())


def test_us_3sleeve_trailing_completely_isolated_from_kr_caps():
    # 미국장 3-Sleeve 코어 호출(arm_atr_mult=5.5, min_arm_pct=0.25)은 국장 6.5%/12% 상한에 영향받지 않는다.
    trail, arm = exit_guard.trailing_params(
        atr_pct=0.05, is_uptrend=False,
        atr_mult=4.5, arm_atr_mult=5.5, min_pct=0.08, max_pct=0.20, min_arm_pct=0.25, uptrend_mult=1.25,
    )
    assert arm >= 0.25  # 5.5 * 0.05 = 0.275 (국장 0.065 상한 미적용!)
    assert abs(trail - 0.20) < 1e-9
