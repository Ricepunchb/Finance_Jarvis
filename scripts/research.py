"""Snapshot -> accounting and shadow evaluation -> separate research DB."""

import argparse
import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import aiosqlite

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import db
from core.ledger.model import zone
from core.repositories import research, settlement
from core.repositories.observations import session_at
from core.research import history, pipeline


async def reconcile(path, market, start, end, statement):
    async with aiosqlite.connect(path) as c:
        c.row_factory = aiosqlite.Row
        await c.executescript(db.SCHEMA)
        await db._migrate_add_missing_columns(c)
        await c.commit()
        if statement and statement.is_file():
            with statement.open(encoding="utf-8-sig") as file:
                await settlement.import_statement(c, market, file)
        prior = history.days_in(
            market,
            str(date.fromisoformat(start) - timedelta(days=15)),
            str(date.fromisoformat(start) - timedelta(days=1)),
        )[-1]
        return await settlement.report(c, market, prior, end)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--output", type=Path, default=Path("data/research"))
    parser.add_argument("--profile", choices=[*pipeline.PROFILES, "all"], default="all")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--statements", type=Path, help="directory of <profile>.csv")
    parser.add_argument(
        "--record-shadow",
        action="store_true",
        help="Register only today’s verified close for prospective review",
    )
    parser.add_argument("--mode", choices=["daily", "intraday"], default="daily")
    parser.add_argument(
        "--december-audit",
        action="store_true",
        help="Include separately documented ISA SOR estimate",
    )
    parser.add_argument(
        "--costs",
        type=Path,
        help="Per-profile JSON decimal fee, slippage and tax rates",
    )
    args = parser.parse_args()
    costs = json.loads(args.costs.read_text()) if args.costs else {}
    if args.statements and not args.statements.is_dir():
        parser.error("Missing statement directory")
    if (
        args.start != date.fromisoformat(args.start).isoformat()
        or args.end != date.fromisoformat(args.end).isoformat()
        or args.start > args.end
    ):
        parser.error("Expected ordered YYYY-MM-DD dates")
    for name, values in costs.items():
        if (
            name not in pipeline.PROFILES
            or set(values) - {"fee", "slippage", "tax"}
            or any(not 0 <= v < 1 for v in values.values())
        ):
            parser.error("Invalid costs")
    profiles = ["real", "isa", "meritz"] if args.profile == "all" else [args.profile]
    with tempfile.TemporaryDirectory() as folder:
        paths = {}
        merged = {}
        digests = {}
        for p in profiles:
            src = (args.data / f"jarvis_{p}.db").resolve()
            path = Path(folder) / src.name
            with (
                sqlite3.connect(src.as_uri() + "?mode=ro", uri=True) as source,
                sqlite3.connect(path) as snap,
            ):
                source.backup(snap)
                snap.row_factory = sqlite3.Row
                if p != "meritz":
                    merged.update(history.prices(snap, "domestic", args.end, 0)[1])
            source.close()
            snap.close()
            paths[p] = path
            with path.open("rb") as raw:
                digests[p] = hashlib.file_digest(raw, "sha256").hexdigest()
        for p, path in paths.items():
            market = pipeline.PROFILES[p][0]
            now = datetime.now(zone(market))
            limit = now.date() - timedelta(
                days=int(not session_at(market, now.timestamp()))
            )
            end = min(date.fromisoformat(args.end), limit).isoformat()
            trading_days = history.days_in(market, args.start, end)
            if not trading_days:
                print(p, "INSUFFICIENT no completed session")
                continue
            end = trading_days[-1]
            statement = args.statements / f"{p}.csv" if args.statements else None
            quality = asyncio.run(reconcile(path, market, args.start, end, statement))
            adjustments = []
            if args.december_audit and p == "isa" and args.start <= "2026-12-14" <= end:
                adjustments = [("2026-12-14", "086450", -5, 28100)]
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as c:
                c.row_factory = sqlite3.Row
                report, panel = pipeline.run(
                    c,
                    p,
                    args.start,
                    end,
                    quality,
                    adjustments,
                    merged if p != "meritz" else None,
                    args.mode,
                    costs.get(p),
                )
            report["provenance"] = {
                "snapshot_sha256": {
                    k: v
                    for k, v in digests.items()
                    if pipeline.PROFILES[k][0] == market
                },
                "statement_sha256": hashlib.sha256(statement.read_bytes()).hexdigest()
                if statement and statement.is_file()
                else None,
            }
            dest = research.save(
                args.output,
                report,
                panel,
                record=args.record_shadow,
                current_session=session_at(market, now.timestamp()),
            )
            print(
                p,
                dest,
                quality["status"],
                json.dumps(
                    {
                        k: v
                        for k, v in report["diagnostic"].items()
                        if k not in ("symbols", "delayed_records", "buy_labels")
                    }
                ),
            )


if __name__ == "__main__":
    main()
