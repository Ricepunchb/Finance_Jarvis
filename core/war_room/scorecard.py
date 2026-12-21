# core/war_room/scorecard.py
"""미래전략실 예측 성적표 (Forecast Accountability & Postmortem).

- 브리핑 시점의 향후 30일·90일 거시 국면 및 방향성 예측을 스냅샷으로 박제한다.
- 평가 도래일(evaluate_after_date)이 지나면 실제 SPY/KOSPI 수익률 및 현 국면과 대조해
  자동 채점(1.0 적중 / 0.5 부분적중 / 0.0 오판)과 오답노트를 기록한다.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional

import aiosqlite

from core.utils.us_calendar import regular_close
from core.war_room import db as wr_db
from core.war_room.models import REGIME_LABELS_KO, RegimeAssessment


def _direction_from_briefing(briefing: Dict[str, Any]) -> str:
    guidance = briefing.get("guidance") or {}
    posture = str(guidance.get("posture") or "").upper()
    if posture in ("RISK_ON", "NEUTRAL", "DEFENSIVE"):
        return posture
    pred = str(briefing.get("predicted_regime") or "GOLDILOCKS")
    if pred in ("STAGFLATION", "DEFLATION"):
        return "DEFENSIVE"
    if pred == "GOLDILOCKS":
        return "RISK_ON"
    return "NEUTRAL"


async def maybe_record_forecast_snapshots(
    conn: aiosqlite.Connection,
    briefing_id: int,
    briefing: Dict[str, Any],
    *,
    min_gap_days: int = 7,
) -> List[int]:
    """최근 7일 내 동일 예측이 없거나 국면이 변경됐을 때 30일·90일 예측 스냅샷을 박제한다."""
    today = date.today()
    today_str = today.isoformat()
    existing = await wr_db.list_forecasts(conn, limit=5)

    pred_regime = str(briefing.get("predicted_regime") or "GOLDILOCKS")
    if existing:
        latest = existing[0]
        latest_d = date.fromisoformat(latest["forecast_date"])
        days_elapsed = (today - latest_d).days
        if days_elapsed < min_gap_days and latest["predicted_regime"] == pred_regime:
            return []

    snap = (briefing.get("regime_detail") or {}).get("metrics_snapshot") or {}
    direction = _direction_from_briefing(briefing)
    created_ids: List[int] = []

    for horizon_days in (30, 90):
        eval_date = (today + timedelta(days=horizon_days)).isoformat()
        fid = await wr_db.record_forecast(
            conn,
            {
                "briefing_id": briefing_id,
                "forecast_date": today_str,
                "horizon_days": horizon_days,
                "evaluate_after_date": eval_date,
                "predicted_regime": pred_regime,
                "predicted_direction": direction,
                "predicted_defcon": int(briefing.get("defcon_level", 4)),
                "confidence": float(briefing.get("transition_probability", 0.5)),
                "thesis_summary": str(briefing.get("headline") or ""),
                "baseline_spy": snap.get("spy"),
                "baseline_kospi": snap.get("kospi"),
                "baseline_us10y": snap.get("us10y"),
                "baseline_vix": snap.get("vix"),
            },
        )
        created_ids.append(fid)
    return created_ids


def score_single_forecast(
    forecast: Dict[str, Any],
    *,
    current_spy: Optional[float],
    current_kospi: Optional[float],
    actual_regime: str,
) -> Dict[str, Any]:
    """단일 만기 도래 예측을 실제 수익률·국면과 대조해 채점한다 (순수 함수)."""
    base_spy = forecast.get("baseline_spy")
    base_kospi = forecast.get("baseline_kospi")
    spy_ret = ((current_spy / base_spy) - 1.0) * 100.0 if (current_spy and base_spy and base_spy > 0) else None
    kospi_ret = ((current_kospi / base_kospi) - 1.0) * 100.0 if (current_kospi and base_kospi and base_kospi > 0) else None

    pred_regime = str(forecast.get("predicted_regime") or "")
    pred_dir = str(forecast.get("predicted_direction") or "NEUTRAL")
    regime_hit = (pred_regime == actual_regime)

    # 대표 수익률 (SPY 우선, 없으면 KOSPI)
    ref_ret = spy_ret if spy_ret is not None else kospi_ret
    dir_hit = False
    if ref_ret is not None:
        if pred_dir == "RISK_ON" and ref_ret >= 0.5:
            dir_hit = True
        elif pred_dir == "DEFENSIVE" and ref_ret <= -1.0:
            dir_hit = True
        elif pred_dir == "NEUTRAL" and -4.0 <= ref_ret <= 4.0:
            dir_hit = True

    if regime_hit and dir_hit:
        hit_score = 1.0
        verdict_txt = "완전 적중"
    elif regime_hit or dir_hit:
        hit_score = 0.5
        verdict_txt = "부분 적중"
    else:
        hit_score = 0.0
        verdict_txt = "오판 (복기 필요)"

    ret_parts = []
    if spy_ret is not None:
        ret_parts.append(f"SPY {spy_ret:+.1f}%")
    if kospi_ret is not None:
        ret_parts.append(f"KOSPI {kospi_ret:+.1f}%")
    ret_str = ", ".join(ret_parts) if ret_parts else "지수 기준가 없음"

    note = (
        f"[{verdict_txt}] 예측 '{REGIME_LABELS_KO.get(pred_regime, pred_regime)}({pred_dir})' vs "
        f"실제 '{REGIME_LABELS_KO.get(actual_regime, actual_regime)}' ({ret_str})"
    )
    return {
        "actual_spy_return_pct": round(spy_ret, 2) if spy_ret is not None else None,
        "actual_kospi_return_pct": round(kospi_ret, 2) if kospi_ret is not None else None,
        "actual_regime": actual_regime,
        "hit_score": hit_score,
        "postmortem_note": note,
    }


async def evaluate_due_forecasts(
    conn: aiosqlite.Connection,
    regime: RegimeAssessment,
    *,
    as_of_date: Optional[str] = None,
) -> int:
    """평가 기한이 도래한 PENDING 예측들을 자동 채점한다."""
    today_str = as_of_date or date.today().isoformat()
    pending = await wr_db.list_forecasts(conn, status="PENDING", limit=100)
    snap = regime.metrics_snapshot or {}
    evaluated = 0

    for fc in pending:
        if str(fc.get("evaluate_after_date") or "") > today_str:
            continue
        res = score_single_forecast(
            fc,
            current_spy=snap.get("spy"),
            current_kospi=snap.get("kospi"),
            actual_regime=regime.current_regime,
        )
        await wr_db.update_forecast_evaluation(
            conn,
            int(fc["id"]),
            actual_spy_return_pct=res["actual_spy_return_pct"],
            actual_kospi_return_pct=res["actual_kospi_return_pct"],
            actual_regime=res["actual_regime"],
            hit_score=res["hit_score"],
            postmortem_note=res["postmortem_note"],
        )
        evaluated += 1
    return evaluated


def summarize_scorecard(forecasts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """성적표 탭 상단 KPI 요약을 산출한다."""
    evaluated = [f for f in forecasts if f.get("status") == "EVALUATED" and f.get("hit_score") is not None]
    pending = [f for f in forecasts if f.get("status") == "PENDING"]
    if not evaluated:
        return {
            "total": len(forecasts),
            "evaluated": 0,
            "pending": len(pending),
            "hit_rate_pct": None,
            "exact_hits": 0,
            "partial_hits": 0,
            "misses": 0,
        }
    scores = [float(f["hit_score"]) for f in evaluated]
    return {
        "total": len(forecasts),
        "evaluated": len(evaluated),
        "pending": len(pending),
        "hit_rate_pct": round((sum(scores) / len(scores)) * 100.0, 1),
        "exact_hits": sum(1 for s in scores if s >= 0.99),
        "partial_hits": sum(1 for s in scores if 0.4 <= s < 0.99),
        "misses": sum(1 for s in scores if s < 0.4),
    }


def _fetch_latest_price_for_shadow_sync(symbol: str, market: str, due_date: date) -> Optional[float]:
    if not symbol or symbol == "PORTFOLIO":
        return None
    import math
    import yfinance as yf

    candidates = [f"{symbol}.KS", f"{symbol}.KQ"] if market == "KR" and symbol.isdigit() else [symbol]
    for tk in candidates:
        try:
            hist = yf.Ticker(tk).history(
                start=(due_date - timedelta(days=10)).isoformat(),
                end=(due_date + timedelta(days=1)).isoformat(), auto_adjust=False,
            )
            if hist is not None and not hist.empty:
                closes = hist["Close"].dropna()
                if closes.empty:
                    continue
                val = float(closes.iloc[-1])
                if math.isfinite(val) and val > 0:
                    return val
        except Exception:
            continue
    return None


async def evaluate_due_shadow_events(
    conn: aiosqlite.Connection, *, now_ts: Optional[float] = None
) -> int:
    """평가 기한(7일)이 도래한 Shadow 가상 개입 이벤트의 실제 사후 수익률을 자동 채점한다."""
    import asyncio
    import math
    import time as _time

    ts_now = now_ts if now_ts is not None else _time.time()
    await conn.execute("""
        UPDATE war_room_shadow_log SET eval_status='INFO_ONLY', eval_after_ts=NULL
        WHERE eval_status='PENDING' AND (symbol='PORTFOLIO' OR ref_price IS NULL OR ref_price<=0)
    """)
    await conn.commit()
    cur = await conn.execute(
        """
        SELECT * FROM war_room_shadow_log
        WHERE eval_status = 'PENDING' AND eval_after_ts IS NOT NULL AND eval_after_ts <= ?
          AND ref_price IS NOT NULL AND ref_price > 0
        ORDER BY created_at ASC LIMIT 30
        """,
        (ts_now,),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return 0

    price_cache: Dict[tuple[str, str, date], Optional[float]] = {}
    evaluated = 0
    for r in rows:
        sym = str(r.get("symbol") or "").upper()
        mkt = str(r.get("market") or "KR").upper()
        tz = ZoneInfo("Asia/Seoul" if mkt == "KR" else "America/New_York")
        deadline = datetime.fromtimestamp(r["eval_after_ts"], tz)
        # 만기 시각 이후의 종가는 사용하지 않는다.
        close_hour, close_min = (15, 30) if mkt == "KR" else (regular_close(deadline.date()).hour, 0)
        due_date = deadline.date()
        if (deadline.hour, deadline.minute) < (close_hour, close_min):
            due_date -= timedelta(days=1)
        key = (sym, mkt, due_date)
        if key not in price_cache:
            price_cache[key] = await asyncio.to_thread(_fetch_latest_price_for_shadow_sync, sym, mkt, due_date)
        cur_p = price_cache[key]
        try:
            ref_p = float(r["ref_price"])
        except (TypeError, ValueError):
            continue
        if not cur_p or not math.isfinite(cur_p) or not math.isfinite(ref_p) or ref_p <= 0:
            continue

        fwd_ret = ((cur_p / ref_p) - 1.0) * 100.0
        rule = str(r.get("rule_name") or "")
        # 주의: "THRESHOLD" 안에 "HOLD"가 부분 문자열로 포함되므로 "_HOLD" / "FALSE_PANIC"만 가속·완화 규칙으로 먼저 판정한다.
        if "FALSE_PANIC" in rule or "_HOLD" in rule or rule == "HOLD":
            # 역발상 매집 가속 또는 강세장 분할익절 완화(50%->40%) -> 주가 상승 시 적중
            label = "ACCEL_HIT" if fwd_ret >= 1.0 else ("OPPORTUNITY_MISS" if fwd_ret <= -2.0 else "NEUTRAL")
        elif any(k in rule for k in ("VETO", "STANDDOWN", "FREEZE", "THRESHOLD", "EXIT")):
            # 매수를 막았거나 익절 비율을 높였는데 실제로 주가가 하락 -> 방어 적중
            label = "DEFENSE_HIT" if fwd_ret <= -0.5 else ("OPPORTUNITY_MISS" if fwd_ret >= 2.5 else "NEUTRAL")
        else:
            label = "NEUTRAL"

        await wr_db.update_shadow_evaluation(
            conn,
            int(r["id"]),
            forward_return_pct=fwd_ret,
            value_add_label=label,
        )
        evaluated += 1
    return evaluated
