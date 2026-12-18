"""미시간대 소비자 설문의 1년 및 5~10년 기대인플레이션 중앙값."""
from __future__ import annotations

import csv
import io
import math
from datetime import datetime

import aiohttp

from core.war_room.collectors.resilient import fetch_with_retry
from core.war_room.models import MacroMetricPoint

MICHIGAN_INFLATION_CSV = "https://www.sca.isr.umich.edu/files/tbmpx1px5.csv"
_SERIES = (
    ("PX_MD", "UMICH_INFLATION_1Y", "미시간대 1년 기대인플레이션"),
    ("PX5_MD", "UMICH_INFLATION_5_10Y", "미시간대 5~10년 기대인플레이션"),
)


def _parse_michigan_inflation(text: str) -> list[MacroMetricPoint]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    rows = []
    for row in reader:
        try:
            obs_date = datetime.strptime(f"{row['Month']} {row['YYYY']}", "%B %Y").date().isoformat()
        except (KeyError, ValueError):
            continue
        rows.append((obs_date, row))
    rows.sort(key=lambda item: item[0], reverse=True)

    points = []
    for column, series_id, name in _SERIES:
        observations = []
        for obs_date, row in rows:
            try:
                value = float(row.get(column) or "")
            except ValueError:
                continue
            if math.isfinite(value):
                observations.append((obs_date, value))
            if len(observations) == 2:
                break
        if not observations:
            continue
        obs_date, value = observations[0]
        prev_value = observations[1][1] if len(observations) == 2 else None
        change = round(value - prev_value, 2) if prev_value is not None else None
        points.append(MacroMetricPoint(
            series_id=series_id,
            name=name,
            region="US",
            category="INFLATION",
            horizon="LEADING",
            source="umich_sca_csv",
            source_tier=0,
            value=value,
            prev_value=prev_value,
            change_pct=change,
            unit="%",
            as_of_date=obs_date,
            note=f"직전 관측 대비 {change:+.2f}%p" if change is not None else "",
            extra={"source_url": MICHIGAN_INFLATION_CSV, "column": column},
        ))
    return points


async def collect_michigan_inflation_expectations() -> list[MacroMetricPoint]:
    async with aiohttp.ClientSession() as session:
        text = await fetch_with_retry(session, MICHIGAN_INFLATION_CSV, max_attempts=2, label="umich_sca_csv")
    return _parse_michigan_inflation(text)
