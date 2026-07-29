"""MeetingBridge Meeting List page — shows all ready meetings and recovery options."""

from __future__ import annotations

import streamlit as st

from apps.web.services import (
    ResourceContext,
    list_ready_meetings,
    list_stuck_meetings,
    reset_meeting,
)


def main() -> None:
    st.title("会议列表")
    st.caption("已成功导入并持久化的会议")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    # ── Project filter ──
    project_id = st.sidebar.text_input(
        "项目 ID（可选）",
        placeholder="限定项目范围",
        key="meeting_list_project_id",
    )
    normalized_project = project_id.strip() if project_id else None
    if normalized_project == "":
        normalized_project = None

    # ── Ready meetings ──
    meetings = list_ready_meetings(
        ctx.conn, lock=ctx.lock, project_id=normalized_project
    )

    if not meetings:
        st.info("还没有已导入的会议，请前往导入页面上传转写文件。")

    for meeting in meetings:
        with st.container(border=True):
            col1, col2, col3, col4 = st.columns([3, 1, 1, 1])
            col1.markdown(f"**{meeting.title or '未命名会议'}**")
            col2.markdown(f"`{meeting.id[:8]}…`")
            col3.caption(f"日期: {meeting.meeting_date or '—'}")
            col4.caption(f"来源: {meeting.source or '—'}")
            st.caption(
                f"项目: `{meeting.project_id or '无'}` · "
                f"状态: `{meeting.status}`"
            )

    # ── Recovery: stuck meetings ──
    stuck = list_stuck_meetings(ctx.conn, lock=ctx.lock)
    if stuck:
        st.divider()
        st.subheader("需要恢复的会议")
        st.caption("这些会议在持久化过程中出现了异常，可以重置后重新导入。")

        for meeting in stuck:
            with st.container(border=True):
                col1, col2 = st.columns([4, 1])
                col1.markdown(f"**{meeting.title or '未命名会议'}**")
                col1.caption(
                    f"`{meeting.id[:8]}…` · "
                    f"状态: `{meeting.status}` · "
                    f"来源: {meeting.source or '—'}"
                )
                if col2.button("重置", key=f"reset_{meeting.id}", type="secondary"):
                    ok = reset_meeting(
                        ctx.conn,
                        ctx.chroma,
                        meeting.id,
                        lock=ctx.lock,
                    )
                    if ok:
                        st.toast(f"已重置 `{meeting.id[:8]}…`，可以重新导入。")
                        st.rerun()
                    else:
                        st.toast("重置失败，请刷新后重试。")


if __name__ == "__main__":
    main()