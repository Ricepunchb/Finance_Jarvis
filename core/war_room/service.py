# core/war_room/service.py
"""미래전략실(Strategic War Room) 통합 오케스트레이터 및 텔레그램 브리핑 서비스.

현재는 모드 1(advisory: 순수 브리핑·자문 부서)로 동작하며,
`get_latest_strategic_context()` 표준 계약을 통해 추후 모드 2(AI 리밸런싱 컨텍스트 주입) 및
모드 3(DEFCON 자동 방어 가드레일)으로 손쉽게 확장할 수 있다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from core.config import settings
from core.intel import db as intel_db
from core.war_room import db as wr_db
from core.war_room.collectors.alt_macro import collect_alt_macro_resilient
from core.war_room.collectors.calendar_feed import collect_calendar_events
from core.war_room.collectors.global_events import collect_global_shock_events
from core.war_room.collectors.kr_macro import collect_dart_corporate_events, collect_kr_macro_resilient
from core.war_room.collectors.market_macro import collect_us_and_market_resilient
from core.war_room.collectors.plumbing import collect_plumbing_resilient
from core.war_room.collectors.positioning import collect_positioning_resilient
from core.war_room.collectors.youtube_monitor import collect_youtube_whitelist_claims
from core.war_room.youtube_review import retry_missing_transcripts
from core.war_room.fact_checker import verify_shock_events, verify_youtube_claims
from core.war_room.models import (
    DEFCON_LABELS_KO,
    REGIME_LABELS_KO,
    VERDICT_LABELS_KO,
    ShockEventItem,
)
from core.war_room.regime_engine import evaluate_macro_regime
from core.war_room.scorecard import (
    evaluate_due_forecasts,
    evaluate_due_shadow_events,
    maybe_record_forecast_snapshots,
)
from core.war_room.strategist import enrich_shock_butterfly_effects, generate_strategic_briefing

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")


def format_war_room_telegram_briefing(briefing: Dict[str, Any]) -> str:
    """미래전략실 모드 1 텔레그램 전략 브리핑 메시지를 정갈하게 포맷한다."""
    defcon = int(briefing.get("defcon_level", 4))
    cur_ko = REGIME_LABELS_KO.get(str(briefing.get("current_regime", "")), str(briefing.get("current_regime", "")))
    pred_ko = REGIME_LABELS_KO.get(str(briefing.get("predicted_regime", "")), str(briefing.get("predicted_regime", "")))
    prob = float(briefing.get("transition_probability", 0.5))
    div_ko = VERDICT_LABELS_KO.get(str(briefing.get("hype_divergence_label", "")), "중립")
    now_str = datetime.now(tz=KST).strftime("%Y-%m-%d %H:%M KST")

    lines = [
        f"[미래전략실 전략 브리핑] ({now_str})",
        f"- 경보 등급: {DEFCON_LABELS_KO.get(defcon, f'DEFCON {defcon}')}",
        f"- 현 시황: {cur_ko}",
        f"- 1~2분기 전망: {pred_ko} (확률 {prob:.0%})",
        f"- 하드 데이터 건전성: {float(briefing.get('hard_data_health', 50)):.0f}/100 | 신용 스트레스: {float(briefing.get('credit_stress_score', 25)):.0f}/100",
        f"- 선동 판독기: 여론온도 {float(briefing.get('crowd_hype_temp', 50)):.0f}/100 -> {div_ko}",
        "",
        f"[핵심 진단]",
        str(briefing.get("executive_summary") or ""),
        "",
        f"[향후 전망]",
        str(briefing.get("outlook_summary") or ""),
    ]

    butterflies = briefing.get("butterfly_impacts") or []
    if butterflies:
        lines.append("")
        lines.append("[예상 나비효과]")
        for b in butterflies[:3]:
            lines.append(f"- {b}")

    mode_code = str(briefing.get("integration_mode") or "advisory").lower()
    mode_footer = {
        "advisory": "※ 모드 1(순수 자문·브리핑 전용) — 자동매매 파라미터 미개입",
        "shadow": "※ Shadow 검증 모드(모드 2·3 가상 개입 원장 기록 중 · 실주문 미개입)",
        "context": "※ 모드 2 활성(AI 리밸런싱·발굴 연동 · 실시간 주문 미개입)",
        "guarded": "※ 모드 2+3 전면 활성(실시간 방어 가드레일 가동 중)",
    }.get(mode_code, f"※ 연동 모드: {mode_code}")
    lines.append("")
    lines.append(mode_footer)
    return "\n".join(lines)[:3900]


async def send_war_room_telegram_briefing(briefing: Dict[str, Any]) -> bool:
    """미래전략실 브리핑을 텔레그램으로 안전하게 발송한다 (뉴스 특수문자 파싱 오류 방지를 위해 평문 전송)."""
    if not getattr(settings, "WAR_ROOM_TELEGRAM_ENABLED", True):
        return False
    try:
        import asyncio
        from core.us_market.notifier import get_telegram_config, send_telegram_message_with_result

        token, chat_id = get_telegram_config()
        if not token or not chat_id:
            return False
        text = format_war_room_telegram_briefing(briefing)
        ok, _ = await asyncio.to_thread(send_telegram_message_with_result, token, chat_id, text, "")
        return bool(ok)
    except Exception as e:
        logger.warning(f"[war_room] 텔레그램 브리핑 발송 오류: {e}")
        return False


_EARNINGS_CACHE_TTL_SEC = 86400  # 어닝 브레드스·실적 캘린더는 24시간 캐시
_SLOW_ALT_CACHE_TTL_SEC = 21600  # 주간·월간 대체데이터(CFTC·GSCPI·GPR)는 6시간 캐시


async def run_macro_cycle(
    db_path: Optional[str] = None,
    *,
    force_earnings: bool = False,
    force_alt: bool = False,
) -> Dict[str, Any]:
    """Tier 0 거시·자금시장(Plumbing)·포지셔닝·한국 특화 지표 및 이벤트 캘린더를 병렬 갱신하고 만기 예측을 채점한다."""
    await wr_db.init_war_room_db(db_path)

    now = time.time()
    conn = await intel_db.get_intel_connection(db_path)
    try:
        last_earn = float((await intel_db.get_daemon_state(conn, "war_room_last_earnings_at")) or 0.0)
        last_slow_alt = float((await intel_db.get_daemon_state(conn, "war_room_last_slow_alt_at")) or 0.0)
    finally:
        await conn.close()
    include_earnings = force_earnings or ((now - last_earn) >= _EARNINGS_CACHE_TTL_SEC)
    include_slow_alt = force_alt or ((now - last_slow_alt) >= _SLOW_ALT_CACHE_TTL_SEC)

    calendar_health = {}
    tasks: List[Any] = [
        collect_us_and_market_resilient(include_earnings=include_earnings),
        collect_kr_macro_resilient(),
        collect_plumbing_resilient(),
        collect_positioning_resilient(include_weekly=include_slow_alt),
        collect_calendar_events(include_earnings=include_earnings, health=calendar_health),
    ]
    if include_slow_alt:
        tasks.append(collect_alt_macro_resilient())

    results = await asyncio.gather(*tasks, return_exceptions=True)

    us_market_pts, us_chains = (
        results[0] if isinstance(results[0], tuple) else ([], [])
    )
    kr_pts, kr_chains = results[1] if isinstance(results[1], tuple) else ([], [])
    plumb_pts, plumb_chains = results[2] if isinstance(results[2], tuple) else ([], [])
    pos_pts, pos_chains = results[3] if isinstance(results[3], tuple) else ([], [])
    cal_events = results[4] if isinstance(results[4], list) else []
    alt_pts, alt_chains = (
        results[5]
        if (include_slow_alt and len(results) > 5 and isinstance(results[5], tuple))
        else ([], [])
    )

    all_pts = [p.to_dict() for p in (us_market_pts + kr_pts + plumb_pts + pos_pts + alt_pts)]
    chain_lineage = [
        c.to_lineage_dict() for c in (us_chains + kr_chains + plumb_chains + pos_chains + alt_chains)
    ]

    conn = await intel_db.get_intel_connection(db_path)
    try:
        saved_metrics = await wr_db.upsert_macro_metrics(conn, all_pts)
        saved_cal = await wr_db.upsert_calendar_events(conn, cal_events)
        await intel_db.set_daemon_state(conn, "war_room_finnhub_status", calendar_health.get("status", "error"))
        latest_metrics = await wr_db.get_latest_macro_metrics(conn)
        regime = evaluate_macro_regime(latest_metrics)
        evaluated_forecasts = await evaluate_due_forecasts(conn, regime)
        evaluated_shadows = await evaluate_due_shadow_events(conn)
        await intel_db.set_daemon_state(conn, "war_room_last_macro_at", str(now))
        await intel_db.set_daemon_state(
            conn, "war_room_last_lineage_json", json.dumps(chain_lineage, ensure_ascii=False)
        )
        if include_earnings:
            await intel_db.set_daemon_state(conn, "war_room_last_earnings_at", str(now))
        if include_slow_alt:
            await intel_db.set_daemon_state(conn, "war_room_last_slow_alt_at", str(now))
    finally:
        await conn.close()

    return {
        "metrics_saved": saved_metrics,
        "calendar_saved": saved_cal,
        "earnings_refreshed": include_earnings,
        "slow_alt_refreshed": include_slow_alt,
        "forecasts_evaluated": evaluated_forecasts,
        "shadows_evaluated": evaluated_shadows,
        "provider_chains": chain_lineage,
        "regime": regime.to_dict(),
        "_regime_obj": regime,
        "_latest_metrics": latest_metrics,
    }


async def run_event_and_youtube_cycle(
    db_path: Optional[str] = None,
    *,
    latest_metrics: Optional[List[Dict[str, Any]]] = None,
    regime: Optional[Any] = None,
) -> Dict[str, Any]:
    """글로벌 7대 쇼크 + 선택적 DART 공시 + 유튜브 화이트리스트를 수집·중복제거·팩트체크한다."""
    await wr_db.init_war_room_db(db_path)

    conn = await intel_db.get_intel_connection(db_path)
    try:
        if latest_metrics is None:
            latest_metrics = await wr_db.get_latest_macro_metrics(conn)
        channels = await wr_db.list_youtube_channels(conn, only_enabled=True)
        known_yt_ids = await wr_db.get_existing_youtube_video_ids(conn, lookback_days=30)
        existing_shocks = await wr_db.get_existing_shock_event_state(conn, lookback_days=14)
    finally:
        await conn.close()

    if regime is None:
        regime = evaluate_macro_regime(latest_metrics)

    shock_items = await collect_global_shock_events(max_events=40)
    dart_raw = await collect_dart_corporate_events()
    for d in dart_raw:
        shock_items.append(
            ShockEventItem(
                event_id=d["event_id"],
                domain=d["domain"],
                title=d["title"],
                summary=d.get("summary", ""),
                source=d.get("source", "Open DART"),
                source_tier=0,
                url=d.get("url", ""),
                published_at=float(d.get("published_at") or time.time()),
                severity_score=int(d.get("severity_score", 75)),
                affected_symbols=d.get("affected_symbols") or [],
            )
        )

    verified_shocks = verify_shock_events(shock_items, latest_metrics, regime)

    # 이미 DB에 존재하며 판정·시장 스트레스(Z-Score) 변동이 없는 사건은 재처리·재저장 생략
    shocks_to_save: List[ShockEventItem] = []
    shocks_skipped = 0
    for ev in verified_shocks:
        prev = existing_shocks.get(ev.event_id)
        if prev is not None:
            prev_z = float(prev.get("market_z_score") or 0.0)
            if prev.get("verdict") == ev.verdict and abs(prev_z - ev.market_z_score) < 0.25:
                shocks_skipped += 1
                continue
        shocks_to_save.append(ev)

    shocks_to_save = enrich_shock_butterfly_effects(shocks_to_save)

    # 기처리 video_id를 전달해 자막 재요청·재처리 원천 차단
    resolved_ids, raw_new_yt_claims, yt_skipped = await collect_youtube_whitelist_claims(
        channels, max_videos_per_channel=4, known_video_ids=known_yt_ids
    )
    verified_new_claims, _, _ = verify_youtube_claims(raw_new_yt_claims, latest_metrics, regime)

    conn = await intel_db.get_intel_connection(db_path)
    try:
        for ch_key, cid in resolved_ids.items():
            await wr_db.update_youtube_channel_resolved_id(conn, ch_key, cid)
        saved_shocks = await wr_db.upsert_shock_events(
            conn,
            [
                {
                    "event_id": e.event_id,
                    "domain": e.domain,
                    "title": e.title,
                    "summary": e.summary,
                    "source": e.source,
                    "source_tier": e.source_tier,
                    "url": e.url,
                    "published_at": e.published_at,
                    "severity_score": e.severity_score,
                    "market_z_score": e.market_z_score,
                    "verdict": e.verdict,
                    "verdict_reason": e.verdict_reason,
                    "butterfly_chain": e.butterfly_chain,
                    "affected_sectors": e.affected_sectors,
                    "affected_symbols": e.affected_symbols,
                    "raw_json": e.raw_json,
                }
                for e in shocks_to_save
            ],
        )
        saved_claims = await wr_db.upsert_youtube_claims(conn, verified_new_claims)
        enriched = await retry_missing_transcripts(conn)
        if enriched:
            await wr_db.upsert_youtube_claims(conn, enriched)
        # 최근 7일 누적 유튜브 주장을 기준으로 전체 여론 온도 산출
        recent_claims = await wr_db.list_youtube_claims(conn, limit=-1, lookback_days=7)
        await intel_db.set_daemon_state(conn, "war_room_last_event_at", str(time.time()))
    finally:
        await conn.close()

    _, crowd_temp, hype_div = verify_youtube_claims(recent_claims, latest_metrics, regime)
    return {
        "shocks_saved": saved_shocks,
        "shocks_skipped_unchanged": shocks_skipped,
        "youtube_claims_saved": saved_claims,
        "youtube_sample_size": len(recent_claims),
        "youtube_channels": len({c.get("channel_key") for c in recent_claims}),
        "youtube_transcripts_recovered": len(enriched),
        "youtube_skipped_existing": yt_skipped,
        "resolved_youtube_channels": len(resolved_ids),
        "crowd_hype_temp": crowd_temp,
        "hype_divergence_label": hype_div,
    }


async def run_full_war_room_scan(
    db_path: Optional[str] = None,
    *,
    trigger_type: str = "MANUAL",
    use_llm: bool = True,
    send_telegram: bool = False,
) -> Dict[str, Any]:
    """미래전략실 전체 사이클(거시 + 7대 쇼크 + 유튜브 팩트체크 + 종합 브리핑 + 예측 박제)을 실행한다."""
    await wr_db.init_war_room_db(db_path)
    macro_res = await run_macro_cycle(db_path=db_path)
    regime = macro_res.pop("_regime_obj")
    latest_metrics = macro_res.pop("_latest_metrics")

    event_res = await run_event_and_youtube_cycle(
        db_path=db_path, latest_metrics=latest_metrics, regime=regime
    )

    conn = await intel_db.get_intel_connection(db_path)
    try:
        prev_briefing = await wr_db.get_latest_briefing(conn)
        last_fp = await intel_db.get_daemon_state(conn, "war_room_last_llm_fingerprint")
        last_llm_at = float((await intel_db.get_daemon_state(conn, "war_room_last_llm_at")) or 0.0)
        recent_shocks_rows = await wr_db.list_shock_events(conn, limit=30, lookback_days=7)
    finally:
        await conn.close()

    shock_objs = [
        ShockEventItem(
            event_id=r["event_id"],
            domain=r["domain"],
            title=r["title"],
            summary=r.get("summary") or "",
            source=r.get("source") or "",
            source_tier=int(r.get("source_tier", 1)),
            url=r.get("url") or "",
            published_at=float(r.get("published_at") or time.time()),
            severity_score=int(r.get("severity_score", 50)),
            market_z_score=float(r.get("market_z_score", 0.0)),
            verdict=r.get("verdict") or "UNVERIFIED",
            verdict_reason=r.get("verdict_reason") or "",
            butterfly_chain=r.get("butterfly_chain") or [],
            affected_sectors=r.get("affected_sectors") or [],
            affected_symbols=r.get("affected_symbols") or [],
        )
        for r in recent_shocks_rows
    ]

    briefing = await generate_strategic_briefing(
        regime,
        shock_objs,
        float(event_res["crowd_hype_temp"]),
        str(event_res["hype_divergence_label"]),
        trigger_type=trigger_type,
        use_llm=use_llm,
        prev_briefing=prev_briefing,
        last_llm_fingerprint=last_fp,
        last_llm_at=last_llm_at,
    )
    llm_called = bool(briefing.pop("_llm_called", False))
    new_fp = str(briefing.pop("_fingerprint", ""))

    # DEFCON이 직전보다 격상(숫자 감소)되었거나 명시적 발송 요청 시 텔레그램 브리핑 발송
    defcon_escalated = (
        prev_briefing is not None
        and int(briefing["defcon_level"]) < int(prev_briefing.get("defcon_level", 5))
    )
    should_notify = send_telegram or (defcon_escalated and int(briefing["defcon_level"]) <= 3)
    if should_notify:
        briefing["telegram_sent"] = await send_war_room_telegram_briefing(briefing)

    conn = await intel_db.get_intel_connection(db_path)
    try:
        briefing_id = await wr_db.save_briefing(conn, briefing)
        forecast_ids = await maybe_record_forecast_snapshots(conn, briefing_id, briefing)
        await intel_db.set_daemon_state(conn, "war_room_last_briefing_at", str(time.time()))
        if llm_called and new_fp:
            await intel_db.set_daemon_state(conn, "war_room_last_llm_fingerprint", new_fp)
            await intel_db.set_daemon_state(conn, "war_room_last_llm_at", str(time.time()))
    finally:
        await conn.close()

    return {
        "briefing_id": briefing_id,
        "defcon_level": briefing["defcon_level"],
        "current_regime": briefing["current_regime"],
        "predicted_regime": briefing["predicted_regime"],
        "headline": briefing["headline"],
        "model_used": briefing["model_used"],
        "llm_called": llm_called,
        "telegram_sent": briefing["telegram_sent"],
        "forecasts_created": len(forecast_ids),
        "macro": macro_res,
        "events": event_res,
    }


async def get_latest_strategic_context(db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Future Phase (모드 2·3) 및 외부 모듈용 표준 읽기 인터페이스.

    현재 모드 1(advisory)에서는 대시보드 조회에만 사용되며, 추후 `portfolio_agent.py`나
    `market_regime.py`가 이 함수의 반환값을 구독해 전략 연동을 켤 수 있다.
    """
    await wr_db.init_war_room_db(db_path)
    conn = await intel_db.get_intel_connection(db_path)
    try:
        latest = await wr_db.get_latest_briefing(conn)
    finally:
        await conn.close()
    if not latest:
        return None
    return {
        "briefing_id": latest["id"],
        "created_at": latest["created_at"],
        "integration_mode": latest.get("integration_mode", "advisory"),
        "defcon_level": latest["defcon_level"],
        "current_regime": latest["current_regime"],
        "predicted_regime": latest["predicted_regime"],
        "transition_probability": latest["transition_probability"],
        "hard_data_health": latest["hard_data_health"],
        "crowd_hype_temp": latest["crowd_hype_temp"],
        "hype_divergence_label": latest["hype_divergence_label"],
        "headline": latest["headline"],
        "guidance": latest.get("guidance") or {},
        "blocked_sectors": latest.get("blocked_sectors") or [],
    }
