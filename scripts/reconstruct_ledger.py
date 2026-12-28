"""과거 원장 재구성 및 양방향 감사 CLI (P0-2).

기본 동작은 읽기 전용 `--dry-run`이다. 운영 DB를 직접 수정하지 않고,
반드시 백업 사본에서 리포트·멱등성(2회 재생 일치)을 확인한 뒤 사용자 별도 승인 후 반영한다.

예시:
    uv run python scripts/reconstruct_ledger.py --db /tmp/copy_real.db --market domestic
    uv run python scripts/reconstruct_ledger.py --db /tmp/copy_real.db --market domestic --broker-json /tmp/kis_all.json
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from decimal import Decimal
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiosqlite

from core.ledger.model import Conflict, canonical_payload_hash, currency_quantum, key, number, trading_day
from core.ledger.reconcile import audit_day, audit_eod_bidirectional, pure_aggregate_broker_day
from core.ledger.schema import SCHEMA as LEDGER_SCHEMA, ensure_order_source

LEGACY_MANUAL_REASON_HINTS = ("manual", "수동", "sync", "동기화", "external")


def _is_legacy_manual_sync_intent(intent: Dict[str, Any]) -> bool:
    reason = str(intent.get("reason") or "").lower()
    odno = str(intent.get("kis_order_no") or "").upper()
    if odno.startswith(("MANUAL_", "SYNC_", "EXT_")):
        return True
    return any(hint in reason for hint in LEGACY_MANUAL_REASON_HINTS)


async def analyze_database(
    db_path: Path,
    *,
    market: str,
    broker_rows: Optional[List[Dict[str, Any]]] = None,
    apply_changes: bool = False,
) -> Dict[str, Any]:
    """DB 복사본(dry-run) 또는 지정 DB(apply)에서 과거 원장 감사 및 재구성을 수행한다."""
    tmp_dir = None
    work_path = db_path
    if not apply_changes:
        tmp_dir = tempfile.TemporaryDirectory(prefix="jarvis_reconstruct_")
        work_path = Path(tmp_dir.name) / db_path.name
        # 읽기 전용 SQLite backup API로 WAL 실행 중에도 일관된 스냅샷을 안전하게 복제한다(원본 무변경)
        src_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        dst_conn = sqlite3.connect(str(work_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

    conn = await aiosqlite.connect(str(work_path))
    conn.row_factory = aiosqlite.Row
    try:
        await conn.executescript(LEDGER_SCHEMA)
        await ensure_order_source(conn)
        await conn.commit()

        # 1. 과거 order_intents 중 수동 동기화 흔적 / 브로커 미연결 의도 식별
        intents = [
            dict(r)
            for r in await conn.execute_fetchall(
                "SELECT * FROM order_intents WHERE market=? "
                "AND COALESCE(kis_order_no,'') NOT GLOB 'SIM_*' "
                "AND COALESCE(kis_order_no,'') NOT GLOB 'SHADOW_*' "
                "ORDER BY created_at",
                (market,),
            )
        ]
        fills_by_intent: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for f in await conn.execute_fetchall(
            "SELECT f.*, a.amount AS ledger_amount FROM fills f "
            "LEFT JOIN ledger_amounts a USING(fill_id)"
        ):
            fills_by_intent[f["intent_id"]].append(dict(f))

        legacy_manual_candidates: List[Dict[str, Any]] = []
        for it in intents:
            if _is_legacy_manual_sync_intent(it):
                legacy_manual_candidates.append({
                    "intent_id": it["intent_id"],
                    "symbol": it["symbol"],
                    "side": it["side"],
                    "qty": it["qty"],
                    "price": it["price"],
                    "day": trading_day(it["created_at"], market),
                    "reason": it.get("reason"),
                    "kis_order_no": it.get("kis_order_no"),
                })
                await conn.execute(
                    "INSERT OR IGNORE INTO intent_attribution_overrides(intent_id,attribution,reason,updated_at) "
                    "VALUES(?,?,?,?)",
                    (it["intent_id"], "UNCLASSIFIED", f"legacy_manual_sync:{it.get('reason')}", time.time()),
                )
        await conn.commit()

        # 2. 브로커 원본(broker_rows 제공 시) 2회 재생(멱등성) 및 일별 대조
        replay_results: Dict[str, Any] = {}
        missing_in_internal: List[Dict[str, Any]] = []
        amount_diffs: List[Dict[str, Any]] = []
        idempotent_all = True

        if broker_rows is not None:
            by_day: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for row in broker_rows:
                day = str(row.get("ord_dt") or "").replace("-", "")[:8]
                if len(day) == 8 and day.isdigit():
                    by_day[day].append(row)

            for day in sorted(by_day):
                day_rows = by_day[day]
                try:
                    pass1 = pure_aggregate_broker_day(day_rows, market, day)
                    pass2 = pure_aggregate_broker_day(day_rows, market, day)
                    same_pure = pass1 == pass2
                except Conflict as exc:
                    idempotent_all = False
                    replay_results[day] = {"error": str(exc), "idempotent": False}
                    continue

                await audit_day(
                    conn, market, day, day_rows,
                    stage="reconstruct",
                    exchange_scope="ALL" if market == "domestic" else "US",
                    pages=1,
                    complete=True,
                    external_attribution="UNCLASSIFIED",
                )
                snap1 = await _snapshot_day_totals(conn, market, day)
                # 동일 원본 2회차 재생
                await audit_day(
                    conn, market, day, day_rows,
                    stage="reconstruct",
                    exchange_scope="ALL" if market == "domestic" else "US",
                    pages=1,
                    complete=True,
                    external_attribution="UNCLASSIFIED",
                )
                snap2 = await _snapshot_day_totals(conn, market, day)
                day_idem = same_pure and (snap1 == snap2)
                if not day_idem:
                    idempotent_all = False

                eod = await audit_eod_bidirectional(conn, market, day, verify_replay_rows=day_rows)
                replay_results[day] = {
                    "row_count": len(day_rows),
                    "idempotent": day_idem,
                    "eod_status": eod["status"],
                    "reasons": eod["reasons"],
                    "payload_sha256": canonical_payload_hash(day_rows),
                }

                # 증권사에는 체결이 있으나 내부 fills/intent 연결이 없는 건 추출
                for b in await conn.execute_fetchall(
                    "SELECT b.*, bm.exchange_code, "
                    "COALESCE(bm.attribution, CASE WHEN b.intent_id IS NOT NULL THEN 'AGENT' ELSE 'MANUAL_OWNER' END) AS attribution "
                    "FROM broker_orders b LEFT JOIN broker_order_meta bm USING(market,trading_day,order_no) "
                    "WHERE b.market=? AND b.trading_day=? AND b.executed>0",
                    (market, day),
                ):
                    if b["intent_id"] is None:
                        missing_in_internal.append({
                            "trading_day": day,
                            "order_no": b["order_no"],
                            "symbol": b["symbol"],
                            "side": b["side"],
                            "executed": b["executed"],
                            "amount": b["amount"],
                            "exchange_code": b["exchange_code"],
                            "attribution": b["attribution"],
                        })

        # 3. 내부 체결 vs 브로커 체결 금액 차이 (통화 최소 단위 이상, 예: 일반 2원 차이 탐지)
        quantum = currency_quantum(market)
        for b in await conn.execute_fetchall(
            "SELECT * FROM broker_orders WHERE market=? AND intent_id IS NOT NULL", (market,)
        ):
            own_fills = fills_by_intent.get(b["intent_id"], [])
            f_qty = sum(int(round(float(f["qty"]))) for f in own_fills)
            f_amt = sum(
                (number(f["ledger_amount"]) if f["ledger_amount"] is not None
                 else number(f["qty"]) * number(f["price"]) for f in own_fills),
                Decimal(0),
            )
            b_amt = number(b["amount"])
            diff = b_amt - f_amt
            if abs(diff) >= quantum * Decimal("0.5") or f_qty != int(b["executed"]):
                amount_diffs.append({
                    "trading_day": b["trading_day"],
                    "order_no": b["order_no"],
                    "intent_id": b["intent_id"],
                    "symbol": b["symbol"],
                    "broker_qty": int(b["executed"]),
                    "fill_qty": f_qty,
                    "broker_amount": str(b_amt),
                    "fill_amount": str(f_amt),
                    "diff": str(diff),
                })

        # 4. 오프닝 수량 음수 보정(mismatch) 점검 (모의 4종목 / 미장 ANT -1주 등)
        positions = {
            r["symbol"]: dict(r)
            for r in await conn.execute_fetchall("SELECT * FROM positions")
        }
        opening_mismatches: List[Dict[str, Any]] = []
        net_by_sym: Dict[str, float] = defaultdict(float)
        for it in intents:
            if it["status"] != "FILLED" and not fills_by_intent.get(it["intent_id"]):
                continue
            own = fills_by_intent.get(it["intent_id"])
            q = sum(float(f["qty"]) for f in own) if own else float(it["qty"])
            net_by_sym[it["symbol"]] += q if it["side"] == "buy" else -q
        for sym in sorted(set(positions) | set(net_by_sym)):
            cur_qty = float((positions.get(sym) or {}).get("qty") or 0.0)
            raw_open = cur_qty - net_by_sym.get(sym, 0.0)
            if raw_open < -1e-9:
                opening_mismatches.append({
                    "symbol": sym,
                    "positions_qty": cur_qty,
                    "internal_net_qty": net_by_sym.get(sym, 0.0),
                    "implied_opening_qty": raw_open,
                })

        # 5. 일별 확정/잠정 요약
        if broker_rows is None:
            existing_days = sorted({
                r[0] for r in await conn.execute_fetchall(
                    "SELECT DISTINCT trading_day FROM broker_orders WHERE market=?", (market,)
                )
            })
            for day in existing_days:
                eod = await audit_eod_bidirectional(conn, market, day)
                replay_results[day] = {
                    "eod_status": eod["status"],
                    "reasons": eod["reasons"],
                }

        if apply_changes:
            await conn.commit()

        return {
            "db_path": str(db_path),
            "mode": "APPLY" if apply_changes else "DRY_RUN",
            "market": market,
            "intents_total": len(intents),
            "legacy_manual_candidates": legacy_manual_candidates,
            "broker_missing_in_internal": missing_in_internal,
            "amount_or_qty_diffs": amount_diffs,
            "opening_mismatches": opening_mismatches,
            "idempotent_replay_ok": idempotent_all,
            "days_audited": replay_results,
        }
    finally:
        await conn.close()
        if tmp_dir is not None:
            tmp_dir.cleanup()


async def _snapshot_day_totals(conn: aiosqlite.Connection, market: str, day: str) -> Dict[str, Any]:
    b = await conn.execute_fetchall(
        "SELECT b.order_no,b.symbol,b.side,b.executed,b.amount,"
        "COALESCE(bm.attribution, CASE WHEN b.intent_id IS NOT NULL THEN 'AGENT' ELSE 'MANUAL_OWNER' END) "
        "FROM broker_orders b LEFT JOIN broker_order_meta bm USING(market,trading_day,order_no) "
        "WHERE b.market=? AND b.trading_day=? ORDER BY b.order_no",
        (market, day),
    )
    f = await conn.execute_fetchall(
        "SELECT f.intent_id, SUM(f.qty) AS qty, SUM(COALESCE(CAST(a.amount AS REAL), f.qty*f.price)) AS amt "
        "FROM fills f LEFT JOIN ledger_amounts a USING(fill_id) GROUP BY f.intent_id ORDER BY f.intent_id"
    )
    return {
        "broker": [tuple(r) for r in b],
        "fills": [tuple(r) for r in f],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Finance Jarvis 과거 원장 재구성 및 양방향 감사")
    parser.add_argument("--db", required=True, help="대상 SQLite DB 경로 (운영 DB 직접 수정 금지, 사본 권장)")
    parser.add_argument("--market", choices=("domestic", "overseas"), required=True)
    parser.add_argument("--broker-json", help="증권사 전체 체결 원본 JSON 파일 경로 (리스트)")
    parser.add_argument("--apply", action="store_true", help="실제 DB에 반영 (기본은 읽기 전용 dry-run)")
    parser.add_argument(
        "--confirm-target",
        action="store_true",
        help="--apply 사용 시 대상 DB 변경을 명시 확인",
    )
    parser.add_argument("--repair-meritz-day", metavar="YYYYMMDD")
    parser.add_argument("--out", help="JSON 리포트 저장 경로")
    args = parser.parse_args()

    db_path = Path(args.db).resolve()
    if not db_path.exists():
        raise SystemExit(f"DB 파일이 존재하지 않습니다: {db_path}")

    if args.apply:
        if not args.confirm_target:
            raise SystemExit("--apply 사용 시 --confirm-target 플래그가 필요합니다.")
        if db_path.parent.name == "data" and db_path.name.startswith("jarvis"):
            raise SystemExit(
                f"안전 차단: 운영 data/ 디렉토리 DB({db_path.name}) 직접 수정은 금지됩니다. "
                "백업 사본에서 먼저 검증 후 별도 승인 절차를 따르세요."
            )

    broker_rows = None
    if args.broker_json:
        raw = json.loads(Path(args.broker_json).read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise SystemExit("--broker-json은 주문/체결 dict 리스트여야 합니다.")
        broker_rows = raw

    if args.repair_meritz_day:
        from core.ledger.meritz_repair import verify_repair
        if args.market != "overseas" or broker_rows is not None:
            raise SystemExit("메리츠 복구에는 DB에 저장된 원본만 사용합니다.")
        report = verify_repair(db_path, args.repair_meritz_day, args.apply)
    else:
        report = asyncio.run(analyze_database(
            db_path, market=args.market, broker_rows=broker_rows, apply_changes=args.apply))
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(rendered, encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
