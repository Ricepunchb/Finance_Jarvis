# ui/overview.py
"""성과 오버뷰 — 같은 수익률을 종목축 / 날짜축 / 종목×날짜 히트맵 세 가지로 본다."""
import math
from typing import Any, Dict, List, Optional

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from ui import theme
from ui.common import (
    account_currency,
    currency_display_label,
    currency_unit,
    fmt_money,
    fmt_pct,
    number_col_money_format,
    plotly_money_axis_kwargs,
    plotly_money_hover,
    symbol_label,
)

VIEWS = ["종목별", "날짜별", "종목×날짜"]


def _kpis(k: Dict[str, Any], currency: str) -> None:
    cur_lbl = currency_display_label(currency)
    r1 = st.columns(4)
    r1[0].metric("보유 평가액", fmt_money(k["holdings_value_krw"], currency=currency), help=f"보유 수량 × 최신 종가 ({cur_lbl} 기준)")
    r1[1].metric("누적 손익", fmt_money(k["total_pnl_krw"], signed=True, currency=currency), help=f"실현손익 + 평가손익 (원가 기준 · {cur_lbl})")
    r1[2].metric("실현 손익", fmt_money(k["realized_krw"], signed=True, currency=currency), help=f"매도 시점 확정 손익 (이동평균단가 · {cur_lbl})")
    r1[3].metric("평가 손익", fmt_money(k["unrealized_krw"], signed=True, currency=currency), help=f"현재 보유분의 미실현 손익 ({cur_lbl})")
    r2 = st.columns(4)
    r2[0].metric(
        "기간 손익",
        fmt_money(k["period_pnl_krw"], signed=True, currency=currency),
        help=f"선택 기간의 일별 평가손익 합 ({cur_lbl} 기준)",
    )
    r2[1].metric("기간 수익률", fmt_pct(k["period_return"], signed=True), help="일수익률을 이어 붙인 값")
    r2[2].metric("최대 낙폭(MDD)", fmt_pct(k["max_drawdown"]), help="기간 내 고점 대비 최대 하락")
    win = k["win_rate"]
    r2[3].metric("매도 승률", fmt_pct(win, digits=0) if win is not None else "-", help=f"청산 {k['sell_count']}건 기준")


def _bar_by_symbol(rows: List[Dict[str, Any]], names: Dict[str, str], metric: str, currency: str) -> go.Figure:
    colors = theme.gain_loss()
    unit = currency_unit(currency)
    key, is_pct = {
        f"누적손익({unit})": ("total_pnl_krw", False),
        "수익률(ROI)": ("roi", True),
        f"기간손익({unit})": ("period_pnl_krw", False),
    }[metric]
    data = sorted((r for r in rows if r.get(key) is not None), key=lambda r: r[key])
    values = [r[key] * (100 if is_pct else 1) for r in data]
    hover_val = "%{x:+.2f}%" if is_pct else plotly_money_hover("x", signed=True, currency=currency)
    fig = go.Figure(go.Bar(
        x=values, y=[symbol_label(r["symbol"], names) for r in data], orientation="h",
        marker=dict(color=[colors["gain"] if v >= 0 else colors["loss"] for v in values]),
        text=[f"{v:+.2f}%" if is_pct else fmt_money(v, signed=True, currency=currency) for v in values],
        textposition="outside", cliponaxis=False,
        hovertemplate=f"%{{y}}<br>{hover_val}<extra></extra>",
    ))
    fig.update_layout(bargap=0.45)
    if is_pct:
        fig.update_xaxes(tickprefix="", ticksuffix="%", tickformat=None)
    else:
        fig.update_xaxes(**plotly_money_axis_kwargs(currency))
    # 종목코드("000660")를 Plotly가 숫자 축으로 오인하지 않도록 카테고리로 고정
    fig.update_yaxes(type="category", showgrid=False, zeroline=False)
    fig.update_xaxes(showgrid=True, gridcolor=theme.tokens()["grid"], zeroline=True, zerolinecolor=theme.tokens()["axis"])
    return theme.style(fig, height=max(220, 44 * len(data) + 60), legend=False)


def _clean_num(val: Any) -> Optional[float]:
    if val in (None, "-", ""):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _price_col_meta(rows: List[Dict[str, Any]], currency: str) -> tuple[str, str, str]:
    """종목 표의 평단/종가 컬럼명과 숫자 포맷을 계좌 통화·시장 구성에 맞춰 반환한다."""
    if currency == "USD":
        return "평단(USD)", "종가(USD)", "%,.2f"
    has_overseas = any(r.get("market") == "overseas" for r in rows)
    if has_overseas:
        return "평단(현지)", "종가(현지)", "%,.2f"
    return "평단(원)", "종가(원)", "%,.0f"


def _symbol_table(rows: List[Dict[str, Any]], names: Dict[str, str], currency: str) -> tuple[pd.DataFrame, Dict[str, Any]]:
    unit = currency_unit(currency)
    avg_col, close_col, price_fmt = _price_col_meta(rows, currency)
    val_col = f"평가액({unit})"
    real_col = f"실현손익({unit})"
    unreal_col = f"평가손익({unit})"
    total_col = f"누적손익({unit})"
    period_col = f"기간손익({unit})"

    out = []
    for r in rows:
        notes = []
        if r["estimated"]:
            notes.append("추정 포함")
        if r.get("mismatch_qty"):
            notes.append(f"잔고 불일치({r['mismatch_qty']:g}주)")
        out.append({
            "종목": symbol_label(r["symbol"], names),
            "시장": "해외(USD)" if r["market"] == "overseas" else "국내(KRW)",
            "수량": _clean_num(r.get("qty")),
            avg_col: _clean_num(r.get("avg_local")),
            close_col: _clean_num(r.get("last_close")),
            val_col: _clean_num(r.get("value_krw")),
            real_col: _clean_num(r.get("realized_krw")),
            unreal_col: _clean_num(r.get("unrealized_krw")),
            total_col: _clean_num(r.get("total_pnl_krw")),
            "ROI": (float(r["roi"]) * 100) if r.get("roi") is not None else None,
            period_col: _clean_num(r.get("period_pnl_krw")),
            "승률": (float(r["win_rate"]) * 100) if r.get("win_rate") is not None else None,
            "거래": r.get("trade_count", 0),
            "비고": ", ".join(notes),
        })
    unsigned_fmt = number_col_money_format(signed=False, currency=currency)
    signed_fmt = number_col_money_format(signed=True, currency=currency)
    col_cfg = {
        "수량": st.column_config.NumberColumn(format="%g"),
        avg_col: st.column_config.NumberColumn(format=price_fmt),
        close_col: st.column_config.NumberColumn(format=price_fmt),
        val_col: st.column_config.NumberColumn(format=unsigned_fmt),
        real_col: st.column_config.NumberColumn(format=signed_fmt),
        unreal_col: st.column_config.NumberColumn(format=signed_fmt),
        total_col: st.column_config.NumberColumn(format=signed_fmt),
        "ROI": st.column_config.NumberColumn(format="%+.2f%%"),
        period_col: st.column_config.NumberColumn(format=signed_fmt),
        "승률": st.column_config.NumberColumn(format="%.0f%%"),
    }
    return pd.DataFrame(out), col_cfg


def _render_by_symbol(data: Dict[str, Any], names: Dict[str, str], currency: str) -> None:
    rows = data["symbols"]
    if not rows:
        st.caption("아직 체결 이력이나 보유 종목이 없습니다.")
        return
    unit = currency_unit(currency)
    metric = st.radio("지표", [f"누적손익({unit})", "수익률(ROI)", f"기간손익({unit})"], horizontal=True, key="ov_symbol_metric")
    st.plotly_chart(_bar_by_symbol(rows, names, metric, currency), width="stretch")
    df, col_cfg = _symbol_table(rows, names, currency)
    st.dataframe(df, width="stretch", hide_index=True, column_config=col_cfg)
    st.caption(
        f"모든 평가·손익 금액은 {currency_display_label(currency)} 기준입니다. "
        "누적손익은 매수 원가 기준(실현+평가), 기간손익은 선택 기간의 일별 평가손익 합이라 두 값은 다를 수 있습니다."
    )


def _render_by_date(data: Dict[str, Any], currency: str) -> None:
    daily = data["daily"]
    if not daily:
        st.caption("선택 기간에 표시할 일별 데이터가 없습니다.")
        return
    unit = currency_unit(currency)
    colors = theme.gain_loss()
    dates = [d["date"] for d in daily]
    axis_kw = plotly_money_axis_kwargs(currency)

    st.markdown(f"##### 일별 평가손익 ({unit})")
    pnl = [d["pnl_krw"] for d in daily]
    fig = go.Figure(go.Bar(
        x=dates, y=pnl, marker=dict(color=[colors["gain"] if v >= 0 else colors["loss"] for v in pnl]),
        hovertemplate=f"%{{x}}<br>{plotly_money_hover('y', signed=True, currency=currency)}<extra></extra>",
    ))
    fig.update_layout(bargap=0.4)
    fig.update_xaxes(type="category", tickangle=-45)
    fig.update_yaxes(**axis_kw)
    st.plotly_chart(theme.style(fig, height=280, legend=False), width="stretch")

    st.markdown("##### 누적 수익률과 낙폭")
    fig2 = go.Figure()
    fig2.add_trace(go.Scatter(
        x=dates, y=[d["cum_ret"] * 100 for d in daily], mode="lines", name="누적 수익률", line=dict(color=theme.tokens()["text2"], width=2),
        hovertemplate="%{x}<br>누적 %{y:+.2f}%<extra></extra>",
    ))
    fig2.add_trace(go.Scatter(
        x=dates, y=[d["drawdown"] * 100 for d in daily], mode="lines", name="고점 대비 낙폭",
        line=dict(color=theme.tokens()["muted"], width=1.5, dash="dot"),
        hovertemplate="%{x}<br>낙폭 %{y:.2f}%<extra></extra>",
    ))
    fig2.update_xaxes(type="category", tickangle=-45)
    fig2.update_yaxes(ticksuffix="%")
    st.plotly_chart(theme.style(fig2, height=300, hovermode="x unified"), width="stretch")

    equity = data.get("equity") or []
    if len(equity) >= 2:
        with st.expander(f"계좌 총자산 추이 ({unit} · 엔진 기록, 참고용)"):
            fig3 = go.Figure(go.Scatter(
                x=[e["date"] for e in equity], y=[e["equity_krw"] for e in equity], mode="lines+markers", name="총자산",
                line=dict(color=theme.tokens()["text2"], width=2), marker=dict(size=6),
                hovertemplate=f"%{{x}}<br>{plotly_money_hover('y', signed=False, currency=currency)}<extra></extra>",
            ))
            fig3.update_xaxes(type="category")
            fig3.update_yaxes(**axis_kw, rangemode="normal")
            st.plotly_chart(theme.style(fig3, height=240, legend=False), width="stretch")
            st.caption("입출금은 추적되지 않아 입출금이 있으면 손익과 다를 수 있습니다.")

    pnl_col = f"평가손익({unit})"
    cum_col = f"누적손익({unit})"
    signed_fmt = number_col_money_format(signed=True, currency=currency)
    with st.expander("표로 보기"):
        st.dataframe(pd.DataFrame([{
            "날짜": d["date"], pnl_col: d["pnl_krw"], "일수익률(%)": (d["ret"] * 100) if d["ret"] is not None else None,
            cum_col: d["cum_pnl_krw"], "누적수익률(%)": d["cum_ret"] * 100, "낙폭(%)": d["drawdown"] * 100,
        } for d in daily]), width="stretch", hide_index=True, column_config={
            pnl_col: st.column_config.NumberColumn(format=signed_fmt),
            "일수익률(%)": st.column_config.NumberColumn(format="%+.2f"),
            cum_col: st.column_config.NumberColumn(format=signed_fmt),
            "누적수익률(%)": st.column_config.NumberColumn(format="%+.2f"),
            "낙폭(%)": st.column_config.NumberColumn(format="%.2f"),
        })


def _render_heatmap(data: Dict[str, Any], names: Dict[str, str], currency: str) -> None:
    matrix = data["matrix"]
    if not matrix:
        st.caption("선택 기간에 표시할 종목×날짜 데이터가 없습니다.")
        return
    unit = currency_unit(currency)
    metric = st.radio("값", ["일수익률(%)", f"평가손익({unit})"], horizontal=True, key="ov_heat_metric")
    use_ret = metric.startswith("일수익률")
    df = pd.DataFrame(matrix)
    df["val"] = df["ret"] * 100 if use_ret else df["pnl_krw"]
    # 보유가 없던 날(수량 0, 손익 0)은 빈 칸으로 둔다
    df.loc[(df["qty"].abs() < 1e-9) & (df["pnl_krw"].abs() < 1e-9), "val"] = float("nan")
    dates = sorted(df["date"].unique())
    order = df.groupby("symbol")["pnl_krw"].sum().sort_values(ascending=False).index.tolist()
    z = df.pivot(index="symbol", columns="date", values="val").reindex(index=order, columns=dates)
    pnl_p = df.pivot(index="symbol", columns="date", values="pnl_krw").reindex(index=order, columns=dates)
    close_p = df.pivot(index="symbol", columns="date", values="close").reindex(index=order, columns=dates)
    qty_p = df.pivot(index="symbol", columns="date", values="qty").reindex(index=order, columns=dates)

    finite = [abs(v) for v in z.to_numpy().flatten() if isinstance(v, float) and not math.isnan(v)]
    bound = max(finite) if finite else 1.0
    labels = [symbol_label(s, names) for s in order]
    custom = [[[pnl_p.iloc[i, j], close_p.iloc[i, j], qty_p.iloc[i, j]] for j in range(len(dates))] for i in range(len(order))]
    show_text = len(order) * len(dates) <= 120
    if use_ret:
        fmt = "{:+.1f}"
    elif currency == "USD":
        fmt = "{:+,.2f}"
    else:
        fmt = "{:+,.0f}"
    text = [[("" if (isinstance(v, float) and math.isnan(v)) else fmt.format(v)) for v in row] for row in z.to_numpy()] if show_text else None

    cb_cfg: Dict[str, Any] = dict(title=dict(text="%" if use_ret else unit), thickness=10, len=0.8)
    if not use_ret:
        cb_cfg.update(plotly_money_axis_kwargs(currency))

    has_overseas = any(r.get("market") == "overseas" for r in data.get("symbols") or [])
    if currency == "USD":
        close_hover = "종가 %{customdata[1]:$,.2f}"
    elif has_overseas:
        close_hover = "종가 %{customdata[1]:,.2f}"
    else:
        close_hover = "종가 %{customdata[1]:,.0f}원"

    pnl_hover_z = plotly_money_hover("z", signed=True, currency=currency)
    pnl_hover_c = plotly_money_hover("customdata[0]", signed=True, currency=currency)
    fig = go.Figure(go.Heatmap(
        z=z.to_numpy(), x=dates, y=labels, zmid=0, zmin=-bound, zmax=bound, colorscale=theme.diverging_colorscale(),
        xgap=2, ygap=2, customdata=custom, text=text, texttemplate="%{text}" if show_text else None,
        textfont=dict(size=11), hoverongaps=False,
        colorbar=cb_cfg,
        hovertemplate="%{y}<br>%{x}<br>" + ("수익률 %{z:+.2f}%" if use_ret else f"손익 {pnl_hover_z}")
                      + f"<br>손익 {pnl_hover_c} · {close_hover} · 보유 %{{customdata[2]:g}}주<extra></extra>",
    ))
    fig.update_xaxes(type="category", tickangle=-45, side="bottom")
    fig.update_yaxes(type="category", autorange="reversed", showgrid=False, zeroline=False)
    st.plotly_chart(theme.style(fig, height=max(240, 46 * len(order) + 120), legend=False), width="stretch")
    st.caption(
        f"행은 기간 손익 큰 순, 색은 0을 중립(회색)으로 한 양/음 대칭 척도입니다. "
        f"금액 단위는 {currency_display_label(currency)}이며 빈 칸은 보유하지 않은 날입니다."
    )

    totals = df.groupby("symbol")["pnl_krw"].sum().reindex(order)
    tot_col = f"기간 평가손익({unit})"
    with st.expander("종목별 기간 합계 · 표로 보기"):
        st.dataframe(
            pd.DataFrame({"종목": labels, tot_col: totals.to_numpy()}),
            width="stretch",
            hide_index=True,
            column_config={tot_col: st.column_config.NumberColumn(format=number_col_money_format(signed=True, currency=currency))},
        )


def render(data: Dict[str, Any], names: Dict[str, str]) -> None:
    currency = account_currency(data)
    dq = data.get("data_quality") or {}
    if dq.get("status") and dq.get("status") != "CONFIRMED":
        reasons_txt = ", ".join(dq.get("reasons") or [])
        st.warning(
            f"**[잠정 · PROVISIONAL]** 양방향 원장 대조/기초 잔고 검증 미완료 구간입니다 "
            f"(확정 수익률 표시 및 전략 학습·자동 승격 제외): {reasons_txt}"
        )
    elif dq.get("status") == "CONFIRMED":
        st.success("**[확정 · CONFIRMED]** 양방향 원장 대조 및 기초 명세 검증 통과 구간")
    for w in data.get("warnings", []):
        st.warning(w)
    _kpis(data["kpis"], currency)
    rng = data["range"]
    has_overseas = any(r.get("market") == "overseas" for r in data.get("symbols") or [])
    if currency == "USD":
        basis_note = "미국 현지 거래일 · USD($) 기준"
    elif has_overseas:
        basis_note = "국내 KST · 해외 미국 현지 거래일 (원화 환산)"
    else:
        basis_note = "국내 거래일 · 원화(KRW) 기준"
    st.caption(
        f"기간 {rng['start']} ~ {rng['end']} (엔진 기록 시작 {rng.get('data_start') or '-'}) · "
        f"{basis_note} · 수수료·세금 미반영 · 추정치는 '추정 포함'으로 표시"
    )
    view = st.segmented_control("보기", VIEWS, default=VIEWS[0], key="ov_view") or VIEWS[0]
    if view == "종목별":
        _render_by_symbol(data, names, currency)
    elif view == "날짜별":
        _render_by_date(data, currency)
    else:
        _render_heatmap(data, names, currency)
