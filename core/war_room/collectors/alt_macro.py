# core/war_room/collectors/alt_macro.py
"""글로벌 대체 거시 데이터 수집기 (뉴욕 연은 GSCPI 공급망 압력지수 + 일간 지정학 리스크 GPR 지수).

두 소스 모두 API 키가 불필요한 학계·중앙은행 표준 공개 파일(`.xls`)이며,
`xlrd`가 없거나 일시 네트워크 장애 시에도 예외를 전파하지 않고 안전하게 빈 리스트로 폴백한다.
"""
from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime
from typing import Any, List, Optional, Tuple

import aiohttp
import pandas as pd

from core.war_room.collectors.resilient import (
    FallbackChainResult,
    ProviderSpec,
    execute_fallback_chain,
)
from core.war_room.models import MacroMetricPoint

logger = logging.getLogger(__name__)

NYFED_GSCPI_URL = "https://www.newyorkfed.org/medialibrary/research/interactives/gscpi/downloads/gscpi_data.xlsx"
GPR_DAILY_XLS_URL = "https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.xls"


def _zscore(values: List[float], window: int = 60) -> Optional[float]:
    if len(values) < 10:
        return None
    s = pd.Series(values[-window:], dtype=float)
    std = float(s.std(ddof=0))
    if std <= 1e-12 or math.isnan(std):
        return 0.0
    return round((float(s.iloc[-1]) - float(s.mean())) / std, 2)


def _format_xls_date(wb: Any, val: Any) -> Optional[str]:
    try:
        import xlrd
    except ImportError:
        return None
    if isinstance(val, (int, float)) and val > 10000:
        try:
            dt = xlrd.xldate_as_datetime(val, wb.datemode)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            pass
    s = str(val or "").strip()
    if not s:
        return None
    # e.g. "20261218" or "31-Dec-2025" or "2025-12-31"
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_gscpi_xls_bytes(raw_bytes: bytes) -> List[MacroMetricPoint]:
    """뉴욕 연은 GSCPI `.xls` 바이트에서 글로벌 공급망 압력지수 시계열을 파싱한다."""
    try:
        import xlrd
    except ImportError:
        logger.warning("[war_room] xlrd 미설치 — 뉴욕 연은 GSCPI 파싱 스킵")
        return []

    wb = xlrd.open_workbook(file_contents=raw_bytes)
    sheet_name = next((n for n in wb.sheet_names() if "gscpi" in n.lower()), wb.sheet_names()[0])
    sh = wb.sheet_by_name(sheet_name)

    parsed: List[Tuple[str, float]] = []
    for r in range(sh.nrows):
        if sh.ncols < 2:
            continue
        dt_str = _format_xls_date(wb, sh.cell_value(r, 0))
        if not dt_str:
            continue
        v_raw = sh.cell_value(r, 1)
        try:
            v = float(v_raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            parsed.append((dt_str, v))

    if not parsed:
        return []

    parsed.sort(key=lambda x: x[0])
    cur_dt, cur_v = parsed[-1]
    prev_v = parsed[-2][1] if len(parsed) >= 2 else None
    chg = round(cur_v - prev_v, 2) if prev_v is not None else None
    z = _zscore([v for _, v in parsed], window=60)
    sig = "DANGER" if cur_v >= 1.5 else "WARNING" if cur_v >= 0.8 else "POSITIVE" if cur_v <= 0.3 else "NEUTRAL"

    return [
        MacroMetricPoint(
            series_id="NYFED_GSCPI",
            name="뉴욕 연은 글로벌 공급망 압력지수 (GSCPI)",
            region="GLOBAL",
            category="INFLATION",
            horizon="LEADING",
            source="nyfed",
            source_tier=0,
            value=round(cur_v, 2),
            prev_value=round(prev_v, 2) if prev_v is not None else None,
            change_pct=chg,
            z_score=z,
            unit="sd",
            as_of_date=cur_dt,
            signal=sig,
            note=f"글로벌 운임·제조업 배송지연 통합 (0=장기평균, 직전 대비 {chg:+.2f})" if chg is not None else "글로벌 공급망 압력",
        )
    ]


def parse_gpr_xls_bytes(raw_bytes: bytes) -> List[MacroMetricPoint]:
    """Caldara-Iacoviello 일간 지정학 리스크(GPRD, GPRD_ACT, GPRD_THREAT) `.xls` 바이트를 파싱한다."""
    try:
        import xlrd
    except ImportError:
        logger.warning("[war_room] xlrd 미설치 — 일간 GPR 지수 파싱 스킵")
        return []

    wb = xlrd.open_workbook(file_contents=raw_bytes)
    sh = wb.sheet_by_index(0)
    if sh.nrows < 5:
        return []

    headers = {str(sh.cell_value(0, c)).strip().upper(): c for c in range(sh.ncols)}
    col_date = headers.get("DAY", headers.get("DATE"))
    col_gpr = headers.get("GPRD")
    col_act = headers.get("GPRD_ACT")
    col_threat = headers.get("GPRD_THREAT")
    if col_date is None or col_gpr is None:
        return []

    start_row = max(1, sh.nrows - 120)
    dates: List[str] = []
    gpr_vals: List[float] = []
    act_vals: List[float] = []
    threat_vals: List[float] = []

    for r in range(start_row, sh.nrows):
        dt_str = _format_xls_date(wb, sh.cell_value(r, col_date))
        if not dt_str:
            continue
        try:
            g = float(sh.cell_value(r, col_gpr))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(g):
            continue
        dates.append(dt_str)
        gpr_vals.append(g)
        if col_act is not None:
            try:
                a = float(sh.cell_value(r, col_act))
                if math.isfinite(a):
                    act_vals.append(a)
            except (TypeError, ValueError):
                pass
        if col_threat is not None:
            try:
                t = float(sh.cell_value(r, col_threat))
                if math.isfinite(t):
                    threat_vals.append(t)
            except (TypeError, ValueError):
                pass

    if not dates:
        return []

    cur_dt = dates[-1]
    points: List[MacroMetricPoint] = []
    specs = [
        ("GPR_DAILY_INDEX", "글로벌 지정학 리스크 지수 (GPRD)", gpr_vals, "종합 지정학 긴장도 (1985~2019=100)"),
    ]
    if act_vals:
        specs.append(("GPR_DAILY_ACT", "지정학 실질 행동 지수 (GPRD Act)", act_vals, "실제 무력 충돌·교전·테러 행동 반영"))
    if threat_vals:
        specs.append(("GPR_DAILY_THREAT", "지정학 수사/위협 지수 (GPRD Threat)", threat_vals, "언론·정치권 위협/블러핑 강도 반영"))

    for sid, name, vals, note_txt in specs:
        cur = vals[-1]
        prev = vals[-6] if len(vals) >= 6 else (vals[-2] if len(vals) >= 2 else None)
        chg = ((cur / prev) - 1.0) * 100.0 if prev and prev > 0 else None
        z = _zscore(vals, window=60)
        sig = "DANGER" if (z is not None and z >= 2.0) else "WARNING" if (z is not None and z >= 1.2) else "NEUTRAL"
        points.append(
            MacroMetricPoint(
                series_id=sid,
                name=name,
                region="GLOBAL",
                category="SENTIMENT",
                horizon="LEADING",
                source="gpr",
                source_tier=0,
                value=round(cur, 1),
                prev_value=round(prev, 1) if prev is not None else None,
                change_pct=round(chg, 1) if chg is not None else None,
                z_score=z,
                unit="pt",
                as_of_date=cur_dt,
                signal=sig,
                note=note_txt,
            )
        )
    return points


async def _fetch_binary(url: str, timeout_sec: float = 20.0) -> bytes:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinanceJarvis-WarRoom/1.0)"}
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} for {url}")
            return await resp.read()


async def collect_nyfed_gscpi() -> List[MacroMetricPoint]:
    raw = await _fetch_binary(NYFED_GSCPI_URL)
    return parse_gscpi_xls_bytes(raw)


async def collect_gpr_daily_index() -> List[MacroMetricPoint]:
    raw = await _fetch_binary(GPR_DAILY_XLS_URL, timeout_sec=25.0)
    return parse_gpr_xls_bytes(raw)


async def collect_alt_macro_resilient() -> Tuple[List[MacroMetricPoint], List[FallbackChainResult]]:
    """뉴욕 연은 GSCPI 및 일간 지정학 리스크(GPR) 지표를 병렬 복원력 체인으로 수집한다."""
    gscpi_task = execute_fallback_chain(
        "GLOBAL_SUPPLY_CHAIN_GSCPI",
        [ProviderSpec("뉴욕 연은 GSCPI 공급망 압력지수", "nyfed", False, collect_nyfed_gscpi)],
    )
    gpr_task = execute_fallback_chain(
        "GLOBAL_GEOPOLITICAL_RISK_GPR",
        [ProviderSpec("Caldara-Iacoviello 일간 GPR 지수", "gpr", False, collect_gpr_daily_index)],
    )
    results = await asyncio.gather(gscpi_task, gpr_task, return_exceptions=True)
    chains: List[FallbackChainResult] = [r for r in results if isinstance(r, FallbackChainResult)]
    merged: List[MacroMetricPoint] = []
    for c in chains:
        merged.extend(c.items)
    return merged, chains
