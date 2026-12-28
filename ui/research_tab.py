"""Dashboard summaries in the selected account's own currency."""

import requests
import streamlit as st


def percent(value):
    return "—" if value is None else f"{value:.2%}"


def headline(data):
    q = data.get("quality", {})
    return f"{data['currency']} / {data['status']} / TWR {percent(q.get('twr'))} / MDD {percent(q.get('max_drawdown'))}"


def warnings(data):
    q = data.get("quality", {})
    now = data["current"]
    issues = {
        "마감 NAV 누락": len(q.get("missing_nav", [])),
        "입출금 미확인 일수": len(q.get("missing_flow_coverage", [])),
        "현재 보류": now["holds"],
        "거래 검토": now["pending_transactions"] + now["unverified_flows"],
    }
    return " / ".join(f"{label} {n}" for label, n in issues.items() if n)


@st.cache_data(ttl=60, show_spinner=False)
def _summary(port):
    try:
        response = requests.get(
            f"http://127.0.0.1:{int(port)}/analytics/data-quality", timeout=0.8
        )
        if response.ok:
            return response.json()
    except (requests.RequestException, ValueError):
        return None


def account_card(port):
    data = _summary(port)
    if data:
        st.caption(headline(data))
        if data.get("end"):
            st.caption(f"{data['end']} 기준")
        if issues := warnings(data):
            st.warning(issues)


def render(get):
    data = get("/analytics/data-quality", ttl=60, timeout=3)
    if not data:
        return
    with st.expander("계좌 성과와 Shadow 연구", expanded=True):
        st.markdown(headline(data))
        if issues := warnings(data):
            st.warning(issues)
        if data["status"] == "NO_REPORT":
            st.caption("scripts/research.py 실행 후 계좌별 결과가 표시됩니다.")
            return
        st.caption(
            f"{data['start']} ~ {data['end']} / Benchmark {data['benchmark']} / {data['run_id'][:12]}"
        )
        q = data["quality"]
        c = data["coverage"]
        columns = st.columns(3)
        columns[0].metric(
            f"Net P&L ({data['currency']})",
            f"{q['net_pnl']:,.2f}" if q["net_pnl"] is not None else "—",
        )
        columns[1].metric("마감 후 후보 관측", c["after_close_rows"])
        columns[2].metric(
            "AI 전후 기록", f"{c['paired_decisions']} / {c['decision_count']}"
        )
        for key in ("factors", "models", "attribution"):
            saved = get("/research/" + key, ttl=60, timeout=3) or {}
            if saved.get("run_id") != data["run_id"]:
                continue
            result = saved[key]
            if key == "attribution":
                st.caption(
                    f"Shadow / {result['status']} / {result.get('sessions', 0)} sessions"
                )
                result = [
                    {"path": path, **r} for path, r in result.get("paths", {}).items()
                ]
            elif key == "factors" and not result:
                st.caption("Factor IC 계산에 필요한 시점별 표본 수집 중")
            if result:
                st.dataframe(
                    [
                        {
                            k: v
                            for k, v in row.items()
                            if not isinstance(v, (list, dict))
                        }
                        for row in result
                    ],
                    hide_index=True,
                )
