"""계좌 성과·복기 탭의 KRW(원) / USD($) 통화·단위 표기 정합성 단위 테스트."""
from ui import calendar_tab, common, dividend_tab, overview, replay


def test_fmt_money_krw_and_usd():
    assert common.fmt_money(12345.67, currency="USD") == "$12,345.67"
    assert common.fmt_money(-28.889, currency="USD") == "-$28.89"
    assert common.fmt_money(265.305, signed=True, currency="USD") == "+$265.31"
    assert common.fmt_money(-28.889, signed=True, currency="USD") == "-$28.89"
    assert common.fmt_money(0.0, signed=True, currency="USD") == "$0.00"

    assert common.fmt_money(590450.0, currency="KRW") == "590,450원"
    assert common.fmt_money(-23470.4, signed=True, currency="KRW") == "-23,470원"
    assert common.fmt_money(6695.0, signed=True, currency="KRW") == "+6,695원"
    assert common.fmt_money(None, currency="USD") == "-"


def test_plotly_money_helpers():
    assert common.plotly_money_hover("y", signed=True, currency="USD") == "%{y:+$,.2f}"
    assert common.plotly_money_hover("y", signed=False, currency="USD") == "%{y:$,.2f}"
    assert common.plotly_money_hover("x", signed=True, currency="KRW") == "%{x:+,.0f}원"
    assert common.plotly_money_axis_kwargs("USD") == {"tickprefix": "", "ticksuffix": "", "tickformat": "$,.2f"}
    assert common.plotly_money_axis_kwargs("KRW") == {"tickprefix": "", "ticksuffix": "원", "tickformat": ",.0f"}


def test_overview_symbol_table_and_bar_usd_vs_krw():
    usd_rows = [
        {
            "symbol": "AMZN", "market": "overseas", "qty": 2.0, "avg_local": 250.5, "last_close": 260.0,
            "value_krw": 520.0, "realized_krw": -15.06, "unrealized_krw": 19.0, "total_pnl_krw": 3.94,
            "roi": 0.015, "period_pnl_krw": 3.94, "win_rate": 0.5, "trade_count": 2, "estimated": False, "mismatch_qty": None,
        }
    ]
    df_usd, cfg_usd = overview._symbol_table(usd_rows, {}, "USD")
    assert "평가액(USD)" in df_usd.columns
    assert "평단(USD)" in df_usd.columns
    assert "종가(USD)" in df_usd.columns
    assert "누적손익(USD)" in df_usd.columns
    assert "평가액(원)" not in df_usd.columns
    assert cfg_usd["평가액(USD)"]["type_config"]["format"] == "%,.2f"
    assert cfg_usd["누적손익(USD)"]["type_config"]["format"] == "%+,.2f"

    fig_usd = overview._bar_by_symbol(usd_rows, {}, "누적손익(USD)", "USD")
    assert fig_usd.data[0].text[0] == "+$3.94"
    assert "$," in fig_usd.data[0].hovertemplate
    assert "원" not in fig_usd.data[0].hovertemplate
    assert fig_usd.layout.xaxis.tickformat == "$,.2f"

    krw_rows = [
        {
            "symbol": "005930", "market": "domestic", "qty": 10.0, "avg_local": 72000.0, "last_close": 75000.0,
            "value_krw": 750000.0, "realized_krw": 0.0, "unrealized_krw": 30000.0, "total_pnl_krw": 30000.0,
            "roi": 0.0416, "period_pnl_krw": 30000.0, "win_rate": None, "trade_count": 1, "estimated": False, "mismatch_qty": None,
        }
    ]
    df_krw, cfg_krw = overview._symbol_table(krw_rows, {"005930": "삼성전자"}, "KRW")
    assert "평가액(원)" in df_krw.columns
    assert "평단(원)" in df_krw.columns
    assert "종가(원)" in df_krw.columns
    assert cfg_krw["평단(원)"]["type_config"]["format"] == "%,.0f"
    assert cfg_krw["평가액(원)"]["type_config"]["format"] == "%,.0f"

    fig_krw = overview._bar_by_symbol(krw_rows, {"005930": "삼성전자"}, "누적손익(원)", "KRW")
    assert fig_krw.data[0].text[0] == "+30,000원"
    assert "원" in fig_krw.data[0].hovertemplate
    assert fig_krw.layout.xaxis.ticksuffix == "원"
    assert fig_krw.layout.xaxis.tickformat == ",.0f"


def test_calendar_events_currency_formatting():
    days = [{"date": "2026-12-07", "sells": 1, "buys": 0, "pnl_krw": -15.06, "estimated": False}]
    ev_usd = calendar_tab._events(days, "USD")
    assert ev_usd[0]["title"] == "-$15.06"

    days_krw = [{"date": "2026-12-07", "sells": 1, "buys": 0, "pnl_krw": 4500.0, "estimated": True}]
    ev_krw = calendar_tab._events(days_krw, "KRW")
    assert ev_krw[0]["title"] == "≈+4,500원"


def test_replay_and_dividend_charts_currency():
    prices_us = {"market": "overseas", "interval": "1d", "bars": [{"date": "2026-12-07", "close": 130.87}]}
    fig_us, _ = replay._price_chart(prices_us, [], False, False)
    assert fig_us.layout.yaxis.tickformat == "$,.2f"
    assert fig_us.layout.yaxis.title.text == "가격(USD)"
    assert "$,.2f" in fig_us.data[0].hovertemplate

    prices_kr = {"market": "domestic", "interval": "1d", "bars": [{"date": "2026-12-07", "close": 99800.0}]}
    fig_kr, _ = replay._price_chart(prices_kr, [], False, False)
    assert fig_kr.layout.yaxis.ticksuffix == "원"
    assert fig_kr.layout.yaxis.tickformat == ",.0f"
    assert fig_kr.layout.yaxis.title.text == "가격(원)"

    fig_div_usd = dividend_tab._chart_monthly([{"month": "2026-12", "net_amount_krw": 42.5}], "USD")
    assert fig_div_usd.data[0].text[0] == "$42.50"
    assert fig_div_usd.layout.yaxis.tickformat == "$,.2f"
    assert "원" not in fig_div_usd.data[0].hovertemplate

    fig_div_krw = dividend_tab._chart_monthly([{"month": "2026-12", "net_amount_krw": 50100.0}], "KRW")
    assert fig_div_krw.data[0].text[0] == "50,100원"
    assert fig_div_krw.layout.yaxis.ticksuffix == "원"
    assert fig_div_krw.layout.yaxis.tickformat == ",.0f"
