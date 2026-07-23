"""MeetingBridge Meeting List page — shows all ready meetings."""

from __future__ import annotations

import streamlit as st

from apps.web.services import ResourceContext, list_ready_meetings


def main() -> None:
    st.title("📋 会议列表")
    st.caption("已成功导入并持久化的会议")

    ctx: ResourceContext = st.session_state["resource_ctx"]
    meetings = list_ready_meetings(ctx.conn, lock=ctx.lock)

    if not meetings:
        st.info("还没有已导入的会议。请前往 **导入** 页面上传转写文件。")
        return

    for meeting in meetings:
        with st.container(border=True):
            col1, col2, col3, col4 = st.columns([3, 1, 1, 1])
            col1.markdown(f"**{meeting.title or '未命名会议'}**")
            col2.markdown(f"`{meeting.id[:8]}…`")
            col3.markdown(f"{meeting.started_at or '—'}")
            col4.markdown(f"**{meeting.source or '—'}**")
            st.markdown(
                f"项目: `{meeting.project_id or '无'}` · "
                f"状态: `{meeting.status}`"
            )


if __name__ == "__main__":
    main()