"""Write-once local reports. Never import a trading engine."""

import hashlib
import json
import sqlite3
import time
from pathlib import Path

import numpy as np
import pandas as pd


def clean(data):
    if isinstance(data, dict):
        return {k: clean(v) for k, v in data.items()}
    if isinstance(data, (tuple, list)):
        return [clean(v) for v in data]
    if isinstance(data, np.generic):
        return clean(data.item())
    if isinstance(data, float) and not np.isfinite(data):
        return None
    return data


def code_hash():
    root = Path(__file__).resolve().parents[2]
    files = [
        *sorted((root / "core/research").glob("*.py")),
        Path(__file__),
        root / "scripts/research.py",
        *(
            root / "core" / name
            for name in [
                "accounting.py",
                "pnl.py",
                "meta_labeling.py",
                "exit_guard.py",
                "repositories/observations.py",
                "repositories/settlement.py",
                "utils/krx_calendar.py",
                "utils/us_calendar.py",
            ]
        ),
    ]
    return hashlib.sha256(b"".join(p.read_bytes() for p in files)).hexdigest()


def save(folder, report, panel, *, record=False, current_session=None):
    from core.research.review import track

    profile = report["profile"]
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "research.db"
    if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
        raise ValueError("Research output must use an independent database")
    report.setdefault("provenance", {}).update(
        code_sha256=code_hash(),
        panel_sha256=hashlib.sha256(panel.to_csv(index=False).encode()).hexdigest(),
    )
    with sqlite3.connect(path) as output:
        if output.execute(
            "SELECT 1 FROM sqlite_master WHERE name='order_intents'"
        ).fetchone():
            raise ValueError("Refusing account database")
        track(output, report, current_session, record)
        encoded = json.dumps(
            clean(report), ensure_ascii=False, sort_keys=True, allow_nan=False
        )
        run_id = hashlib.sha256(encoded.encode()).hexdigest()
        dest = folder / f"{profile}-{run_id[:12]}"
        dest.mkdir(exist_ok=True)
        output.executescript("""
            CREATE TABLE IF NOT EXISTS experiments(id TEXT PRIMARY KEY,profile TEXT,created REAL,report TEXT);
            CREATE TABLE IF NOT EXISTS forward_returns(run_id TEXT,symbol TEXT,day TEXT,horizon INTEGER,
                raw REAL,net_excess REAL,PRIMARY KEY(run_id,symbol,day,horizon));""")
        output.execute(
            "INSERT OR IGNORE INTO experiments VALUES(?,?,?,?)",
            (run_id, profile, time.time(), encoded),
        )
        output.executemany(
            "INSERT OR IGNORE INTO forward_returns VALUES(?,?,?,?,?,?)",
            [
                (
                    run_id,
                    r.symbol,
                    r.day,
                    h,
                    getattr(r, f"return{h}"),
                    getattr(r, f"net{h}"),
                )
                for r in panel.itertuples()
                for h in (1, 5, 20)
                if pd.notna(getattr(r, f"return{h}"))
            ],
        )
    (dest / "report.json").write_text(
        json.dumps(json.loads(encoded), ensure_ascii=False, indent=2)
    )
    pd.DataFrame(report["diagnostic"].get("delayed_records", [])).to_csv(
        dest / "delayed.csv", index=False
    )
    paths = report["attribution"].get("paths", {})
    for series in ("daily", "trades"):
        pd.DataFrame(
            [
                {"strategy": name, **row}
                for name, path in paths.items()
                for row in path[series]
            ]
        ).to_csv(dest / (series + ".csv"), index=False)
    panel.to_csv(dest / "observations.csv", index=False)
    for key in ["models", "factors"]:
        pd.DataFrame(report[key]).to_csv(dest / (key + ".csv"), index=False)
    pd.DataFrame(report["diagnostic"].get("symbols", [])).to_csv(
        dest / "pnl.csv", index=False
    )
    lines = [
        f"# {profile} ({report['currency']})",
        f"{report['start']} ~ {report['end']}",
        "",
        f"Benchmark {report['benchmark']}",
        "",
        "|항목|결과|",
        "|---|---:|",
    ]
    for key in ("quality", "coverage", "diagnostic", "attribution"):
        for field, value in report[key].items():
            if not isinstance(value, (dict, list)):
                lines.append(f"|{key}.{field}|{value if value is not None else '—'}|")
    for key in ("missing_nav", "missing_flow_coverage", "unverified_days"):
        lines.append(f"|{key}|{len(report['quality'][key])}|")
    for field in (
        "estimated_adjustments",
        "rebuy_by_reason",
        "buy_labels",
        "delayed_records",
    ):
        if report["diagnostic"].get(field):
            lines.extend(
                [
                    "",
                    field,
                    "",
                    json.dumps(report["diagnostic"][field], ensure_ascii=False),
                ]
            )
    lines.extend(
        [
            "",
            "## Shadow replay",
            "",
            "|Path|TWR|MDD|Net excess vs Control|Costs|Unfilled|Gate|",
            "|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    for name, r in paths.items():
        lines.append(
            f"|{name}|{r['twr']:.3%}|{r['mdd']:.3%}|{r['excess']:.3%}|{r['costs']:.2f}|{r['unfilled']}|{r.get('gate', '—')}|"
        )
    for name, reason in report["attribution"].get("skipped", {}).items():
        lines.extend(["", f"{name} / {reason}"])
    (dest / "report.md").write_text("\n".join(lines) + "\n")
    return dest


def latest(folder, profile):
    path = Path(folder) / "research.db"
    if not path.is_file():
        return None
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as c:
        row = c.execute(
            "SELECT id,created,report FROM experiments WHERE profile=? ORDER BY created DESC LIMIT 1",
            (profile,),
        ).fetchone()
    return (
        {"run_id": row[0], "generated_at": row[1], **json.loads(row[2])}
        if row
        else None
    )
