"""P1-4 정책 리플레이 CLI (읽기 전용 DB 입력 → 3경로 비교 및 단일 변인 Ablation 리포트).

예시:
    uv run python scripts/run_policy_replay.py --db data/jarvis_isa.db --start 2026-11-20 --end 2026-12-19 --cost-bps 5
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.backtest.replay_experiment import (
    ReplayConfig,
    ReplayEvent,
    ReplayPolicyFlags,
    run_ablation_suite,
    run_three_path_comparison,
)


def load_replay_config_from_db(
    db_path: Path, *, market: str, start_date: str, end_date: str, initial_cash: float = 0.0
) -> ReplayConfig:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tz = ZoneInfo("America/New_York" if market == "overseas" else "Asia/Seoul")
        bars = conn.execute(
            "SELECT symbol, date, close FROM daily_bars WHERE market=? AND date>=? AND date<=? ORDER BY date",
            (market, start_date, end_date),
        ).fetchall()
        prices: Dict[str, Dict[str, float]] = defaultdict(dict)
        dates_set = set()
        for b in bars:
            prices[b["symbol"]][b["date"]] = float(b["close"])
            dates_set.add(b["date"])
        dates = sorted(dates_set)

        # 승인된 리밸런싱 이벤트 로드
        ev_rows = conn.execute(
            "SELECT id, trigger_type, decided_at, created_at, proposed_snapshot_json, prior_snapshot_json "
            "FROM rebalance_events WHERE status IN ('APPROVED','AUTO_APPLIED') ORDER BY COALESCE(decided_at, created_at)"
        ).fetchall()
        events: List[ReplayEvent] = []
        initial_targets: Dict[str, float] = {}
        for row in ev_rows:
            ts = float(row["decided_at"] or row["created_at"])
            ev_day = datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")
            prop = json.loads(row["proposed_snapshot_json"] or "{}").get("weights") or {}
            prior = json.loads(row["prior_snapshot_json"] or "{}").get("weights") or {}
            if ev_day < start_date:
                initial_targets = dict(prop)
                continue
            if ev_day > end_date:
                continue
            if not initial_targets and prior:
                initial_targets = dict(prior)
            # 다음 체결 가능 거래일에 매핑
            exec_days = [d for d in dates if d >= ev_day]
            if not exec_days:
                continue
            events.append(ReplayEvent(
                date=exec_days[0], ts=ts, weights=dict(prop),
                trigger_type=row["trigger_type"], event_id=int(row["id"]),
            ))

        # 기초 수량 추정 (현재 positions - 기간 내 순매수)
        pos_rows = conn.execute("SELECT symbol, qty FROM positions").fetchall()
        holdings = {r["symbol"]: int(round(float(r["qty"] or 0))) for r in pos_rows}
        trade_rows = conn.execute(
            "SELECT o.symbol, o.side, COALESCE(SUM(f.qty), o.qty) AS qty, o.created_at "
            "FROM order_intents o LEFT JOIN fills f USING(intent_id) "
            "WHERE o.market=? AND o.status='FILLED' "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SIM_*' "
            "AND COALESCE(o.kis_order_no,'') NOT GLOB 'SHADOW_*' "
            "GROUP BY o.intent_id",
            (market,),
        ).fetchall()
        for tr in trade_rows:
            d = datetime.fromtimestamp(float(tr["created_at"]), tz).strftime("%Y-%m-%d")
            if d >= start_date:
                delta = int(round(float(tr["qty"] or 0)))
                if tr["side"] == "buy":
                    holdings[tr["symbol"]] = max(0, holdings.get(tr["symbol"], 0) - delta)
                else:
                    holdings[tr["symbol"]] = holdings.get(tr["symbol"], 0) + delta
        initial_holdings = {s: q for s, q in holdings.items() if q > 0}

        return ReplayConfig(
            dates=dates,
            prices=dict(prices),
            initial_holdings=initial_holdings,
            initial_cash=initial_cash,
            initial_targets=initial_targets,
            target_events=events,
        )
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Finance Jarvis 3-경로 병행 리플레이 및 Ablation 실험")
    parser.add_argument("--db", required=True, help="읽기 전용 SQLite DB 경로")
    parser.add_argument("--market", choices=("domestic", "overseas"), default="domestic")
    parser.add_argument("--start", required=True, help="시작일 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="종료일 YYYY-MM-DD")
    parser.add_argument("--cost-bps", type=float, default=5.0, help="편도 거래비용(bp)")
    parser.add_argument("--initial-cash", type=float, default=0.0, help="시작 현금")
    args = parser.parse_args()

    cfg = load_replay_config_from_db(
        Path(args.db).resolve(),
        market=args.market,
        start_date=args.start,
        end_date=args.end,
        initial_cash=args.initial_cash,
    )
    three = run_three_path_comparison(cfg, ReplayPolicyFlags(est_cost_bps=args.cost_bps))
    ablation = run_ablation_suite(cfg, est_cost_bps=args.cost_bps)
    compact_paths = {
        k: {m: v[m] for m in (
            "net_pnl", "gross_pnl", "total_cost", "twr", "max_drawdown",
            "total_turnover_notional", "trade_count", "unfilled_count",
            "reentry_count", "same_day_roundtrip_count",
        )}
        for k, v in three["paths"].items()
    }
    print(json.dumps({
        "range": {"start": args.start, "end": args.end, "days": len(cfg.dates)},
        "events_count": len(cfg.target_events),
        "three_path": compact_paths,
        "deltas": three["deltas"],
        "ablation": ablation,
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
