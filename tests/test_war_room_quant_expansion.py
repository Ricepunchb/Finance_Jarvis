# tests/test_war_room_quant_expansion.py
"""미래전략실 AI 퀀트 Phase 1~3 확장 지표 수집기·레짐 엔진·오케스트레이션 단위/통합 테스트."""
from __future__ import annotations

import asyncio
import math
import time
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from core.intel import db as intel_db
from core.war_room import db as wr_db, service
from core.war_room.collectors import alt_macro, kr_macro, market_macro, plumbing, positioning
from core.war_room.collectors.resilient import FallbackChainResult
from core.war_room.regime_engine import evaluate_macro_regime


def test_fred_derived_plumbing_credit_g3_and_us_jp_spread():
    # 16개 관측치로 SOFR-IORB, CCC-BB, HY-IG, US-JP 10Y, G3 CB Liquidity, MMF, DFII10 파생 검증
    dates_w = [f"2026-09-{i:02d}" for i in range(1, 17)]
    raw_map = {
        "DFII10": [(d, 2.0 + i * 0.02) for i, d in enumerate(dates_w)],
        "WRMFNS": [(d, 3000.0 + i * 10.0) for i, d in enumerate(dates_w)],
        "SOFR": [(d, 4.25) for d in dates_w],
        "IORB": [(d, 4.10) for d in dates_w],  # +15bp -> DANGER
        "BAMLH0A0HYM2": [(d, 4.50) for d in dates_w],
        "BAMLC0A0CM": [(d, 1.10) for d in dates_w],
        "BAMLH0A1HYBB": [(d, 2.20) for d in dates_w],
        "BAMLH0A3HYC": [(d, 11.20) for d in dates_w],
        "DGS10": [(d, 4.50) for d in dates_w],
        "IRLTLT01JPM156N": [(d, 1.50) for d in dates_w],
        "WALCL": [(d, 7_000_000.0 + i * 10_000.0) for i, d in enumerate(dates_w)],
        "RRPONTSYD": [(d, 200.0) for d in dates_w],
        "WTREGEN": [(d, 700_000.0) for d in dates_w],
        "ECBASSETSW": [(d, 6_000_000.0 + i * 15_000.0) for i, d in enumerate(dates_w)],
        "JPNASSETS": [(d, 6_500_000.0 + i * 20_000.0) for i, d in enumerate(dates_w)],
    }
    pts = {p.series_id: p for p in market_macro._build_fred_metric_points(raw_map, "fred_api")}

    assert pts["FRED_DFII10"].value == 2.3
    assert pts["FRED_DFII10"].z_score is not None
    assert pts["FRED_US_MMF"].value == 3.15
    assert pts["FRED_US_MMF"].unit == "조$"
    assert pts["FRED_SOFR_IORB_SPREAD"].value == 15.0
    assert pts["FRED_SOFR_IORB_SPREAD"].signal == "DANGER"
    assert pts["FRED_CCC_BB_SPREAD"].value == 9.0
    assert pts["FRED_CCC_BB_SPREAD"].signal == "DANGER"
    assert pts["FRED_HY_IG_SPREAD"].value == 3.4
    assert pts["FRED_US_JP_10Y_SPREAD"].value == 3.0
    assert "FRED_G3_CB_LIQUIDITY_MOM" in pts
    assert pts["FRED_G3_CB_LIQUIDITY_MOM"].value > 0


def test_yfinance_ratios_vix_term_breadth_and_implied_rate(monkeypatch):
    idx = pd.date_range("2026-08-01", periods=30, freq="B")
    cols = {}
    base = {
        "^VIX": [16.0] * 29 + [28.0],
        "^VIX3M": [20.0] * 29 + [22.0],   # VIX/VIX3M = 1.2727 -> DANGER
        "SPY": [500.0 + i for i in range(30)],
        "RSP": [180.0 - i * 0.2 for i in range(30)],  # RSP/SPY 하락
        "HG=F": [4.0 + i * 0.02 for i in range(30)],
        "GC=F": [2500.0] * 30,
        "KRE": [60.0] * 29 + [48.0],
        "XLF": [50.0] * 30,
        "XLU": [40.0] * 29 + [46.0],
        "ZQ=F": [95.5] * 29 + [96.0],     # 4.5% -> 4.0%
        "^TNX": [4.2] * 30,
        "^IRX": [4.0] * 30,
    }
    for sym, vals in base.items():
        cols[(sym, "Close")] = vals
    df = pd.DataFrame(cols, index=idx)
    df.columns = pd.MultiIndex.from_tuples(df.columns)

    import yfinance as yf
    monkeypatch.setattr(yf, "download", lambda *a, **kw: df)

    pts = {p.series_id: p for p in market_macro._download_yfinance_macro_sync()}
    assert pts["YF_VIX_TERM_RATIO"].value == pytest.approx(28.0 / 22.0, abs=1e-3)
    assert pts["YF_VIX_TERM_RATIO"].signal == "DANGER"
    assert "YF_RSP_SPY_RATIO" in pts
    assert pts["YF_RSP_SPY_RATIO"].z_score < -1.0
    assert "YF_COPPER_GOLD_RATIO" in pts
    assert pts["YF_KRE_XLF_RATIO"].signal == "DANGER"
    assert pts["YF_XLU_SPY_RATIO"].signal == "DANGER"
    assert pts["YF_IMPLIED_FED_RATE"].value == 4.0
    assert "_YF_ZQ" not in pts


def test_plumbing_parsers_tga_auctions_and_defillama():
    tga_payload = {
        "data": [
            {"record_date": f"2026-11-{i:02d}", "account_type": "Treasury General Account (TGA) Closing Balance", "close_today_bal": str(700_000 + i * 10_000), "open_today_bal": "690000"}
            for i in range(1, 25)
        ]
    }
    tga_pts = plumbing.parse_fiscal_tga_payload(tga_payload)
    assert len(tga_pts) == 1
    assert tga_pts[0].series_id == "FISCAL_US_TGA_DAILY"
    assert tga_pts[0].value == pytest.approx(940.0, abs=0.1)

    auc_payload = {
        "data": [
            # TIPS는 필터링되어야 함
            {"record_date": "2026-12-10", "security_term": "10-Year", "inflation_index_security": "Yes", "bid_to_cover_ratio": "2.10", "indirect_bidder_accepted": "10", "total_accepted": "20"},
            {"record_date": "2026-12-01", "security_term": "10-Year", "inflation_index_security": "No", "bid_to_cover_ratio": "2.15", "high_yield": "4.65", "indirect_bidder_accepted": "5000", "total_accepted": "10000"},
            {"record_date": "2026-12-02", "security_term": "30-Year", "inflation_index_security": "No", "bid_to_cover_ratio": "2.48", "high_yield": "4.95"},
        ]
    }
    auc_pts = {p.series_id: p for p in plumbing.parse_fiscal_auctions_payload(auc_payload)}
    assert auc_pts["FISCAL_US_10Y_BTC"].value == 2.15
    assert auc_pts["FISCAL_US_10Y_BTC"].signal == "DANGER"
    assert auc_pts["FISCAL_US_10Y_INDIRECT_PCT"].value == 50.0
    assert auc_pts["FISCAL_US_30Y_BTC"].value == 2.48
    assert auc_pts["FISCAL_US_30Y_BTC"].signal == "POSITIVE"

    base_ts = 1790000000
    defi_rows = [
        {"date": base_ts + i * 86400, "totalCirculatingUSD": {"peggedUSD": (250.0 - i * 0.5) * 1e9}}
        for i in range(40)
    ]
    defi_pts = {p.series_id: p for p in plumbing.parse_defillama_stablecoins(defi_rows)}
    assert defi_pts["DEFILLAMA_STABLECOIN_MCAP_30D"].value < -4.0
    assert defi_pts["DEFILLAMA_STABLECOIN_MCAP_30D"].signal == "DANGER"


def test_positioning_parsers_cftc_kalshi_and_cnn():
    cftc_rows = [
        {
            "report_date_as_yyyy_mm_dd": f"2026-{(i // 4) + 1:02d}-{(i % 4) * 7 + 1:02d}",
            "lev_money_positions_long": "50000",
            "lev_money_positions_short": str(55000 if i < 15 else 95000),
            "open_interest_all": "200000",
        }
        for i in range(16)
    ]
    pt = positioning.parse_cftc_contract_rows(
        {"code": "097741", "series_id": "CFTC_JPY_LEV_NET_PCT", "name": "JPY COT", "region": "GLOBAL"},
        cftc_rows,
    )
    assert pt is not None
    assert pt.value == pytest.approx(-22.5, abs=0.1)
    assert pt.z_score < -2.0
    assert pt.signal == "DANGER"

    kalshi_rec = positioning.parse_kalshi_recession_payload(
        {
            "markets": [
                {"ticker": "KXRECSSNBER-26", "expected_expiration_time": "2027-01-10T15:00:00Z", "volume_fp": "500000", "yes_bid_dollars": "0.00", "yes_ask_dollars": "0.01"},
                {"ticker": "KXRECSSNBER-27", "expected_expiration_time": "2028-01-31T15:00:00Z", "volume_fp": "120000", "yes_bid_dollars": "0.35", "yes_ask_dollars": "0.37"},
            ]
        }
    )
    assert len(kalshi_rec) == 1
    assert kalshi_rec[0].value == 36.0
    assert kalshi_rec[0].signal == "WARNING"

    kalshi_fomc = {
        p.series_id: p
        for p in positioning.parse_kalshi_fomc_payload(
            {
                "events": [
                    {
                        "event_ticker": "KXFEDDECISION-27JAN",
                        "title": "Fed Jan 2027",
                        "markets": [
                            {"ticker": "KXFEDDECISION-27JAN-C25", "yes_sub_title": "Cut 25bps", "yes_bid_dollars": "0.61", "yes_ask_dollars": "0.63"},
                            {"ticker": "KXFEDDECISION-27JAN-H0", "yes_sub_title": "Fed maintains rate", "yes_bid_dollars": "0.33", "yes_ask_dollars": "0.35"},
                            {"ticker": "KXFEDDECISION-27JAN-H25", "yes_sub_title": "Hike 25bps", "yes_bid_dollars": "0.03", "yes_ask_dollars": "0.05"},
                        ],
                    }
                ]
            }
        )
    }
    assert kalshi_fomc["KALSHI_FOMC_CUT_PROB"].value == 62.0
    assert kalshi_fomc["KALSHI_FOMC_CUT_PROB"].signal == "POSITIVE"
    assert kalshi_fomc["KALSHI_FOMC_HOLD_PROB"].value == 34.0
    assert kalshi_fomc["KALSHI_FOMC_HIKE_PROB"].value == 4.0

    cnn_pts = positioning.parse_cnn_fear_greed_payload(
        {
            "fear_and_greed": {"score": 20.0, "previous_1_week": 32.0, "rating": "extreme fear"},
            "stock_price_breadth": {"score": 28.0, "previous_1_week": 45.0, "rating": "fear"},
        }
    )
    assert len(cnn_pts) == 2
    assert cnn_pts[0].series_id == "CNN_FEAR_GREED"
    assert cnn_pts[0].signal == "DANGER"


def test_alt_macro_graceful_fallback_when_xlrd_missing(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "xlrd":
            raise ImportError("no xlrd")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert alt_macro.parse_gscpi_xls_bytes(b"invalid") == []
    assert alt_macro.parse_gpr_xls_bytes(b"invalid") == []


def test_kr_macro_daily_spreads_and_naver_flows():
    dates = [f"202612{i:02d}" for i in range(1, 16)]
    raw_daily = {
        "ECOS_KR_KTB3Y": [(d, 3.00) for d in dates],
        "ECOS_KR_KTB10Y": [(d, 3.30) for d in dates],
        "_ECOS_KR_CORP_AA": [(d, 4.50) for d in dates],  # AA- - KTB3Y = 1.50 -> DANGER
        "_ECOS_KR_CORP_BBB": [(d, 10.60) for d in dates],  # 7.60 -> DANGER
        "_ECOS_KR_CD91": [(d, 3.40) for d in dates],
        "_ECOS_KR_CP91": [(d, 4.30) for d in dates],      # CP-CD = 0.90 -> DANGER
    }
    pts = {p.series_id: p for p in kr_macro._build_ecos_kr_daily_spreads(raw_daily)}
    assert pts["ECOS_KR_TERM_SPREAD_10Y3Y"].value == pytest.approx(0.30, abs=1e-3)
    assert pts["ECOS_KR_CREDIT_SPREAD_AA"].value == pytest.approx(1.50, abs=1e-3)
    assert pts["ECOS_KR_CREDIT_SPREAD_AA"].signal == "DANGER"
    assert pts["ECOS_KR_PF_CP_SPREAD"].value == pytest.approx(0.90, abs=1e-3)
    assert pts["ECOS_KR_PF_CP_SPREAD"].signal == "DANGER"

    flow_pts = {
        p.series_id: p
        for p in kr_macro.parse_naver_kospi_trend(
            {"bizdate": "20261218", "foreignValue": "-6,100", "institutionalValue": "+3,200"}
        )
    }
    assert flow_pts["KR_KOSPI_FOREIGN_NET"].value == -6100.0
    assert flow_pts["KR_KOSPI_FOREIGN_NET"].signal == "DANGER"
    assert flow_pts["KR_KOSPI_INST_NET"].value == 3200.0
    assert flow_pts["KR_KOSPI_INST_NET"].signal == "POSITIVE"


def test_regime_engine_subbuckets_internals_positioning_and_carry_alert():
    # 기본 지표에 내부 브레드스 붕괴 + 엔캐리 복합 경보 + 단기자금 경색 주입
    metrics = [
        {"series_id": "FRED_US_GDPNOW", "name": "GDPNow", "horizon": "COINCIDENT", "value": 2.4, "signal": "POSITIVE"},
        {"series_id": "FRED_US_CPI_YOY", "name": "CPI", "horizon": "LAGGING", "value": 2.2, "signal": "POSITIVE"},
        {"series_id": "FRED_DFII10", "name": "DFII10", "horizon": "LEADING", "value": 1.6, "signal": "NEUTRAL"},
        {"series_id": "FRED_HY_OAS", "name": "HY", "horizon": "LEADING", "value": 3.8, "signal": "NEUTRAL"},
        {"series_id": "FRED_SOFR_IORB_SPREAD", "name": "SOFR-IORB", "horizon": "LEADING", "value": 18.0, "signal": "DANGER"},
        {"series_id": "YF_VIX", "name": "VIX", "horizon": "COINCIDENT", "value": 27.0, "z_score": 1.9, "signal": "WARNING"},
        {"series_id": "YF_VIX_TERM_RATIO", "name": "VIX/VIX3M", "horizon": "LEADING", "value": 1.08, "z_score": 2.4, "signal": "DANGER"},
        {"series_id": "YF_RSP_SPY_RATIO", "name": "RSP/SPY", "horizon": "LEADING", "value": 0.41, "z_score": -2.1, "signal": "DANGER"},
        {"series_id": "YF_IWM_SPY_RATIO", "name": "IWM/SPY", "horizon": "LEADING", "value": 0.44, "z_score": -1.8, "signal": "DANGER"},
        {"series_id": "CNN_FEAR_GREED", "name": "CNN FG", "horizon": "COINCIDENT", "value": 18.0, "signal": "DANGER"},
        {"series_id": "CFTC_JPY_LEV_NET_PCT", "name": "JPY COT", "horizon": "LEADING", "value": -24.0, "z_score": -2.2, "signal": "DANGER"},
        {"series_id": "YF_USDJPY", "name": "USD/JPY", "horizon": "LEADING", "value": 146.0, "change_pct": -3.2, "z_score": -2.1, "signal": "DANGER"},
    ]
    res = evaluate_macro_regime(metrics)
    assert res.internals_score < -40.0
    assert res.positioning_score < -40.0
    assert res.credit_stress_score >= 65.0
    assert any("엔캐리 복합 청산 경보" in d for d in res.key_drivers)
    assert "sub_buckets" in res.metrics_snapshot
    assert "funding_plumbing" in res.metrics_snapshot["sub_buckets"]["credit_stress"]
    assert math.isfinite(res.to_dict()["internals_score"])


def test_service_run_macro_cycle_ttl_and_parallel_orchestration(tmp_path):
    db_file = str(tmp_path / "intel_exp.db")

    def _pt(sid: str, val: float):
        from core.war_room.models import MacroMetricPoint
        return MacroMetricPoint(
            series_id=sid, name=sid, region="US", category="GROWTH",
            horizon="LEADING", source="test", value=val, as_of_date="2026-12-18",
        )

    calls = {"pos_weekly": [], "alt": 0}

    async def fake_us(*, include_earnings=True):
        return [_pt("YF_SPY", 580.0)], [FallbackChainResult("US_OFFICIAL_MACRO", active_provider="test")]

    async def fake_kr():
        return [_pt("ECOS_KR_CLI", 101.0)], [FallbackChainResult("KR_MACRO", active_provider="test")]

    async def fake_plumb():
        return [_pt("FISCAL_US_TGA_DAILY", 850.0)], [FallbackChainResult("US_FISCAL_TGA", active_provider="test")]

    async def fake_pos(*, include_weekly=True):
        calls["pos_weekly"].append(include_weekly)
        return [_pt("CNN_FEAR_GREED", 55.0)], [FallbackChainResult("US_MARKET_SENTIMENT", active_provider="test")]

    async def fake_alt():
        calls["alt"] += 1
        return [_pt("GPR_DAILY_INDEX", 90.0)], [FallbackChainResult("GLOBAL_GEOPOLITICAL_RISK_GPR", active_provider="test")]

    async def _run():
        with (
            patch.object(service, "collect_us_and_market_resilient", side_effect=fake_us),
            patch.object(service, "collect_kr_macro_resilient", side_effect=fake_kr),
            patch.object(service, "collect_plumbing_resilient", side_effect=fake_plumb),
            patch.object(service, "collect_positioning_resilient", side_effect=fake_pos),
            patch.object(service, "collect_alt_macro_resilient", side_effect=fake_alt),
            patch.object(service, "collect_calendar_events", AsyncMock(return_value=[])),
        ):
            # 1차 실행: 최초이므로 slow_alt (CFTC/GSCPI/GPR) 포함
            r1 = await service.run_macro_cycle(db_path=db_file, force_earnings=False, force_alt=False)
            assert r1["slow_alt_refreshed"] is True
            assert r1["metrics_saved"] == 5
            assert calls["pos_weekly"] == [True]
            assert calls["alt"] == 1

            # 2차 실행 (6시간 TTL 이내): slow_alt 스킵
            r2 = await service.run_macro_cycle(db_path=db_file, force_earnings=False, force_alt=False)
            assert r2["slow_alt_refreshed"] is False
            assert calls["pos_weekly"] == [True, False]
            assert calls["alt"] == 1

            # DB 확인
            conn = await intel_db.get_intel_connection(db_file)
            try:
                latest = await wr_db.get_latest_macro_metrics(conn)
                sids = {m["series_id"] for m in latest}
                assert {"YF_SPY", "ECOS_KR_CLI", "FISCAL_US_TGA_DAILY", "CNN_FEAR_GREED", "GPR_DAILY_INDEX"} <= sids
            finally:
                await conn.close()

    asyncio.run(_run())
