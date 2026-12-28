# pages/1_KIS_자동매매.py
"""KIS 자동매매 엔진 제어 UI. FastAPI 제어 플레인(api/main.py, 기본 8800포트)을
폴링하는 thin client — 엔진 로직은 여기 없다.

먼저 `uvicorn api.main:app --port 8800` 로 제어 플레인을 띄운 뒤 이 페이지를 사용한다.
"""
import ast
import html
import json
import time
import os
import urllib.parse
from datetime import datetime, timezone, timedelta

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
from core.war_room.review import discovery_notes
from ui.war_room_review import render_review

from core.config import settings

API_BASE = os.environ.get("JARVIS_API_BASE", f"http://127.0.0.1:{settings.API_PORT}")
KST = timezone(timedelta(hours=9))

is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
page_title = "메리츠 해외 자동매매" if is_meritz else "KIS 자동매매"

st.set_page_config(layout="wide", page_title=page_title)

# --- 스타일 -------------------------------------------------------------
st.markdown(
    """
    <style>
    .block-container { padding-top: 2rem; max-width: 1200px; }
    div[data-testid="stMetric"] {
        background: rgba(127,127,127,0.08);
        border: 1px solid rgba(127,127,127,0.18);
        border-radius: 12px;
        padding: 14px 16px 8px 16px;
    }
    .jarvis-badge {
        display: inline-block; padding: 3px 10px; border-radius: 999px;
        font-size: 0.78rem; font-weight: 600; margin-right: 6px; color: white;
    }
    .badge-buy { background: #1f9d55; }
    .badge-sell { background: #d64545; }
    .badge-noop { background: #7a7a7a; }
    .badge-mock { background: #2f6fed; }
    .badge-live { background: #d64545; }
    .jarvis-card {
        background: rgba(127,127,127,0.06);
        border: 1px solid rgba(127,127,127,0.16);
        border-radius: 12px;
        padding: 14px 18px;
        margin-bottom: 10px;
    }
    .jarvis-card h4 { margin: 0 0 4px 0; }
    .jarvis-muted { opacity: 0.65; font-size: 0.85rem; }
    </style>
    """,
    unsafe_allow_html=True,
)


def api_get(path: str, timeout: int = 20, **params):
    """실패(타임아웃/연결끊김/4xx·5xx)는 예외를 올리지 않고 None을 반환한다.
    호출부는 기존 `if x:` 패턴으로 자연스럽게 폴백 처리하도록 통일."""
    try:
        resp = requests.get(f"{API_BASE}{path}", params=params, timeout=timeout)
    except requests.exceptions.RequestException:
        return None
    if resp.status_code >= 400:
        return None
    return resp.json()


def api_post(path: str, json_body: dict | None = None, timeout: int | None = None):
    # /engine/start·/engine/kill은 reconciliation·웹소켓 연결·주문취소처럼, /discovery/seed는
    # 후보 종목마다 모의투자 1req/sec 제한으로 순차 KIS 조회를(최대 20종목 * 최대 2건),
    # /portfolio/weights/propose는 후보 스크리닝 + LLM 호출을 응답 전에 끝마치므로 기본
    # 10초보다 넉넉한 타임아웃이 필요하다.
    _LONG_TIMEOUT_PATHS = ("/engine/start", "/engine/kill", "/discovery/seed", "/portfolio/weights/propose")
    eff_timeout = timeout if timeout is not None else (60 if path in _LONG_TIMEOUT_PATHS else 10)
    try:
        resp = requests.post(f"{API_BASE}{path}", json=json_body, timeout=eff_timeout)
    except requests.exceptions.Timeout:
        st.warning(
            f"{eff_timeout}초 안에 응답이 없습니다 — 서버 쪽에서는 계속 처리 중일 수 있으니 "
            "새로고침으로 실제 상태(engine_running)를 먼저 확인하세요."
        )
        return None
    except requests.exceptions.RequestException as e:
        st.warning(f"API 서버 연결 실패: {e}")
        return None
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except Exception:
            detail = resp.text
        st.error(detail)
        return None
    try:
        return resp.json()
    except Exception:
        return resp.text


def confirm_emergency_stop(state_key: str):
    st.session_state[state_key] = False
    if api_post("/engine/kill") is None:
        st.error("긴급정지 또는 전량 취소를 확인하지 못했습니다. 증권사 미체결 목록과 엔진 상태를 확인하세요.")
        st.stop()
    st.rerun()


def api_delete(path: str):
    try:
        resp = requests.delete(f"{API_BASE}{path}", timeout=10)
    except requests.exceptions.RequestException as e:
        st.error(str(e))
        return None
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except Exception:
            detail = resp.text
        st.error(detail)
        return None
    try:
        return resp.json()
    except Exception:
        return resp.text


SOURCE_LABELS = {"momentum": "급등/거래급증", "broker": "증권사 리포트", "news": "뉴스 언급", "value": "저평가", "theme": "테마 후발"}


def fmt_kst(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=KST).strftime("%m-%d %H:%M:%S")


def fmt_pct(v) -> str:
    try:
        return f"{float(v) * 100:.2f}%"
    except (TypeError, ValueError):
        return "-"


def parse_sentiment(raw: str | None):
    if not raw or raw == "None":
        return None
    try:
        return ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return {"raw": raw}


# --- 사이드바 -------------------------------------------------------------
with st.sidebar:
    st.title("Finance Jarvis")
    st.caption("메리츠 해외 자동매매 관제탑" if is_meritz else "KIS 자동매매 제어판")
    st.divider()
    auto_refresh = st.toggle("자동 새로고침", value=False, key="main_auto_refresh")
    refresh_sec = st.slider("주기(초)", 5, 60, 15, disabled=not auto_refresh, key="main_refresh_sec")
    if st.button("지금 새로고침", width='stretch', key="main_btn_refresh"):
        st.rerun()

status = api_get("/engine/status")
config = api_get("/engine/config")
if status is None or config is None:
    st.error(
        "제어 플레인(FastAPI)에 연결할 수 없습니다 (타임아웃 포함). "
        f"`uvicorn api.main:app --port {settings.API_PORT}`을 먼저 실행하세요."
    )
    st.stop()

review_policy = render_review() if status.get("profile_name") == settings.PROFILE_NAME else None
ledger = api_get("/engine/ledger") or {}
if not ledger:
    st.warning("체결 원장 상태 조회 실패 · 잔고와 미체결 확인 필요")
elif not ledger.get("enabled"):
    st.caption("체결 원장 자동 대조 꺼짐")
if ledger.get("enabled"):
    holds = ledger["holds"]
    if ledger.get("us_ledger_blocks"):
        st.warning("미국 자동 리밸런싱 보류 / " + ", ".join(ledger["us_ledger_blocks"]))
    elif ledger.get("us_last_block"):
        last_block = ledger["us_last_block"]
        st.caption(f"최근 미국 리밸런싱 보류 기록 {fmt_kst(last_block['at'])} / {last_block['reason']}")
    if ledger.get("unknown_actions"):
        st.caption("정정·취소 주체 미확인 · " + ", ".join(ledger["unknown_actions"]))
    if ledger.get("manual_open"):
        st.warning("계좌주 수동 매매 잔여 주문 · " + ", ".join(ledger["manual_open"]))
    if ledger.get("reentry_review"):
        st.warning("수동 매도 후 매수 목표가 남아 있습니다. 재개 전 확인하세요. " + ", ".join(ledger["reentry_review"]))
    if ledger.get("balance_gaps"):
        st.warning("증권사 잔고와 화면 잔고 차이")
        st.dataframe(ledger["balance_gaps"], hide_index=True)
    if ledger.get("balance_at"):
        st.caption(f"최근 잔고 대조 {fmt_kst(float(ledger['balance_at']))} · 매매 정지 중 자동 비중 변경 중지")
    if holds or ledger["mismatches"] or ledger["health"] != "ok":
        st.warning(f"체결 원장 확인 필요 · 상태 {ledger.get('health') or '준비 중'} · 보류 {len(holds)}건 · 수량 불일치 {ledger['mismatches']}건")
    with st.expander("주문·체결 원장 대조", expanded=bool(holds)):
        st.caption(f"수집 주문 {ledger['orders']}건 · 계좌주 수동 매매 {ledger['external']}건 (정정·취소 포함) · 자동 대조 {ledger.get('health') or '준비 중'}")
        if holds:
            st.dataframe(holds, hide_index=True)
        st.caption(f"24시간 대조 실패 {ledger.get('errors_24h', 0)}회 · 누락·형식 오류 {ledger.get('invalid_24h', 0)}회")
        if ledger["checks"]:
            st.dataframe(ledger["checks"], hide_index=True)

# 국내 종목이 많으면 KIS 조회가 순차적으로 이뤄져 기본 타임아웃보다 오래 걸릴 수 있어 넉넉히 잡는다.
symbol_names = api_get("/portfolio/symbol-names", timeout=45) or {}


def label(symbol: str) -> str:
    """국내종목은 'AAPL' 대신 '삼성전자(005930)'처럼 한글명을 붙여 보여준다.
    조회 실패/해외종목은 코드 그대로 폴백."""
    name = symbol_names.get(symbol)
    return f"{name}({symbol})" if name else symbol

with st.sidebar:
    prof_name = status.get("profile_display_name") or ("메리츠 해외 실전" if is_meritz else settings.PROFILE_DISPLAY_NAME)
    acnt_no = status.get("account_no") or (getattr(settings, "MERITZ_ACCOUNT_NO", "") if is_meritz else settings.KIS_ACCOUNT_NO)
    st.caption(f"**{prof_name}** (`{acnt_no}`)")
    mode_class = "badge-mock" if status["is_mock"] else "badge-live"
    mode_text = "모의투자" if status["is_mock"] else ("실전투자 (USD)" if is_meritz else "실전투자")
    st.markdown(f'<span class="jarvis-badge {mode_class}">{mode_text}</span>', unsafe_allow_html=True)
    st.markdown(
        f'<span class="jarvis-badge {"badge-buy" if status["engine_running"] else "badge-noop"}">'
        f'{"실행 중" if status["engine_running"] else "정지"}</span>',
        unsafe_allow_html=True,
    )
    if status["kill_switch_active"]:
        st.markdown('<span class="jarvis-badge badge-sell">Kill Switch 활성</span>', unsafe_allow_html=True)

    if is_meritz:
        st.divider()
        mkt_status = api_get("/us-market/status", timeout=10) or {}
        st.markdown("##### 미국 증시 상태")
        status_label = mkt_status.get("status_label", "확인 불가")
        status_code = mkt_status.get("status", "CLOSED")
        badge_class = "badge-mkt-open" if status_code == "REGULAR" else ("badge-mkt-pre" if "PRE" in status_code or "AFTER" in status_code else "badge-mkt-closed")
        st.html(f'<span class="badge {badge_class}">{status_label}</span>')
        st.caption(f"뉴욕: `{mkt_status.get('ny_time_str', '-')}`")
        st.caption(f"한국: `{mkt_status.get('kst_time_str', '-')}`")
        st.caption(f"정규장: `{mkt_status.get('kst_reg_hours', '-')}`")

        sched_running = mkt_status.get("scheduler_running", False)
        sched_toggle = st.toggle("30분 백그라운드 자동 스캔", value=sched_running, key="meritz_sb_sched_toggle")
        if sched_toggle != sched_running:
            api_post(f"/us-market/scheduler/toggle?enable={str(sched_toggle).lower()}")
            st.toast(f"백그라운드 스케줄러: {'활성화' if sched_toggle else '비활성화'}")
            st.rerun()

        if st.button("지금 즉시 전체 스캔", width="stretch", type="primary", key="meritz_sb_scan_btn"):
            with st.spinner("미국 모니터링 종목 30분 시그널 전체 스캔 중..."):
                res = api_post("/us-market/scan", {"send_notifications": True}, timeout=60)
                if res and res.get("status") == "ok":
                    st.toast(f"스캔 완료: {res.get('scanned_count')}개 종목 갱신됨")
                    time.sleep(0.5)
                    st.rerun()
    else:
        st.divider()
        st.caption("**국내 주식/ETF 전용 계좌** (미국장 종목은 메리츠 해외 계좌에서 독립 운용)")


# --- 메리츠 해외 자동매매 대시보드 렌더러 ---
def render_meritz_overseas_dashboard(status: dict, config: dict) -> None:
    from ui.us_market_ui import (
        inject_us_ui_styles,
        render_us_rebalance_section,
        render_us_signals_board_section,
        render_us_watchlist_manage_section,
        render_us_history_section,
        render_us_telegram_settings_section,
    )
    inject_us_ui_styles()

    st.title("메리츠 해외 자동매매")
    st.caption("순수 USD 해외 계좌 자동매매·자산배분·30분 시그널 관제 (글로벌 유망 종목 발굴과 외신 뉴스 서프라이즈는 '글로벌 인사이트' 페이지에서 확인)")

    if not status.get("is_mock"):
        st.error("실전투자 모드입니다 (순수 USD 해외 계좌). 실제 달러 자산이 거래됩니다.")

    if status.get("kill_switch_active"):
        st.warning(f"Kill switch 사유: {status.get('kill_switch_reason')}")
        if st.button("Kill switch 해제 (사람이 원인 확인 후에만)", key="meritz_clear_kill"):
            api_post("/engine/clear-kill-switch")
            st.rerun()

    tab_overview, tab_rebalance, tab_signals, tab_watchlist, tab_log, tab_cash_reserve, tab_settings = st.tabs(
        [
            "개요",
            "자산배분 · 리밸런싱",
            "30분 시그널 보드",
            "관심종목 관리",
            "매매 · 시그널 로그",
            "현금 확보",
            "설정 · 리스크 · 알림",
        ]
    )

    # 1. 개요 탭
    with tab_overview:
        reb_status = api_get("/us-market/rebalance/status", timeout=15) or {}
        tot_eq = float(reb_status.get("total_equity_usd") or 0.0)
        avail_usd = float(reb_status.get("available_usd") or 0.0)
        inflow_usd = float(reb_status.get("inflow_detected_usd") or 0.0)
        mkt_status = api_get("/us-market/status", timeout=10) or {}

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("엔진 상태", "실행 중" if status.get("engine_running") else "정지")
        c2.metric("미국 증시 상태", mkt_status.get("status_label", "확인 불가"))
        c3.metric(
            "가용 달러 (USD)",
            f"${avail_usd:,.2f}",
            delta=f"+${inflow_usd:,.2f} 입금 감지" if inflow_usd > 10.0 else None,
        )
        c4.metric("총 평가자산 (USD)", f"${tot_eq:,.2f}")

        st.write("")
        b1, b2, b3, b4 = st.columns(4)
        if b1.button("시작", disabled=status.get("engine_running"), width='stretch', key="meritz_start_btn"):
            if api_post("/engine/start") is not None:
                st.rerun()
        if b2.button("정지", disabled=not status.get("engine_running"), width='stretch', key="meritz_stop_btn"):
            api_post("/engine/stop")
            st.rerun()
        if b3.button("긴급정지 (전량 주문취소)", width='stretch', key="meritz_kill_btn"):
            st.session_state["confirm_kill_meritz"] = True
        if b4.button("새로고침", width='stretch', key="meritz_rf_btn"):
            st.rerun()

        if st.session_state.get("confirm_kill_meritz"):
            st.warning("신규 주문을 차단하고 계좌주 수동 주문을 포함한 미체결 주문 전량 취소를 요청합니다. 계속할까요?")
            cc1, cc2 = st.columns(2)
            if cc1.button("네, 긴급정지합니다", key="meritz_confirm_kill_yes"):
                confirm_emergency_stop("confirm_kill_meritz")
            if cc2.button("취소", key="meritz_confirm_kill_no"):
                st.session_state["confirm_kill_meritz"] = False
                st.rerun()

        st.divider()
        pos_list = reb_status.get("positions", [])
        if pos_list:
            st.subheader("미국장 보유 종목 자산 구성 (실시간 시가 평가액 기준)")
            pie_rows = [
                {"symbol": p["symbol"], "name": p.get("name", p["symbol"]), "val": float(p.get("eval_value_usd", 0.0))}
                for p in pos_list if float(p.get("qty", 0.0)) > 0
            ]
            if avail_usd > 0.5:
                pie_rows.append({"symbol": "USD Cash", "name": "가용 달러(현금)", "val": avail_usd})

            if pie_rows:
                fig = go.Figure(
                    data=[
                        go.Pie(
                            labels=[f"{r['name']} ({r['symbol']})" for r in pie_rows],
                            values=[r["val"] for r in pie_rows],
                            hole=0.45,
                            textinfo="label+percent",
                            hovertemplate="%{label}<br>$%{value:,.2f} (%{percent})<extra></extra>",
                        )
                    ]
                )
                fig.update_layout(margin=dict(t=10, b=10, l=10, r=10), height=340, template="plotly_dark")
                st.plotly_chart(fig, width='stretch')
            else:
                st.caption("보유 주식이 없으며 전액 현금 상태입니다.")
        else:
            st.caption("보유 포지션 정보가 없습니다.")

    # 2. 자산배분 · 리밸런싱 탭
    with tab_rebalance:
        render_us_rebalance_section(key_prefix="meritz_reb")

    # 3. 30분 시그널 보드 탭
    with tab_signals:
        render_us_signals_board_section(key_prefix="meritz_sig")

    # 4. 관심종목 관리 탭
    with tab_watchlist:
        render_us_watchlist_manage_section(key_prefix="meritz_tab_manage")

    # 5. 매매 · 시그널 로그 탭
    with tab_log:
        st.markdown("#### 미국장 30분 시그널 판정 이력")
        render_us_history_section(key_prefix="meritz_tab_hist")

        st.divider()
        st.markdown("#### 메리츠 엔진 매매 체결 및 주문 로그")
        limit = st.slider("표시 개수", 10, 200, 50, step=10, key="meritz_log_limit")
        decisions = api_get("/decisions/recent", limit=limit)
        if not decisions:
            st.caption("아직 기록된 의사결정이 없습니다.")
        else:
            rows = []
            for d in decisions:
                badge = d["action"]
                reason = d.get("reason") or "-"
                rows.append({
                    "시각": fmt_kst(d["ts"]),
                    "종목": d["symbol"],
                    "액션": badge,
                    "수량": d.get("qty") or None,
                    "현재비중": fmt_pct(d.get("current_weight")),
                    "목표비중": fmt_pct(d.get("target_weight")),
                    "사유": reason,
                })
            st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True)

    # 6. 설정 · 리스크 · 알림 탭
    with tab_cash_reserve:
        from ui.cash_reserve_tab import render_cash_reserve_tab
        render_cash_reserve_tab(api_get, api_post, key_prefix="meritz")

    with tab_settings:
        st.markdown("#### 메리츠 해외 계좌 실행 파라미터 (읽기 전용)")
        r1, r2, r3 = st.columns(3)
        r1.metric("계좌 모드", "실전투자 (순수 USD 해외 계좌)" if not status.get("is_mock") else "모의투자")
        r2.metric("브로커 플러그인", "Meritz Securities (meritz_client)")
        r3.metric("기준 통화", "USD (원화 자동환전 방지)")

        r4, r5, r6 = st.columns(3)
        r4.metric("리밸런스 허용 밴드", "±5.0%p")
        r5.metric("고단가 1주 보호", "EXCESS_LOCKED 적용")
        r6.metric("달러 입금 리밸런싱", "Cash-Inflow (매도 0건 우선 매수)")

        st.divider()
        st.markdown("#### 텔레그램 연동 및 시그널 가드레일")
        render_us_telegram_settings_section(key_prefix="meritz_tab_tg")


if is_meritz:
    render_meritz_overseas_dashboard(status, config)
    if auto_refresh:
        time.sleep(refresh_sec)
        st.rerun()
    st.stop()

st.title("KIS 자동매매 제어")

if not status["is_mock"]:
    st.error("실전투자 모드입니다 (IS_MOCK=False). 실제 자금이 거래됩니다.")

if status["kill_switch_active"]:
    st.warning(f"Kill switch 사유: {status['kill_switch_reason']}")
    if st.button("Kill switch 해제 (사람이 원인 확인 후에만)"):
        api_post("/engine/clear-kill-switch")
        st.rerun()

tab_overview, tab_settings, tab_portfolio, tab_ai, tab_log, tab_cash_reserve = st.tabs(
    ["개요", "설정 · 리스크", "포트폴리오 · 비중", "AI 에이전트", "매매 로그", "현금 확보"]
)

# =========================================================================
# 개요
# =========================================================================
with tab_overview:
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("엔진 상태", "실행 중" if status["engine_running"] else "정지")
    c2.metric("Heartbeat", f"{status['heartbeat_age_sec']:.0f}s 전" if status["heartbeat_age_sec"] else "N/A")
    c3.metric("체결통보 웹소켓", f"{status['ws_last_message_age_sec']:.0f}s 전" if status["ws_last_message_age_sec"] else "N/A")
    c4.metric("Kill Switch", "활성" if status["kill_switch_active"] else "정상")

    st.write("")
    b1, b2, b3, b4 = st.columns(4)
    if b1.button("시작", disabled=status["engine_running"], width='stretch'):
        if api_post("/engine/start") is not None:
            st.rerun()
    if b2.button("정지", disabled=not status["engine_running"], width='stretch'):
        api_post("/engine/stop")
        st.rerun()
    if b3.button("긴급정지 (전량 주문취소)", width='stretch'):
        st.session_state["confirm_kill"] = True
    if b4.button("새로고침", width='stretch'):
        st.rerun()

    if st.session_state.get("confirm_kill"):
        st.warning("신규 주문을 차단하고 계좌주 수동 주문을 포함한 미체결 주문 전량 취소를 요청합니다. 계속할까요?")
        cc1, cc2 = st.columns(2)
        if cc1.button("네, 긴급정지합니다"):
            confirm_emergency_stop("confirm_kill")
        if cc2.button("취소"):
            st.session_state["confirm_kill"] = False
            st.rerun()

    st.divider()
    positions = api_get("/portfolio/positions")
    if positions:
        st.subheader("보유 종목 장부가치 비중 (참고용 — 실시간 시가 아님)")
        rows = [
            {"symbol": sym, "book_value": p["qty"] * p["avg_price"]}
            for sym, p in positions.items() if p["qty"]
        ]
        if rows:
            fig = go.Figure(data=[go.Pie(labels=[label(r["symbol"]) for r in rows], values=[r["book_value"] for r in rows], hole=0.45)])
            fig.update_layout(margin=dict(t=10, b=10, l=10, r=10), height=320)
            st.plotly_chart(fig, width='stretch')
        else:
            st.caption("보유 수량이 0인 종목만 있습니다.")
    else:
        st.caption("보유 포지션이 없습니다.")

# =========================================================================
# 설정 · 리스크
# =========================================================================
with tab_settings:
    st.caption("core/config.py 기본값 및 .env 오버라이드가 반영된 현재 실행 설정값입니다 (읽기 전용).")

    st.markdown("#### 안전장치")
    r1, r2, r3 = st.columns(3)
    r1.metric("모드", "모의투자" if config["is_mock"] else "실전투자")
    r2.metric("모니터링/매매 윈도우", f"{config['cycle_interval_sec'] // 60}분")
    r3.metric("종목당 재주문 쿨다운", f"{config['order_cooldown_sec'] // 60}분")

    r4, r5, r6 = st.columns(3)
    r4.metric("리밸런스 밴드", fmt_pct(config["rebalance_band_pct"]))
    r5.metric("종목당 최대 비중", fmt_pct(config["max_position_pct"]))
    r6.metric("1회 주문 최대 금액", f"{config['max_order_notional_krw']:,}원")

    r7, r8 = st.columns(2)
    r7.metric("일일 손실 한도", fmt_pct(config["max_daily_loss_pct"]))
    r8.metric("체결통보 WS 무응답 허용", f"{config['ws_staleness_threshold_sec']}초")

    st.divider()
    st.markdown("#### 손절 · 트레일링익절 (밴드/쿨다운과 무관하게 항상 우선 평가)")
    e1, e2 = st.columns(2)
    e1.metric("손절", f"평단가 대비 -{fmt_pct(config['stop_loss_pct'])}")
    e2.metric("ATR 미확인 시 기본 익절 폭", f"고점 대비 -{fmt_pct(config['trailing_take_profit_pct'])}")
    if config.get("domestic_only") and (config.get("profit_protection") or {}).get("fast_scan"):
        st.caption("장중 5분마다 보유 종목 익절 검사 | LLM 호출 없음 | 매수 1호가 기준 예상 순수익 확인")
    elif status.get("profile_name") == "meritz" and (config.get("profit_protection") or {}).get("fast_scan"):
        st.caption("미국 정규장 5분 익절 검사 | LLM 호출 없음 | 예상 거래비용을 반영한 지정가 하한 적용")

    st.divider()
    st.markdown("#### 스윙 시그널 (밴드는 보조 상한으로만 작동)")
    s1, s2, s3 = st.columns(3)
    s1.metric("스윙 진입 임계강도", config["swing_signal_threshold"])
    s2.metric("스윙 1회 최대비중", fmt_pct(config["swing_trade_max_equity_fraction"]))
    s3.metric("밴드 상한 버퍼", fmt_pct(config["band_ceiling_buffer_pct"]))
    s4, s5 = st.columns(2)
    s4.metric("분봉 캔들 단위", f"{config['intraday_bar_minutes']}분")
    s5.metric("분봉 백필 기간", f"{config['intraday_lookback_calendar_days']}일")

    st.divider()
    st.markdown("#### LLM (뉴스 감성분석 · 비중제안) · 밸류에이션")
    l1, l2, l3 = st.columns(3)
    l1.metric("Provider", config["llm_provider"])
    fast_m = config.get("gemini_fast_model") or config.get("gemini_model") or "-"
    smart_m = config.get("gemini_smart_model") or "-"
    l2.metric("Fast / Smart 모델", f"{fast_m} / {smart_m}")
    l3.metric("API Key", "설정됨" if config["gemini_configured"] else "미설정 (감성분석 비활성)")
    open_jev_mode = config.get("open_jev_mode", "off")
    open_jev_model = config.get("open_jev_model", "laya-router")
    st.caption(
        f"Tier 1 로컬 SLM: {open_jev_model} ({open_jev_mode}) · "
        f"백업 모델(429/5xx 시): {config['gemini_fallback_model'] or '미설정 (폴백 없음)'}"
    )

    l4, l5, l6 = st.columns(3)
    l4.metric("뉴스 lookback", f"{config['news_lookback_hours']}시간")
    l5.metric("종목당 최대 기사 수", config["news_max_articles_per_symbol"])
    l6.metric(
        "펀더멘털 밸류에이션",
        "활성" if config["enable_fundamental_valuation"] else "비활성 (국내 종목만 지원)",
    )

    st.divider()
    st.markdown("#### AI 포트폴리오 에이전트 (제안 검증 한도 · 트리거)")
    a1, a2, a3 = st.columns(3)
    a1.metric("1회 제안 최대 회전율", fmt_pct(config["ai_rebalance_max_turnover_pct"]))
    a2.metric("종목당 최대 비중변화", fmt_pct(config["ai_rebalance_max_weight_delta_pct"]))
    a3.metric("포트폴리오 최대 종목수", config["ai_rebalance_max_portfolio_symbols"])
    a4, a5, a6 = st.columns(3)
    a4.metric("1회 최대 신규편입", config["ai_rebalance_max_symbols_added"])
    a5.metric("1회 최대 제외", config["ai_rebalance_max_symbols_removed"])
    a6.metric("종목당 최소 비중", fmt_pct(config["ai_rebalance_min_symbol_weight_pct"]))
    st.caption(
        f"발굴 스크리닝 상위 노출 종목수: {config['discovery_top_n']}개 "
        f"(점수 {config.get('discovery_min_score', 0.4):g} 이상만)"
    )

    a7, a8, a9 = st.columns(3)
    a7.metric("에이전트 자체 결정 쿨다운", f"{config['ai_rebalance_min_interval_sec'] // 3600}시간")
    a8.metric("정기 재검토 주기", f"{config['ai_rebalance_periodic_interval_days']}일")
    a9.metric("발굴 트리거 점수 임계치", f"{config.get('ai_rebalance_discovery_trigger_score', 0.45):g}")
    a10, a11 = st.columns(2)
    a10.metric("드리프트 트리거 버퍼", fmt_pct(config["ai_rebalance_drift_trigger_buffer_pct"]))
    a11.metric("뉴스 트리거 강도 임계치", config["ai_rebalance_news_trigger_strength"])
    st.caption(f"무위험수익률(연, 샤프/소티노 계산용): {fmt_pct(config['risk_free_rate_annual'])}")

# =========================================================================
# 포트폴리오 · 비중
# =========================================================================
with tab_portfolio:
    st.markdown("#### 포트폴리오 종목 등록")
    with st.form("add_symbol_form"):
        domestic_only = bool(config.get("domestic_only", False))
        fc1, fc2, fc3 = st.columns([1, 2, 1])
        if domestic_only:
            new_market = "국내"
            fc1.caption("국내 전용 (주식·ETF)")
        else:
            new_market = fc1.radio("구분", ["국내", "해외(미국만 실증됨)"], horizontal=False)
        new_symbol = fc2.text_input("종목코드 (예: 005930, ETF는 069500)" if domestic_only else "종목코드 (예: 005930 또는 AAPL)")
        new_exchange = None
        if new_market.startswith("해외"):
            new_exchange = fc3.selectbox("거래소", ["NASD", "NYSE", "AMEX"])
        submitted = st.form_submit_button("등록")
        if submitted and new_symbol:
            clean_sym = new_symbol.strip()
            # 한글이나 공백이 포함된 경우 종목명이 아닌지 확인
            if any("\uac00" <= ch <= "\ud7a3" for ch in clean_sym) or " " in clean_sym:
                st.error("종목코드에 한글이나 공백이 포함되어 있습니다. 종목명이 아닌 6자리 종목코드(예: 005930)를 입력해주세요.")
            else:
                payload = {"symbol": clean_sym, "market": "domestic" if new_market == "국내" else "overseas"}
                if new_exchange:
                    payload["exchange"] = new_exchange
                api_post("/portfolio/symbols", payload)
                st.rerun()

    symbols = api_get("/portfolio/symbols")
    if symbols:
        symbols_df = pd.DataFrame(symbols)
        symbols_df.insert(1, "종목명", symbols_df["symbol"].map(lambda s: symbol_names.get(s, "-")))
        if "winding_down_at" not in symbols_df:  # API 서버가 구버전이면 컬럼 자체가 없다 (재시작 필요)
            symbols_df["winding_down_at"] = None
        symbols_df["상태"] = symbols_df["winding_down_at"].map(
            lambda t: "-" if pd.isna(t) else f"정리 대기 ({fmt_kst(t)} 삭제)"
        )
        st.dataframe(symbols_df, width='stretch', hide_index=True)

        dc1, dc2 = st.columns([3, 1])
        symbols_to_delete = [r['symbol'] for r in symbols if not r.get("winding_down_at")]
        delete_target = dc1.selectbox(
            "포트폴리오에서 삭제할 종목",
            symbols_to_delete,
            format_func=lambda s: f"{s} {symbol_names.get(s, '')}".strip(),
            index=None,
            placeholder="종목 선택",
        )
        dc1.caption(
            "삭제해도 즉시 매도하지 않습니다. 보유 중이면 신규 매수를 멈추고 '정리 대기'로 두었다가, "
            "매도 신호가 오면 전량 매도한 뒤 목록에서 사라집니다 "
            f"(신호가 없어도 {config['winddown_max_days']}일 뒤에는 강제 청산)."
        )
        dc2.write("")
        if dc2.button("삭제", disabled=delete_target is None, width='stretch'):
            encoded_symbol = urllib.parse.quote(delete_target, safe="")
            result = api_delete(f"/portfolio/symbols/{encoded_symbol}")
            if result is not None:
                if result.get("status") == "winding_down":
                    st.toast(f"{delete_target}: 정리 대기로 전환했습니다")
                else:
                    st.toast(f"{delete_target}: 포트폴리오에서 삭제되었습니다")
                st.rerun()

    st.divider()
    st.markdown("#### 목표 비중")
    with st.form("set_weight_form"):
        wc1, wc2, wc3 = st.columns([2, 2, 1])
        w_symbol = wc1.text_input("종목코드")
        w_value = wc2.number_input("목표 비중 (0.0 ~ 1.0)", min_value=0.0, max_value=1.0, step=0.01)
        wc3.write("")
        wc3.write("")
        w_submitted = wc3.form_submit_button("설정 (즉시승인)")
        if w_submitted and w_symbol:
            api_post("/portfolio/weights", {"symbol": w_symbol.strip(), "weight": w_value})
            st.rerun()

    weights = api_get("/portfolio/weights")
    if weights:
        sorted_items = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)
        wdf = pd.DataFrame({
            "symbol": [sym for sym, _ in sorted_items],
            "종목명": [symbol_names.get(sym, "-") for sym, _ in sorted_items],
            "target_weight_pct": [w * 100 for _, w in sorted_items],
        })
        wc_table, wc_chart = st.columns([1, 1])
        wc_table.dataframe(
            wdf,
            width='stretch',
            hide_index=True,
            column_config={"target_weight_pct": st.column_config.NumberColumn("목표비중", format="%.2f%%")},
        )
        # 고정 순서 8색 카테고리 팔레트 (portfolio 상한 8종목과 맞춤 - 인접쌍 CVD 검증됨)
        pie_colors = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#4a3aa7", "#e34948"]
        fig = go.Figure(data=[go.Pie(
            labels=[label(sym) for sym, _ in sorted_items],
            values=wdf["target_weight_pct"],
            hole=0.45,
            sort=False,
            marker=dict(colors=pie_colors[: len(sorted_items)], line=dict(color="#fcfcfb", width=2)),
            textinfo="percent",
            hovertemplate="%{label}<br>%{value:.2f}%<extra></extra>",
        )])
        fig.update_layout(margin=dict(t=10, b=10, l=10, r=10), height=280, showlegend=True)
        wc_chart.plotly_chart(fig, width='stretch')
    else:
        st.caption("승인된 목표 비중이 없습니다.")

    st.divider()
    cp1, cp2 = st.columns([3, 1])
    cp1.markdown("#### 현재 포지션")
    if cp2.button("실잔고 더블 체크", help="한투 API로부터 최신 잔고를 즉시 재조회하여 positions 테이블과 동기화합니다."):
        api_post("/portfolio/positions/sync")
        st.success("한투 실잔고 동기화 완료")
        st.rerun()
    if positions:
        pdf = pd.DataFrame(
            [
                {
                    "symbol": sym,
                    "종목명": symbol_names.get(sym, "-"),
                    "수량": p["qty"],
                    "평균단가": p["avg_price"],
                    "장부가치": p["qty"] * p["avg_price"],
                    "통화": p["currency"],
                    "동기화": fmt_kst(p["last_synced_at"]),
                }
                for sym, p in positions.items()
            ]
        )
        st.dataframe(pdf, width='stretch', hide_index=True)
    else:
        st.caption("보유 포지션이 없습니다.")

# =========================================================================
# AI 에이전트
# =========================================================================
with tab_ai:
    st.markdown("#### 리밸런싱 제안 — 승인 전까지 매매에 반영 안 됨")
    if st.button("리밸런싱 제안 요청 (재비중 + 종목 발굴)"):
        result = api_post("/portfolio/weights/propose")
        if result is not None:
            msg = result.get("rationale", "제안 완료")
            if result.get("adds"):
                msg += f"\n\n신규 편입 제안: {', '.join(label(s) for s in result['adds'])}"
            if result.get("removes"):
                msg += f"\n제외 제안: {', '.join(label(s) for s in result['removes'])}"
            st.success(msg)
            st.rerun()

    # target_weights는 종목 단위지만, 종목 추가/제외가 걸린 제안은 rebalance_event 단위로
    # 원자적으로 승인해야 portfolio_symbols/논거까지 함께 반영된다 - 이벤트별로 묶어서 보여준다.
    proposals = api_get("/portfolio/weights/proposals") or []
    events_by_id = {e["id"]: e for e in (api_get("/portfolio/rebalance-events", limit=50) or [])}
    grouped: dict = {}
    for p in proposals:
        grouped.setdefault(p.get("rebalance_event_id"), []).append(p)

    if grouped:
        for event_id, rows in grouped.items():
            event = events_by_id.get(event_id) if event_id is not None else None
            adds = json.loads(event["symbols_added"]) if event and event.get("symbols_added") else []
            removes = json.loads(event["symbols_removed"]) if event and event.get("symbols_removed") else []
            with st.container():
                weight_lines = "".join(
                    f"<div>{label(r['symbol'])} → {fmt_pct(r['weight'])}"
                    + (" <span class='jarvis-muted'>(제외)</span>" if r["weight"] == 0 else "")
                    + "</div>"
                    for r in sorted(rows, key=lambda r: -r["weight"])
                )
                extra = ""
                if adds:
                    add_txt = html.escape(", ".join(label(a["symbol"]) for a in adds))
                    extra += f"<div class='jarvis-muted'>신규 편입: {add_txt}</div>"
                if removes:
                    rem_txt = html.escape(", ".join(label(r["symbol"]) for r in removes))
                    extra += f"<div class='jarvis-muted'>제외: {rem_txt}</div>"
                rationale = html.escape(str(rows[0].get("rationale", "") or ""))
                proposed_by = html.escape(str(rows[0].get("proposed_by", "") or ""))
                st.markdown(
                    f'<div class="jarvis-card"><h4>제안 #{event_id if event_id is not None else "-"} '
                    f'<span class="jarvis-muted">({proposed_by})</span></h4>'
                    f'{weight_lines}{extra}'
                    f'<div class="jarvis-muted" style="margin-top:6px">{rationale}</div></div>',
                    unsafe_allow_html=True,
                )
                pc1, pc2, _ = st.columns([1, 1, 4])
                if event_id is not None:
                    if pc1.button("전체 승인", key=f"approve_event_{event_id}"):
                        if api_post(f"/portfolio/rebalance-events/{event_id}/decide", {"approve": True}):
                            st.rerun()
                    if pc2.button("전체 거부", key=f"reject_event_{event_id}"):
                        api_post(f"/portfolio/rebalance-events/{event_id}/decide", {"approve": False})
                        st.rerun()
                else:
                    # rebalance_event_id가 없는 옛 형식 제안 (마이그레이션 이전 잔여분) - 종목 단위로 폴백
                    for r in rows:
                        if st.button(f"{label(r['symbol'])} 승인", key=f"approve_{r['id']}"):
                            api_post(f"/portfolio/weights/proposals/{r['id']}/decide", {"approve": True})
                            st.rerun()
    else:
        st.caption("대기 중인 제안이 없습니다.")

    with st.expander("리밸런싱 이벤트 이력 (감사로그 - 승인/거부와 무관하게 전부 기록됨)"):
        events = api_get("/portfolio/rebalance-events", limit=50) or []
        if events:
            edf = pd.DataFrame(
                [
                    {
                        "시각": fmt_kst(e["created_at"]),
                        "트리거": e["trigger_type"],
                        "상태": e["status"],
                        "사유/오류": e.get("error") or "-",
                        "결정시각": fmt_kst(e.get("decided_at")),
                        "결정자": e.get("decided_by") or "-",
                    }
                    for e in events
                ]
            )
            st.dataframe(edf, width='stretch', hide_index=True, height=280)
        else:
            st.caption("이력이 없습니다.")

    st.divider()
    st.markdown("#### 자동 트리거 스케줄러 · 자율 반영 (Auto-Apply)")
    st.caption(
        "스케줄러는 정기(7일)/고득점 발굴/드리프트(±10%)/뉴스이벤트를 감지해 자동으로 리밸런싱을 제안합니다. "
        "**Auto-Apply**가 켜져 있으면 안전 가드레일을 통과한 제안을 사람 승인 대기 없이 즉시 포트폴리오에 자동 반영(자율 매매)합니다."
    )
    scheduler_status = api_get("/ai-rebalance/scheduler")
    if scheduler_status is not None:
        sc1, sc2, sc3, sc4 = st.columns(4)
        sc1.metric("스케줄러 트리거", "켜짐" if scheduler_status.get("enabled") else "꺼짐")
        is_auto = scheduler_status.get("auto_apply", False)
        sc2.metric("자율 반영 (Auto-Apply)", "자동 반영 (무승인)" if is_auto else "수동 승인 대기")
        sc3.metric("마지막 자동 결정", fmt_kst(scheduler_status["last_decision_at"]))
        sc4.metric("마지막 정기실행", fmt_kst(scheduler_status["last_scheduled_run_at"]))
        st.caption(
            f"정기 재검토 주기: {scheduler_status['periodic_interval_days']}일 · "
            f"발굴 트리거 임계치: {scheduler_status.get('discovery_trigger_score', 0.45):g}점 · "
            f"에이전트 자체 결정 쿨다운: {scheduler_status['min_interval_sec'] // 3600}시간"
        )
        sb1, sb2, sb3, sb4 = st.columns(4)
        if sb1.button("스케줄러 켜기", disabled=scheduler_status["enabled"], width="stretch"):
            api_post("/ai-rebalance/scheduler", {"enabled": True})
            st.rerun()
        if sb2.button("스케줄러 끄기", disabled=not scheduler_status["enabled"], width="stretch"):
            api_post("/ai-rebalance/scheduler", {"enabled": False})
            st.rerun()
        if sb3.button("Auto-Apply 켜기", disabled=is_auto, width="stretch"):
            api_post("/ai-rebalance/scheduler", {"auto_apply": True})
            st.rerun()
        if sb4.button("Auto-Apply 끄기", disabled=not is_auto, width="stretch"):
            api_post("/ai-rebalance/scheduler", {"auto_apply": False})
            st.rerun()


    st.divider()
    st.markdown("#### 종목 발굴 후보 (candidate_universe)")
    st.caption("LLM은 이 목록 안에서만 신규 편입을 제안할 수 있다 — 목록 밖 종목코드는 환각으로 간주해 차단된다.")
    dc1, dc2 = st.columns([1, 3])
    if dc1.button("시드 파일 적재 (data/candidate_universe_seed.json)"):
        seed_result = api_post("/discovery/seed")
        if seed_result is not None:
            st.success(f"추가 {seed_result['added']} · 반려 {seed_result['rejected']} · 이미 있음 {seed_result['skipped']}")
            st.rerun()

    with st.form("add_candidate_form"):
        cf1, cf2, cf3 = st.columns([2, 2, 1])
        cand_symbol = cf1.text_input("종목코드 (국내만 지원)")
        cand_name = cf2.text_input("종목명 (선택 - KIS 실제명과 대조 검증)")
        cf3.write("")
        cf3.write("")
        cand_submitted = cf3.form_submit_button("후보 추가")
        if cand_submitted and cand_symbol:
            add_result = api_post("/discovery/candidates", {"symbol": cand_symbol.strip(), "name": cand_name.strip() or None})
            if add_result is not None:
                st.success(f"{add_result['name']}({add_result['symbol']}) 후보 추가됨")
                st.rerun()

    candidates = api_get("/discovery/candidates") or []
    if candidates:
        cdf = pd.DataFrame(
            [
                {
                    "종목명": c.get("name") or "-",
                    "symbol": c["symbol"],
                    "태그": c["universe_tag"],
                    "발굴 소스": ", ".join(SOURCE_LABELS.get(s, s) for s in json.loads(c.get("sources_json") or "{}")) or "-",
                    "만료": fmt_kst(c.get("expires_at")) if c.get("expires_at") else "없음",
                    "추가시각": fmt_kst(c.get("added_at")),
                }
                for c in candidates
            ]
        )
        st.dataframe(cdf, width='stretch', hide_index=True)
        rc1, rc2 = st.columns([3, 1])
        remove_target = rc1.selectbox(
            "후보에서 뺄 종목 (동적 후보도 다음 갱신 때 다시 들어오지 않음)",
            [f"{c['symbol']} {c.get('name') or ''}" for c in candidates],
            index=None,
            placeholder="종목 선택",
        )
        rc2.write("")
        if rc2.button("후보에서 빼기", disabled=remove_target is None, width='stretch'):
            if api_delete(f"/discovery/candidates/{remove_target.split()[0]}") is not None:
                st.rerun()
    else:
        st.caption("발굴 후보가 없습니다 - 위 시드 적재 버튼이나 아래 발굴 갱신으로 채워보세요.")

    st.divider()
    st.markdown("#### 오늘의 발굴")
    st.caption(
        "KOSPI·KOSDAQ 전종목에서 매일 장 마감 후 자동 갱신: 급등/거래급증 순위, 증권사 리포트, 시장 뉴스 "
        "언급, 컨센서스 목표가 괴리(저평가), 테마 동료 급등(후발주). '하입 조기신호'는 관심(뉴스·거래량·"
        "테마)은 늘었는데 주가가 아직 덜 움직였다는 관측일 뿐, 오를 거라는 예측이 아니다."
    )
    discovery_view = api_get("/discovery/shortlist") or {}
    dv1, dv2, dv3 = st.columns([1, 1, 2])
    refreshed_at = discovery_view.get("refreshed_at")
    dv1.metric("마지막 갱신", datetime.fromtimestamp(refreshed_at, tz=KST).strftime("%m-%d %H:%M") if refreshed_at else "-")
    dv2.metric("점수 계산된 후보", discovery_view.get("scored_count", 0))
    with dv3:
        if discovery_view.get("refreshing"):
            st.info("발굴 갱신 중입니다. 잠시 후 새로고침하세요.")
        elif st.button("지금 발굴 갱신", width='stretch'):
            if api_post("/discovery/refresh") is not None:
                st.info("발굴 갱신을 시작했습니다 - 수 분 뒤 새로고침하세요.")
    refresh_summary = discovery_view.get("refresh_summary") or {}
    if refresh_summary.get("sources"):
        st.caption(
            "소스별 발굴 수: "
            + " · ".join(f"{SOURCE_LABELS.get(k, k)} {v}" for k, v in refresh_summary["sources"].items())
            + f" → 후보 반영 {refresh_summary.get('upserted', 0)}, 만료 {refresh_summary.get('expired', 0)}"
        )
    for source, err in (refresh_summary.get("errors") or {}).items():
        st.warning(f"{SOURCE_LABELS.get(source, source)} 소스 실패: {err}")

    shortlist = discovery_view.get("shortlist") or []
    if shortlist:
        notes = discovery_notes(review_policy, shortlist) if review_policy else {}
        sdf = pd.DataFrame(
            [
                {
                    "종목명": e.get("name"),
                    "symbol": e["symbol"],
                    "관점": e.get("angle_label"),
                    "점수": round(e.get("score", 0), 3),
                    **({"미래전략실 참고 / 순위 미반영": notes.get(e["symbol"], "-")} if notes else {}),
                    "근거": " | ".join(e.get("thesis") or []) or "-",
                    "소스": ", ".join(SOURCE_LABELS.get(s, s) for s in e.get("sources") or {}) or e.get("universe_tag"),
                    "PER": e.get("per"),
                    "목표가괴리": fmt_pct(e["target_gap_pct"]) if e.get("target_gap_pct") is not None else "-",
                    "뉴스가속": e.get("news_accel"),
                    "거래량5/20": e.get("vol_ratio_5_20"),
                    "5일수익률": f"{e['ret_5d_pct']:+.1f}%" if e.get("ret_5d_pct") is not None else "-",
                }
                for e in shortlist
            ]
        )
        st.dataframe(sdf, width='stretch', hide_index=True)
    else:
        st.caption(
            f"점수 {config.get('discovery_min_score', 0.4):g} 이상인 발굴 결과가 없습니다 - "
            "'지금 발굴 갱신'을 눌러보세요."
        )

    st.divider()
    st.markdown("#### 보유종목 성과 · 리스크 지표")
    st.caption(
        "AI 리밸런싱 제안이 LLM에 넘기는 것과 같은 지표(종목당 일봉 재조회 필요 - KIS 호출량 때문에 "
        "버튼을 눌러야 조회됨). 매매 판단(손절/스윙시그널)에는 관여하지 않는 참고용 지표다."
    )
    if st.button("성과지표 조회/새로고침"):
        st.session_state["performance_data"] = api_get("/portfolio/performance", timeout=60)

    perf = st.session_state.get("performance_data")
    if perf:
        perf_df = pd.DataFrame(
            [
                {
                    "종목": label(p["symbol"]),
                    "비중": fmt_pct(p.get("weight")),
                    "평단가": p.get("avg_price"),
                    "보유일": p.get("days_held"),
                    "ROI": fmt_pct((p["roi_pct"] / 100) if "roi_pct" in p else None),
                    "CAGR": fmt_pct((p["cagr_pct"] / 100) if "cagr_pct" in p else None),
                    "기간수익률(90일)": fmt_pct((p["period_return_pct"] / 100) if "period_return_pct" in p else None),
                    "MDD": fmt_pct((p["mdd_pct"] / 100) if "mdd_pct" in p else None),
                    "변동성(연)": fmt_pct((p["volatility_pct"] / 100) if "volatility_pct" in p else None),
                    "샤프": round(p["sharpe"], 2) if "sharpe" in p else None,
                    "소티노": round(p["sortino"], 2) if "sortino" in p else None,
                    "베타(KODEX200)": round(p["beta"], 2) if "beta" in p else None,
                    "RSI": round(p["rsi"], 1) if "rsi" in p else None,
                }
                for p in perf
            ]
        )
        st.dataframe(perf_df, width='stretch', hide_index=True)
    elif perf is not None:
        st.caption("보유종목(승인된 목표비중 대상)이 없습니다.")

# =========================================================================
# 매매 로그
# =========================================================================
with tab_log:
    with st.expander("국장 매도·재진입 섀도 비교"):
        st.caption(
            "실제 주문은 그대로 유지합니다. 차이는 가상으로 미룬 체결 수량 기준이며 양수면 기다리는 쪽이 유리합니다. "
            "1·3·5거래일은 일봉 캐시 기준입니다. 미체결, 미도래, 시세 누락은 비워 둡니다."
        )
        if st.checkbox("최근 비교 내역 불러오기", key="kr_sell_shadow_report"):
            comparisons = api_get("/decisions/kr-sell-shadow", limit=100)
            rules = {
                "WAIT_SELL": "매도 재확인", "HALF_SELL": "절반 매도", "WAIT_BUY": "재매수 보류",
                "STRONG_SELL": "강한 매도 유지", "CONFIRMED_SELL": "연속 매도 유지",
                "DEFER_EXIT": "편출 유예", "IMMEDIATE": "편출 유지",
            }
            if comparisons:
                st.dataframe(pd.DataFrame([{
                    "시각": fmt_kst(r["ts"]), "종목": label(r["symbol"]),
                    "비교안": rules.get(r["rule"], r["rule"]), "분류": r.get("exit_type"),
                    "상태": r["status"], "실주문": r["ordered"], "체결": r["filled"], "가상 주문": r["qty"],
                    "다음 사이클(원)": r.get("next_cycle"), "유예 기한": r.get("due"),
                    "1일(원)": r.get("d1"), "3일(원)": r.get("d3"), "5일(원)": r.get("d5"),
                    "5일 최대 불리한 차이(원)": r.get("worst_5d"),
                    "유예 만기 수수료 반영(원)": r.get("due_after_fee"),
                    "교체 후보(원)": r.get("replacement_delta"), "재매수 비용(원)": r.get("round_trip"),
                    **{f"스윙 {name} {days}일(원)": r.get(f"{key}_d{days}")
                       for days in (1, 3, 5) for name, key in (("전량 보류", "wait"), ("절반 매도", "half"))},
                } for r in comparisons]), hide_index=True, width="stretch")
                st.caption(
                    "스윙 두 대안은 각 주문을 기준으로 따로 계산합니다. 유예 만기 수수료 반영액과 재매수 비용 외에는 비용 전입니다. "
                    "교체 후보는 하나일 때만 같은 금액을 당일 종가에 투자한 가정입니다. "
                    "재매수 비용은 이전 손실 매도가 대비 가격 차이와 백테스트 기본 왕복 수수료 추정치입니다. 거래세는 제외합니다."
                )
            elif comparisons is None:
                st.warning("섀도 기록을 조회하지 못했습니다.")
            else:
                st.caption("아직 비교할 주문이 없습니다.")
    limit = st.slider("표시 개수", 10, 200, 50, step=10)
    decisions = api_get("/decisions/recent", limit=limit)

    if not decisions:
        st.caption("아직 기록된 의사결정이 없습니다.")
    else:
        all_symbols = sorted({d["symbol"] for d in decisions})
        fc1, fc2 = st.columns([2, 2])
        symbol_filter = fc1.multiselect("종목 필터", all_symbols, format_func=label)
        action_filter = fc2.multiselect("액션 필터", ["BUY", "SELL", "NO_OP"])

        rows = []
        for d in decisions:
            if symbol_filter and d["symbol"] not in symbol_filter:
                continue
            if action_filter and d["action"] not in action_filter:
                continue
            badge = d["action"]
            reason = d.get("reason") or "-"
            reason_badge = {
                "STOP_LOSS": "손절(STOP_LOSS)",
                "TRAILING_TAKE_PROFIT": "트레일링익절",
                "TRAILING_BREAKEVEN_EXIT": "트레일링본전보호",
                "swing_signal": "스윙시그널",
                "excluded_liquidation": "목표 0% 편출",
                "band_ceiling_forced_trim": "밴드상한 강제축소",
            }.get(reason, reason)
            sentiment = parse_sentiment(d.get("sentiment_signal"))
            sentiment_txt = (
                f'{sentiment.get("direction", "?")} ({sentiment.get("strength", 0):.2f})'
                if sentiment and "direction" in sentiment
                else "-"
            )
            rows.append(
                {
                    "시각": fmt_kst(d["ts"]),
                    "종목": label(d["symbol"]),
                    "액션": badge,
                    "수량": d.get("qty") or None,
                    "현재비중": fmt_pct(d.get("current_weight")),
                    "목표비중": fmt_pct(d.get("target_weight")),
                    "드리프트": fmt_pct(d.get("drift")),
                    "기술시그널": d.get("tech_signal") or "-",
                    "감성시그널": sentiment_txt,
                    "사유": reason_badge,
                    "_id": d["id"],
                }
            )

        if not rows:
            st.caption("필터에 해당하는 로그가 없습니다.")
        else:
            df = pd.DataFrame(rows)
            st.dataframe(df.drop(columns=["_id"]), width='stretch', hide_index=True, height=560)

            st.divider()
            st.markdown("#### 원시 스냅샷 상세 조회")
            options = {f'{r["시각"]} · {r["종목"]} · {r["액션"]}': r["_id"] for r in rows}
            picked = st.selectbox("행 선택", list(options.keys()))
            if picked:
                target = next(d for d in decisions if d["id"] == options[picked])
                try:
                    ctx = json.loads(target.get("context_json") or "{}")
                except json.JSONDecodeError:
                    ctx = {"raw": target.get("context_json")}
                st.json(ctx)

# =========================================================================
# 현금 확보
# =========================================================================
with tab_cash_reserve:
    from ui.cash_reserve_tab import render_cash_reserve_tab
    render_cash_reserve_tab(api_get, api_post, key_prefix="kr")

if auto_refresh:
    time.sleep(refresh_sec)
    st.rerun()
