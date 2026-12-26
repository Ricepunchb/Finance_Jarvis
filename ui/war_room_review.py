"""Display-only account insights. Loaded from each profile's own dashboard."""
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from core.config import settings
from core.war_room.review import load_review


def render_review():
    review = load_review()
    if not review:
        return None
    if review.get("unavailable"):
        st.caption(review["unavailable"])
        return None
    stamp = datetime.fromtimestamp(review["created_at"], ZoneInfo("Asia/Seoul"))
    with st.container(border=True):
        st.markdown(f"**미래전략실 / {settings.PROFILE_DISPLAY_NAME}**")
        st.caption(f"{stamp:%m/%d %H:%M} KST 브리핑 기준 / 목표 비중 검토 전용")
        active = f"승인 #{review['approved_id']} 전후" if review.get("approved_id") else "현재 목표"
        for title, data in [(active, review), (f"제안 #{review.get('event_id')}", review.get("proposal"))]:
            if not data:
                continue
            if data["summary"]:
                st.write(f"{title} / {data['summary']}")
            for warning in data["warnings"]:
                st.warning(f"{title} / {warning}")
    return review["policy"]
