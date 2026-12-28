# ui/cash_reserve_tab.py
"""선언적 현금 확보(Cash Reserve / Liquidity Target) 대시보드 탭 (KRW/USD 공용)."""
from datetime import datetime, timedelta, timezone
from typing import Callable

import pandas as pd
import streamlit as st

KST = timezone(timedelta(hours=9))

_PHASE_LABELS = {
    "OPPORTUNISTIC": "여유 탐색 (매도 시그널 · 수익 과비중 우선)",
    "BALANCED": "균형 확보 (수익 종목 · 저변동 방어 ETF)",
    "FINAL_DEADLINE": "마감 긴급 (최소 손실 순 확정 확보)",
}

_STATUS_LABELS = {
    "ACTIVE": "확보 진행 중 (신규 매수 차단)",
    "FULFILLED": "목표 달성 · 출금 대기 (유보금 잠금)",
    "COMPLETED": "출금 완료 (정상 복귀)",
    "CANCELLED": "취소됨",
}

_PRIORITY_LABELS = {
    "CASH_PARKING": "현금파킹 ETF",
    "SELL_SIGNAL": "매도 시그널",
    "PROFIT_OVERWEIGHT": "수익 과비중",
    "DEFENSIVE_ETF": "방어/채권 ETF",
    "PROFIT_TRIM": "수익 구간 축소",
    "MIN_LOSS_DEADLINE": "마감 최소손실",
}


def _fmt_money(amount: float, currency: str) -> str:
    if currency == "USD":
        return f"${float(amount or 0):,.2f}"
    return f"₩{float(amount or 0):,.0f}"


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts), tz=KST).strftime("%Y-%m-%d %H:%M")


def render_cash_reserve_tab(
    api_get: Callable,
    api_post: Callable,
    *,
    key_prefix: str = "kr",
) -> None:
    st.markdown("#### 현금 확보 (출금 유보 · 기한 내 자동 현금화)")
    st.caption(
        "목표 비중을 수동으로 훼손하지 않고, **N 거래일 내 계좌 총 보유 현금 X원**을 확보하도록 선언합니다. "
        "진행 중에는 유보금이 재매수되지 않으며, 목표 달성 후 외부 출금 시에도 이중 매도가 발생하지 않습니다."
    )

    notice = st.session_state.pop(f"{key_prefix}_cr_notice", None)
    if notice:
        level = notice.get("level", "info")
        text = str(notice.get("text") or "")
        if level == "warning":
            st.warning(text)
        elif level == "success":
            st.success(text)
        else:
            st.info(text)

    data = api_get("/cash-reserve", timeout=20)
    if data is None:
        st.warning("현금 확보 상태를 불러오지 못했습니다. 제어 플레인 연결 상태를 확인하세요.")
        return

    currency = data.get("currency", "KRW")
    settlement_label = data.get("settlement_label", "KRX T+2")
    active_plan = data.get("active_plan")
    budget = data.get("budget") or {}
    phase = data.get("phase")
    rem_days = data.get("remaining_trading_days")
    balance_live = bool(data.get("balance_live"))
    open_reserve_orders = data.get("open_reserve_orders") or []

    confirm_key = f"{key_prefix}_cr_confirm_action"
    confirm_plan_key = f"{key_prefix}_cr_confirm_plan_id"
    if not active_plan or st.session_state.get(confirm_plan_key) != active_plan["id"]:
        st.session_state.pop(confirm_key, None)
        st.session_state.pop(confirm_plan_key, None)

    if not balance_live:
        st.info("실시간 브로커 잔고 조회에 실패해 최근 저장된 DB 기준 추정치를 표시 중입니다.")

    # --- 1. 현재 상태 요약 ---
    if active_plan:
        status = active_plan["status"]
        target_amt = float(active_plan["target_cash_amount"])
        projected = float(budget.get("projected_cash") or 0)
        settled = float(budget.get("settled_cash") or 0)
        shortfall = float(budget.get("shortfall") or 0)
        progress = 1.0 if status == "FULFILLED" else (min(1.0, projected / target_amt) if target_amt > 0 else 0.0)

        if data.get("external_withdrawal_suspected"):
            st.warning(
                "정산 기준 현금이 목표액의 85% 미만으로 감소했습니다. 증권사에서 이미 출금을 마치셨다면 "
                "아래 **[출금 완료 / 정상 운용 복귀]** 버튼을 눌러 유보 잠금을 해제하세요."
            )
        elif status == "FULFILLED":
            st.success(f"계획 #{active_plan['id']} — {_STATUS_LABELS.get(status, status)}")
        else:
            st.info(f"계획 #{active_plan['id']} — {_STATUS_LABELS.get(status, status)}")

        st.progress(progress, text=f"진행률 {progress * 100:.1f}% ({_fmt_money(projected, currency)} / {_fmt_money(target_amt, currency)})")

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("목표 현금", _fmt_money(target_amt, currency))
        c2.metric(f"정산기준 현금 ({settlement_label})", _fmt_money(settled, currency))
        c3.metric("남은 부족액", _fmt_money(shortfall, currency))
        c4.metric(
            "매도 마감 / 출금 가능일",
            active_plan["sell_by_date"],
            delta=f"출금 {active_plan['withdraw_date']} (잔여 {rem_days}거래일)" if rem_days is not None else None,
        )

        st.caption(
            f"현재 단계: **{_PHASE_LABELS.get(phase, phase or '-')}** · "
            f"미체결 매도예정: {_fmt_money(budget.get('pending_sell_notional', 0), currency)} · "
            f"매수 가능 잉여금: {_fmt_money(budget.get('free_buy_cash', 0), currency)}"
            + (f" · 메모: {active_plan['note']}" if active_plan.get("note") else "")
        )

        if open_reserve_orders:
            order_summary = ", ".join(
                f"{o['symbol']} {int(float(o['qty']))}주({o['status']})" for o in open_reserve_orders
            )
            st.info(f"접수된 미체결 현금확보 매도 주문 {len(open_reserve_orders)}건: {order_summary}")

        a1, a2, _ = st.columns([2, 2, 4])
        if a1.button(
            "출금 완료 / 정상 운용 복귀",
            type="primary",
            disabled=(status != "FULFILLED"),
            help="목표 현금 확보 완료(FULFILLED) 상태에서만 출금 완료 처리할 수 있습니다.",
            width="stretch",
            key=f"{key_prefix}_cr_complete",
        ):
            st.session_state[confirm_key] = "complete"
            st.session_state[confirm_plan_key] = active_plan["id"]
            st.rerun()
        if a2.button("요청 취소 (잠금 해제)", width="stretch", key=f"{key_prefix}_cr_cancel"):
            st.session_state[confirm_key] = "cancel"
            st.session_state[confirm_plan_key] = active_plan["id"]
            st.rerun()

        confirm_action = st.session_state.get(confirm_key)
        if confirm_action == "cancel":
            with st.container(border=True):
                if open_reserve_orders:
                    order_lines = "\n".join(
                        f"- `{o['symbol']}` / {int(float(o['qty']))}주 / 주문번호 `{o.get('kis_order_no') or '-'}` ({o['status']})"
                        for o in open_reserve_orders
                    )
                    st.warning(
                        f"**계획 #{active_plan['id']} 취소 확인**\n\n"
                        f"아래 미체결 현금확보 매도 주문 {len(open_reserve_orders)}건에 대해 증권사 취소 요청이 함께 접수되며, "
                        f"이미 체결된 물량은 되돌릴 수 없습니다.\n\n{order_lines}"
                    )
                else:
                    st.warning(
                        f"**계획 #{active_plan['id']} 취소 확인**\n\n"
                        "미체결 현금확보 매도 주문은 없으며, 유보 현금 잠금이 해제되어 즉시 정상 자동 운용으로 복귀합니다."
                    )
                cc1, cc2, _ = st.columns([2, 2, 4])
                if cc1.button("취소 확정", type="primary", width="stretch", key=f"{key_prefix}_cr_confirm_cancel"):
                    res = api_post(f"/cash-reserve/{active_plan['id']}/cancel")
                    if res is not None:
                        manual_req = bool(res.get("manual_check_required"))
                        msg = str(res.get("message") or f"계획 #{active_plan['id']} 취소 완료")
                        if manual_req:
                            failed_items = (res.get("open_orders") or {}).get("failed") or []
                            if failed_items:
                                failed_txt = ", ".join(
                                    f"{f.get('symbol')}({f.get('order_no')}): {f.get('error')}"
                                    for f in failed_items
                                )
                                msg += f" — 수동 확인 필요: {failed_txt}"
                        st.session_state[f"{key_prefix}_cr_notice"] = {
                            "level": "warning" if manual_req else "success",
                            "text": msg,
                        }
                        st.session_state.pop(confirm_key, None)
                        st.session_state.pop(confirm_plan_key, None)
                        st.session_state.pop(f"{key_prefix}_cr_preview", None)
                        st.rerun()
                if cc2.button("돌아가기", width="stretch", key=f"{key_prefix}_cr_abort_cancel"):
                    st.session_state.pop(confirm_key, None)
                    st.session_state.pop(confirm_plan_key, None)
                    st.rerun()
        elif confirm_action == "complete":
            with st.container(border=True):
                st.info(
                    f"**계획 #{active_plan['id']} 출금 완료 확인**\n\n"
                    "증권사에서 현금 출금을 마쳤는지 확인하세요. 확정 시 유보 잠금이 해제되어 정상 자동 운용으로 복귀합니다."
                )
                cc1, cc2, _ = st.columns([2, 2, 4])
                if cc1.button("출금 완료 확정", type="primary", width="stretch", key=f"{key_prefix}_cr_confirm_complete"):
                    res = api_post(f"/cash-reserve/{active_plan['id']}/complete")
                    if res is not None:
                        st.session_state[f"{key_prefix}_cr_notice"] = {
                            "level": "success",
                            "text": str(res.get("message") or f"계획 #{active_plan['id']} 출금 완료 처리됨"),
                        }
                        st.session_state.pop(confirm_key, None)
                        st.session_state.pop(confirm_plan_key, None)
                        st.session_state.pop(f"{key_prefix}_cr_preview", None)
                        st.rerun()
                if cc2.button("돌아가기", width="stretch", key=f"{key_prefix}_cr_abort_complete"):
                    st.session_state.pop(confirm_key, None)
                    st.session_state.pop(confirm_plan_key, None)
                    st.rerun()
    else:
        total_eq = float(budget.get("total_equity") or 0)
        settled = float(budget.get("settled_cash") or 0)
        d0 = float(budget.get("d0_cash") or 0)
        c1, c2, c3 = st.columns(3)
        c1.metric("현재 총자산", _fmt_money(total_eq, currency))
        c2.metric(f"정산기준 현금 ({settlement_label})", _fmt_money(settled, currency))
        c3.metric("D+0 예수금", _fmt_money(d0, currency))
        st.caption("현재 활성화된 현금 확보 계획이 없습니다. 계좌가 정상 자동 운용 중입니다.")

    st.divider()

    # --- 2. 신규 요청 & 미리보기 ---
    st.markdown("##### 새 현금 확보 요청 및 매도 우선순위 미리보기")
    default_step = 10.0 if currency == "USD" else 10_000.0
    default_val = min(
        max(default_step, round(float(budget.get("total_equity") or 0) * 0.2, 2 if currency == "USD" else 0)),
        max(default_step, float(budget.get("total_equity") or default_step) * 0.95),
    )

    f1, f2, f3 = st.columns([2, 1, 2])
    target_input = f1.number_input(
        f"계좌 총 목표 현금 ({currency})",
        min_value=default_step,
        value=float(default_val),
        step=default_step,
        format="%.2f" if currency == "USD" else "%.0f",
        key=f"{key_prefix}_cr_target",
    )
    horizon_input = f2.number_input(
        "매도 기한 (거래일)",
        min_value=1,
        max_value=30,
        value=5,
        step=1,
        key=f"{key_prefix}_cr_horizon",
    )
    note_input = f3.text_input("메모 (선택)", placeholder="예: 생활비 / 카드대금", key=f"{key_prefix}_cr_note")

    btn1, btn2, _ = st.columns([2, 2, 4])
    if btn1.button("매도 우선순위 미리보기", width="stretch", key=f"{key_prefix}_cr_btn_preview"):
        prev = api_get(
            "/cash-reserve/preview",
            timeout=20,
            target_cash_amount=float(target_input),
            days_horizon=int(horizon_input),
        )
        if prev is not None:
            st.session_state[f"{key_prefix}_cr_preview"] = prev
    if btn2.button(
        "현금 확보 시작",
        type="primary",
        disabled=active_plan is not None,
        width="stretch",
        key=f"{key_prefix}_cr_btn_start",
    ):
        created = api_post(
            "/cash-reserve",
            json_body={
                "target_cash_amount": float(target_input),
                "days_horizon": int(horizon_input),
                "note": note_input.strip(),
            },
        )
        if created is not None:
            st.session_state.pop(f"{key_prefix}_cr_preview", None)
            st.rerun()

    preview = st.session_state.get(f"{key_prefix}_cr_preview")
    if preview:
        pb = preview.get("budget") or {}
        st.markdown(
            f"**시뮬레이션 결과**: 부족액 **{_fmt_money(pb.get('shortfall', 0), currency)}** · "
            f"매도 마감일 `{preview['sell_by_date']}` · 은행 출금 가능일 `{preview['withdraw_date']}` ({settlement_label})"
        )
        if float(pb.get("shortfall") or 0) <= 0:
            st.success("현재 정산 기준 현금이 목표 금액 이상입니다. 등록 시 추가 매도 없이 출금 전까지 재매수만 잠급니다.")
        else:
            plans = preview.get("plans_by_phase") or {}
            ptab1, ptab2, ptab3 = st.tabs(["1단계: 여유 탐색", "2단계: 균형 확보", "3단계: 마감 긴급"])
            for ptab, ph_key in ((ptab1, "OPPORTUNISTIC"), (ptab2, "BALANCED"), (ptab3, "FINAL_DEADLINE")):
                with ptab:
                    rows = plans.get(ph_key) or []
                    if not rows:
                        st.caption("이 단계의 조건을 충족하는 매도 대상 종목이 없습니다 (다음 단계로 이관).")
                    else:
                        df = pd.DataFrame(
                            [
                                {
                                    "종목": f"{r['name']} ({r['symbol']})",
                                    "우선순위": _PRIORITY_LABELS.get(r["priority_tag"], r["priority_tag"]),
                                    "매도수량": int(r["qty"]),
                                    "예상단가": _fmt_money(r["price"], currency),
                                    "예상확보액": _fmt_money(r["est_proceeds"], currency),
                                }
                                for r in rows
                            ]
                        )
                        st.dataframe(df, width="stretch", hide_index=True)

    st.divider()

    # --- 3. 체결 내역 및 과거 이력 ---
    hcol1, hcol2 = st.columns(2)
    with hcol1:
        st.markdown("##### 최근 현금화 매도 내역")
        fills = data.get("recent_fills") or []
        if not fills:
            st.caption("아직 현금 확보 매도 내역이 없습니다.")
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "종목": f["symbol"],
                            "수량": f.get("fill_qty") or f.get("qty"),
                            "단가": _fmt_money(f.get("fill_price") or 0, currency),
                            "상태": f["status"],
                            "사유": "긴급" if f["reason"] == "cash_reserve_urgent" else "분할",
                            "체결시각": _fmt_ts(f.get("filled_at")),
                        }
                        for f in fills
                    ]
                ),
                width="stretch",
                hide_index=True,
            )

    with hcol2:
        st.markdown("##### 과거 계획 이력")
        history = data.get("history") or []
        if not history:
            st.caption("저장된 현금 확보 계획 이력이 없습니다.")
        else:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "ID": h["id"],
                            "목표금액": _fmt_money(h["target_cash_amount"], h.get("currency", currency)),
                            "기한": h["sell_by_date"],
                            "상태": _STATUS_LABELS.get(h["status"], h["status"]),
                            "등록시각": _fmt_ts(h.get("created_at")),
                        }
                        for h in history
                    ]
                ),
                width="stretch",
                hide_index=True,
            )
