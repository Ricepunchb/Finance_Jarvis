# pages/4_미래전략실.py
"""Finance Jarvis 「미래전략실 (Strategic War Room)」 대시보드.

- 상단 커맨드 바: DEFCON 경보 등급, 현 시황 vs 향후 1~2분기 예상 국면, 선동 판독기
- 중단 메인 뷰: 4계절 거시 국면 나침반(Plotly), 전략 브리핑 & API 연동 현황, 선행/동행/후행 신호등 보드
- 하단 4개 탭:
  1) 글로벌 7대 쇼크 타임라인 // 예상 나비효과
  2) 이벤트 캘린더
  3) 유튜브 모니터링 채널 관리
  4) 미래전략실 예측 성적표
"""
from __future__ import annotations

import asyncio
import html
import math
from datetime import date, datetime
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from core.config import settings
from core.intel import db as intel_db
from core.war_room import db as wr_db
from core.war_room.youtube_review import review_reason
from core.war_room.api_keys import get_api_integration_status
from core.war_room.collectors.youtube_monitor import parse_youtube_input
from core.war_room.models import (
    DEFCON_LABELS_KO,
    REGIME_LABELS_KO,
    SHOCK_DOMAINS,
    VERDICT_LABELS_KO,
)
from core.war_room.policy import summarize_shadow_audit, feature_modes
from core.war_room.review import audit_shadow, review_flags
from ui.war_room_review import render_review
from core.war_room.scorecard import summarize_scorecard
from core.war_room.service import run_full_war_room_scan, send_war_room_telegram_briefing

KST = ZoneInfo("Asia/Seoul")

st.set_page_config(layout="wide", page_title="미래전략실 · War Room")

st.html(
    """
    <style>
    .block-container { padding-top: 1.6rem; max-width: 1400px; }
    .wr-card {
        background: rgba(127, 127, 127, 0.06);
        border: 1px solid rgba(127, 127, 127, 0.20);
        border-radius: 12px;
        padding: 16px 18px;
        margin-bottom: 12px;
    }
    .defcon-badge {
        display: inline-block; padding: 6px 14px; border-radius: 999px;
        font-weight: 700; font-size: 0.92rem; letter-spacing: 0.02em;
    }
    .defcon-5 { background: rgba(16, 185, 129, 0.20); color: #10b981; border: 1px solid #10b981; }
    .defcon-4 { background: rgba(59, 130, 246, 0.20); color: #3b82f6; border: 1px solid #3b82f6; }
    .defcon-3 { background: rgba(245, 158, 11, 0.22); color: #f59e0b; border: 1px solid #f59e0b; }
    .defcon-2 { background: rgba(249, 115, 22, 0.25); color: #f97316; border: 1px solid #f97316; }
    .defcon-1 { background: rgba(239, 68, 68, 0.28); color: #ef4444; border: 1px solid #ef4444; }
    .verdict-pill {
        display: inline-block; padding: 2px 9px; border-radius: 999px;
        font-size: 0.78rem; font-weight: 600;
    }
    .v-STRUCTURAL_SHOCK { background: rgba(239,68,68,0.22); color: #ef4444; }
    .v-HYPE_WARNING { background: rgba(249,115,22,0.22); color: #f97316; }
    .v-FALSE_PANIC { background: rgba(16,185,129,0.22); color: #10b981; }
    .v-FACT_ALIGNED { background: rgba(59,130,246,0.20); color: #3b82f6; }
    .v-RHETORIC_NOISE { background: rgba(107,114,128,0.22); color: #9ca3af; }
    .v-UNVERIFIED { background: rgba(107,114,128,0.16); color: #9ca3af; }
    </style>
    """
)


def _run_async(coro):
    try:
        return asyncio.run(coro)
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()


async def _load_war_room_snapshot() -> Dict[str, Any]:
    await wr_db.init_war_room_db()
    conn = await intel_db.get_intel_connection()
    try:
        briefing = await wr_db.get_latest_briefing(conn)
        briefings_hist = await wr_db.list_briefings(conn, limit=8)
        metrics = await wr_db.get_latest_macro_metrics(conn)
        shocks = await wr_db.list_shock_events(conn, limit=60, lookback_days=14)
        channels = await wr_db.list_youtube_channels(conn, only_enabled=False)
        yt_claims = await wr_db.list_youtube_claims(conn, limit=40, lookback_days=14)
        coverage = await conn.execute("""
            SELECT COUNT(*), COUNT(DISTINCT channel_key),
              COUNT(*) FILTER(WHERE transcript_source='transcript'), COALESCE(SUM(attempts),0)
            FROM war_room_youtube_claims LEFT JOIN war_room_transcript_attempts USING(video_id)
            WHERE published_at>=unixepoch()-604800
        """)
        yt_coverage = tuple(await coverage.fetchone())
        finnhub_status = await intel_db.get_daemon_state(conn, "war_room_finnhub_status")
        cal_start = date.today().isoformat()
        calendar_events = await wr_db.list_calendar_events(conn, start_date=cal_start, limit=60)
        forecasts = await wr_db.list_forecasts(conn, limit=60)
        shadow_events = await wr_db.list_shadow_events(
            conn, profile=settings.PROFILE_NAME, limit=1000, lookback_days=30)
    finally:
        await conn.close()
    return {
        "briefing": briefing,
        "briefings_hist": briefings_hist,
        "metrics": metrics,
        "shocks": shocks,
        "channels": channels,
        "yt_claims": yt_claims,
        "yt_coverage": yt_coverage,
        "calendar_events": calendar_events,
        "finnhub_status": finnhub_status,
        "forecasts": forecasts,
        "shadow_events": shadow_events,
    }


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts), tz=KST).strftime("%Y-%m-%d %H:%M KST")


def _safe_markdown_link(title: str, url: str) -> str:
    """외부 RSS/유튜브 링크에서 javascript:/data: 등 비안전 스킴을 차단하고 마크다운 링크를 생성한다."""
    clean_title = (title or "").replace("[", "(").replace("]", ")")
    u = (url or "").strip()
    if u.startswith(("http://", "https://")):
        safe_u = u.replace(")", "%29").replace(" ", "%20")
        return f"**[{clean_title}]({safe_u})**"
    return f"**{clean_title}**"


def _safe_pct_int(val: Any, default: int = 50) -> int:
    try:
        f = float(val)
        if not math.isfinite(f):
            return default
        return int(max(0, min(100, round(f))))
    except (TypeError, ValueError):
        return default


def _build_regime_compass_figure(briefing: Dict[str, Any], history: List[Dict[str, Any]]) -> go.Figure:
    """성장(X) x 물가(Y) 4계절 거시 국면 나침반 차트."""
    cur_g = float(briefing.get("growth_score", 0.0))
    cur_i = float(briefing.get("inflation_score", 0.0))
    snap = (briefing.get("regime_detail") or {}).get("metrics_snapshot") or {}
    proj_g = float(snap.get("projected_growth", cur_g))
    proj_i = float(snap.get("projected_inflation", cur_i))

    fig = go.Figure()
    # 4사분면 음영
    fig.add_shape(type="rect", x0=0, y0=-100, x1=100, y1=10, fillcolor="rgba(16,185,129,0.08)", line_width=0)
    fig.add_shape(type="rect", x0=0, y0=10, x1=100, y1=100, fillcolor="rgba(245,158,11,0.08)", line_width=0)
    fig.add_shape(type="rect", x0=-100, y0=10, x1=0, y1=100, fillcolor="rgba(239,68,68,0.09)", line_width=0)
    fig.add_shape(type="rect", x0=-100, y0=-100, x1=0, y1=10, fillcolor="rgba(59,130,246,0.08)", line_width=0)

    # 기준선
    fig.add_vline(x=0, line_dash="dot", line_color="rgba(156,163,175,0.5)")
    fig.add_hline(y=10, line_dash="dot", line_color="rgba(156,163,175,0.5)")

    # 사분면 라벨
    annotations = [
        dict(x=55, y=-60, text="<b>골디락스</b><br>(성장↑ · 물가 안정)", showarrow=False, font=dict(color="#10b981", size=12)),
        dict(x=55, y=65, text="<b>리플레이션 / 과열</b><br>(성장↑ · 물가↑)", showarrow=False, font=dict(color="#f59e0b", size=12)),
        dict(x=-55, y=65, text="<b>스태그플레이션</b><br>(성장↓ · 물가↑)", showarrow=False, font=dict(color="#ef4444", size=12)),
        dict(x=-55, y=-60, text="<b>경기침체 / 디플레이션</b><br>(성장↓ · 물가↓)", showarrow=False, font=dict(color="#3b82f6", size=12)),
    ]

    # 과거 브리핑 궤적
    if len(history) > 1:
        ordered = list(reversed(history))
        fig.add_trace(
            go.Scatter(
                x=[float(h.get("growth_score", 0.0)) for h in ordered],
                y=[float(h.get("inflation_score", 0.0)) for h in ordered],
                mode="lines+markers",
                name="최근 추이",
                line=dict(color="rgba(148,163,184,0.6)", width=2),
                marker=dict(size=6, color="rgba(148,163,184,0.8)"),
            )
        )

    # 현재 위치 & 1~2분기 예상 위치 화살표
    fig.add_trace(
        go.Scatter(
            x=[cur_g],
            y=[cur_i],
            mode="markers+text",
            name="현재 시황",
            text=["현재"],
            textposition="top center",
            marker=dict(size=15, color="#3b82f6", line=dict(width=2, color="white")),
        )
    )
    fig.add_trace(
        go.Scatter(
            x=[proj_g],
            y=[proj_i],
            mode="markers+text",
            name="1~2분기 예상",
            text=["예상"],
            textposition="bottom center",
            marker=dict(size=14, symbol="diamond", color="#f59e0b", line=dict(width=2, color="white")),
        )
    )
    if abs(proj_g - cur_g) > 1.5 or abs(proj_i - cur_i) > 1.5:
        annotations.append(
            dict(
                x=proj_g, y=proj_i, ax=cur_g, ay=cur_i,
                xref="x", yref="y", axref="x", ayref="y",
                showarrow=True, arrowhead=3, arrowsize=1.3, arrowwidth=2.2, arrowcolor="#f59e0b",
            )
        )

    fig.update_layout(
        height=340,
        margin=dict(l=20, r=20, t=20, b=20),
        xaxis=dict(title="성장 모멘텀 (Growth Score)", range=[-100, 100], zeroline=False),
        yaxis=dict(title="물가 압력 (Inflation Score)", range=[-100, 100], zeroline=False),
        annotations=annotations,
        legend=dict(orientation="h", yanchor="bottom", y=1.01, xanchor="right", x=1),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return fig


# --- 상단 헤더 & 수동 스캔 제어 ---
h_col1, h_col2, h_col3 = st.columns([3.2, 1.1, 1.1])
with h_col1:
    _mode_raw = str(getattr(settings, "WAR_ROOM_INTEGRATION_MODE", "shadow")).strip().lower()
    _mode_labels = {
        "advisory": "모드 1 · 순수 브리핑/자문 전용",
        "shadow": "Shadow 검증 모드 (모드 2·3 가상 개입 로깅 중 · 실주문 미개입)",
        "context": "모드 2 활성 (AI 리밸런싱·발굴 연동)",
        "guarded": "모드 2+3 전면 활성 (실시간 방어 가드레일 가동)",
    }
    _live_feats = list(getattr(settings, "WAR_ROOM_LIVE_FEATURES", []) or [])
    if _mode_raw == "shadow" and _live_feats:
        mode_tag = f"Shadow 검증 모드 + KR 선택 실전 활성 ({', '.join(_live_feats)})"
    else:
        mode_tag = _mode_labels.get(_mode_raw, _mode_raw)
    st.title("미래전략실 (Strategic War Room)")
    st.caption(f"지표·데이터 기반 시황 진단 · 선동 필터링 · 거시 국면 예측 참모본부 | 현재 운영: `{mode_tag}`")

with h_col2:
    st.write("")
    if st.button("전체 전략 스캔 실행", width="stretch", type="primary"):
        with st.spinner("yfinance·FRED 거시 데이터, 7대 쇼크, 유튜브 화이트리스트를 수집·검증 중입니다..."):
            res = _run_async(
                run_full_war_room_scan(trigger_type="MANUAL", use_llm=True, send_telegram=False)
            )
        st.success(
            f"전략 스캔 완료 — DEFCON {res['defcon_level']} | "
            f"지표 {res['macro']['metrics_saved']}건, "
            f"신규 쇼크 {res['events']['shocks_saved']}건(중복 스킵 {res['events'].get('shocks_skipped_unchanged', 0)}), "
            f"신규 유튜브 {res['events']['youtube_claims_saved']}건(기처리 스킵 {res['events'].get('youtube_skipped_existing', 0)}) | "
            f"엔진: {res.get('model_used', 'rule_based')}"
        )
        st.rerun()

with h_col3:
    st.write("")
    send_tg_clicked = st.button("텔레그램 브리핑 발송", width="stretch", type="secondary")

data = _run_async(_load_war_room_snapshot())
briefing = data["briefing"]

if send_tg_clicked:
    if not briefing:
        st.warning("먼저 '전체 전략 스캔 실행'으로 브리핑을 생성해 주세요.")
    else:
        ok = _run_async(send_war_room_telegram_briefing(briefing))
        if ok:
            st.success("텔레그램으로 미래전략실 브리핑을 발송했습니다.")
        else:
            st.warning("텔레그램 설정(TELEGRAM_BOT_TOKEN/CHAT_ID)이 비어 있거나 발송에 실패했습니다.")

render_review()
with st.expander("계좌별 활성 기능과 Shadow 설정"):
    st.caption("실전 화면에 표시 중인 기능")
    st.write(", ".join(k for k, enabled in review_flags().items() if enabled and settings.WAR_ROOM_ENABLED) or "없음")
    modes = feature_modes(_mode_raw if settings.WAR_ROOM_ENABLED else "advisory")
    names = {"macro_context": "LLM 입력", "gross_cap": "노출 상한", "discovery_tilt": "발굴 점수",
             "regime_shift": "국면 전환 트리거", "sizing": "매수 수량과 문턱", "panic_accel": "적립 가속",
             "freeze": "신규 매수 동결", "shock_veto": "쇼크 차단", "sector_veto": "섹터 차단",
             "event": "거시 이벤트 차단", "earnings": "실적 전 대기", "kr_exit": "국내 익절",
             "us_exit": "미국 익절", "income_parking": "Income 대피"}
    info = {"macro_context", "gross_cap", "discovery_tilt", "regime_shift", "income_parking"}
    st.dataframe([{"기능": names[k], "설정": v, "Shadow 채점": (
        "-" if v != "shadow" else "정보 기록" if k in info else "신호 발생 7일 후"
    )} for k, v in modes.items()], hide_index=True)

# --- 데이터 없을 때 온보딩 안내 ---
if not briefing:
    st.info(
        "아직 미래전략실 스캔 기록이 없습니다. 우측 상단의 **[전체 전략 스캔 실행]** 버튼을 누르면 "
        "API 키 없이도 `yfinance` + FRED 무인증 공개 CSV + 공식 RSS + 유튜브 프리셋(Bloomberg/CNBC/한경/매경)으로 즉시 첫 전략 브리핑을 생성합니다."
    )
else:
    # --- 상단 커맨드 KPI 바 ---
    defcon = int(briefing.get("defcon_level", 4))
    cur_reg = str(briefing.get("current_regime", "GOLDILOCKS"))
    pred_reg = str(briefing.get("predicted_regime", "GOLDILOCKS"))
    prob = float(briefing.get("transition_probability", 0.5))
    hype_div = str(briefing.get("hype_divergence_label", "FACT_ALIGNED"))

    st.html(
        f"""
        <div class="wr-card" style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px;">
            <div>
                <span class="defcon-badge defcon-{defcon}">{html.escape(DEFCON_LABELS_KO.get(defcon, f'DEFCON {defcon}'))}</span>
                <span style="margin-left:12px; font-weight:600; font-size:1.02rem;">{html.escape(str(briefing.get('headline', '')))}</span>
            </div>
            <div style="font-size:0.82rem; color:#9ca3af;">
                최종 검증: {html.escape(_fmt_ts(briefing.get('created_at')))} · 분석엔진: {html.escape(str(briefing.get('model_used', 'rule_based')))}
            </div>
        </div>
        """
    )

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "현재 시황 국면",
        REGIME_LABELS_KO.get(cur_reg, cur_reg).split(" (")[0],
        f"하드 데이터 건전성 {float(briefing.get('hard_data_health', 50)):.0f}/100",
    )
    k2.metric(
        "1~2분기 예상 국면",
        REGIME_LABELS_KO.get(pred_reg, pred_reg).split(" (")[0],
        f"전환/유지 확률 {prob:.0%}",
    )
    k3.metric(
        "신용 스트레스 / 유동성",
        f"{float(briefing.get('credit_stress_score', 25)):.0f} / 100",
        f"유동성 점수 {float(briefing.get('liquidity_score', 0)):+.0f}",
        delta_color="inverse",
    )
    k4.metric(
        "선동 판독기 (여론 vs 데이터)",
        VERDICT_LABELS_KO.get(hype_div, hype_div),
        f"여론온도 {float(briefing.get('crowd_hype_temp', 50)):.0f} vs 데이터 {float(briefing.get('hard_data_health', 50)):.0f}",
    )

    # --- 중단: 좌측 4계절 나침반 + 우측 브리핑 & 선동 판독기 ---
    mid_left, mid_right = st.columns([1.15, 1.0])
    with mid_left:
        st.subheader("4계절 거시 국면 나침반 (현재 → 예상)")
        st.plotly_chart(
            _build_regime_compass_figure(briefing, data["briefings_hist"]),
            width="stretch",
        )

    with mid_right:
        st.subheader("전략실 핵심 브리핑 · 선동 판독")
        st.markdown(f"**[현 시황 객관 진단]**\n\n{briefing.get('executive_summary', '')}")
        st.markdown(f"**[향후 1~2분기 전망]**\n\n{briefing.get('outlook_summary', '')}")

        # 핵심 나비효과 요약
        butterflies = briefing.get("butterfly_impacts") or []
        if butterflies:
            st.markdown("**[주요 예상 나비효과]**")
            for b in butterflies[:3]:
                st.markdown(f"- {b}")

        # 선동 판독기 + 2보조 엔진(내부체력 · 포지셔닝) 게이지 바
        crowd_t = float(briefing.get("crowd_hype_temp", 50.0))
        hard_h = float(briefing.get("hard_data_health", 50.0))
        rd = briefing.get("regime_detail") or {}
        snap = rd.get("metrics_snapshot") or {}
        internals_v = float(rd.get("internals_score", snap.get("internals_score", 0.0)) or 0.0)
        pos_v = float(rd.get("positioning_score", snap.get("positioning_score", 0.0)) or 0.0)
        g1, g2, g3, g4 = st.columns(4)
        with g1:
            st.caption(f"여론·유튜브 ({crowd_t:.0f}/100)")
            st.progress(_safe_pct_int(crowd_t, 50))
        with g2:
            st.caption(f"하드 데이터 ({hard_h:.0f}/100)")
            st.progress(_safe_pct_int(hard_h, 50))
        with g3:
            st.caption(f"내부 체력 ({internals_v:+.0f})")
            st.progress(_safe_pct_int((internals_v + 100.0) / 2.0, 50))
        with g4:
            st.caption(f"포지셔닝·심리 ({pos_v:+.0f})")
            st.progress(_safe_pct_int((pos_v + 100.0) / 2.0, 50))

        sub_buckets = snap.get("sub_buckets") or {}
        if sub_buckets:
            with st.expander("4축 직교 서브버킷 점수 분해", expanded=False):
                rows_sb = []
                axis_ko = {
                    "growth": "성장",
                    "inflation": "물가",
                    "liquidity": "유동성",
                    "credit_stress": "신용·자금 스트레스",
                }
                for ax_key, bmap in sub_buckets.items():
                    if isinstance(bmap, dict) and bmap:
                        detail = " | ".join(f"{bk}: {bv:+.1f}" if ax_key != "credit_stress" else f"{bk}: {bv:.1f}" for bk, bv in bmap.items())
                        rows_sb.append({"거시 축": axis_ko.get(ax_key, ax_key), "서브버킷 세부 점수": detail})
                if rows_sb:
                    st.dataframe(pd.DataFrame(rows_sb), width="stretch", hide_index=True)

# --- 외부 공식 API 연동 상태 & 출처 우선순위 계보 패널 ---
with st.expander("데이터 수집 소스 · 전문 API 우선순위 / 폴백 계보 (.env 연동 현황)", expanded=False):
    st.caption(
        "모든 거시 지표는 **관세청·FRED·한국은행 ECOS 전문 API(3회 지수 백오프 재시도)**를 1순위로 사용하며, "
        "API 오류·미설정 시에만 최후 수단으로 `yfinance` 시장 프록시로 자동 폴백합니다."
    )
    if briefing:
        lineage = ((briefing.get("regime_detail") or {}).get("metrics_snapshot") or {}).get("data_lineage") or {}
        if lineage:
            st.markdown("**현재 국면 판정에 실제 채택된 데이터 출처 (Authoritative-First 계보)**")
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "거시 축": k,
                            "채택된 출처": v,
                            "등급": "Fallback" if "Fallback" in str(v) else "공식 전문 API",
                        }
                        for k, v in lineage.items()
                    ]
                ),
                width="stretch",
                hide_index=True,
            )
    api_rows = get_api_integration_status()
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "우선순위": r["priority"],
                    "API 명칭": r["name"],
                    "환경변수 (.env)": r["env_key"],
                    "상태": str(r["status_label"]),
                    "제공 데이터": r["coverage"],
                    "발급처": r["signup_url"],
                }
                for r in api_rows
            ]
        ),
        width="stretch",
        hide_index=True,
    )

# --- 한·미 거시 & 유동성 신호등 보드 (선행 / 동행 / 후행 3열 분리) ---
st.subheader("한·미·글로벌 핵심 거시·자금시장·심리 신호등 보드 (선행 / 동행 / 후행 분리)")
metrics = data["metrics"]
if not metrics:
    st.caption("수집된 거시 지표가 아직 없습니다.")
else:
    fc1, fc2 = st.columns([1.4, 1.0])
    with fc1:
        cats_avail = sorted({str(m.get("category") or "").upper() for m in metrics if m.get("category")})
        sel_cat = st.selectbox("카테고리 필터", ["전체"] + cats_avail, key="wr_metric_cat_filter")
    with fc2:
        regs_avail = sorted({str(m.get("region") or "").upper() for m in metrics if m.get("region")})
        sel_reg = st.selectbox("지역 필터", ["전체"] + regs_avail, key="wr_metric_reg_filter")

    filtered_metrics = [
        m for m in metrics
        if (sel_cat == "전체" or str(m.get("category") or "").upper() == sel_cat)
        and (sel_reg == "전체" or str(m.get("region") or "").upper() == sel_reg)
    ]
    st.caption(f"표시 중: {len(filtered_metrics)}개 지표 / 전체 {len(metrics)}개")

    sig_icon = {"POSITIVE": "양호", "NEUTRAL": "중립", "WARNING": "주의", "DANGER": "경고"}
    hc1, hc2, hc3 = st.columns(3)
    for col, horizon_code, title in (
        (hc1, "LEADING", "선행 지표 (Leading · +3~6개월)"),
        (hc2, "COINCIDENT", "동행 지표 (Coincident · 현재)"),
        (hc3, "LAGGING", "후행 지표 (Lagging · 확인용)"),
    ):
        with col:
            st.markdown(f"**{title}**")
            subset = [m for m in filtered_metrics if str(m.get("horizon", "")).upper() == horizon_code]
            if not subset:
                st.caption("항목 없음")
                continue
            df_h = pd.DataFrame(
                [
                    {
                        "상태": sig_icon.get(str(m.get("signal")), "중립"),
                        "지표": m["name"],
                        "수치": f"{m['value']}{m.get('unit', '')}",
                        "변화/Z": (
                            f"Z={m['z_score']:+.1f}"
                            if m.get("z_score") is not None
                            else (f"{m['change_pct']:+.2f}" if m.get("change_pct") is not None else "-")
                        ),
                        "기준일": m.get("as_of_date", ""),
                    }
                    for m in subset
                ]
            )
            st.dataframe(df_h, width="stretch", hide_index=True, height=380)

st.divider()

# --- 하단 4개 확정 탭 ---
tab1, tab2, tab3, tab4 = st.tabs(
    [
        "글로벌 7대 쇼크 타임라인",
        "이벤트 캘린더",
        "유튜브 모니터링 채널 관리",
        "예측 성적표",
    ]
)

# ==============================================================================
# 탭 1: 글로벌 7대 쇼크 타임라인 // 예상 나비효과
# ==============================================================================
with tab1:
    f_col1, f_col2 = st.columns([1.2, 1.2])
    with f_col1:
        domain_opts = ["ALL"] + list(SHOCK_DOMAINS.keys())
        sel_domain = st.selectbox(
            "쇼크 도메인 필터",
            options=domain_opts,
            format_func=lambda k: "전체 (7대 도메인)" if k == "ALL" else SHOCK_DOMAINS[k],
        )
    with f_col2:
        verdict_opts = ["ALL", "STRUCTURAL_SHOCK", "FACT_ALIGNED", "RHETORIC_NOISE", "FALSE_PANIC", "UNVERIFIED"]
        sel_verdict = st.selectbox(
            "팩트 검증 판정 필터",
            options=verdict_opts,
            format_func=lambda k: "전체 판정" if k == "ALL" else VERDICT_LABELS_KO.get(k, k),
        )

    shocks = data["shocks"]
    filtered_shocks = [
        s
        for s in shocks
        if (sel_domain == "ALL" or s.get("domain") == sel_domain)
        and (sel_verdict == "ALL" or s.get("verdict") == sel_verdict)
    ]

    if not filtered_shocks:
        st.info("조건에 해당하는 글로벌 쇼크 이벤트가 없습니다.")
    else:
        for ev in filtered_shocks[:25]:
            dom_ko = SHOCK_DOMAINS.get(ev.get("domain", ""), ev.get("domain", ""))
            v_code = str(ev.get("verdict") or "UNVERIFIED")
            v_ko = "과거 방향 일치 · 수치 미검증" if v_code == "FACT_ALIGNED" else VERDICT_LABELS_KO.get(v_code, v_code)
            syms = ev.get("affected_symbols") or []
            sym_badge = f" · 보유종목 영향: `{', '.join(syms)}`" if syms else ""

            with st.container(border=True):
                st.html(
                    f"""
                    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:6px;">
                        <div>
                            <span class="verdict-pill v-{html.escape(v_code)}">{html.escape(v_ko)}</span>
                            <strong style="margin-left:8px;">[{html.escape(dom_ko)}]</strong>
                            <span style="margin-left:6px; font-size:0.84rem; color:#9ca3af;">
                                Tier {int(ev.get('source_tier', 1))} · {html.escape(str(ev.get('source', '')))} · 심각도 {int(ev.get('severity_score', 50))} · 스트레스 Z={float(ev.get('market_z_score', 0.0)):.2f}
                            </span>
                        </div>
                        <span style="font-size:0.80rem; color:#9ca3af;">{html.escape(_fmt_ts(ev.get('published_at')))}</span>
                    </div>
                    """
                )
                title_md = _safe_markdown_link(str(ev.get("title") or ""), str(ev.get("url") or ""))
                st.markdown(f"{title_md}{sym_badge}")
                if ev.get("verdict_reason"):
                    st.caption(f"검증 근거: {ev['verdict_reason']}")

                chain = ev.get("butterfly_chain") or []
                sectors = ev.get("affected_sectors") or []
                if chain or sectors:
                    with st.expander("예상 나비효과 (2차·3차 연쇄 파급 경로)", expanded=(v_code == "STRUCTURAL_SHOCK")):
                        for step in chain:
                            st.markdown(f"- {step}")
                        if sectors:
                            st.caption(f"연관 섹터: {' · '.join(sectors)}")


# ==============================================================================
# 탭 2: 이벤트 캘린더
# ==============================================================================
with tab2:
    st.caption("반복 거시 일정은 추정일을 포함합니다. 공식 발표 시각 확인 전에는 이벤트 차단 성적을 집계에서 제외합니다.")
    cal_events = data["calendar_events"]
    feed_status = data.get("finnhub_status")
    if feed_status and feed_status != "ok":
        labels = {"missing_key": "API 키 미설정", "empty": "대상 일정 없음", "error": "조회 실패"}
        st.caption(f"Finnhub 예상치 수집 · {labels.get(feed_status, feed_status)}")
    macro_events = [e for e in cal_events if e.get("category") != "EARNINGS"]
    with_consensus = sum(bool(str(e.get("consensus_value") or "").strip()) for e in macro_events)
    if macro_events and with_consensus < len(macro_events):
        st.warning(f"거시 일정 {len(macro_events)}건 중 예상치 {with_consensus}건 제공 · 빈 값은 미수집입니다.")
    if not cal_events:
        st.info("등록된 이벤트 일정이 없습니다. 상단의 '전체 전략 스캔 실행'을 눌러 일정을 채워주세요.")
    else:
        c_col1, c_col2 = st.columns(2)
        with c_col1:
            cal_region = st.selectbox("지역", ["ALL", "US", "KR", "GLOBAL"], format_func=lambda x: "전체" if x == "ALL" else x)
        with c_col2:
            cal_cat = st.selectbox(
                "카테고리",
                ["ALL", "CENTRAL_BANK", "INFLATION", "LABOR", "GROWTH", "EARNINGS"],
                format_func=lambda x: {
                    "ALL": "전체",
                    "CENTRAL_BANK": "중앙은행 (FOMC/금통위)",
                    "INFLATION": "물가·기대인플레이션",
                    "LABOR": "고용",
                    "GROWTH": "경기·소비",
                    "EARNINGS": "대표 기업 실적",
                }.get(x, x),
            )

        today_d = date.today()
        filtered_cal = [
            e
            for e in cal_events
            if (cal_region == "ALL" or e.get("region") == cal_region)
            and (cal_cat == "ALL" or e.get("category") == cal_cat)
        ]

        for ev in filtered_cal[:30]:
            try:
                d_diff = (date.fromisoformat(ev["event_date"]) - today_d).days
                dday = "D-Day" if d_diff == 0 else (f"D-{d_diff}" if d_diff > 0 else f"D+{abs(d_diff)}")
            except Exception:
                dday = "-"

            with st.container(border=True):
                top1, top2 = st.columns([3.5, 1.2])
                with top1:
                    st.markdown(f"**`{dday}` · `{ev['event_date']}` ({ev.get('region', 'US')}) — {ev['title']}**")
                    meta_parts = []
                    if ev.get("event_time_kst"):
                        meta_parts.append(f"시각: {ev['event_time_kst']}")
                    if ev.get("consensus_value"):
                        meta_parts.append(f"예상(컨센서스): {ev['consensus_value']}")
                    if ev.get("previous_value"):
                        meta_parts.append(f"이전: {ev['previous_value']}")
                    if ev.get("actual_value"):
                        meta_parts.append(f"실제: {ev['actual_value']}")
                    if ev.get("consensus_value") and ev.get("actual_value"):
                        try:
                            surprise = float(ev["actual_value"]) - float(ev["consensus_value"])
                        except (TypeError, ValueError):
                            surprise = math.nan
                        if math.isfinite(surprise):
                            meta_parts.append(f"예상 대비: {surprise:+.2f}")
                    if meta_parts:
                        st.caption(" | ".join(meta_parts))
                with top2:
                    st.caption(f"중요도: `{ev.get('importance', 'HIGH')}` · 출처: `{ev.get('source', '')}`")

                sc = ev.get("scenarios") or {}
                if sc:
                    with st.expander("D-Day 3대 시나리오 대응표 (상회 / 부합 / 하회)"):
                        st.markdown(f"- **예상 상회 (Hot/매파)**: {sc.get('hot', '-')}")
                        st.markdown(f"- **예상 부합 (In-line)**: {sc.get('inline', '-')}")
                        st.markdown(f"- **예상 하회 (Cool/비둘기)**: {sc.get('cool', '-')}")


# ==============================================================================
# 탭 3: 유튜브 모니터링 채널 관리
# ==============================================================================
with tab3:
    st.markdown("#### 화이트리스트 고정 유튜브 채널 추가")
    st.caption(
        "기본 프리셋(Bloomberg, CNBC, 한국경제TV, 매일경제TV, 연준 공식) 외에 "
        "팩트체크하고 싶은 경제/시황 유튜브 채널 URL, `@핸들`, 또는 `UC...` 채널 ID를 직접 등록할 수 있습니다."
    )
    with st.form("add_yt_channel_form", clear_on_submit=True):
        fc1, fc2, fc3, fc4 = st.columns([1.4, 2.0, 0.8, 1.1])
        with fc1:
            new_name = st.text_input("채널 이름", placeholder="예: 삼프로TV")
        with fc2:
            new_raw = st.text_input("유튜브 URL / @핸들 / 채널ID", placeholder="예: https://youtube.com/@3protv 또는 @3protv")
        with fc3:
            new_region = st.selectbox("지역", ["KR", "US", "GLOBAL"])
        with fc4:
            new_role = st.selectbox(
                "채널 역할",
                ["narrative", "primary"],
                format_func=lambda x: "내러티브 검증 대상 (Tier 3)" if x == "narrative" else "1차 공식 방송 (Tier 1)",
            )
        new_notes = st.text_input("메모 (선택)", placeholder="예: 국내 매크로 여론 온도 및 팩트 교차검증용")
        submitted = st.form_submit_button("화이트리스트에 등록", type="primary")
        if submitted:
            ch_key, cid, handle = parse_youtube_input(new_raw)
            if not new_name.strip() or not ch_key:
                st.error("채널 이름과 올바른 유튜브 URL / @핸들 / 채널 ID를 입력해 주세요.")
            else:
                async def _add_ch():
                    conn = await intel_db.get_intel_connection()
                    try:
                        await wr_db.add_youtube_channel(
                            conn,
                            channel_key=ch_key,
                            name=new_name.strip(),
                            channel_id=cid,
                            handle=handle,
                            region=new_region,
                            role=new_role,
                            notes=new_notes,
                        )
                    finally:
                        await conn.close()

                _run_async(_add_ch())
                st.success(f"'{new_name.strip()}' 채널을 화이트리스트에 등록했습니다. 다음 스캔부터 자동 수집·팩트체크됩니다.")
                st.rerun()

    st.markdown("#### 등록된 유튜브 모니터링 채널 목록")
    channels = data["channels"]
    for ch in channels:
        c1, c2, c3, c4, c5 = st.columns([2.0, 1.4, 1.2, 1.1, 0.8])
        preset_badge = "프리셋" if ch.get("is_preset") else "사용자 등록"
        role_txt = "1차 원문" if ch.get("role") == "primary" else "내러티브 검증"
        c1.markdown(f"**{ch['name']}** `{preset_badge}`")
        c2.caption(f"{ch.get('handle') or ch.get('channel_key')} (ID: {ch.get('channel_id') or '스캔 시 자동해석'})")
        c3.caption(f"{ch.get('region')} · {role_txt} (Tier {ch.get('source_tier', 3)})")

        is_on = bool(ch.get("enabled", 1))
        if c4.button("활성 (끄기)" if is_on else "비활성 (켜기)", key=f"yt_toggle_{ch['id']}", width="stretch"):
            async def _toggle(pk=ch["id"], val=not is_on):
                conn = await intel_db.get_intel_connection()
                try:
                    await wr_db.toggle_youtube_channel(conn, pk, val)
                finally:
                    await conn.close()
            _run_async(_toggle())
            st.rerun()

        if not ch.get("is_preset"):
            if c5.button("삭제", key=f"yt_del_{ch['id']}", width="stretch"):
                async def _del(pk=ch["id"]):
                    conn = await intel_db.get_intel_connection()
                    try:
                        await wr_db.delete_youtube_channel(conn, pk)
                    finally:
                        await conn.close()
                _run_async(_del())
                st.rerun()
        else:
            c5.caption("고정")

    st.divider()
    st.markdown("#### 최근 유튜브 영상 주장 vs Tier 0 데이터 팩트체크 결과")
    yt_claims = data["yt_claims"]
    if not yt_claims:
        st.info("수집된 유튜브 영상 팩트체크 기록이 아직 없습니다. 상단의 '전체 전략 스캔 실행'을 눌러주세요.")
    else:
        from importlib.util import find_spec
        if find_spec("youtube_transcript_api") is None:
            st.caption("자막 모듈 미설치 · 제목과 설명만 사용 중")
        samples, channels, transcripts, attempts = data["yt_coverage"]
        st.caption(f"7일 표본 {samples}건 · {channels}개 채널 동일 가중 · 자막 {transcripts}건 · 재시도 {attempts}회")
        st.caption("거시 지표와 영상의 방향을 비교합니다. 개별 발언의 수치와 기준일은 별도 확인이 필요합니다.")
        pending = [c for c in yt_claims if c.get("verdict") == "UNVERIFIED"]
        cited_count = sum(bool(c.get("cited_metrics")) for c in pending)
        st.caption(f"최근 {len(yt_claims)}건 중 미검증 {len(pending)}건 · 지표 언급 {cited_count}건")
        if st.checkbox("지표를 언급한 미검증 영상만 보기"):
            yt_claims = [c for c in pending if c.get("cited_metrics")]
        for cl in yt_claims[:20]:
            v_code = str(cl.get("verdict") or "UNVERIFIED")
            v_ko = VERDICT_LABELS_KO.get(v_code, v_code)
            cited = ", ".join(cl.get("cited_metrics") or []) or "지표 언급 없음"
            with st.container(border=True):
                st.html(
                    f"""
                    <div style="display:flex; justify-content:space-between; flex-wrap:wrap; gap:6px; margin-bottom:4px;">
                        <div>
                            <span class="verdict-pill v-{html.escape(v_code)}">{html.escape(v_ko)}</span>
                            <strong style="margin-left:8px;">{html.escape(str(cl['channel_name']))}</strong>
                            <span style="margin-left:8px; font-size:0.82rem; color:#9ca3af;">
                                선동지수(Hype) {int(cl.get('hype_score', 50))}/100 · 스탠스 {html.escape(str(cl.get('crowd_stance', 'NEUTRAL')))} · 인용: {html.escape(cited)}
                            </span>
                        </div>
                        <span style="font-size:0.80rem; color:#9ca3af;">{html.escape(_fmt_ts(cl.get('published_at')))}</span>
                    </div>
                    """
                )
                st.markdown(_safe_markdown_link(str(cl.get("title") or ""), str(cl.get("url") or "")))
                st.caption(review_reason(cl) if v_code == "UNVERIFIED" else cl.get("verdict_reason", ""))


# ==============================================================================
# 탭 4: 미래전략실 예측 성적표
# ==============================================================================
with tab4:
    forecasts = data["forecasts"]
    summary = summarize_scorecard(forecasts)

    sc1, sc2, sc3, sc4 = st.columns(4)
    sc1.metric("누적 예측 스냅샷", f"{summary['total']}건", f"채점 대기 {summary['pending']}건")
    sc2.metric(
        "누적 예측 적중률",
        f"{summary['hit_rate_pct']:.1f}%" if summary["hit_rate_pct"] is not None else "채점 대기 중",
        f"채점 완료 {summary['evaluated']}건",
    )
    sc3.metric("완전 / 부분 적중", f"{summary['exact_hits']} / {summary['partial_hits']}건")
    sc4.metric("오판 (복기 대상)", f"{summary['misses']}건")

    if not forecasts:
        st.info(
            "아직 박제된 예측 기록이 없습니다. 전략 스캔을 실행하면 향후 30일·90일 국면 예측이 자동 기록되며, "
            "만기 도래 시 실제 SPY·KOSPI 수익률 및 국면과 대조해 자동 채점됩니다."
        )
    else:
        df_fc = pd.DataFrame(
            [
                {
                    "예측일": f["forecast_date"],
                    "평가기간": f"{f['horizon_days']}일 ({f['evaluate_after_date']})",
                    "예측 국면": REGIME_LABELS_KO.get(f["predicted_regime"], f["predicted_regime"]).split(" (")[0],
                    "예측 스탠스": f["predicted_direction"],
                    "DEFCON": f"DEFCON {f['predicted_defcon']}",
                    "신뢰도": f"{float(f.get('confidence', 0.5)):.0%}",
                    "상태": "채점완료" if f["status"] == "EVALUATED" else "평가대기",
                    "실제 SPY": f"{f['actual_spy_return_pct']:+.1f}%" if f.get("actual_spy_return_pct") is not None else "-",
                    "실제 KOSPI": f"{f['actual_kospi_return_pct']:+.1f}%" if f.get("actual_kospi_return_pct") is not None else "-",
                    "적중점수": f"{float(f['hit_score']):.1f}" if f.get("hit_score") is not None else "-",
                    "오답노트 / 복기": f.get("postmortem_note") or f.get("thesis_summary", ""),
                }
                for f in forecasts
            ]
        )
        st.dataframe(df_fc, width="stretch", hide_index=True)

    st.divider()
    st.markdown(f"#### {settings.PROFILE_DISPLAY_NAME} Shadow 채점")
    try:
        shadow_events = audit_shadow(data.get("shadow_events") or [])
    except Exception:
        st.warning("체결 원장 조회 실패로 적중률 계산을 보류합니다.")
        shadow_events = []
    eligible = [e for e in shadow_events if not e["exclusion"]]
    sh_sum = summarize_shadow_audit(eligible)
    pending = [e for e in shadow_events if e["eval_status"] == "PENDING"]
    if pending:
        st.dataframe([{"만기 KST": _fmt_ts(e["eval_after_ts"]), "규칙": e["rule_name"], "종목": e["symbol"],
                       "집계": e["exclusion"] or "채점 대기"}
                      for e in sorted(pending, key=lambda e: e["eval_after_ts"] or 0)], hide_index=True)
    st.caption(f"최근 30일 최대 1,000건 / 집계 제외 {len(shadow_events)-len(eligible)}건. "
               "가격 신호는 발생 7일 후 첫 거시 수집 때 채점합니다. 정보 기록은 자동 채점하지 않습니다.")
    sh1, sh2, sh3, sh4 = st.columns(4)
    sh1.metric("체결 연결 신호", f"{sh_sum['evaluated']+sh_sum['pending']}건", f"채점 대기 {sh_sum['pending']}건")
    sh2.metric(
        "사후 방어/가속 적중률",
        f"{sh_sum['hit_rate_pct']:.1f}%" if sh_sum["hit_rate_pct"] is not None else "7일 경과 대기",
        f"적중 {sh_sum['hits']} / 기회비용 {sh_sum['misses']}",
    )
    sh3.metric(
        "차단 매수 사후 평균 수익률",
        f"{sh_sum['avg_blocked_forward_ret_pct']:+.2f}%" if sh_sum["avg_blocked_forward_ret_pct"] is not None else "-",
        "음수(-)일수록 손실 회피 성공",
    )
    top_rule = max(sh_sum["by_rule"].items(), key=lambda kv: kv[1])[0] if sh_sum["by_rule"] else "-"
    sh4.metric("최다 발동 룰", top_rule, f"총 {len(sh_sum['by_rule'])}종 룰 관측")

    if not shadow_events:
        st.info(
            "현재 Shadow 모드가 가동 중이며, 실제 매매 사이클에서 미래전략실 모드 2·3 정책이 기존 엔진과 "
            "다른 판단(쇼크 Veto, 이벤트 스탠드다운, 과열 문턱 상향, 미국 위험 관리)을 내릴 때마다 이곳에 자동 기록됩니다."
        )
    else:
        df_sh = pd.DataFrame(
            [
                {
                    "시각": _fmt_ts(e.get("created_at")),
                    "계좌": e.get("profile", ""),
                    "단계": e.get("stage", ""),
                    "발동 룰": e.get("rule_name", ""),
                    "종목": e.get("symbol", ""),
                    "기존 신호": e.get("baseline_action", ""),
                    "미래전략실 (가상)": e.get("war_room_action", ""),
                    "채점 만기": _fmt_ts(e.get("eval_after_ts")),
                    "사후 수익률": f"{e['forward_return_pct']:+.2f}%" if e.get("forward_return_pct") is not None else "-",
                    "판정": e["exclusion"] or e.get("value_add_label") or ("정보 기록" if e["eval_status"] == "INFO_ONLY" else "7일 대기"),
                    "사유": e.get("reason", ""),
                }
                for e in shadow_events
            ]
        )
        st.dataframe(df_sh, width="stretch", hide_index=True)
