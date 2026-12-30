"""Replays use synthetic order IDs. No network or profile data."""
import asyncio
from datetime import datetime
from decimal import Decimal
import random
import time
from unittest.mock import AsyncMock

import pytest

from core import db
from core.config import settings
from core.ledger import service
from core.ledger.model import trading_day, zone
from core.ledger.reconcile import audit_day
from core.ledger.store import rows, ws_fill
from core.order_manager import _cancel_ack
from core.order_safety import TradingHalted, guarded_send

KR = "domestic"
US = "overseas"


@pytest.fixture
def replay(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(settings, "ORDER_LEDGER_ENABLED", True)

    def run(fn):
        async def case():
            await db.init_db()
            c = await db.get_connection()
            try:
                await fn(c, trading_day(time.time(), KR))
            finally:
                await c.close()
        asyncio.run(case())
    return run


async def submit(c, symbol, qty, no, side="buy", market=KR):
    iid = await db.create_order_intent(c, await db.new_cycle(c), symbol, side, qty,
                                       "limit", 100, "replay", market)
    await db.update_order_intent(c, iid, "SUBMITTED", str(no))
    return iid


def kr(symbol, no, qty, done, gross, side="buy"):
    return dict(pdno=symbol, odno=str(no), sll_buy_dvsn_cd="02" if side == "buy" else "01",
                ord_qty=qty, tot_ccld_qty=done, tot_ccld_amt=gross, avg_prvs=round(gross/max(done, 1)))


def meritz_row(day, done, gross, remaining):
    return dict(pdno="ABC", odno="123", sll_buy_dvsn_cd="02", ft_ord_qty=1,
                ft_ccld_qty=done, cntg_dqty=done, cntg_camt=gross, ncnt_odqt=remaining,
                crcd="USD", oder_date=day, oder_rctf_cncl_cls_code="0", aspr_type_code="2",
                oder_cnfr_yn="Y", oder_cond_cls_code="0", ovrs_stck_oder_stat_cls_code="0")


@pytest.mark.parametrize("ws,rest,allowed", [
    ("100.3085", "100.31", True), ("100.3104", "100.31", True),
    ("100.305", "100.31", False), ("100.3085", "100.30", False),
    ("100.3085", "100.3090", False),
])
def test_meritz_cent_settlement(replay, monkeypatch, ws, rest, allowed):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    @replay
    async def run(c, _):
        day = trading_day(time.time(), US)
        iid = await submit(c, "ABC", 1, 123, market=US)
        intent = (await rows(c, "SELECT * FROM order_intents WHERE intent_id=?", (iid,)))[0]
        await ws_fill(c, intent, 1, float(ws), time.time())
        raw = [meritz_row(day, 1, rest, 0)]
        for _ in range(2):
            assert not await audit_day(c, US, day, raw)
            assert bool(await rows(c, "SELECT * FROM ledger_holds")) != allowed
            assert await totals(c, iid) == (1, Decimal(rest if allowed else ws))
            assert (await rows(c, "SELECT price FROM fills"))[0][0] == float(ws)
            assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='MERITZ_USD_ROUNDING'")) == int(allowed)


def test_meritz_expiry_needs_complete_history_and_prior_working_qty(replay, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")
    @replay
    async def run(c, _):
        day = "20261222"
        now = datetime(2026,12,22,12,tzinfo=zone(US)).timestamp()
        iid = await submit(c, "ABC", 1, 123, market=US)
        await c.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now, iid))
        await c.commit()
        async def check(row, expected="SUBMITTED", complete=True):
            assert not await audit_day(c, US, day, [row], complete=complete)
            for table in ("order_intents", "broker_orders"):
                assert (await rows(c, f"SELECT status FROM {table}"))[0][0] == expected
        zero = meritz_row(day, 0, "0", 0)
        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: now + 86400)
            await check(zero)
            await check(meritz_row(day, 0, "0", 1))
            m.setattr(time, "time", lambda: now)
            await check(zero)
            m.setattr(time, "time", lambda: now + 86400)
            await check(zero, complete=False)
            await check(dict(zero, ncnt_odqt=None))
            await check(dict(zero, oder_cond_cls_code="1"))
            await check(zero, "CANCELLED")
            await check(zero, "CANCELLED")
        assert not await rows(c, "SELECT * FROM fills")
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='MERITZ_DAY_EXPIRED'")) == 1


async def totals(c, iid):
    data = await rows(c, "SELECT qty,price,amount FROM fills LEFT JOIN ledger_amounts USING(fill_id) "
                      "WHERE intent_id=?", (iid,))
    return sum(r[0] for r in data), sum(Decimal(r[2]) if r[2] else Decimal(str(r[0]*r[1])) for r in data)


def test_ten_historical_gaps(replay):
    @replay
    async def run(c, day):
        cases = [
            ("454780", 3, 2, 102600, 307800, "buy"), ("051500", 37, 21, 20411, 755650, "buy"),
            ("036460", 15, 8, 38200, 573000, "buy"), ("000660", 1, 0, 0, 1810000, "sell"),
            ("214150", 11, 1, 23000, 253000, "buy"), ("251970", 7, 2, 77100, 539700, "sell"),
            ("086450", 18, 4, 26600, 478800, "sell"), ("005930", 4, 0, 0, 1089000, "sell"),
            ("365780", 11, 4, 86811, 954950, "sell"),
        ]
        records, expected = [], {}
        for no, (sym, qty, old, price, total, side) in enumerate(cases, 1):
            iid = await submit(c, sym, qty, no, side)
            if old:
                await db.record_rest_fill(c, iid, old, price)
            await db.update_order_intent(c, iid, "FILLED")
            records.append(kr(sym, no, qty, qty, total, side))
            expected[iid] = (qty, total)
        assert len(await audit_day(c, KR, day, records)) == 9
        assert not await audit_day(c, KR, day, records[::-1])
        for iid, pair in expected.items():
            assert await totals(c, iid) == pair
        iid = await submit(c, "SCHD", 4, "001", market=US)
        await db.update_order_intent(c, iid, "SUBMITTED", "2")
        parent = dict(pdno="SCHD", odno="1", sll_buy_dvsn_cd="02", ft_ord_qty=4,
                      ft_ccld_qty=0, cntg_camt=0, ft_ord_unpr3="35.58")
        child = dict(parent, odno="2", orgl_oder_no="1", ft_ccld_qty=4, cntg_camt="142.80",
                     cntg_no="123", ft_ord_unpr3="35.70")
        usday = trading_day(time.time(), US)
        assert len(await audit_day(c, US, usday, [child, child, parent])) == 1
        assert not await audit_day(c, US, usday, [parent, child])
        assert await totals(c, iid) == (4, Decimal("142.80"))
        assert not await rows(c, "SELECT * FROM ledger_holds")
        await audit_day(c, US, usday, [parent, dict(child, cntg_camt=150)])
        assert (await rows(c, "SELECT detail FROM ledger_holds"))[0][0].startswith("execution ID")
        assert await totals(c, iid) == (4, Decimal("142.80"))


def test_concurrent_notices_and_cumulative_replay(replay):
    @replay
    async def run(c, day):
        iid = await submit(c, "A", 20, 42)
        intent = (await db.get_unresolved_intents(c))[0]
        rng = random.Random(42)
        total = 0
        for done in range(1, 21):
            price = rng.randrange(100, 200)
            total += price
            record = kr("A", 42, 20, done, total)
            await asyncio.gather(ws_fill(c, intent, 1, price, time.time()),
                                 audit_day(c, KR, day, [record, record]))
            assert await totals(c, iid) == (done, total)
        await _cancel_ack(c, iid)
        assert not await db.get_unresolved_intents(c)
        await audit_day(c, KR, day, [kr("A", 42, 20, 1, 101), kr("B", 43, 1, 1, 100)])
        assert await totals(c, iid) == (20, total)
        assert (await service.report(c))["external"] == 1
        with pytest.raises(db.StaleTargetError):
            await submit(c, "A", 1, 44)
        await audit_day(c, KR, day, [record])
        assert not await rows(c, "SELECT * FROM ledger_holds")
        await audit_day(c, KR, "20000101", [kr("A", 42, 1, 1, 100)])
        assert (await service.report(c))["external"] == 2


def test_uncertain_dispatch_is_never_repeated(replay, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "IS_MOCK", True)

    @replay
    async def run(c, day):
        iid = await db.create_order_intent(c, await db.new_cycle(c), "X", "buy", 1, "limit", 1, "test")
        send = AsyncMock(side_effect=TimeoutError)
        with pytest.raises(TimeoutError):
            await guarded_send(c, iid, send)
        with pytest.raises(TradingHalted):
            await guarded_send(c, iid, send)
        assert send.await_count == 1
        await audit_day(c, KR, day, [kr("X", 1, 1, 1, 1)])
        assert (await service.report(c))["holds"]
        assert await totals(c, iid) == (0, 0)


def test_positions_and_scheduling(replay):
    assert len({d for d, _ in service.schedule(KR, datetime(2026, 12, 19, tzinfo=zone(KR)))}) == 5

    @replay
    async def run(c, day):
        await service.snapshot(c, KR, {"X": 5})
        await audit_day(c, KR, day, [kr("X", 1, 3, 3, 300)])
        await service.snapshot(c, KR, {"X": 7})
        await service.snapshot(c, KR, {"X": 7})
        assert (await service.report(c))["holds"][0]["reason"] == "POSITION"
        await service.snapshot(c, KR, {"X": 8})
        assert not (await service.report(c))["holds"]
        assert not await rows(c, "SELECT * FROM fills")


def test_manual_order_revision_and_late_agent_link(replay):
    @replay
    async def run(c, day):
        original = kr("A", 1, 3, 0, 0)
        revised = dict(kr("A", 2, 3, 3, 300), orgn_odno="1")
        manual = dict(kr("B", 3, 5, 2, 200, "sell"), cncl_yn="Y")
        records = [original, revised, manual]
        for _ in range(2):
            assert not await audit_day(c, KR, day, records)
        query = "SELECT order_source,executed FROM broker_orders ORDER BY order_no"
        assert [tuple(r) for r in await rows(c, query)] == [
            ("계좌주 수동 매매", 0), ("계좌주 수동 매매", 3), ("계좌주 수동 매매", 2)]
        assert not await rows(c, "SELECT * FROM order_intents")
        assert not await rows(c, "SELECT * FROM fills")
        iid = await submit(c, "A", 3, 1)
        await audit_day(c, KR, day, records)
        assert [tuple(r) for r in await rows(c, query)] == [
            ("에이전트 주문", 0), ("에이전트 주문", 3), ("계좌주 수동 매매", 2)]
        assert await totals(c, iid) == (3, 300)
        assert (await service.report(c))["external"] == 1


def test_existing_manual_order_migration_and_old_writer(replay):
    from core.ledger.schema import ensure_order_source

    @replay
    async def run(c, day):
        await c.execute("ALTER TABLE broker_orders DROP COLUMN order_source")
        old_insert = "INSERT INTO broker_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
        args = (KR, day, "7", "", None, "A", "sell", 1, 1, "100", "FILLED", time.time())
        await c.execute(old_insert, args)
        await ensure_order_source(c)
        await ensure_order_source(c)
        await c.execute(old_insert, (KR, day, "8", *args[3:]))
        assert [r[0] for r in await rows(c, "SELECT order_source FROM broker_orders")] == [
            "계좌주 수동 매매", "계좌주 수동 매매"]


def test_domestic_day_expiry_zero_fill_and_guards(replay, monkeypatch):
    @replay
    async def run(c, _):
        day = "20261222"
        now = datetime(2026, 12, 22, 12, tzinfo=zone(KR)).timestamp()
        iid = await submit(c, "005930", 2, 101, market=KR)
        await c.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now, iid))
        await c.execute(
            "INSERT INTO ledger_holds VALUES(?,?,?,?,?)",
            (KR, "005930", "UNVERIFIED_OPEN_ORDER", "absent", now),
        )
        await c.commit()
        open_row = dict(kr("005930", 101, 2, 0, 0), ord_dt=day)
        rsvn_row = dict(open_row, rsvn_ord_end_dt="20261230")

        async def check(row, expected="SUBMITTED", complete=True):
            assert not await audit_day(c, KR, day, [row], complete=complete)
            for table in ("order_intents", "broker_orders"):
                assert (await rows(c, f"SELECT status FROM {table}"))[0][0] == expected

        with monkeypatch.context() as m:
            # Same trading day must stay open.
            m.setattr(time, "time", lambda: now + 3600)
            await check(open_row, "SUBMITTED")
            # Next day but incomplete page or active reservation order must stay open.
            m.setattr(time, "time", lambda: now + 86400)
            await check(open_row, "SUBMITTED", complete=False)
            await check(rsvn_row, "SUBMITTED")
            # Complete history after KST rollover resolves to CANCELLED idempotently.
            await check(open_row, "CANCELLED")
            await check(open_row, "CANCELLED")

        assert not await rows(c, "SELECT * FROM fills")
        assert not await rows(c, "SELECT * FROM ledger_holds")
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='KIS_DAY_EXPIRED'")) == 1
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='RESOLVED' AND detail='UNVERIFIED_OPEN_ORDER'")) == 1


def test_domestic_day_expiry_partial_fill_and_revised_chain(replay, monkeypatch):
    @replay
    async def run(c, _):
        day = "20261222"
        now = datetime(2026, 12, 22, 12, tzinfo=zone(KR)).timestamp()
        iid = await submit(c, "000660", 10, 1, market=KR)
        await db.record_order_revision(c, iid, 105, new_order_no="2")
        await c.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now, iid))
        await c.commit()
        parent = dict(kr("000660", 1, 10, 4, 400), ord_dt=day)
        child = dict(kr("000660", 2, 6, 0, 0), ord_dt=day, orgn_odno="1")

        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: now + 86400)
            changes = await audit_day(c, KR, day, [parent, child])
            assert len(changes) == 1
            assert not await audit_day(c, KR, day, [parent, child])

        assert await totals(c, iid) == (4, Decimal("400"))
        assert (await rows(c, "SELECT status FROM order_intents WHERE intent_id=?", (iid,)))[0][0] == "CANCELLED"
        assert (await rows(c, "SELECT status FROM broker_orders WHERE order_no='2'"))[0][0] == "CANCELLED"
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='KIS_DAY_EXPIRED'")) == 1


def test_domestic_day_expiry_manual_order_clears_hold(replay, monkeypatch):
    @replay
    async def run(c, _):
        day = "20261222"
        now = datetime(2026, 12, 22, 12, tzinfo=zone(KR)).timestamp()
        manual = dict(kr("035420", 77, 3, 0, 0, "sell"), ord_dt=day)
        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: now)
            await audit_day(c, KR, day, [manual])
            assert (await rows(c, "SELECT reason FROM ledger_holds"))[0][0] == f"EXTERNAL:{day}/77"
            m.setattr(time, "time", lambda: now + 86400)
            await audit_day(c, KR, day, [manual])
            await audit_day(c, KR, day, [manual])

        assert not await rows(c, "SELECT * FROM order_intents")
        assert not await rows(c, "SELECT * FROM fills")
        assert not await rows(c, "SELECT * FROM ledger_holds")
        assert (await rows(c, "SELECT status FROM broker_orders WHERE order_no='77'"))[0][0] == "CANCELLED"
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='KIS_DAY_EXPIRED'")) == 1


def test_meritz_day_expiry_partial_fill(replay, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")

    @replay
    async def run(c, _):
        day = "20261222"
        now = datetime(2026, 12, 22, 12, tzinfo=zone(US)).timestamp()
        iid = await submit(c, "SGOV", 10, 501, market=US)
        await c.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now, iid))
        await c.commit()
        working = dict(meritz_row(day, 4, "401.20", 6), pdno="SGOV", odno="501", ft_ord_qty=10)
        expired = dict(working, ncnt_odqt=0)

        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: now)
            assert len(await audit_day(c, US, day, [working])) == 1
            assert (await rows(c, "SELECT status FROM order_intents"))[0][0] == "PARTIALLY_FILLED"
            m.setattr(time, "time", lambda: now + 86400)
            assert not await audit_day(c, US, day, [expired])
            assert not await audit_day(c, US, day, [expired])

        assert await totals(c, iid) == (4, Decimal("401.20"))
        assert (await rows(c, "SELECT status FROM order_intents"))[0][0] == "CANCELLED"
        assert (await rows(c, "SELECT status FROM broker_orders WHERE order_no='501'"))[0][0] == "CANCELLED"
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='MERITZ_DAY_EXPIRED'")) == 1


def test_meritz_day_expiry_revised_chain(replay, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")

    @replay
    async def run(c, _):
        day = "20261222"
        now = datetime(2026, 12, 22, 12, tzinfo=zone(US)).timestamp()
        iid = await submit(c, "OZEM", 5, 100, market=US)
        await db.record_order_revision(c, iid, 31.0, new_order_no="101")
        await c.execute("UPDATE order_intents SET created_at=? WHERE intent_id=?", (now, iid))
        await c.commit()
        parent = dict(meritz_row(day, 0, "0", 0), pdno="OZEM", odno="100", ft_ord_qty=5)
        child_working = dict(
            meritz_row(day, 0, "0", 5),
            pdno="OZEM", odno="101", orgl_oder_no="100", ft_ord_qty=5, oder_rctf_cncl_cls_code="1",
        )
        child_expired = dict(child_working, ncnt_odqt=0)

        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: now)
            await audit_day(c, US, day, [parent, child_working])
            assert (await rows(c, "SELECT status FROM order_intents"))[0][0] == "SUBMITTED"
            m.setattr(time, "time", lambda: now + 86400)
            await audit_day(c, US, day, [parent, child_expired])
            await audit_day(c, US, day, [parent, child_expired])

        assert not await rows(c, "SELECT * FROM fills")
        assert (await rows(c, "SELECT status FROM order_intents"))[0][0] == "CANCELLED"
        assert (await rows(c, "SELECT status FROM broker_orders WHERE order_no='101'"))[0][0] == "CANCELLED"
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='MERITZ_DAY_EXPIRED'")) == 1


def test_meritz_day_expiry_manual_order_clears_hold(replay, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "meritz")

    @replay
    async def run(c, _):
        day = "20261222"
        now = datetime(2026, 12, 22, 12, tzinfo=zone(US)).timestamp()
        working = dict(meritz_row(day, 0, "0", 2), pdno="SGOV", odno="888", ft_ord_qty=2)
        expired = dict(working, ncnt_odqt=0)

        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: now)
            await audit_day(c, US, day, [working])
            assert (await rows(c, "SELECT reason FROM ledger_holds"))[0][0] == f"EXTERNAL:{day}/888"
            m.setattr(time, "time", lambda: now + 86400)
            await audit_day(c, US, day, [expired])
            await audit_day(c, US, day, [expired])

        assert not await rows(c, "SELECT * FROM order_intents")
        assert not await rows(c, "SELECT * FROM fills")
        assert not await rows(c, "SELECT * FROM ledger_holds")
        assert (await rows(c, "SELECT status FROM broker_orders WHERE order_no='888'"))[0][0] == "CANCELLED"
        assert len(await rows(c, "SELECT * FROM reconciliation_log WHERE kind='MERITZ_DAY_EXPIRED'")) == 1


def test_service_tick_rechecks_provisional_past_day_on_open_resolution(replay, monkeypatch):
    monkeypatch.setattr(settings, "BROKER", "kis")
    monkeypatch.setattr(settings, "IS_MOCK", True)

    @replay
    async def run(c, _):
        day = "20261222"
        t_day = datetime(2026, 12, 22, 10, tzinfo=zone(KR)).timestamp()
        manual = dict(kr("035420", 99, 2, 0, 0, "buy"), ord_dt=day)
        await c.execute(
            "INSERT INTO ledger_baseline_statements("
            "market,statement_date,symbol,qty,cash_balance,currency,source,verified_at,note"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (KR, day, "035420", 0.0, 0.0, "KRW", "kis_balance_api", t_day, ""),
        )
        await c.commit()

        from core.kis_domestic import PagedRows
        from core.ledger.reconcile import audit_eod_bidirectional

        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: t_day)
            await audit_day(c, KR, day, [manual], exchange_scope="ALL")
            status_before = await audit_eod_bidirectional(c, KR, day)
            assert status_before["status"] == "PROVISIONAL"

            # Next day tick: EXTERNAL hold triggers ("open") audit, clears hold, and promotes PROVISIONAL -> CONFIRMED.
            next_day = datetime(2026, 12, 23, 10, tzinfo=zone(KR)).timestamp()
            m.setattr(time, "time", lambda: next_day)
            m.setattr(service, "fetch_day", AsyncMock(return_value=PagedRows([manual], pages=1, complete=True, exchange_scope="ALL")))
            m.setattr(service, "read_holdings", AsyncMock(return_value={}))
            m.setattr(service, "schedule", lambda market, now: [])
            await service.tick(c, object())

        assert not await rows(c, "SELECT * FROM ledger_holds")
        period = (await rows(c, "SELECT status FROM ledger_period_status WHERE market=? AND trading_day=?", (KR, day)))[0][0]
        assert period == "CONFIRMED"
