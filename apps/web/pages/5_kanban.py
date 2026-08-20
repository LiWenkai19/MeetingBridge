"""MeetingBridge Commitment Kanban — cross-meeting task board grouped by state."""

from __future__ import annotations

from datetime import UTC, datetime, time

import streamlit as st

from apps.web.services import (
    ResourceContext,
    complete_commitment,
    list_all_commitments,
    list_projects,
    update_commitment,
)


_STATE_LABELS = {
    "PENDING": ("⏳ 待处理", "#f0ad4e"),
    "DONE": ("✅ 已完成", "#5cb85c"),
    "MODIFIED": ("🔄 已变更", "#5bc0de"),
    "UNKNOWN": ("❓ 状态未知", "#d9534f"),
}


@st.dialog("编辑待办事项")
def _edit_dialog(ctx: ResourceContext, commitment) -> None:
    """弹窗编辑一条承诺的 content / owner / deadline。"""
    action = st.text_area("待办内容", value=commitment.action, height=120)
    owner = st.text_input(
        "负责人",
        value="" if commitment.owner == "unknown" else commitment.owner,
    )
    default_date = commitment.deadline.date() if commitment.deadline else None
    picked = st.date_input("截止日期", value=default_date)
    if st.button("保存", type="primary"):
        if picked:
            if commitment.deadline and commitment.deadline.date() == picked:
                deadline = commitment.deadline  # 日期未变则保留原时刻
            else:
                deadline = datetime.combine(picked, time.min, tzinfo=UTC)
        else:
            deadline = None
        update_commitment(
            ctx.conn,
            commitment_id=commitment.id,
            content=action,
            owner=owner,
            deadline=deadline,
            lock=ctx.lock,
        )
        st.toast("已更新")
        st.rerun()


def main() -> None:
    st.title("承诺看板")
    st.caption("跨会议承诺/待办追踪，按当前状态分组。每次导入新会议后自动检测更新。")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    # ── Project filter (sidebar selectbox 下拉) ──
    projects = list_projects(ctx.conn, lock=ctx.lock)
    project_ids = [p.id for p in projects]
    filter_options = ["全部", *project_ids]
    prev = st.session_state.get("kanban_project_choice", "全部")
    index = filter_options.index(prev) if prev in filter_options else 0
    choice = st.sidebar.selectbox(
        "项目筛选",
        filter_options,
        index=index,
        key="kanban_project_choice",
    )
    normalized_project = None if choice == "全部" else choice

    groupings = list_all_commitments(
        ctx.conn, lock=ctx.lock, project_id=normalized_project
    )

    # Metric row
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("待处理", len(groupings["PENDING"]))
    m2.metric("已完成", len(groupings["DONE"]))
    m3.metric("已变更", len(groupings["MODIFIED"]))
    m4.metric("状态未知", len(groupings["UNKNOWN"]))

    total = sum(len(v) for v in groupings.values())
    if total == 0:
        st.info("还没有任何承诺记录。请先导入会议。")
        return

    # Columns per state
    cols = st.columns(4)
    for col, (state, label_color) in zip(
        cols,
        [
            ("PENDING", _STATE_LABELS["PENDING"]),
            ("DONE", _STATE_LABELS["DONE"]),
            ("MODIFIED", _STATE_LABELS["MODIFIED"]),
            ("UNKNOWN", _STATE_LABELS["UNKNOWN"]),
        ],
    ):
        label, color = label_color
        entries = groupings[state]
        with col:
            st.markdown(
                f"<span style='color:{color};font-weight:bold'>{label} ({len(entries)})</span>",
                unsafe_allow_html=True,
            )
            for entry in entries:
                c = entry.commitment
                with st.container(border=True):
                    st.markdown(f"**{c.owner}**")
                    st.caption(c.action)
                    if c.deadline:
                        st.caption(f"截止: {c.deadline.strftime('%Y-%m-%d')}")
                    if c.deadline_expression:
                        st.caption(f"原文: {c.deadline_expression}")
                    st.caption(f"`{c.id[:20]}…`")
                    b1, b2 = st.columns(2)
                    if state != "DONE" and b1.button("完成", key=f"done_{c.id}", use_container_width=True):
                        complete_commitment(ctx.conn, commitment_id=c.id, lock=ctx.lock)
                        st.toast("已标记完成")
                        st.rerun()
                    if b2.button("编辑", key=f"edit_{c.id}", use_container_width=True):
                        _edit_dialog(ctx, c)


if __name__ == "__main__":
    main()
