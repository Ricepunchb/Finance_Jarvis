"""Persist only prospective, pre-registered, same-session comparisons."""

import json
from datetime import date, timedelta
from hashlib import sha256

import numpy as np

from core.research.history import days_in
from core.research.replay import review_gate

SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_sessions (
    experiment TEXT, strategy TEXT, day TEXT, candidate REAL, control REAL,
    stressed REAL, stressed_control REAL, PRIMARY KEY(experiment,strategy,day));
"""


def stats(values):
    wealth = np.r_[1, np.cumprod(1 + np.array(values))]
    return float(wealth[-1] - 1), float(
        np.min(wealth / np.maximum.accumulate(wealth) - 1)
    )


def track(conn, report, current_session, record):
    conn.execute(SCHEMA)
    config = [
        report[k]
        for k in (
            "profile",
            "start",
            "currency",
            "mode",
            "benchmark",
            "costs",
            "version",
            "seed",
        )
    ]
    config.append(report["provenance"]["code_sha256"])
    experiment = sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    report["experiment"] = experiment
    period = report["attribution"]
    if not period.get("paths"):
        return
    paths = period["paths"]
    latest = paths["Control"]["daily"][-1]["day"]
    calendar = days_in(
        report["market"], str(date.fromisoformat(latest) - timedelta(days=14)), latest
    )
    for name, trial in paths.items():
        if "gate" not in trial:
            continue
        key = (experiment, name)
        if (
            record
            and latest == current_session
            and report["quality"]["status"] == "VERIFIED"
            and not report["coverage"]["holds"]
        ):
            prior = conn.execute(
                "SELECT 1 FROM shadow_sessions WHERE experiment=? AND strategy=? AND day=?",
                (*key, calendar[-2]),
            ).fetchone()
            scores = (None,) * 4
            if (
                prior
                and not trial["daily"][-1].get("unfilled", 0)
                and not paths["Control"]["daily"][-1].get("unfilled", 0)
                and "stress_today" in trial
            ):
                scores = (
                    trial["daily"][-1]["return"],
                    paths["Control"]["daily"][-1]["return"],
                    *trial["stress_today"],
                )
            conn.execute(
                "INSERT OR IGNORE INTO shadow_sessions VALUES(?,?,?,?,?,?,?)",
                (*key, latest, *scores),
            )
        records = conn.execute(
            """SELECT candidate,control,stressed,stressed_control FROM shadow_sessions
            WHERE experiment=? AND strategy=? AND day<=? AND candidate IS NOT NULL ORDER BY day""",
            (*key, latest),
        ).fetchall()
        n = len(records)
        trial["shadow_days"] = n
        if not n:
            continue
        a, b, sa, sb = zip(*records)
        net, dd = stats(a)
        control, cdd = stats(b)
        forward = {
            "mdd": dd,
            "excess": net - control,
            "double_cost_excess": stats(sa)[0] - stats(sb)[0],
        }
        if "worst_leave_one_out" in trial:
            forward["worst_leave_one_out"] = trial["worst_leave_one_out"]
        folds = [
            stats(part[:, 0])[0] - stats(part[:, 1])[0]
            for part in np.array_split(np.array(records), 3)
            if len(part)
        ]
        trial["forward"] = forward
        model = None
        if name == "RankingMeta":
            model = next(
                m
                for m in report["models"]
                if m["label"] == "excess" and m["model"] == "ridge"
            )
            if model["status"] != "REVIEW":
                continue
        trial["gate"] = review_gate(forward, {"mdd": cdd}, folds, n, n, model)
