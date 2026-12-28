"""Read-only summaries of the current profile's last offline evaluation."""

from pathlib import Path

from fastapi import APIRouter

from api.deps import with_conn
from core.accounting import currency_for
from core.config import settings
from core.ledger.service import market_name
from core.repositories import research

router = APIRouter()


def _saved():
    profile = settings.PROFILE_NAME
    report = research.latest(Path(settings.DB_PATH).parent / "research", profile)
    if report and report["currency"] == currency_for(market_name()):
        return report
    return None


async def _counts(c):
    async def count(sql):
        return (await c.execute_fetchall(sql, (market_name(),)))[0][0]

    return {
        "holds": await count("SELECT count(*) FROM ledger_holds WHERE market=?"),
        "pending_transactions": await count("""SELECT count(*) FROM transaction_review t
             WHERE market=? AND NOT EXISTS(SELECT 1 FROM flow_refs f JOIN cash_flows c ON f.flow_id=c.id
             WHERE f.reference=t.reference AND f.market=t.market AND c.verified=1)"""),
        "unverified_flows": await count(
            "SELECT count(*) FROM cash_flows WHERE market=? AND verified=0"
        ),
    }


@router.get("/analytics/data-quality")
async def data_quality():
    counts = await with_conn(_counts)
    report = _saved()
    summary = {
        "profile": settings.PROFILE_NAME,
        "currency": currency_for(market_name()),
        "current": counts,
    }
    if not report:
        return {**summary, "status": "NO_REPORT"}
    quality = report["quality"]
    return {
        **summary,
        "status": quality["status"],
        **{
            k: report[k]
            for k in ("start", "end", "benchmark", "run_id", "generated_at", "coverage")
        },
        "quality": {k: v for k, v in quality.items() if k != "sub_periods"},
        "diagnostic": {k: v for k, v in report["diagnostic"].items() if k != "symbols"},
    }


def _section(key):
    report = _saved()
    if report is None:
        return {"status": "NO_REPORT"}
    data = report[key]
    if key == "attribution":
        data = {
            **data,
            "paths": {
                p: {k: v for k, v in result.items() if k not in ("daily", "trades")}
                for p, result in data.get("paths", {}).items()
            },
        }
    return {"run_id": report["run_id"], "currency": report["currency"], key: data}


@router.get("/research/factors")
def factors():
    return _section("factors")


@router.get("/research/models")
def models():
    return _section("models")


@router.get("/research/attribution")
def attribution():
    return _section("attribution")


@router.get("/research/experiments")
def experiments():
    report = _saved()
    if report is None:
        return {"status": "NO_REPORT"}
    return {
        k: report[k]
        for k in (
            "run_id",
            "generated_at",
            "profile",
            "currency",
            "version",
            "seed",
            "costs",
            "start",
            "end",
            "benchmark",
            "coverage",
            "provenance",
        )
        if k in report
    }
