"""MeetingBridge Commitment Kanban — cross-meeting task board grouped by state."""

from __future__ import annotations

import streamlit as st

from apps.web.services import ResourceContext, list_all_commitments


_STATE_LABELS = {
    "PENDING": ("⏳ 待处理", "#f0ad4e"),
    "DONE": ("✅ 已完成", "#5cb85c"),
    "MODIFIED": ("🔄 已变更", "#5bc0de"),
    "UNKNOWN": ("❓ 状态未知", "#d9534f"),
}


def main() -> None:
    st.title("承诺看板")
    st.caption("跨会议承诺/待办追踪，按当前状态分组。每次导入新会议后自动检测更新。")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    # ── Project filter ──
    project_id = st.sidebar.text_input(
        "项目 ID（可选）",
        placeholder="限定项目范围",
        key="kanban_project_id",
    )
    normalized_project = project_id.strip() if project_id else None
    if normalized_project == "":
        normalized_project = None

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


if __name__ == "__main__":
    main()
