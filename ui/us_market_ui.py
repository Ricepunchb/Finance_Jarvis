# ui/us_market_ui.py
"""🇺🇸 미국장 및 메리츠 해외 계좌 전용 공용 UI 모듈.

미국장 30분 시그널 관제실(pages/3_미국장_모니터링.py)과
메리츠 해외 자동매매 올인원 관제탑(pages/1_KIS_자동매매.py)이 공통으로 사용하는
자산배분/리밸런싱, 글로벌 뉴스 서프라이즈, 30분 시그널 보드, 종목 관리, 알림 설정을
위젯 ID 충돌 없이 재사용 가능한 컴포넌트로 제공합니다.
"""
from __future__ import annotations

import html
import json
import os
import time
import urllib.parse
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd
import pandas_ta as ta
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from ui.common import API_BASE, api_delete, api_get, api_post, fmt_kst, fmt_pct


# --- 커스텀 스타일 ---
US_UI_CSS = """
<style>
.signal-card {
    background: rgba(127,127,127,0.05);
    border: 1px solid rgba(127,127,127,0.18);
    border-radius: 14px;
    padding: 18px 20px;
    margin-bottom: 14px;
    transition: border-color 0.15s ease;
}
.signal-card:hover {
    border-color: rgba(66, 133, 244, 0.45);
}
.badge {
    display: inline-block; padding: 3px 10px; border-radius: 999px;
    font-size: 0.78rem; font-weight: 600; margin-right: 6px; color: white;
}
.badge-buy-strong { background: #059669; }
.badge-buy { background: #10b981; }
.badge-sell-strong { background: #dc2626; }
.badge-sell { background: #ef4444; }
.badge-hold { background: #6b7280; }
.badge-exit-stop { background: #b91c1c; animation: pulse 2s infinite; }
.badge-exit-tp { background: #d97706; }
.badge-mkt-open { background: #10b981; }
.badge-mkt-pre { background: #f59e0b; }
.badge-mkt-closed { background: #4b5563; }
.recommendation-box {
    background: rgba(16, 185, 129, 0.08);
    border-left: 4px solid #10b981;
    border-radius: 6px;
    padding: 10px 14px;
    margin-top: 10px;
    font-size: 0.92rem;
    font-weight: 500;
}
.recommendation-box-sell {
    background: rgba(239, 68, 68, 0.08);
    border-left: 4px solid #ef4444;
    border-radius: 6px;
    padding: 10px 14px;
    margin-top: 10px;
    font-size: 0.92rem;
    font-weight: 500;
}
.recommendation-box-neutral {
    background: rgba(107, 114, 128, 0.08);
    border-left: 4px solid #6b7280;
    border-radius: 6px;
    padding: 10px 14px;
    margin-top: 10px;
    font-size: 0.92rem;
}
</style>
"""


def inject_us_ui_styles() -> None:
    st.html(US_UI_CSS)


# =========================================================================
# 1. 자산배분 & 자동 리밸런싱 컴포넌트
# =========================================================================
def render_us_rebalance_section(key_prefix: str = "us_reb") -> None:
    """순수 USD 기준 스마트 자산배분 & 자동 리밸런싱 제어 섹션."""
    reb_status = api_get("/us-market/rebalance/status", timeout=15)
    if not reb_status:
        st.warning("미국장 포트폴리오 비중 상태를 불러올 수 없습니다. FastAPI 서버를 확인하세요.")
        return

    core_sgov = reb_status.get("strategy_mode") == "us_core_sgov"
    strategy_label = "Core 65 / SGOV 35" if core_sgov else "미국장 자산배분"
    st.subheader(f"{strategy_label} 자동 리밸런싱")
    if core_sgov:
        st.caption("발굴 종목은 Core 내부에서 본주로 편입합니다. 종목별 상한은 35%이며 초과분은 SGOV에 배정합니다. Income ETF 신규 매수는 차단합니다.")
    tot_eq = float(reb_status.get("total_equity_usd") or 0.0)
    tot_stock = float(reb_status.get("total_stock_eval_usd") or 0.0)
    avail_usd = float(reb_status.get("available_usd") or 0.0)
    inflow_usd = float(reb_status.get("inflow_detected_usd") or 0.0)
    pos_list = reb_status.get("positions", [])

    if not reb_status.get("live_verified"):
        st.warning("잔고·시세·주문가능액을 모두 확인하지 못했습니다. 아래 평가액은 참고용입니다.")

    # 1. 상단 핵심 자산 지표 (달러 기준)
    rm1, rm2, rm3, rm4 = st.columns(4)
    rm1.metric("총 평가자산 (USD)", f"${tot_eq:,.2f}")
    rm2.metric("주식 평가액 (USD)", f"${tot_stock:,.2f}")
    rm3.metric(
        "가용 달러 (Available USD)",
        f"${avail_usd:,.2f}",
        delta=f"+${inflow_usd:,.2f} 입금 감지" if inflow_usd > 10.0 else None,
    )
    excess_cnt = len(reb_status.get("excess_positions", []))
    deficit_cnt = len(reb_status.get("deficit_positions", []))
    rm4.metric(
        "포트폴리오 균형 상태",
        "균형 유지 (정상)" if excess_cnt == 0 and deficit_cnt == 0 else f"초과 {excess_cnt} / 미달 {deficit_cnt}",
        delta="리밸런싱 권장" if excess_cnt > 0 or (avail_usd >= 30.0 and deficit_cnt > 0) else "안정",
        delta_color="normal" if excess_cnt == 0 else "inverse",
    )

    st.divider()

    # 목표 비중 총합 왜곡 경고 안내
    if reb_status.get("target_weight_warning"):
        st.warning(f"{reb_status['target_weight_warning']}")

    # 2. 포트폴리오 비중 현황 테이블
    st.markdown("##### 종목별 현재 비중 vs 목표 비중 현황")
    rows = []
    tot_cur_w = 0.0
    tot_tgt_w = 0.0

    for p in pos_list:
        sym = p.get("symbol", "")
        name = p.get("name", sym)
        qty = p.get("qty", 0.0)
        prc = p.get("current_price", 0.0)
        val = p.get("eval_value_usd", 0.0)
        cur_w = p.get("current_weight", 0.0) * 100
        tgt_w = p.get("target_weight", 0.0) * 100
        drift = p.get("drift_pct", 0.0) * 100
        stat = p.get("status", "BALANCED")

        tot_cur_w += cur_w
        tot_tgt_w += tgt_w

        pnl_val = p.get("pnl_pct", 0.0)
        avg_prc = p.get("avg_price", 0.0)

        if stat == "EXCESS":
            stat_badge = "과비중 (+5%p 초과)"
        elif stat == "EXCESS_LOCKED":
            stat_badge = "유지 (1주 단가 보호)"
        elif stat == "EXCESS_LOSS_LOCKED":
            stat_badge = f"유지 (손실 보호 {pnl_val:+.1f}%)"
        elif stat == "DEFICIT":
            stat_badge = "저비중 (-5%p 미달)"
        elif stat == "UNMANAGED":
            stat_badge = "비편입 보유 (온보딩 정리 대기)"
        elif stat == "STANDBY":
            stat_badge = "⏸️ 대기 (0%, 유니버스 유지)"
        else:
            stat_badge = "균형 (정상)"

        pnl_str = f"{pnl_val:+.1f}%" if avg_prc > 0 and qty > 0 else "-"

        rows.append({
            "티커": sym,
            "종목명": name,
            "보유 수량": f"{qty:.0f}주",
            "내 평단가": f"${avg_prc:,.2f}" if avg_prc > 0 and qty > 0 else "-",
            "현재가": f"${prc:,.2f}",
            "수익률": pnl_str,
            "평가액": f"${val:,.2f}",
            "현재 비중": f"{cur_w:.1f}%",
            "목표 비중": f"{tgt_w:.1f}%",
            "괴리(Drift)": f"{drift:+.1f}%p",
            "상태": stat_badge,
        })

    if rows:
        cash_w = (avail_usd / tot_eq * 100) if tot_eq > 0 else 0.0
        tot_drift = (tot_cur_w + cash_w) - tot_tgt_w
        tgt_status = "100% 정상" if abs(tot_tgt_w - 100.0) < 0.1 else f"합계 {tot_tgt_w:.1f}%"

        rows.append({
            "티커": "자산 합계",
            "종목명": f"{len(pos_list)}종목 (주식 {tot_cur_w:.1f}% + 달러 {cash_w:.1f}%)",
            "보유 수량": "-",
            "내 평단가": "-",
            "현재가": "-",
            "수익률": "-",
            "평가액": f"${tot_eq:,.2f}",
            "현재 비중": f"{(tot_cur_w + cash_w):.1f}%",
            "목표 비중": f"{tot_tgt_w:.1f}%",
            "괴리(Drift)": f"{tot_drift:+.1f}%p",
            "상태": tgt_status,
        })
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

        if abs(tot_tgt_w - 100.0) >= 0.5:
            st.warning(
                f"현재 등록된 목표 비중의 합계가 **{tot_tgt_w:.1f}%**입니다. "
                f"목표 비중의 합이 100%가 되지 않으면 리밸런싱 계획에 왜곡이 발생할 수 있습니다. "
                f"아래 [목표 비중 편집기]에서 [100% 자동 비례 정규화]를 클릭해 합계를 100%로 맞추세요."
            )
    else:
        st.info("현재 등록된 미국장 포트폴리오 종목이 없습니다.")

    # 3. 계좌 포트폴리오 종목 수동 편입 & 제외 (모니터링 워치리스트와 독립 관리, 테이블 바로 아래 기본 펼침)
    with st.expander("미국장 계좌 포트폴리오 종목 수동 편입 & 제외", expanded=True):
        st.caption(
            "실제 계좌의 자산배분 및 자동 리밸런싱 대상 포트폴리오(`portfolio_symbols` & `active_target_weights`)에 "
            "새로운 종목을 직접 편입하거나 제외합니다. (시그널 알림용 모니터링 워치리스트와는 독립적으로 관리됩니다.)"
        )
        col_add_p, col_del_p = st.columns([3, 2])

        with col_add_p:
            with st.form(f"{key_prefix}_add_portfolio_sym_form", clear_on_submit=True):
                st.markdown("###### 신규 종목 수동 편입")
                pa1, pa2, pa3 = st.columns([1.4, 1.3, 1.3])
                new_p_sym = pa1.text_input(
                    "미국 티커 심볼",
                    placeholder="예: ANT, AAPL, MSFT",
                ).strip().upper()
                exch_choice = pa2.selectbox(
                    "거래소",
                    ["자동 감지 (기본 NASD)", "NASD (나스닥)", "NYSE (뉴욕)", "AMEX (아멕스/ETF)"],
                )
                new_p_weight_pct = pa3.number_input(
                    "배정할 목표 비중 (%)",
                    min_value=0.5,
                    max_value=35.0 if core_sgov else 100.0,
                    value=5.0,
                    step=0.5,
                )
                auto_norm_add = st.checkbox(
                    "기존 편입 종목들의 비중을 자동 비례 조정하여 총합 100% 유지",
                    value=True,
                )
                add_p_submitted = st.form_submit_button(
                    "계좌 포트폴리오에 종목 편입",
                    type="primary",
                    width="stretch",
                )
                if add_p_submitted:
                    if not new_p_sym:
                        st.error("편입할 미국 주식 티커 심볼을 입력하세요.")
                    else:
                        exch_code = None
                        if exch_choice.startswith("NASD"):
                            exch_code = "NASD"
                        elif exch_choice.startswith("NYSE"):
                            exch_code = "NYSE"
                        elif exch_choice.startswith("AMEX"):
                            exch_code = "AMEX"
                        res = api_post(
                            "/us-market/rebalance/symbols",
                            {
                                "symbol": new_p_sym,
                                "target_weight": round(new_p_weight_pct / 100.0, 4),
                                "exchange": exch_code,
                                "auto_normalize": auto_norm_add,
                            },
                        )
                        if res and res.get("status") == "ok":
                            applied_w = float(res.get("target_weight", new_p_weight_pct / 100.0)) * 100
                            st.success(
                                f"'{new_p_sym}' ({res.get('exchange', 'NASD')}) 종목이 목표 비중 {applied_w:.1f}%로 계좌 포트폴리오에 편입되었습니다!"
                            )
                            time.sleep(0.8)
                            st.rerun()

        with col_del_p:
            st.markdown("###### 편입 종목 수동 제외")
            managed_syms = [
                p["symbol"] for p in pos_list
                if (float(p.get("target_weight") or 0.0) > 0 or p.get("status") == "STANDBY")
                and not (core_sgov and p["symbol"] == "SGOV")
            ]
            if managed_syms:
                sym_to_remove = st.selectbox(
                    "포트폴리오에서 제외할 종목",
                    managed_syms,
                    key=f"{key_prefix}_remove_p_sym_sel",
                )
                auto_norm_del = st.checkbox(
                    "제외한 비중은 SGOV에 배정" if core_sgov else "제외 후 남은 종목들의 비중을 100%로 자동 재정규화",
                    disabled=core_sgov,
                    value=True,
                    key=f"{key_prefix}_remove_p_auto_norm",
                )
                st.caption("포트폴리오 목표 비중에서 제외합니다 (즉시 시장가 강제 매도하지 않음).")
                if st.button(
                    "선택 종목 포트폴리오 제외",
                    width="stretch",
                    key=f"{key_prefix}_remove_p_sym_btn",
                ):
                    encoded_sym = urllib.parse.quote(sym_to_remove, safe="")
                    norm_q = "true" if auto_norm_del else "false"
                    res = api_delete(
                        f"/us-market/rebalance/symbols/{encoded_sym}?auto_normalize={norm_q}"
                    )
                    if res and res.get("status") == "removed":
                        st.success(f"'{sym_to_remove}' 종목이 계좌 포트폴리오에서 제외되었습니다.")
                        time.sleep(0.8)
                        st.rerun()
            else:
                st.caption("현재 목표 비중이 설정된 포트폴리오 종목이 없습니다.")

    # 4. 목표 비중 편집기
    with st.expander("미국장 포트폴리오 목표 비중(Target Weights) 일괄 편집", expanded=False):
        st.caption("각 종목의 목표 비중을 백분율(%)로 입력하세요. 총합이 100%여야 의도한 비율대로 리밸런싱 계획이 수립됩니다.")
        cur_targets = {
            p["symbol"]: round(p["target_weight"] * 100, 2)
            for p in pos_list
            if p.get("status") != "STANDBY" and (not core_sgov or p["target_weight"] > 0)
        }
        w_inputs = {}

        c_w1, c_w2 = st.columns(2)
        for idx, (sym, def_w) in enumerate(cur_targets.items()):
            target_col = c_w1 if idx % 2 == 0 else c_w2
            with target_col:
                w_inputs[sym] = st.number_input(
                    f"{sym} 목표 비중 (%)",
                    min_value=0.0,
                    max_value=100.0,
                    value=float(def_w),
                    step=1.0,
                    key=f"{key_prefix}_target_w_{sym}",
                )

        current_sum = sum(w_inputs.values())
        diff = round(current_sum - 100.0, 1)

        if abs(diff) < 0.05:
            st.success(f"입력된 목표 비중 합계: **{current_sum:.1f}%** (100% 정상 일치)")
        elif diff > 0:
            st.warning(
                f"입력된 목표 비중 합계: **{current_sum:.1f}%** (100% 대비 **+{diff:.1f}%p 초과**)<br>"
                f"합계가 100%를 초과하면 계획 수립 시 100%로 임시 정규화되거나 초과 매수가 추천될 수 있습니다. "
                f"아래 **[100% 자동 비례 정규화]** 버튼을 눌러 100%로 맞추거나 직접 수치를 조정하세요.",
            )
        else:
            st.info(
                f"ℹ️ 입력된 목표 비중 합계: **{current_sum:.1f}%** (100% 대비 **{-diff:.1f}%p 미달**)<br>"
                f"잔여 {abs(diff):.1f}%는 현금(USD)으로 유지하거나 다른 종목에 배분할 수 있습니다.",
            )

        btn_w1, btn_w2 = st.columns(2)
        with btn_w1:
            if st.button("100% 자동 비례 정규화", width="stretch", key=f"{key_prefix}_auto_norm_btn"):
                if current_sum <= 0:
                    st.error("최소 1개 이상의 종목 비중이 0보다 커야 합니다.")
                else:
                    norm_weights = {k: round(v / current_sum, 4) for k, v in w_inputs.items()}
                    res = api_post("/us-market/rebalance/weights", {"weights": norm_weights})
                    if res and res.get("status") == "ok":
                        st.success(f"입력 합계 {current_sum:.1f}%를 100.0%로 비례 정규화하여 저장했습니다!")
                        time.sleep(1)
                        st.rerun()

        with btn_w2:
            if st.button("목표 비중 저장 및 적용", type="primary", width="stretch", key=f"{key_prefix}_save_weights_btn"):
                total_w = sum(w_inputs.values())
                if total_w <= 0:
                    st.error("최소 1개 이상의 종목 비중이 0보다 커야 합니다.")
                else:
                    norm_weights = {k: round(v / total_w, 4) for k, v in w_inputs.items()}
                    res = api_post("/us-market/rebalance/weights", {"weights": norm_weights})
                    if res and res.get("status") == "ok":
                        if abs(diff) >= 0.1:
                            st.info(f"입력 합계({total_w:.1f}%)를 100.0%로 비례 정규화하여 저장했습니다.")
                        else:
                            st.success("미국장 목표 비중이 성공적으로 저장되었습니다!")
                        time.sleep(1)
                        st.rerun()

    with st.expander(f"{strategy_label} 국면 진단 및 목표 비중", expanded=False):
        if core_sgov:
            st.caption("국면 전환 또는 30거래일 경과 시 Core 기준 비중과 종목별 한도를 다시 적용합니다.")
        ds_col1, ds_col2, ds_col3 = st.columns([1.2, 1.4, 1.4])
        with ds_col1:
            ds_top_k = 2 if core_sgov else st.slider("집중 배분 상위 종목 수 (Top-K)", min_value=1, max_value=4, value=2, key=f"{key_prefix}_ds_topk")
        with ds_col2:
            st.write("")
            btn_ds_preview = st.button("현재 국면과 목표 비중 진단", width="stretch", key=f"{key_prefix}_ds_prev_btn")
        with ds_col3:
            st.write("")
            btn_ds_apply = st.button("목표 비중 즉시 적용", type="primary", width="stretch", key=f"{key_prefix}_ds_apply_btn")

        if btn_ds_preview or btn_ds_apply:
            with st.spinner("목표 비중 계산 중..."):
                ds_res = api_post(
                    "/us-market/rebalance/optimize-sortino",
                    {"top_k": ds_top_k, "apply_immediately": bool(btn_ds_apply)},
                    timeout=30,
                )
                if ds_res and ds_res.get("status") == "ok":
                    st.session_state[f"{key_prefix}_ds_last_diag"] = ds_res
                    if btn_ds_apply:
                        st.success(f"목표 비중을 반영했습니다. {ds_res.get('regime_label')}")
                        time.sleep(0.8)
                        st.rerun()

        ds_diag = st.session_state.get(f"{key_prefix}_ds_last_diag")
        if ds_diag and core_sgov and ds_diag.get("strategy_mode") == "us_core_sgov":
            st.info(ds_diag["regime_label"])
            st.dataframe([{"티커": s, "목표 비중": f"{w:.2%}"} for s, w in
                          ds_diag["recommended_weights"].items()], width="stretch", hide_index=True)
        elif ds_diag and not core_sgov:
            st.info(f"**현재 감지된 시장 국면**: {ds_diag.get('regime_label')} (15일 평균 브레드스: `{ds_diag.get('breadth_ma15')}`)")
            rec_w = ds_diag.get("recommended_weights", {})
            sc_map = ds_diag.get("scores", {})
            ds_rows = []
            for sym_k, info_s in sc_map.items():
                ds_rows.append({
                    "티커": sym_k,
                    "Model A 점수 (중기 소티노)": info_s.get("score_a", 0.0),
                    "Model B 점수 (전술 소티노)": info_s.get("score_b", 0.0),
                    "현재 적용 점수": info_s.get("active_score", 0.0),
                    "하방 반편차(30일 연환산)": f"{info_s.get('dvol30_pct', 0.0):.1f}%",
                    "추천 목표 비중": f"{rec_w.get(sym_k, 0.0) * 100:.1f}%",
                })
            if ds_rows:
                st.dataframe(pd.DataFrame(ds_rows), width="stretch", hide_index=True)

    st.divider()

    # 5. 리밸런싱 실행 제어
    st.markdown("##### 스마트 리밸런싱 진단 & 실행 제어")
    col_act1, col_act2 = st.columns([1.5, 2.5])

    with col_act1:
        btn_plan = st.button("리밸런싱 계획 수립/새로고침", width="stretch", type="secondary", key=f"{key_prefix}_btn_plan")
    plan_key = f"{key_prefix}_reviewed_plan"
    if btn_plan:
        st.session_state[plan_key] = api_post("/us-market/rebalance/plan", {"force_inflow_rebalance": False})
    plan_res = st.session_state.get(plan_key)
    block = reb_status.get("execution_block")
    if not reb_status.get("live_verified"):
        missing = reb_status.get("missing_quotes")
        block = "시세 확인 필요 · " + ", ".join(missing) if missing else "실시간 잔고·USD 주문가능액 확인 필요"
    if plan_res and not 0 <= time.time() - float(plan_res.get("created_at", 0)) <= 120:
        block = "계획 유효시간 2분 경과 · 새로고침 필요"
    if block:
        st.caption(f"주문 보류 · {block}")
    available = bool(plan_res and plan_res.get("status") == "PROPOSED" and plan_res.get("items") and not block)
    with col_act2:
        label = "가상 주문 실행" if reb_status.get("order_shadow") else "검토한 계획 실행 (정규장 주문)"
        btn_execute = st.button(label, width="stretch", type="primary", key=f"{key_prefix}_btn_exec",
                                disabled=not available)
    if btn_execute and available:
        st.session_state.pop(plan_key, None)
        with st.spinner("주문 전 잔고와 계획을 재확인하고 있습니다"):
            exec_res = api_post("/us-market/rebalance/execute", {"plan": plan_res}) or {}
            outcome = exec_res.get("status")
            count = exec_res.get("submitted_count", 0)
            if outcome == "SUBMITTED":
                st.success(f"주문 {count}건 접수 · 체결 결과는 원장에서 확인하세요.")
            elif outcome == "PARTIAL":
                st.warning(f"접수 {count}건 · 미접수 또는 일부 수량 {exec_res['failed_count']}건")
            elif outcome == "SUCCESS":
                st.info("가상 주문 처리 완료")
            else:
                st.error(exec_res.get("message") or "계획을 새로고침하고 미체결 내역을 확인하세요.")
            plan_res = None

    # 계획 표시
    if plan_res and plan_res.get("warning"):
        st.warning(f"{plan_res['warning']}")

    if plan_res and plan_res.get("items"):
        trigger_t = plan_res.get("trigger_type", "")
        if trigger_t == "CASH_INFLOW":
            banner_cls = "recommendation-box"
            tag_str = "달러 신규 입금 감지 (기존 주식 매도 0건 — 양도소득세 없는 신규 달러 매수 우선)"
        elif trigger_t == "BAND_DRIFT":
            banner_cls = "recommendation-box-sell"
            tag_str = "비중 허용오차(±5%p) 이탈 감지 (과비중 초과분 분할 매도 및 저비중 재배치)"
        else:
            banner_cls = "recommendation-box"
            tag_str = "목표 비중 채움 리밸런싱"

        st.markdown(
            f'<div class="{banner_cls}" style="margin-bottom:15px;">'
            f'<b>{tag_str}</b><br>'
            f'<span style="font-size:0.88rem; color:#d1d5db;">{plan_res.get("rationale", "")}</span>'
            f'</div>',
            unsafe_allow_html=True,
        )

        p_col1, p_col2 = st.columns(2)
        with p_col1:
            st.markdown("###### 매도 예정 (과비중 슬림화)")
            sells = [it for it in plan_res["items"] if it["action"] == "SELL"]
            if sells:
                for s in sells:
                    st.write(
                        f"- **{s['symbol']}**: **{s['qty']}주** (약 ${s['estimated_amount_usd']:,.2f}) "
                        f"— {s['reason']}"
                    )
            else:
                st.caption("매도 예정 내역 없음 (세금 발생 없음)")

        with p_col2:
            st.markdown("###### 매수 예정 (저비중 채움)")
            buys = [it for it in plan_res["items"] if it["action"] == "BUY"]
            if buys:
                for b in buys:
                    st.write(
                        f"- **{b['symbol']}**: **{b['qty']}주** (약 ${b['estimated_amount_usd']:,.2f}) "
                        f"— {b['reason']}"
                    )
            else:
                st.caption("매수 예정 내역 없음")

        st.caption(
            f"총 매도 회수액: **${plan_res.get('total_sell_usd', 0):,.2f}** | "
            f"총 매수 투입액: **${plan_res.get('total_buy_usd', 0):,.2f}** | "
            f"예상 잔여 달러: **${plan_res.get('projected_residual_usd', 0):,.2f}**"
        )
    elif plan_res and plan_res.get("status") != "BLOCKED":
        st.info("이번 계획에 실행할 주문이 없습니다.")
    elif not plan_res and not btn_execute:
        st.caption("계획을 수립한 뒤 주문 방향과 수량을 확인하세요. 유효시간은 2분입니다.")


# =========================================================================
# 2. 글로벌 뉴스 서프라이즈 컴포넌트
# =========================================================================
def render_us_news_surprise_section(key_prefix: str = "us_news") -> None:
    """글로벌 뉴스 모니터링 종목 관리 및 AI Surprise 점수 분석/알림 피드."""
    st.subheader("글로벌 뉴스 서프라이즈 인텔리전스")
    st.caption(
        "로이터(Reuters), 블룸버그(Bloomberg) 등 주요 외신 뉴스를 실시간 수집 및 사건 단위로 자동 군집화(Clustering)하고, "
        "모니터링 중인 종목의 **Surprise 점수(0~100점)**가 기준선 이상일 때 핵심 요약을 텔레그램으로 전달합니다."
    )

    # ── 뉴스 모니터링 종목 관리 패널 ──────────────────────────────────────
    news_watchlist = api_get("/us-market/news-watchlist", timeout=10) or []
    with st.expander(f"뉴스 모니터링 종목 관리 (현재 {len(news_watchlist)}종목)", expanded=True):
        st.caption(
            "**포트폴리오 등록 종목**은 자동으로 뉴스 모니터링에 등록·유지되며(포트폴리오에서 제외 시 자동 해제), "
            "별도로 관심 종목을 수동 추가하거나 개별 삭제 버튼으로 언제든 정리할 수 있습니다."
        )

        # 수동 추가 폼
        with st.form(f"{key_prefix}_add_news_sym_form", clear_on_submit=True):
            add_c1, add_c2, add_c3 = st.columns([1.4, 2.0, 1.2])
            new_sym = add_c1.text_input(
                "추가할 미국 티커",
                placeholder="예: SPY, QQQ, NVDA",
                key=f"{key_prefix}_add_sym_in",
            ).strip().upper()
            new_name = add_c2.text_input(
                "종목명 (선택, 비워두면 자동 조회)",
                placeholder="예: SPDR S&P 500",
                key=f"{key_prefix}_add_name_in",
            ).strip()
            add_c3.write("")
            add_c3.write("")
            add_submitted = add_c3.form_submit_button("모니터링 추가", type="secondary", width="stretch")
            if add_submitted:
                if not new_sym:
                    st.warning("추가할 티커 심볼을 입력하세요.")
                else:
                    add_res = api_post("/us-market/news-watchlist", {"symbol": new_sym, "name": new_name or None})
                    if add_res and add_res.get("status") == "ok":
                        st.toast(f"'{new_sym}' 종목이 뉴스 모니터링에 추가되었습니다.")
                        st.rerun()
                    else:
                        detail = add_res.get("detail", "추가 실패") if isinstance(add_res, dict) else "추가 실패"
                        st.error(f"종목 추가 실패: {detail}")

        # 현재 모니터링 종목 목록 + 개별 삭제 버튼
        if news_watchlist:
            cols_per_row = 3
            for row_start in range(0, len(news_watchlist), cols_per_row):
                row_items = news_watchlist[row_start : row_start + cols_per_row]
                row_cols = st.columns(cols_per_row)
                for col_idx, item in enumerate(row_items):
                    sym = item.get("symbol", "")
                    nm = item.get("name") or sym
                    in_port = bool(item.get("in_portfolio", False))
                    with row_cols[col_idx]:
                        inner_c1, inner_c2 = st.columns([2.6, 1.1])
                        badge_txt = "포트폴리오 자동" if in_port else "수동 등록"
                        inner_c1.markdown(f"**{sym}** · {nm}  \n<span style='font-size:0.78rem; color:#9ca3af;'>{badge_txt}</span>", unsafe_allow_html=True)
                        if in_port:
                            inner_c2.button(
                                "자동",
                                key=f"{key_prefix}_locked_{sym}",
                                disabled=True,
                                help="포트폴리오 등록 종목은 자동으로 유지됩니다 (포트폴리오에서 제외 시 자동 해제).",
                                width="stretch",
                            )
                        else:
                            if inner_c2.button(
                                "삭제",
                                key=f"{key_prefix}_del_news_{sym}",
                                help=f"'{sym}' 뉴스 모니터링에서 제외",
                                width="stretch",
                            ):
                                del_res = api_delete(f"/us-market/news-watchlist/{sym}")
                                if del_res and del_res.get("status") == "deleted":
                                    st.toast(f"'{sym}' 뉴스 모니터링에서 삭제되었습니다.")
                                    st.rerun()
                                else:
                                    detail = del_res.get("detail", "삭제 실패") if isinstance(del_res, dict) else "삭제 실패"
                                    st.error(f"삭제 실패: {detail}")
        else:
            st.info("현재 등록된 뉴스 모니터링 종목이 없습니다. 포트폴리오에 해외 종목을 편입하거나 위에서 수동 추가해 주세요.")

    st.divider()

    ctrl_col1, ctrl_col2, ctrl_col3 = st.columns([1.5, 2, 1.5])
    with ctrl_col1:
        news_sym_filter = st.text_input("종목 심볼 필터 (전체는 'ALL')", value="ALL", key=f"{key_prefix}_sym_filter").strip().upper()
        only_monitored_chk = st.checkbox(
            "현재 모니터링 종목만 보기",
            value=True,
            key=f"{key_prefix}_only_monitored",
        )
    with ctrl_col2:
        threshold_slider = st.slider(
            "Surprise 점수 텔레그램 발송 기준선 (Threshold)",
            min_value=50,
            max_value=95,
            value=75,
            step=5,
            help="권장: 75점 (모니터링 중인 종목의 75점 이상 서프라이즈 뉴스만 텔레그램으로 발송됩니다)",
            key=f"{key_prefix}_threshold_slider",
        )
    with ctrl_col3:
        st.write("")
        st.write("")
        if st.button("뉴스 즉시 스캔 & 분석", type="primary", width="stretch", key=f"{key_prefix}_btn_scan"):
            with st.spinner("글로벌 뉴스 수집, 사건 군집화 및 AI 서프라이즈 점수 산출 중..."):
                scan_res = api_post(
                    "/us-market/scan-news",
                    {
                        "symbols": None if news_sym_filter in ("", "ALL") else [news_sym_filter],
                        "threshold": threshold_slider,
                        "send_notifications": True,
                    },
                    timeout=30,
                )
                if scan_res and scan_res.get("status") == "ok":
                    alerted = scan_res.get("alerted_count", 0)
                    total_art = scan_res.get("total_articles", 0)
                    clusters_n = scan_res.get("clusters_count", 0)
                    filtered = scan_res.get("filtered_count", 0)
                    avg_s = scan_res.get("average_score", 0.0)
                    st.success(
                        f"스캔 완료: 총 {total_art}개 기사 {clusters_n}개 사건 군집화 (평균 {avg_s}점) | "
                        f"기준선({threshold_slider}점) 이상 {alerted}건 서프라이즈 포착 (일상 시황 {filtered}건 정상 제외)"
                    )
                    time.sleep(1)
                    st.rerun()
                else:
                    detail = scan_res.get("detail", "서버 응답 오류") if isinstance(scan_res, dict) else "스캔 실패"
                    st.error(f"뉴스 스캔 실패: {detail}")

    st.divider()

    # 뉴스 알림 목록 조회
    filter_arg = None if news_sym_filter in ("", "ALL") else news_sym_filter
    url = f"/us-market/news-alerts?limit=50&only_monitored={'true' if only_monitored_chk else 'false'}"
    if filter_arg:
        url += f"&symbol={filter_arg}"

    news_alerts = api_get(url, timeout=10) or []

    if news_alerts:
        st.markdown(f"##### 포착된 서프라이즈 뉴스 피드 (최근 {len(news_alerts)}건)")
        st.caption("ℹ️ 일상적인 시황·칼럼 등 평범한 뉴스(15~60점대)는 AI가 노이즈로 자동 제외하며, 시장 컨센서스 괴리도가 기준선(75점) 이상인 핵심 서프라이즈 이슈만 선별하여 보관 및 알림을 제공합니다.")
        for n_item in news_alerts:
            n_sym = n_item.get("symbol", "")
            n_title = n_item.get("title", "")
            n_score = int(n_item.get("surprise_score", 0))
            n_impact = n_item.get("impact_type", "중립")
            n_sector = n_item.get("affected_sector", "글로벌 거시경제")
            n_source = n_item.get("source", "외신 종합")
            n_clusters = int(n_item.get("cluster_count", 1))
            n_sent_at = n_item.get("sent_at")
            n_summary = n_item.get("summary", "")

            # 영향 배지 스타일
            if n_impact == "호재":
                impact_badge = '<span class="badge badge-buy-strong" style="font-size:0.85rem;">호재</span>'
                card_border = "#10b981"
            elif n_impact == "악재":
                impact_badge = '<span class="badge badge-sell-strong" style="font-size:0.85rem;">악재</span>'
                card_border = "#ef4444"
            else:
                impact_badge = '<span class="badge badge-hold" style="font-size:0.85rem;">중립</span>'
                card_border = "#6b7280"

            # 서프라이즈 점수 색상
            if n_score >= 85:
                score_badge = f'<span style="background:#dc2626; color:white; padding:3px 10px; border-radius:999px; font-weight:700; font-size:0.85rem;">Surprise {n_score}점 (초대형 임팩트)</span>'
            elif n_score >= 75:
                score_badge = f'<span style="background:#f59e0b; color:white; padding:3px 10px; border-radius:999px; font-weight:700; font-size:0.85rem;">Surprise {n_score}점 (유의미한 서프라이즈)</span>'
            else:
                score_badge = f'<span style="background:#6b7280; color:white; padding:3px 10px; border-radius:999px; font-weight:700; font-size:0.85rem;">Surprise {n_score}점</span>'

            # 클러스터 매체 레이블
            src_display = n_source
            if n_clusters > 1 and "개 매체" not in src_display:
                src_display += f" (외 {n_clusters - 1}개 매체 보도)"

            # 요약 문장 분리 (XSS 방지 html.escape)
            summary_lines = [line.strip() for line in n_summary.split("\n") if line.strip()]
            summary_html_items = "".join(
                [f"<li style='margin-bottom:4px;'>{html.escape(line)}</li>" for line in summary_lines[:3]]
            )
            esc_sym = html.escape(str(n_sym or ""))
            esc_title = html.escape(str(n_title or ""))
            esc_sector = html.escape(str(n_sector or ""))
            esc_source = html.escape(str(src_display or ""))

            news_card_html = (
                f'<div style="background:rgba(127,127,127,0.05); border:1px solid rgba(127,127,127,0.18); '
                f'border-left:5px solid {card_border}; border-radius:12px; padding:16px 20px; margin-bottom:14px;">'
                f'<div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; margin-bottom:8px;">'
                f'<div>'
                f'<span style="font-size:1.25rem; font-weight:800; margin-right:10px;">[{esc_sym}]</span>'
                f'{impact_badge} {score_badge}'
                f'</div>'
                f'<div style="text-align:right; font-size:0.82rem; color:gray;">'
                f'보도/발송: {fmt_kst(n_sent_at)}'
                f'</div>'
                f'</div>'
                f'<div style="font-size:1.05rem; font-weight:700; margin-bottom:6px;">{esc_title}</div>'
                f'<div style="font-size:0.84rem; color:#9ca3af; margin-bottom:10px;">'
                f'영향 섹터/테마: <b style="color:#d1d5db;">{esc_sector}</b> &nbsp;|&nbsp; 출처: {esc_source}'
                f'</div>'
                f'<div style="background:rgba(0,0,0,0.15); border-radius:8px; padding:10px 14px; font-size:0.92rem; line-height:1.5;">'
                f'<ol style="margin:0; padding-left:18px;">{summary_html_items}</ol>'
                f'</div>'
                f'</div>'
            )
            st.html(news_card_html)
    else:
        st.info(
            f"아직 기준선({threshold_slider}점) 이상의 서프라이즈 뉴스가 포착되지 않았습니다.\n\n"
            f"우측 상단의 **'뉴스 즉시 스캔 & 분석'** 버튼을 눌러 글로벌 뉴스를 즉시 수집하고 분석해 보세요!"
        )


# =========================================================================
# 3. 30분 실시간 시그널 보드 컴포넌트
# =========================================================================
def render_us_signals_board_section(key_prefix: str = "us_board") -> None:
    """30분봉 스윙 시그널, 볼린저 밴드, RSI 및 손절/익절 감시 보드."""
    watchlist = api_get("/us-market/watchlist", timeout=15) or []

    if not watchlist:
        st.info(
            "현재 등록된 미국장 모니터링 종목이 없습니다.\n\n"
            "**[관심종목 관리]**에서 종목(예: AAPL, NVDA, TSLA 등)을 추가하거나 "
            "원클릭 프리셋으로 주요 빅테크 종목들을 간편하게 등록해 보세요!"
        )
        return

    # 요약 메트릭 계산
    total_symbols = len(watchlist)
    buy_count = 0
    sell_count = 0
    exit_alert_count = 0
    total_pnl_usd = 0.0
    has_holdings = False
    alerts_to_show = []

    for item in watchlist:
        sig = item.get("latest_signal") or {}
        action = sig.get("combined_action", "HOLD")
        exit_trig = sig.get("exit_trigger", "NONE")
        price = sig.get("price") or 0.0
        avg_p = item.get("avg_entry_price")
        qty = item.get("held_qty") or 0.0

        if action == "BUY":
            buy_count += 1
        elif action == "SELL":
            sell_count += 1

        if exit_trig in ("STOP_LOSS", "TRAILING_TAKE_PROFIT"):
            exit_alert_count += 1
            alerts_to_show.append((item["symbol"], sig.get("reason", "")))

        if avg_p and avg_p > 0 and qty > 0 and price > 0:
            has_holdings = True
            total_pnl_usd += (price - avg_p) * qty

    # 긴급 알림 배너 (손절 / 트레일링 익절)
    if alerts_to_show:
        for sym, alert_reason in alerts_to_show:
            st.error(f"**[{sym}]** {alert_reason}")

    # 메트릭 행
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("모니터링 종목 수", f"{total_symbols}개")
    m2.metric("매수 시그널 (BUY)", f"{buy_count}개", delta="진입/비중확대 고려" if buy_count > 0 else None)
    m3.metric(
        "매도/경고 (SELL/Exit)",
        f"{sell_count + exit_alert_count}개",
        delta=f"손절/익절 {exit_alert_count}건" if exit_alert_count > 0 else None,
        delta_color="inverse",
    )
    if has_holdings:
        m4.metric("보유 종목 평가손익(합산)", f"${total_pnl_usd:+,.2f}")
    else:
        m4.metric("합산 시그널 상태", "정상 관제 중")

    st.write("")

    # 필터링 라디오
    filter_action = st.radio(
        "시그널 필터",
        ["전체 보기", "매수(BUY)", "매도/경고(SELL)", "관망(HOLD)"],
        horizontal=True,
        label_visibility="collapsed",
        key=f"{key_prefix}_filter_action",
    )

    st.divider()

    # 종목별 카드 렌더링
    for item in watchlist:
        sym = item["symbol"]
        name = item.get("name") or sym
        sector = item.get("sector") or "US Equity"
        avg_entry = item.get("avg_entry_price")
        held_qty = item.get("held_qty") or 0.0
        sig = item.get("latest_signal") or {}

        action = sig.get("combined_action", "HOLD")
        strength = sig.get("strength") or 0.0
        price = sig.get("price") or 0.0
        change_pct = sig.get("change_pct")
        exit_trigger = sig.get("exit_trigger", "NONE")
        reason = sig.get("reason") or "아직 스캔되지 않음 ('전체 스캔' 클릭)"
        scanned_ts = sig.get("ts")

        # 필터 적용
        if filter_action == "매수(BUY)" and action != "BUY":
            continue
        if filter_action == "매도/경고(SELL)" and action != "SELL" and exit_trigger == "NONE":
            continue
        if filter_action == "관망(HOLD)" and action != "HOLD":
            continue

        # 뱃지 결정
        if exit_trigger == "STOP_LOSS":
            action_badge = '<span class="badge badge-exit-stop">긴급 손절선 도달</span>'
            rec_box_class = "recommendation-box-sell"
        elif exit_trigger == "TRAILING_TAKE_PROFIT":
            action_badge = '<span class="badge badge-exit-tp">트레일링 분할익절</span>'
            rec_box_class = "recommendation-box-sell"
        elif action == "BUY":
            action_badge = f'<span class="badge {"badge-buy-strong" if strength >= 0.6 else "badge-buy"}">BUY ({int(strength*100)}%)</span>'
            rec_box_class = "recommendation-box"
        elif action == "SELL":
            action_badge = f'<span class="badge {"badge-sell-strong" if strength >= 0.6 else "badge-sell"}">SELL ({int(strength*100)}%)</span>'
            rec_box_class = "recommendation-box-sell"
        else:
            action_badge = '<span class="badge badge-hold">HOLD (관망)</span>'
            rec_box_class = "recommendation-box-neutral"

        # 보유 손익 계산
        holding_str = ""
        if avg_entry and avg_entry > 0 and price > 0:
            pnl_pct = ((price - avg_entry) / avg_entry) * 100
            pnl_usd = (price - avg_entry) * held_qty
            pnl_color = "#10b981" if pnl_pct >= 0 else "#ef4444"
            holding_str = (
                f"&nbsp;&nbsp;•&nbsp;&nbsp;내 평단: <b>${avg_entry:,.2f}</b> ({held_qty:.1f}주) "
                f"| 손익: <b style='color:{pnl_color}'>{pnl_pct:+.2f}% (${pnl_usd:+,.2f})</b>"
            )

        # 가격 등락률 스타일
        chg_str = f"{change_pct:+.2f}%" if change_pct is not None else "-"
        chg_color = "#10b981" if (change_pct or 0) >= 0 else "#ef4444"

        card_html = (
            f'<div class="signal-card">'
            f'<div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap;">'
            f'<div>'
            f'<span style="font-size:1.35rem; font-weight:700; margin-right:8px;">{sym}</span>'
            f'<span style="font-size:1.0rem; color:gray; margin-right:12px;">{name}</span>'
            f'<span style="font-size:0.8rem; background:rgba(127,127,127,0.15); padding:2px 8px; border-radius:6px;">{sector}</span>'
            f'</div>'
            f'<div style="text-align:right;">'
            f'<span style="font-size:1.35rem; font-weight:700; margin-right:8px;">${price:,.2f}</span>'
            f'<span style="font-size:1.05rem; font-weight:600; color:{chg_color};">{chg_str}</span>'
            f'</div>'
            f'</div>'
            f'<div style="margin-top:8px; font-size:0.88rem;">'
            f'{action_badge}'
            f'<span style="color:gray;">판정시각: {fmt_kst(scanned_ts)}</span>'
            f'{holding_str}'
            f'</div>'
            f'<div class="{rec_box_class}">'
            f'{reason}'
            f'</div>'
            f'</div>'
        )
        st.html(card_html)

        # 개별 종목 인터랙티브 차트 및 상세 분석 펼치기
        with st.expander(f"{sym} 30분봉 차트 & 퀀트 지표 세부 분석", expanded=False):
            chart_data = api_get(f"/us-market/chart/{sym}", timeout=15)
            if chart_data and chart_data.get("bars_30m"):
                bars = chart_data["bars_30m"]
                df_chart = pd.DataFrame(bars)
                df_chart["close"] = pd.to_numeric(df_chart["close"], errors="coerce")
                df_chart["open"] = pd.to_numeric(df_chart["open"], errors="coerce")
                df_chart["high"] = pd.to_numeric(df_chart["high"], errors="coerce")
                df_chart["low"] = pd.to_numeric(df_chart["low"], errors="coerce")
                df_chart["volume"] = pd.to_numeric(df_chart["volume"], errors="coerce")

                # 볼린저 밴드 & RSI 계산
                if len(df_chart) >= 20:
                    try:
                        df_chart.ta.bbands(length=20, std=2, append=True)
                        df_chart.ta.rsi(length=14, append=True)
                    except Exception:
                        pass

                # 서브플롯 차트 생성
                fig = make_subplots(
                    rows=2,
                    cols=1,
                    shared_xaxes=True,
                    vertical_spacing=0.08,
                    row_heights=[0.72, 0.28],
                )

                # 1. 30분봉 캔들스틱
                fig.add_trace(
                    go.Candlestick(
                        x=df_chart["date"],
                        open=df_chart["open"],
                        high=df_chart["high"],
                        low=df_chart["low"],
                        close=df_chart["close"],
                        name="30분봉",
                        increasing_line_color="#10b981",
                        decreasing_line_color="#ef4444",
                    ),
                    row=1,
                    col=1,
                )

                # 볼린저 밴드 라인
                bbu_col = [c for c in df_chart.columns if c.startswith("BBU_")]
                bbl_col = [c for c in df_chart.columns if c.startswith("BBL_")]
                if bbu_col and bbl_col:
                    fig.add_trace(
                        go.Scatter(
                            x=df_chart["date"],
                            y=df_chart[bbu_col[0]],
                            line=dict(color="rgba(150, 150, 255, 0.5)", width=1, dash="dot"),
                            name="BB 상단",
                        ),
                        row=1,
                        col=1,
                    )
                    fig.add_trace(
                        go.Scatter(
                            x=df_chart["date"],
                            y=df_chart[bbl_col[0]],
                            line=dict(color="rgba(150, 150, 255, 0.5)", width=1, dash="dot"),
                            name="BB 하단",
                        ),
                        row=1,
                        col=1,
                    )

                # 2. RSI (14)
                rsi_col = [c for c in df_chart.columns if c.startswith("RSI_")]
                if rsi_col:
                    fig.add_trace(
                        go.Scatter(
                            x=df_chart["date"],
                            y=df_chart[rsi_col[0]],
                            line=dict(color="#f59e0b", width=1.5),
                            name="RSI (14)",
                        ),
                        row=2,
                        col=1,
                    )
                    fig.add_hline(y=70, line_dash="dash", line_color="rgba(239, 68, 68, 0.5)", row=2, col=1)
                    fig.add_hline(y=30, line_dash="dash", line_color="rgba(16, 185, 129, 0.5)", row=2, col=1)

                fig.update_layout(
                    height=420,
                    margin=dict(l=20, r=20, t=25, b=20),
                    xaxis_rangeslider_visible=False,
                    template="plotly_dark",
                    showlegend=False,
                )
                st.plotly_chart(fig, width="stretch")
            else:
                st.caption("차트 데이터를 불러오는 중이거나 데이터가 부족합니다.")

            # 세부 지표 스냅샷 파싱
            ind_json_str = sig.get("indicators_json")
            if ind_json_str:
                try:
                    snap_obj = json.loads(ind_json_str) if isinstance(ind_json_str, str) else ind_json_str
                    intra_snap = snap_obj.get("intraday") or {}
                    cons_snap = snap_obj.get("consensus") or {}

                    c_a, c_b, c_c, c_d = st.columns(4)
                    c_a.metric("30분봉 RSI (14)", f"{intra_snap.get('rsi', '-')}")
                    c_b.metric("30분봉 MACD", f"{intra_snap.get('macd', '-')}")
                    c_c.metric(
                        "월가 평균 목표가",
                        f"${cons_snap.get('target_mean', 0):,.2f}" if cons_snap.get("target_mean") else "-",
                        delta=f"괴리율 {cons_snap.get('target_gap_pct'):+.1f}%" if cons_snap.get("target_gap_pct") is not None else None,
                    )
                    c_d.metric("월가 투자의견", f"{cons_snap.get('recommendation_key', '-').upper()}")
                except Exception:
                    pass


# =========================================================================
# 4. 관심 & 모니터링 종목 관리 컴포넌트
# =========================================================================
def render_us_watchlist_manage_section(key_prefix: str = "us_manage") -> None:
    """미국장 모니터링 종목 추가, 원클릭 프리셋 및 손절/익절 감시 평단가 설정."""
    st.subheader("30분 시그널 모니터링 종목 관리")
    st.caption("30분 시그널 보드에서 추적할 관심 종목을 등록하거나, 보유 평단가($)를 입력하여 손절·익절 지표를 확인하세요.")
    st.info(
        "**관심사 분리 안내**: 이 탭은 **30분 시그널 보드용 모니터링 종목(`us_watchlist`)** 전용 공간입니다. "
        "실제 계좌의 자산배분 포트폴리오 종목 편입·제외는 **[자산배분 · 리밸런싱]** 탭에서, "
        "글로벌 뉴스 모니터링 종목 추가·삭제는 **[글로벌 인사이트 > 글로벌 뉴스 서프라이즈]**에서 관리됩니다."
    )

    # 원클릭 프리셋 버튼
    st.markdown("##### 원클릭 테마 프리셋 일괄 추가")
    p_col1, p_col2, p_col3 = st.columns(3)

    PRESET_GROUPS = {
        "bigtech": [("AAPL", "Apple"), ("MSFT", "Microsoft"), ("NVDA", "NVIDIA"), ("GOOGL", "Alphabet"), ("AMZN", "Amazon"), ("META", "Meta"), ("TSLA", "Tesla")],
        "ai_semi": [("NVDA", "NVIDIA"), ("TSM", "TSMC"), ("AVGO", "Broadcom"), ("AMD", "AMD"), ("VST", "Vistra"), ("CEG", "Constellation Energy")],
        "etf_div": [("SPY", "SPDR S&P 500"), ("QQQ", "Invesco QQQ"), ("SCHD", "Schwab US Dividend"), ("GLD", "SPDR Gold")],
    }

    if p_col1.button("빅테크 Top 7", width="stretch", help="AAPL, MSFT, NVDA, GOOGL, AMZN, META, TSLA", key=f"{key_prefix}_preset_bigtech"):
        for s, n in PRESET_GROUPS["bigtech"]:
            api_post("/us-market/watchlist", {"symbol": s, "name": n})
        st.toast("빅테크 7개 종목이 등록되었습니다.")
        st.rerun()

    if p_col2.button("AI 반도체 & 전력 인프라", width="stretch", help="NVDA, TSM, AVGO, AMD, VST, CEG", key=f"{key_prefix}_preset_ai"):
        for s, n in PRESET_GROUPS["ai_semi"]:
            api_post("/us-market/watchlist", {"symbol": s, "name": n})
        st.toast("AI 반도체 및 전력 인프라 종목이 등록되었습니다.")
        st.rerun()

    if p_col3.button("지수 & 배당 ETF", width="stretch", help="SPY, QQQ, SCHD, GLD", key=f"{key_prefix}_preset_etf"):
        for s, n in PRESET_GROUPS["etf_div"]:
            api_post("/us-market/watchlist", {"symbol": s, "name": n})
        st.toast("대표 지수 및 배당 ETF가 등록되었습니다.")
        st.rerun()

    st.divider()

    # 개별 종목 수동 등록 / 수정 폼
    with st.form(f"{key_prefix}_add_us_symbol_form", clear_on_submit=True):
        st.markdown("##### 시그널 모니터링 종목 추가 / 손절·익절 감시 평단가 설정")
        f1, f2 = st.columns(2)
        sym_input = f1.text_input("미국 티커 (예: AAPL, NVDA, TSLA, PLTR 등)", placeholder="티커 심볼 입력").strip().upper()
        name_input = f2.text_input("종목명 (선택, 비워두면 자동 조회)", placeholder="예: Apple Inc.")

        f3, f4 = st.columns(2)
        avg_price_input = f3.number_input("내 매수 평단가 ($) (미보유 시 0)", min_value=0.0, step=0.1, value=0.0, help="입력 시 손절(-6%) 및 트레일링 익절 알림이 활성화됩니다.")
        held_qty_input = f4.number_input("보유 수량 (주) (미보유 시 0)", min_value=0.0, step=1.0, value=0.0)

        notes_input = st.text_input("메모 / 투자 아이디어 (선택)", placeholder="예: 30분봉 눌림목 반등 시 분할 매수 예정")
        alert_toggle_input = st.checkbox("이 종목의 시그널 텔레그램 푸시 알림 받기", value=True)

        submitted = st.form_submit_button("모니터링 종목 저장 / 등록", type="primary", width="stretch")
        if submitted:
            if not sym_input:
                st.error("티커 심볼을 입력하세요.")
            else:
                payload = {
                    "symbol": sym_input,
                    "name": name_input or None,
                    "avg_entry_price": avg_price_input if avg_price_input > 0 else None,
                    "held_qty": held_qty_input if held_qty_input > 0 else 0.0,
                    "alert_enabled": 1 if alert_toggle_input else 0,
                    "notes": notes_input or "",
                }
                res = api_post("/us-market/watchlist", payload)
                if res and res.get("status") == "ok":
                    st.success(f"'{sym_input}' 종목이 시그널 모니터링 목록에 저장되었습니다.")
                    st.rerun()

    st.divider()

    # 등록된 종목 목록 테이블 및 삭제 제어
    st.markdown("##### 현재 등록된 시그널 모니터링 종목 목록")
    current_list = api_get("/us-market/watchlist", timeout=10) or []
    if current_list:
        rows_to_render = []
        for it in current_list:
            rows_to_render.append({
                "티커": it["symbol"],
                "종목명": it.get("name") or it["symbol"],
                "섹터": it.get("sector") or "-",
                "내 평단가": f"${it['avg_entry_price']:,.2f}" if it.get("avg_entry_price") else "-",
                "보유 수량": f"{it.get('held_qty', 0):.1f}주" if it.get("held_qty") else "-",
                "알림": "ON" if it.get("alert_enabled", 1) else "OFF",
                "메모": it.get("notes") or "",
            })
        st.dataframe(pd.DataFrame(rows_to_render), width="stretch", hide_index=True)

        # 종목 삭제 버튼
        del_col1, del_col2 = st.columns([3, 1])
        with del_col1:
            sym_to_delete = st.selectbox("삭제할 종목 선택", [it["symbol"] for it in current_list], key=f"{key_prefix}_del_select")
        with del_col2:
            st.write("")
            st.write("")
            if st.button("선택 종목 삭제", width="stretch", key=f"{key_prefix}_btn_delete"):
                res = api_delete(f"/us-market/watchlist/{sym_to_delete}")
                if res and res.get("status") == "deleted":
                    st.toast(f"'{sym_to_delete}' 종목이 삭제되었습니다.")
                    st.rerun()
    else:
        st.caption("등록된 종목이 없습니다.")


# =========================================================================
# 5. 시그널 복기 로그 타임라인
# =========================================================================
def render_us_history_section(key_prefix: str = "us_hist") -> None:
    """30분 시그널 판정 이력 및 복기 로그."""
    st.subheader("30분 시그널 판정 이력 & 복기 로그")
    st.caption("매 30분 사이클마다 생성된 매수/매도/손절/익절 판단 기록을 확인합니다.")

    hist_sym_filter = st.text_input("종목 심볼로 검색 (전체는 'ALL' 입력)", value="ALL", key=f"{key_prefix}_hist_filter").strip().upper()
    hist_limit = st.slider("조회 건수", 20, 200, 50, key=f"{key_prefix}_hist_limit")

    history_records = api_get(f"/us-market/history/{hist_sym_filter or 'ALL'}?limit={hist_limit}", timeout=15) or []

    if history_records:
        df_hist = pd.DataFrame(history_records)
        df_hist["시각 (KST)"] = df_hist["ts"].apply(lambda t: fmt_kst(t, "%m-%d %H:%M:%S"))
        df_hist["종목"] = df_hist["symbol"]
        df_hist["현재가"] = df_hist["price"].apply(lambda p: f"${p:,.2f}")
        df_hist["등락률"] = df_hist["change_pct"].apply(lambda c: f"{c:+.2f}%" if c is not None else "-")

        def fmt_action(row):
            act = row.get("combined_action", "HOLD")
            strg = int((row.get("strength") or 0.0) * 100)
            ex = row.get("exit_trigger", "NONE")
            if ex == "STOP_LOSS":
                return "손절선 도달"
            elif ex == "TRAILING_TAKE_PROFIT":
                return "트레일링 익절"
            elif act == "BUY":
                return f"BUY ({strg}%)"
            elif act == "SELL":
                return f"SELL ({strg}%)"
            return f"HOLD ({strg}%)"

        df_hist["최종 시그널"] = df_hist.apply(fmt_action, axis=1)
        df_hist["판단 근거"] = df_hist["reason"]

        display_cols = ["시각 (KST)", "종목", "현재가", "등락률", "최종 시그널", "판단 근거"]
        st.dataframe(df_hist[display_cols], width="stretch", hide_index=True)
    else:
        st.info("아직 누적된 시그널 기록이 없습니다.")


# =========================================================================
# 6. 알림 및 텔레그램 연동 설정 컴포넌트
# =========================================================================
def render_us_telegram_settings_section(key_prefix: str = "us_tg") -> None:
    """텔레그램 봇 토큰/채팅 ID 설정 및 미국장 리스크 파라미터 안내."""
    st.subheader("실시간 알림 & 텔레그램 연동 설정")
    st.caption("한국 시각 야간 미국 정규장 운영 중 스마트폰 텔레그램으로 시그널 및 리밸런싱 브리핑을 수신합니다.")

    c_cfg1, c_cfg2 = st.columns(2)
    with c_cfg1:
        st.markdown("##### 텔레그램 봇 연동")
        from core.config import settings
        tg_token_env = getattr(settings, "TELEGRAM_BOT_TOKEN", "") or os.getenv("TELEGRAM_BOT_TOKEN") or ""
        tg_chat_env = getattr(settings, "TELEGRAM_CHAT_ID", "") or os.getenv("TELEGRAM_CHAT_ID") or ""

        tg_token_input = st.text_input("Telegram Bot Token", value=tg_token_env, type="password", help="@BotFather 에서 발급받은 봇 토큰", key=f"{key_prefix}_token")
        tg_chat_input = st.text_input("Telegram Chat ID", value=tg_chat_env, help="알림을 수신할 개인 또는 채널의 숫자 Chat ID (예: 123456789)", key=f"{key_prefix}_chat_id")

        btn_col1, btn_col2 = st.columns(2)
        with btn_col1:
            if st.button("설정 저장 (.env)", type="primary", width="stretch", key=f"{key_prefix}_btn_save"):
                with st.spinner("설정 저장 중..."):
                    save_res = api_post("/us-market/telegram/save", {"token": tg_token_input, "chat_id": tg_chat_input})
                    if save_res and save_res.get("status") == "ok":
                        st.success("텔레그램 설정이 .env에 성공적으로 저장되었습니다!")
                    else:
                        st.error("설정 저장 실패")

        with btn_col2:
            if st.button("테스트 메시지 전송", type="secondary", width="stretch", key=f"{key_prefix}_btn_test"):
                with st.spinner("테스트 메시지 발송 중..."):
                    test_res = api_post("/us-market/telegram/test", {"token": tg_token_input, "chat_id": tg_chat_input})
                    if test_res and test_res.get("status") == "ok":
                        st.success("텔레그램 테스트 메시지가 정상 발송되었습니다! 스마트폰을 확인하세요.")
                    else:
                        detail = test_res.get("detail", "봇 토큰과 채팅 ID를 확인하세요.") if isinstance(test_res, dict) else "발송 실패"
                        st.error(f"{detail}")

    with c_cfg2:
        st.markdown("##### 텔레그램 알림 발송 이벤트 트리거 (4종 한정)")
        st.info(
            "- **1. 포트폴리오 리밸런싱 발생**: 리밸런싱 매매 집행 또는 목표 비중 리밸런싱 반영 시\n"
            "- **2. 실제 매수 체결**: 국내/해외 실제 매수 주문 체결 확정 시\n"
            "- **3. 실제 매도 체결**: 국내/해외 실제 매도 주문 체결 확정 시\n"
            "- **4. 모니터링 종목 서프라이즈 뉴스**: 뉴스 모니터링 등록 종목의 기준선 이상 서프라이즈 뉴스 포착 시\n\n"
            "※ 30분 기술적 시그널 예고 및 단순 리밸런싱 계획 권고는 텔레그램으로 발송되지 않습니다."
        )


# =========================================================================
# 7. 점수 기반 글로벌 유망 종목 발굴 & 포트폴리오 진화 컴포넌트
# =========================================================================
def render_us_discovery_section(key_prefix: str = "us_disc") -> None:
    """5대 멀티팩터(0~100점) 기반 글로벌 주도 섹터 및 유망 종목 발굴 & 포트폴리오 진화 제안 섹션."""
    st.subheader("점수 기반 글로벌 유망 종목 발굴 & 포트폴리오 진화 엔진")
    st.caption(
        "현재의 **고정종목관리 + 리밸런싱**을 초기값(`Init`)으로 삼아, "
        "**5대 멀티팩터 스코어링(총 100점 만점)**을 통해 글로벌 주도 섹터 및 유망 미국 종목을 능동적으로 발굴하고 "
        "포트폴리오 목표비중 진화(`Init → AI 발굴 편입`)를 제안합니다."
    )
    st.markdown(
        '<div style="background:rgba(16,185,129,0.08); border-left:4px solid #10b981; border-radius:8px; padding:10px 14px; font-size:0.88rem; margin-bottom:14px;">'
        '<b>[5대 멀티팩터 채점 체계 (총 100점 만점)]</b><br>'
        '① <b>퀀트 & 기술적 모멘텀 (25점)</b>: 추세 정배열(SMA20/60), 위험조정 샤프지수, 3개월 모멘텀, RSI/거래량 수급 &nbsp;|&nbsp; '
        '② <b>월가 컨센서스 & 리포트 (25점)</b>: 목표주가 괴리율(Upside %), 투자의견(Strong Buy/Buy), 리서치 커버리지 &nbsp;|&nbsp; '
        '③ <b>글로벌 판 & 주도 섹터 상대강도 (20점)</b>: S&P 500 섹터 ETF의 SPY 대비 초과수익률(RS) &nbsp;|&nbsp; '
        '④ <b>펀더멘털 밸류에이션 (15점)</b>: PER 적정성 및 52주 고점 대비 위치 &nbsp;|&nbsp; '
        '⑤ <b>뉴스 속보 & AI Surprise (15점)</b>: 최신 외신 군집화 호재/악재 및 서프라이즈 점수 반영'
        '</div>',
        unsafe_allow_html=True,
    )

    c_top1, c_top2, c_top3 = st.columns([2, 2, 1.5])
    with c_top3:
        force_rf = st.button(
            "글로벌 섹터 & 종목 점수 재계산",
            type="primary",
            width="stretch",
            key=f"{key_prefix}_btn_refresh",
        )

    with st.spinner("글로벌 섹터 상대강도 및 미국 유망 후보군 5대 멀티팩터 스코어링 분석 중..."):
        disc_url = "/us-market/discovery?refresh=true" if force_rf else "/us-market/discovery"
        disc_data = api_get(disc_url, timeout=90)

    if not disc_data or not disc_data.get("candidates"):
        st.warning("미국장 발굴 스코어링 데이터를 불러올 수 없습니다. 잠시 후 새로고침해 주세요.")
        return

    scored_at = disc_data.get("scored_at")
    sector_leaders = disc_data.get("sector_leaders", [])
    candidates = disc_data.get("candidates", [])
    top_new_picks = disc_data.get("top_new_picks", [])

    # 1. 글로벌 판 & S&P 500 주도 섹터 리더보드
    st.markdown(f"##### 글로벌 판 진단: S&P 500 섹터 상대강도(vs SPY) 리더보드 (기준: {fmt_kst(scored_at)})")
    if sector_leaders:
        sec_rows = []
        for s in sector_leaders:
            sec_rows.append({
                "순위": f"#{s.get('rank', '-')}",
                "섹터 ETF": s.get("sector_etf", ""),
                "글로벌 섹터/테마": s.get("sector_name", ""),
                "섹터 점수(100)": f"{s.get('sector_score', 0):.1f}점",
                "국면 판정": s.get("regime_label", ""),
                "1개월 수익률": f"{s.get('return_1m_pct', 0):+.2f}%",
                "SPY 대비 1M 상대강도": f"{s.get('rel_strength_1m', 0):+.2f}%p",
                "3개월 수익률": f"{s.get('return_3m_pct', 0):+.2f}%",
                "SPY 대비 3M 상대강도": f"{s.get('rel_strength_3m', 0):+.2f}%p",
                "추세": "정배열 상승" if s.get("is_uptrend") else "조정/횡보",
            })
        st.dataframe(pd.DataFrame(sec_rows), width="stretch", hide_index=True)

    st.divider()

    # 2. 신규 발굴 Top 추천 카드 (미보유 주도주)
    if top_new_picks:
        st.markdown("##### AI 발굴 엔진 포착 — 신규 편입 유망 글로벌 주도주 Top Picks (현재 미보유)")
        cols_pick = st.columns(min(3, len(top_new_picks)))
        for idx, pick in enumerate(top_new_picks[:3]):
            with cols_pick[idx]:
                upside_str = f"{pick['target_upside_pct']:+.1f}%" if pick.get("target_upside_pct") is not None else "-"
                tgt_p_str = f"${pick['target_mean_price']:,.2f}" if pick.get("target_mean_price") else "-"
                card_html = (
                    f'<div style="background:rgba(127,127,127,0.06); border:1px solid rgba(16,185,129,0.45); '
                    f'border-radius:12px; padding:14px 16px; margin-bottom:10px;">'
                    f'<div style="display:flex; justify-content:space-between; align-items:center;">'
                    f'<span style="font-size:1.2rem; font-weight:800;">#{pick.get("rank")} {pick["symbol"]}</span>'
                    f'<span class="badge badge-buy-strong">{pick.get("total_score", 0):.1f}점 ({pick.get("grade", "A").split()[0]})</span>'
                    f'</div>'
                    f'<div style="font-size:0.88rem; color:#9ca3af; margin-top:2px;">{pick.get("name")} · {pick.get("sector")}</div>'
                    f'<div style="margin-top:8px; font-size:0.9rem;">'
                    f'현재가: <b>${pick.get("current_price", 0):,.2f}</b> (3M: {pick.get("return_3m_pct", 0):+.1f}%)<br>'
                    f'월가 목표가: <b>{tgt_p_str}</b> (괴리율 <b>{upside_str}</b>)'
                    f'</div>'
                    f'<div style="margin-top:6px; font-size:0.78rem; color:#d1d5db;">'
                    f'팩터: 퀀트 {pick.get("quant_tech_pts")}/25 · 월가 {pick.get("consensus_pts")}/25 · '
                    f'섹터 {pick.get("sector_macro_pts")}/20 · 밸류 {pick.get("valuation_pts")}/15 · 뉴스 {pick.get("news_surprise_pts")}/15'
                    f'</div>'
                    f'<div style="margin-top:8px; background:rgba(16,185,129,0.1); padding:6px 10px; border-radius:6px; font-size:0.82rem;">'
                    f'{pick.get("thesis", "")}'
                    f'</div>'
                    f'</div>'
                )
                st.html(card_html)

    # 3. 전체 종목 5대 팩터 스코어링 랭킹 테이블
    st.markdown("##### 미국 유망 종목 5대 멀티팩터 스코어링 전체 랭킹")
    all_sectors = ["전체 섹터"] + sorted({c.get("sector", "기타") for c in candidates})
    with c_top1:
        sel_sector = st.selectbox("섹터별 필터", all_sectors, key=f"{key_prefix}_sec_filter")
    with c_top2:
        sel_hold = st.selectbox(
            "보유 상태 필터",
            ["전체 종목", "신규 발굴 후보 (미보유)", "현재 포트폴리오 보유 (Init)", "자동 발굴 후보"],
            key=f"{key_prefix}_hold_filter",
        )

    filtered_cands = []
    for c in candidates:
        if sel_sector != "전체 섹터" and c.get("sector") != sel_sector:
            continue
        if sel_hold == "신규 발굴 후보 (미보유)" and c.get("is_in_portfolio"):
            continue
        if sel_hold == "현재 포트폴리오 보유 (Init)" and not c.get("is_in_portfolio"):
            continue
        if sel_hold == "자동 발굴 후보" and not c.get("discovery_evidence"):
            continue
        filtered_cands.append(c)

    cand_rows = []
    for c in filtered_cands:
        upside = c.get("target_upside_pct")
        evidence = c.get("discovery_evidence", [])
        cand_rows.append({
            "순위": c.get("rank", 0),
            "티커": c.get("symbol", ""),
            "종목명": c.get("name", ""),
            "섹터": c.get("sector", ""),
            "종합점수(100)": c.get("total_score", 0.0),
            "등급": c.get("grade", ""),
            "포트폴리오": f"보유 ({c.get('current_target_weight', 0)*100:.1f}%)" if c.get("is_in_portfolio") else "미보유 후보",
            "퀀트(25)": c.get("quant_tech_pts", 0.0),
            "월가컨센(25)": c.get("consensus_pts", 0.0),
            "섹터(20)": c.get("sector_macro_pts", 0.0),
            "밸류(15)": c.get("valuation_pts", 0.0),
            "뉴스(15)": c.get("news_surprise_pts", 0.0),
            "현재가": f"${c.get('current_price', 0):,.2f}",
            "3M 수익률": f"{c.get('return_3m_pct', 0):+.1f}%",
            "샤프지수": f"{c.get('sharpe_ratio', 0):.2f}",
            "목표가 괴리율": f"{upside:+.1f}%" if upside is not None else "-",
            "핵심 투자포인트 (Thesis)": c.get("thesis", ""),
            "자동 발굴 근거": " · ".join(f"{item['provider']} | {item['title']}" for item in evidence),
        })

    if cand_rows:
        st.dataframe(pd.DataFrame(cand_rows), width="stretch", hide_index=True)
    else:
        st.info("조건에 부합하는 종목이 없습니다.")

    st.divider()

    # 4. 포트폴리오 진화 제안 (Init 고정 종목 AI 발굴 유망주 편입)
    st.markdown("##### 스마트 포트폴리오 진화 제안 (`Init 고정포트` → `AI 발굴 유망주 편입`)")
    st.caption(
        "기존 보유 종목(Init)은 강제 손절/청산 없이 코어로 안전하게 유지하면서, "
        "발굴 엔진이 찾아낸 최상위 글로벌 주도주를 목표 비중에 편입(ADD)하여 향후 달러 입금분 및 리밸런싱 재원이 자연스럽게 유입되도록 설계합니다."
    )

    feed = disc_data.get("news_feed") or {}
    if feed.get("healthy"):
        st.caption(
            f"관심 종목 뉴스 {fmt_kst(feed['last_scan'])} · 발굴 후보 뉴스 {fmt_kst(feed['discovery_scan'])} · "
            f"최근 {feed['lookback_hours']}시간 "
            "종목별 최신 서프라이즈 75점 이상 반영"
        )
    else:
        st.warning("공용 미국 뉴스 수집 상태를 확인할 수 없어 자동 편입을 보류합니다.")
    evolution = disc_data.get("evolution") or {}
    if evolution.get("enabled"):
        st.info(
            f"목표 비중 자동 갱신 중 · {evolution['eval_days']}일마다 평가 · "
            f"{evolution['update_days']}일마다 반영 · k={evolution['k']} · "
            f"최근 반영 {evolution.get('last_update', '대기')} (미국 동부) · "
            f"신규 편입 {', '.join(evolution.get('added', [])) or '없음'}"
        )
        st.caption("S 전원 우선 편입 후 A, B 순으로 남은 자리를 채웁니다. 아래 설정은 수동 제안용입니다.")

    p_col1, p_col2, p_col3 = st.columns([1.5, 1.5, 2])
    with p_col1:
        max_add = st.slider("신규 편입 수 k (S는 초과 가능)", min_value=1, max_value=4, value=2, step=1, key=f"{key_prefix}_max_add")
    with p_col2:
        each_w_pct = st.slider("신규 종목당 초기 목표비중 (%)", min_value=4, max_value=15, value=8, step=1, key=f"{key_prefix}_each_w")

    proposal = api_post(
        "/us-market/discovery/propose-weights",
        {
            "max_new_additions": max_add,
            "new_pick_weight_each": each_w_pct / 100.0,
            "min_discovery_score": 55.0,
        },
    )

    if proposal and proposal.get("items"):
        st.markdown(
            f'<div class="recommendation-box" style="margin-bottom:12px;">'
            f'<b>포트폴리오 진화 제안 요약</b><br>'
            f'<span style="font-size:0.9rem;">{proposal.get("summary_reason", "")}</span>'
            f'</div>',
            unsafe_allow_html=True,
        )

        prop_rows = []
        for it in proposal["items"]:
            prop_rows.append({
                "티커": it["symbol"],
                "종목명": it.get("name", it["symbol"]),
                "섹터": it.get("sector", ""),
                "구분": it.get("action", ""),
                "발굴 점수": f"{it.get('total_score', 0):.1f}점 ({it.get('grade', '-')})",
                "기존 비중 (Init)": f"{it.get('prev_weight', 0)*100:.1f}%",
                "진화 비중 (Proposed)": f"{it.get('new_weight', 0)*100:.1f}%",
                "비중 조정폭": f"{it.get('delta_weight', 0)*100:+.1f}%p",
                "핵심 투자 근거": it.get("thesis", ""),
            })
        st.dataframe(pd.DataFrame(prop_rows), width="stretch", hide_index=True)

        with p_col3:
            st.write("")
            st.write("")
            if st.button(
                "발굴 종목 포함 목표비중 즉시 적용",
                type="primary",
                width="stretch",
                key=f"{key_prefix}_apply_evolution_btn",
            ):
                proposed_weights = proposal.get("proposed_weights", {})
                if proposed_weights:
                    with st.spinner("발굴 종목을 포트폴리오 및 모니터링 워치리스트에 편입하고 목표 비중을 업데이트 중..."):
                        res = api_post("/us-market/rebalance/weights", {"weights": proposed_weights})
                        if res and res.get("status") == "ok":
                            added_str = ", ".join(proposal.get("added_symbols", []))
                            st.success(
                                f"포트폴리오 진화 완료! 신규 발굴 종목({added_str})이 목표 비중 및 워치리스트에 편입되었습니다. "
                                f"[메리츠 해외 자동매매 > 자산배분 · 리밸런싱] 탭에서 리밸런싱 계획을 바로 확인하실 수 있습니다."
                            )
                            time.sleep(1.2)
                            st.rerun()
                        else:
                            st.error("목표 비중 업데이트에 실패했습니다.")


