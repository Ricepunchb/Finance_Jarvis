"""Account review for the dashboard. No writes, order APIs or LLM calls."""
from contextlib import closing
import json
import logging
import re
from pathlib import Path
import sqlite3
import time

from core.config import settings
from core.market_regime import is_defensive_asset
from core.war_room.policy import apply_war_room_discovery_tilt, compute_war_room_policy

logger = logging.getLogger(__name__)


def read_only(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    return conn


def review_flags():
    return {
        "거시 2차 검토": settings.WAR_ROOM_REVIEW_ENABLED,
        "보유 종목 쇼크 알림": settings.WAR_ROOM_HOLDINGS_ALERT_ENABLED,
        "노출 경고": settings.WAR_ROOM_EXPOSURE_ALERT_ENABLED,
        "발굴 근거": settings.WAR_ROOM_DISCOVERY_NOTES_ENABLED,
    }


def review_weights(policy, weights, names, held, *, prior=None):
    """Evaluate a copy of an existing target or proposal. Never change weights."""
    if policy.is_stale or not settings.WAR_ROOM_ENABLED:
        return {}
    def exposure(target):
        return sum(w for s, w in target.items() if w > 0 and not is_defensive_asset(s, names.get(s, "")))

    lines, warnings = [], []
    if settings.WAR_ROOM_REVIEW_ENABLED:
        lines.append(f"DEFCON {policy.defcon_level} / {policy.current_regime} → "
                     f"{policy.predicted_regime} {policy.transition_probability:.0%} / "
                     f"신용 스트레스 {policy.credit_stress_score:.1f}점")
        if weights:
            symbol = max(weights, key=weights.get)
            lines.append(f"최대 목표 {names.get(symbol) or symbol} {weights[symbol]:.1%}")
        if settings.US_CORE_SGOV_ENABLED:
            lines.append(f"Core 목표 {sum(w for s,w in weights.items() if s != 'SGOV'):.1%} / "
                         f"SGOV 목표 {weights.get('SGOV', 0):.1%}")
        if policy.rebalance_shift_recommended:
            warnings.append(policy.rebalance_shift_reason)
    if settings.WAR_ROOM_EXPOSURE_ALERT_ENABLED:
        value = exposure(weights)
        previous = f"{exposure(prior):.1%} → " if prior is not None else ""
        lines.append(f"비방어 목표 {previous}{value:.1%} / 경고 기준 {policy.gross_equity_cap:.0%}")
        if value > policy.gross_equity_cap + 1e-8:
            warnings.append(f"비방어 목표가 기준보다 {(value-policy.gross_equity_cap)*100:.1f}%p 높습니다.")
    if settings.WAR_ROOM_HOLDINGS_ALERT_ENABLED:
        affected = policy.shock_veto_symbols & (set(held) | {s for s,w in weights.items() if w > 0})
        for symbol in sorted(affected):
            role = "보유" if symbol in held else "편입 목표"
            warnings.append(f"{role} {names.get(symbol) or symbol} / {policy.shock_veto_reasons[symbol]}")
        if not affected:
            lines.append(f"최근 {settings.WAR_ROOM_SHOCK_VETO_HOURS:g}시간 보유 및 목표 종목 쇼크 매칭 0건")
    return {"summary": " | ".join(lines), "warnings": warnings}


def discovery_notes(policy, entries):
    if not settings.WAR_ROOM_DISCOVERY_NOTES_ENABLED or not settings.WAR_ROOM_ENABLED or policy.is_stale:
        return {}
    _, changes = apply_war_room_discovery_tilt(entries, policy)
    return {e["symbol"]: f"{', '.join(e['matched'])} / 가상 {e['old_score']:.3f} → {e['new_score']:.3f}"
            for e in changes}


def load_review(now=None):
    if not settings.WAR_ROOM_ENABLED or not any(review_flags().values()):
        return {}
    now = time.time() if now is None else now
    try:
        with closing(read_only(settings.INTEL_DB_PATH)) as intel:
            row = intel.execute("SELECT * FROM war_room_briefings ORDER BY created_at DESC LIMIT 1").fetchone()
            if not row or not 0 <= now - row["created_at"] <= settings.WAR_ROOM_STALE_MAX_HOURS * 3600:
                return {"unavailable": "최신 브리핑이 없어 계좌 검토를 보류합니다."}
            brief = dict(row)
            brief["regime_detail"] = json.loads(row["regime_detail_json"])
            brief["blocked_sectors"] = json.loads(row["blocked_sectors_json"])
            shocks = [dict(r, affected_symbols=json.loads(r["affected_symbols_json"])) for r in intel.execute(
                "SELECT * FROM war_room_shock_events WHERE verdict='STRUCTURAL_SHOCK' "
                "AND published_at BETWEEN ? AND ? ORDER BY published_at",
                (now-settings.WAR_ROOM_SHOCK_VETO_HOURS*3600, now))]
            metrics = [dict(r) for r in intel.execute(
                "SELECT * FROM war_room_macro_metrics WHERE series_id='CUSTOMS_KR_EXPORT_TW_YOY' "
                "AND updated_at <= ? ORDER BY as_of_date DESC LIMIT 1", (now,))]
        # Compute advisory fields independently of the simulation filters.
        policy = compute_war_room_policy(brief, metrics=metrics, recent_shocks=shocks,
                                         integration_mode="shadow", now_ts=now, review_only=True)
        with closing(read_only(settings.DB_PATH)) as account:
            targets = dict(account.execute("SELECT symbol,weight FROM active_target_weights WHERE weight>0"))
            held = {r[0] for r in account.execute("SELECT symbol FROM positions WHERE qty>0")}
            event = account.execute(
                """SELECT id,proposed_snapshot_json,prior_snapshot_json,status FROM rebalance_events
                   WHERE status IN ('PROPOSED','APPROVED') AND proposed_snapshot_json IS NOT NULL
                   ORDER BY (status='PROPOSED') DESC, id DESC LIMIT 1""").fetchone()
            pending = json.loads(event[1])["weights"] if event and event[1] else {}
            prior = json.loads(event[2]).get("weights", {}) if event and event[2] else {}
            symbols = sorted(set(targets) | held | set(pending) | set(prior))
            marks = ",".join("?" for _ in symbols)
            names = dict(account.execute(f"SELECT symbol,name FROM stock_master WHERE symbol IN ({marks})", symbols))
        result = review_weights(policy, targets, names, held)
        if pending and event["status"] == "PROPOSED":
            result["proposal"] = review_weights(policy, pending, names, held, prior=targets)
            result["event_id"] = event[0]
        elif prior and targets == {s: w for s, w in pending.items() if w > 0}:
            result = review_weights(policy, targets, names, held, prior=prior)
            result["approved_id"] = event[0]
        return dict(result, policy=policy, created_at=brief["created_at"])
    except (ValueError, TypeError, KeyError, sqlite3.Error, OSError, AttributeError):
        logger.warning("미래전략실 계좌 검토 조회 실패", exc_info=True)
        return {"unavailable": "계좌 검토 데이터를 읽을 수 없습니다."}


def audit_shadow(events):
    """Classify records for display without changing the daemon's raw scorecard."""
    rows = [dict(e) for e in events if e["profile"] == settings.PROFILE_NAME]
    with closing(read_only(settings.DB_PATH)) as account:
        for row in rows:
            row["exclusion"] = ""
            if row["eval_status"] == "INFO_ONLY":
                continue
            if row["rule_name"] == "PRE_EVENT_STANDDOWN":
                row["exclusion"] = "공식 발표 시각 검증 대기"
                continue
            before, after = (re.match(r"^(BUY|SELL)\s+(\d+)", row[key])
                             for key in ("baseline_action", "war_room_action"))
            if before and after and before.groups() == after.groups():
                row["exclusion"] = "주문 수량 동일"
                continue
            decisions = account.execute(
                """SELECT d.action, d.reason, (SELECT SUM(qty) FROM fills f WHERE f.intent_id=d.intent_id)
                   FROM decision_log d WHERE d.symbol=? AND d.ts BETWEEN ? AND ?""",
                (row["symbol"], row["created_at"]-5, row["created_at"]+5)).fetchall()
            if len(decisions) != 1:
                row["exclusion"] = "체결 연결 불명확"
            elif not decisions[0][2]:
                row["exclusion"] = "체결 없음 / " + str(decisions[0][1] or "")
    return rows
