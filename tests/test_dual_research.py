"""Synthetic, offline checks for per-account reconciliation and research."""

import asyncio
import json
import sqlite3
from datetime import datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import AsyncMock

import aiosqlite
import numpy as np
import pandas as pd
import pytest

from core import db, meritz_overseas
from core.accounting import CurrencyMismatchError, Money, performance
from core.ledger.meritz_repair import repair_day
from core.ledger.model import Conflict, canonical_payload_hash, zone
from core.ledger.settlement import transactions
from core.meritz_symbols import normalize_symbol, venue
from core.repositories import dividends, observations, research, settlement
from core.research import factors, models, pipeline, replay


def test_dual_currency():
    usd = Money("11.005", "USD")
    assert usd.amount == Decimal("11.005") and usd.settled() == Decimal("11.01")
    assert Money("23.5", "KRW").settled() == 24
    with pytest.raises(CurrencyMismatchError):
        usd + Money(0, "KRW")
    with pytest.raises(CurrencyMismatchError):
        performance("domestic", [{"currency": "USD"}], [], set(), set())


def test_keep_class_and_validate_venue():
    assert normalize_symbol("MSFT.OQ", "0537") == "MSFT"
    assert normalize_symbol("MSFT.OQ", "NYSE") == "MSFT.OQ"
    assert normalize_symbol("BRK.B", "NYSE") == "BRK.B"
    assert normalize_symbol("HSAI.OQ", "") == "HSAI"
    assert normalize_symbol("SGOV.NY", "") == "SGOV"
    assert normalize_symbol("ANGX.NY", "NYSE") == "ANGX"
    assert normalize_symbol("SPY.AX", "") == "SPY"
    assert normalize_symbol("SPY.AX", "AMEX") == "SPY"
    assert normalize_symbol("BF.A", "") == "BF.A"
    assert normalize_symbol("BF.A", "AMEX") == "BF.A"
    assert venue({"iscd": "HSAI.OQ"}) == "NASD"
    assert venue({"iscd": "SGOV.NY"}) == "NYSE"
    assert venue({"iscd": "SPY.AX"}) == "AMEX"
    with pytest.raises(ValueError):
        venue(dict(ovrs_excg_cd="NASD", ovrs_exch_vndr_idno="0321"))


def test_ledger_normalize_meritz_empty_venue_suffix():
    from core.ledger.model import normalize as normalize_order

    hsai_row = {
        "odno": "495982",
        "orgl_oder_no": 0,
        "pdno": "HSAI.OQ",
        "iscd": "HSAI.OQ",
        "ovrs_excg_cd": "",
        "sll_buy_dvsn_cd": "02",
        "ft_ord_qty": "14",
        "ft_ccld_qty": "14",
        "cntg_camt": "237.9600",
        "ncnt_odqt": 0,
        "cntg_no": 0,
    }
    sgov_row = {
        "odno": "495987",
        "orgl_oder_no": 0,
        "pdno": "SGOV.NY",
        "iscd": "SGOV.NY",
        "ovrs_excg_cd": "",
        "sll_buy_dvsn_cd": "02",
        "ft_ord_qty": "1",
        "ft_ccld_qty": "0",
        "cntg_camt": "0.0000",
        "ncnt_odqt": 1,
        "cntg_no": 0,
    }
    o_hsai = normalize_order(hsai_row, "overseas")
    o_sgov = normalize_order(sgov_row, "overseas")
    assert (o_hsai.symbol, o_hsai.exchange, o_hsai.status) == ("HSAI", "NASD", "FILLED")
    assert (o_sgov.symbol, o_sgov.exchange, o_sgov.status) == ("SGOV", "NYSE", "SUBMITTED")


def fixture_ledger():
    c = sqlite3.connect(":memory:")
    c.executescript(db.SCHEMA)
    ts = datetime(2026, 12, 28, 10, tzinfo=zone("overseas")).timestamp()
    raw = []
    for order, sym in (("1", "ONE"), ("2", "TWO")):
        aliased = sym + ".OQ"
        raw.append(
            dict(
                pdno=aliased,
                ovrs_excg_cd="NASD",
                crcd="USD",
                oder_date="20261228",
                odno=order,
                ft_ord_qty=1,
                ft_ccld_qty=1,
                sll_buy_dvsn_cd="02",
                cntg_camt="12.3456",
            )
        )
        c.execute(
            """INSERT INTO order_intents(intent_id,cycle_id,symbol,market,side,qty,order_type,status,
                 kis_order_no,client_match_key,created_at,updated_at)
                 VALUES(?,1,?,'overseas','buy',1,'limit','FILLED',?,'match',?,?)""",
            (sym, sym, order, ts, ts),
        )
        c.execute("INSERT INTO fills VALUES(NULL,?,1,12.3456,?,'WS')", (sym, ts))
        c.execute(
            """INSERT INTO broker_orders VALUES('overseas','20261228',?,NULL,NULL,?,'buy',1,1,
                 '12.3456','FILLED',0)""",
            (order, aliased),
        )
        c.execute(
            "INSERT INTO broker_order_meta VALUES('overseas','20261228',?,'NASD','MANUAL_OWNER',0)",
            (order,),
        )
        for name, qty in ((sym, 1), (aliased, 0)):
            c.execute(
                "INSERT INTO position_snapshots VALUES(NULL,'overseas',?,0,?,?,?)",
                (name, qty, 1 - qty, 1 - qty),
            )
            c.execute(
                "INSERT INTO ledger_holds VALUES('overseas',?,'POSITION','gap',0)",
                (name,),
            )
        c.execute(
            "INSERT INTO ledger_holds VALUES('overseas',?,'ORDER:20261228','broker record missing',0)",
            (sym,),
        )
    c.execute(
        "INSERT INTO broker_raw_pages VALUES(NULL,'overseas','20261228','daily_ccld','NASD',1,1,0,?,?)",
        (canonical_payload_hash(raw), json.dumps(raw)),
    )
    c.commit()
    return c


def test_idempotent_repair():
    c = fixture_ledger()
    assert repair_day(c, "20261228") == ["ONE", "TWO"]
    assert repair_day(c, "20261228") == []
    assert c.execute("SELECT count(*) FROM ledger_holds").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM fills").fetchone()[0] == 2
    assert (
        c.execute(
            "SELECT count(*) FROM broker_order_meta WHERE attribution='AGENT'"
        ).fetchone()[0]
        == 2
    )


@pytest.mark.parametrize(
    "fault",
    [
        "UPDATE fills SET price=12.35 WHERE intent_id='TWO'",
        "UPDATE broker_raw_pages SET raw_json='[]'",
        "UPDATE broker_raw_pages SET complete=0",
    ],
)
def test_atomic_repair(fault):
    c = fixture_ledger()
    c.execute(fault)
    c.commit()
    with pytest.raises(Conflict):
        repair_day(c, "20261228")
    assert c.execute("SELECT count(*) FROM ledger_holds").fetchone()[0] == 6
    assert not c.execute(
        "SELECT 1 FROM broker_orders WHERE intent_id IS NOT NULL"
    ).fetchone()


def test_statement_eod_idempotence_and_gap():
    async def check():
        async with aiosqlite.connect(":memory:") as c:
            c.row_factory = aiosqlite.Row
            await c.executescript(db.SCHEMA)
            text = """date,type,amount,holdings,cash,currency,flows_complete,reference
2026-12-21,NAV,100,80,20,USD,1,
2026-12-22,NAV,160,85,75,USD,1,
2026-12-22,DEPOSIT,50,,,USD,,deposit
2026-12-22,DIVIDEND,5,,,USD,,div
2026-12-23,WITHDRAWAL,16,,,USD,,withdraw
2026-12-23,NAV,128,100,28,USD,1,
"""
            for _ in range(2):
                await settlement.import_statement(c, "overseas", StringIO(text))
            for mistake in (
                text.replace("USD", "KRW"),
                text.replace("DEPOSIT,50", "DEPOSIT,60"),
            ):
                with pytest.raises(ValueError):
                    await settlement.import_statement(c, "overseas", StringIO(mistake))
            assert len(await c.execute_fetchall("SELECT 1 FROM cash_flows")) == 3
            await c.execute("""INSERT INTO ledger_period_status(market,trading_day,status,evaluated_at)
                SELECT market,trading_day,'CONFIRMED',0 FROM daily_nav_snapshots""")
            data = await settlement.report(c, "overseas")
            assert data["status"] == "VERIFIED" and data["net_pnl"] == -6
            assert data["twr"] == pytest.approx(-0.01)
            assert data["max_drawdown"] == pytest.approx(-0.1)
            await c.execute("DELETE FROM close_evidence")
            assert (await settlement.report(c, "overseas"))["twr"] is None
            await c.execute(
                "DELETE FROM daily_nav_snapshots WHERE trading_day='20261222'"
            )
            assert (await settlement.report(c, "overseas"))["missing_nav"] == [
                "20261222"
            ]

    asyncio.run(check())


def test_no_fx_and_complete_transactions():
    async def check():
        client = AsyncMock()
        client.request.side_effect = [
            {"data": [], "rsp_cd": "5766"},
            {"data": [dict(crcd="USD", frcr_amt=100, entm_aset_vltn_amt=100)]},
        ]
        result = await meritz_overseas.get_present_balance_usd(client)
        assert (
            "tot_asst_krw" not in result["totals"] and client.request.await_count == 2
        )
        client.request.side_effect = [
            dict(data=[1], rsp_cd="5762", tr_cont_key="a"),
            dict(data=[2], rsp_cd="5766"),
        ]
        assert await transactions(client, "20261228") == [1, 2]
        client.request.side_effect = [dict(data=[], rsp_cd="5762")]
        with pytest.raises(ValueError):
            await transactions(client, "20261228")

    asyncio.run(check())


def test_dividend_migration():
    async def check():
        async with aiosqlite.connect(":memory:") as c:
            c.row_factory = aiosqlite.Row
            await c.executescript(
                db.SCHEMA.replace(
                    "net_amount_krw REAL,", "net_amount_krw REAL NOT NULL,"
                )
            )
            await dividends.add_dividend(
                c, dict(symbol="KR", payment_date="20261221", net_amount=100)
            )
            for _ in range(2):
                await dividends.migrate_local_currency(c)
            await dividends.add_dividend(
                c,
                dict(
                    symbol="US",
                    market="overseas",
                    currency="USD",
                    payment_date="20261221",
                    net_amount=1.25,
                ),
            )
            assert [
                r[0]
                for r in await c.execute_fetchall(
                    "SELECT net_amount_krw FROM dividends ORDER BY id"
                )
            ] == [100, None]

    asyncio.run(check())


def test_pit_data():
    ts = datetime(2026, 12, 21, 14, tzinfo=zone("domestic")).timestamp()
    frame = pd.DataFrame(
        [
            dict(date=d, open=10, close=11, high=12, low=9, volume=100)
            for d in ["2026-12-18", "2026-12-21"]
        ]
    )
    assert len(observations.completed_bars(frame, "domestic", ts)) == 1
    assert len(observations.completed_bars(frame, "domestic", ts + 7200)) == 2

    async def check():
        async with aiosqlite.connect(":memory:") as c:
            await c.executescript(db.SCHEMA)
            for _ in range(2):
                await observations.record_scan(
                    c,
                    "domestic",
                    ts,
                    ["A", "B", "C"],
                    [dict(symbol="A"), dict(symbol="B", available_at=ts + 1)],
                    {},
                    {},
                )
            await observations.shortlist(c, ts, ["A"], ["A"], [])
            assert await c.execute_fetchall(
                "SELECT symbol FROM candidate_observations"
            ) == [("A",)]
            assert len(await c.execute_fetchall("SELECT 1 FROM selection_events")) == 3

    asyncio.run(check())


def test_forward_and_spread():
    bars = {("A", day): dict(open=10, close=12, dividend=1) for day in ["d1", "d2"]}
    assert factors.forward(bars, "A", ["d1", "d2"]) == pytest.approx(0.3)
    assert factors.forward(bars, "A", ["d1", "d3"]) is None
    rows = []
    for i in range(20):
        row = dict.fromkeys(factors.FACTORS, np.nan)
        row.update(
            symbol=str(i), day="d1", asset="stock", baseline=i, cost=0.01, regime="UP"
        )
        for h in (1, 5, 20):
            row[f"return{h}"] = i * 0.01
            row[f"net{h}"] = i * 0.01 - 0.04
        rows.append(row)
    stat = factors.statistics(factors.rank_panel(pd.DataFrame(rows)))[0]
    assert stat["rank_ic"] == 1 and stat["net_spread"] == pytest.approx(0.14)
    assert stat["trimmed_spread"] == pytest.approx(0.135)


@pytest.mark.parametrize("name", ["ridge", "lightgbm"])
def test_purged_calibrated_models(name):
    if name == "lightgbm":
        pytest.importorskip("lightgbm")
    days = [f"{i:04}" for i in range(300)]
    samples = [
        models.Sample(days[i], days[i + 5], "A", (i % 2, i / 300), i % 2, "new", 0.01)
        for i in range(295)
    ]
    result, preds = models.evaluate(samples, days, 5, name)
    assert result["status"] == "REVIEW" and result["brier_skill"] > 0 and preds
    assert all(int(f["train_end"]) + 5 < int(f["test_start"]) for f in result["folds"])


def test_replay_no_lookahead_and_gate():
    days = ["a", "b"]
    events = pipeline.event_map(
        [("a", "A", "BUY", 1, "swing_signal", 2, {})], days, {}, {}
    )
    assert list(events) == ["b"]
    costs = replay.CostModel("USD")
    bars = {("A", "b"): dict(open=50, close=60)}
    result = replay.run_path(
        "Control",
        ["b"],
        bars,
        events,
        (100, {}, {}),
        costs,
        {},
        intraday={("A", "b"): [(2, 1), (3, 52)]},
    )
    assert result["trades"][0]["price"] == 52 and result["net_pnl"] == pytest.approx(
        7.97
    )
    candidate = dict(
        mdd=-0.02, excess=0.01, double_cost_excess=0.005, worst_leave_one_out=0.002
    )
    assert replay.review_gate(candidate, result, [1, 1, 1], 120, 0) == "COLLECTING"
    assert (
        replay.review_gate(candidate, {"mdd": -0.01}, [1, 1, 1], 120, 60) == "REJECTED"
    )
    assert (
        replay.review_gate(candidate, {"mdd": -0.02}, [1, 1, -1], 120, 60) == "REVIEW"
    )


def test_shadow_replay_is_not_forward_evidence():
    from core.research.review import track

    c = sqlite3.connect(":memory:")
    candidate = {
        "gate": "COLLECTING",
        "unfilled": 0,
        "daily": [],
        "stress_today": [0.002, 0.001],
    }
    base = {"unfilled": 0, "daily": []}
    report = dict(
        profile="real",
        market="domestic",
        currency="KRW",
        start="2026-11-30",
        benchmark="069500",
        mode="daily",
        costs={},
        version=1,
        seed=42,
        provenance={"code_sha256": "abc"},
        quality={"status": "VERIFIED"},
        coverage={"holds": 0},
        attribution={"paths": {"Control": base, "TrimPause": candidate}},
    )
    for d in ("2026-12-21", "2026-12-22", "2026-12-23"):
        candidate["daily"].append({"day": d, "return": 0.01})
        base["daily"].append({"day": d, "return": 0})
        track(c, report, "2026-12-24", True)
        assert candidate["shadow_days"] == 0
    track(c, report, d, True)
    for path in [candidate, base]:
        path["daily"].append(
            {"day": "2026-12-24", "return": 0.01 if path is candidate else 0}
        )
    for _ in range(2):
        track(c, report, "2026-12-24", True)
    assert candidate["shadow_days"] == 1
    assert candidate["forward"]["excess"] == pytest.approx(0.01)
    assert candidate["gate"] == "COLLECTING"


def test_close_values_from_same_snapshot(monkeypatch):
    from core.ledger.settlement import capture

    now = datetime(2026, 12, 21, 16, 30, tzinfo=zone("overseas"))
    fetch = AsyncMock(
        return_value={
            "account_summary": [
                dict(entm_aset_vltn_amt="105", frcr_amt="10", estm_frcr_amt="5")
            ],
            "holdings": [dict(pdno="USA", cblc_qty13="2", frcr_vltn_amt="100")],
        }
    )
    monkeypatch.setattr(meritz_overseas, "get_present_balance_usd", fetch)

    async def check():
        async with aiosqlite.connect(":memory:") as c:
            await c.executescript(db.SCHEMA)
            client = AsyncMock()
            client.request.return_value = dict(rsp_cd="5766", data=[])
            await capture(c, client, "overseas", now.replace(hour=10))
            assert not fetch.called
            for _ in range(2):
                await capture(c, client, "overseas", now)
            assert fetch.await_count == 1
            assert await c.execute_fetchall("SELECT amount FROM close_positions") == [
                (100,)
            ]
            assert await c.execute_fetchall(
                "SELECT settled,pending,available FROM close_evidence"
            ) == [(10, -5, None)]
            assert await c.execute_fetchall(
                "SELECT reconciled_with_broker FROM daily_nav_snapshots"
            ) == [(0,)]

    asyncio.run(check())


def test_research_api_no_account_blending(tmp_path, monkeypatch):
    from api.routers import research as routes
    from core.config import settings

    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "jarvis_real.db"))
    monkeypatch.setattr(settings, "PROFILE_NAME", "real")
    monkeypatch.setattr(settings, "BROKER", "kis")
    report = dict(
        profile="real",
        market="domestic",
        currency="KRW",
        start="2026-11-30",
        end="2026-12-21",
        benchmark="069500",
        mode="daily",
        costs={},
        version=1,
        seed=42,
        quality={
            "status": "INSUFFICIENT",
            "missing_nav": [],
            "missing_flow_coverage": [],
            "unverified_days": [],
        },
        coverage={"holds": 0},
        attribution={"status": "INSUFFICIENT"},
        factors=[],
        models=[],
        diagnostic={},
    )
    out = tmp_path / "research"
    path = research.save(out, report, pd.DataFrame())
    assert path == research.save(out, report, pd.DataFrame())
    assert routes.experiments()["currency"] == "KRW"
    assert routes.attribution()["attribution"]["paths"] == {}
    monkeypatch.setattr(settings, "PROFILE_NAME", "meritz")
    monkeypatch.setattr(settings, "BROKER", "meritz")
    assert routes.models() == {"status": "NO_REPORT"}


def test_panel_blocks_revised_future_bars():
    from core.research.history import days_in

    days = days_in("domestic", "2026-09-01", "2026-12-21")
    ts = datetime(2026, 12, 21, 16, tzinfo=zone("domestic")).timestamp()
    history = [
        (ts, (s, d), dict(close=100, volume=100)) for s in ["A", "069500"] for d in days
    ]
    history.append((ts + 86400, ("A", days[-1]), dict(close=200, volume=100)))
    panel = pipeline.panel_for(
        [(ts, ("snapshot", 1, {"A": {}}))],
        "domestic",
        days,
        {},
        history,
        replay.CostModel("KRW"),
    )
    assert panel.rs20.iloc[0] == 0 and np.isnan(panel.net1.iloc[0])
