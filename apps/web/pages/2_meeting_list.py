"""MeetingBridge Meeting List page — shows all ready meetings and recovery options."""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from apps.web.services import (
    ResourceContext,
    delete_meeting,
    list_projects,
    list_ready_meetings,
    list_stuck_meetings,
    reset_meeting,
)

_ALL = "全部"
_DETAIL_PAGE = Path(__file__).resolve().parent / "3_meeting_detail.py"


def main() -> None:
    st.title("会议列表")
    st.caption("已成功导入并持久化的会议")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    # ── 项目概览区 (顶部) ──────────────────────────────────────
    # 卡片 grid 展示所有项目 + ready 会议数; 点击筛选按钮 -> 设 sidebar filter。
    projects = list_projects(ctx.conn, lock=ctx.lock)
    project_ids = [p.id for p in projects]
    if projects:
        st.subheader("项目概览")
        cols = st.columns(min(len(projects), 4))
        for i, proj in enumerate(projects):
            col = cols[i % len(cols)]
            with col:
                with st.container(border=True):
                    st.markdown(f"**{proj.name}**")
                    st.metric("会议数", proj.meeting_count)
                    st.caption(f"`{proj.id}`")
                    if st.button("筛选", key=f"proj_filter_{proj.id}"):
                        st.session_state["meeting_list_project_choice"] = proj.id
                        st.rerun()
        st.divider()

    # ── Project filter (sidebar selectbox, 与卡片联动) ──
    filter_options = [_ALL, *project_ids]
    prev_choice = st.session_state.get("meeting_list_project_choice", _ALL)
    index = filter_options.index(prev_choice) if prev_choice in filter_options else 0
    choice = st.sidebar.selectbox(
        "项目筛选",
        filter_options,
        index=index,
        key="meeting_list_project_choice",
    )
    normalized_project = None if choice == _ALL else choice

    # ── Ready meetings ──
    meetings = list_ready_meetings(
        ctx.conn, lock=ctx.lock, project_id=normalized_project
    )

    if not meetings:
        st.info("还没有已导入的会议，请前往导入页面上传转写文件。")

    for meeting in meetings:
        with st.container(border=True):
            col1, col2, col3, col4, col5 = st.columns([3, 1, 1, 1, 1])
            if col1.button(meeting.title or "未命名会议", key=f"open_{meeting.id}", use_container_width=True):
                st.session_state["pending_meeting_id"] = meeting.id
                st.query_params["meeting_id"] = meeting.id
                st.switch_page(str(_DETAIL_PAGE))
            col2.markdown(f"`{meeting.id[:8]}…`")
            col3.caption(f"日期: {meeting.meeting_date or '—'}")
            col4.caption(f"来源: {meeting.source or '—'}")
            with col5.popover("删除", help="删除该会议（不可恢复）"):
                st.write("删除后不可恢复：将删除该会议的全部转写、决议、承诺与索引。")
                if st.button("确认删除", key=f"confirm_del_{meeting.id}", type="primary"):
                    if delete_meeting(ctx.conn, ctx.chroma, meeting.id, lock=ctx.lock):
                        st.toast(f"已删除会议 `{meeting.id[:8]}…`")
                        st.rerun()
                    else:
                        st.toast("删除失败，请刷新后重试")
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