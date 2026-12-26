# pages/5_전략_백테스트.py
"""전략 백테스트 전용 페이지 — 국내 스윙 전략과 미국장 Core/SGOV, 기존 3-Sleeve, Dual-Sortino 전략을 과거 데이터로 시뮬레이션한다."""
import importlib
import streamlit as st

from core.config import settings
from ui import backtest_tab
from ui.common import API_BASE, api_get, cached_get, clear_cache

importlib.reload(backtest_tab)

is_meritz = getattr(settings, "BROKER", "kis").lower() == "meritz"
account_no = getattr(settings, "MERITZ_ACCOUNT_NO", "") if is_meritz else settings.KIS_ACCOUNT_NO

st.set_page_config(layout="wide", page_title="Finance Jarvis 전략 백테스트")
st.markdown(
    """
    <style>
    .block-container { max-width: 1300px; }
    div[data-testid="stMetric"] { border: 1px solid rgba(128,128,128,0.25); border-radius: 10px; padding: 10px 14px; }
    </style>
    """,
    unsafe_allow_html=True,
)

with st.sidebar:
    st.title("전략 백테스트")
    st.caption(f"**{settings.PROFILE_DISPLAY_NAME}** (`{account_no}`)")
    st.caption("과거 데이터 기반 전략 시뮬레이션 및 벤치마크 비교")
    if st.button("캐시 초기화", width="stretch"):
        clear_cache()
        st.rerun()
    st.divider()
    st.caption(f"API: {API_BASE}")

if api_get("/engine/status", timeout=5) is None:
    st.error(
        "제어 플레인(FastAPI)에 연결할 수 없습니다. "
        f"`uv run uvicorn api.main:app --port {settings.API_PORT}` 이 실행 중인지 확인하세요."
    )
    st.stop()

names = cached_get("/portfolio/symbol-names", ttl=3600, timeout=60) or {}

st.title("전략 백테스트")
backtest_tab.render(names)
