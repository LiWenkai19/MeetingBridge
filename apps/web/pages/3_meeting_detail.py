"""MeetingBridge Meeting Detail page — shows one meeting's persisted data."""

from __future__ import annotations

import streamlit as st

from apps.web.services import ResourceContext, get_meeting_detail


def main() -> None:
    st.title("📄 会议详情")
    st.caption("从 SQLite 读取的已持久化数据")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    meeting_id = st.query_params.get("meeting_id")
    if not meeting_id:
        meeting_id = st.text_input("meeting_id", placeholder="输入 16 位 hex meeting_id")
        if not meeting_id:
            st.info("输入 meeting_id 或在 **导入** 页面完成导入后自动跳转。")
            return

    detail = get_meeting_detail(ctx.conn, meeting_id, lock=ctx.lock)
    if detail is None:
        st.warning(f"未找到 `{meeting_id}` 或会议未就绪。请先导入。")
        return

    rec = detail.record
    st.markdown(f"## {rec.title or '未命名会议'}")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("meeting_id", rec.id[:8] + "…")
    m2.metric("状态", rec.status)
    m3.metric("转写条数", len(detail.utterances))
    m4.metric("决议", len(detail.decisions))

    tab1, tab2, tab3 = st.tabs(["📝 转写", "✅ 决议", "🎯 承诺"])
    with tab1:
        for u in detail.utterances:
            st.markdown(
                f"`{u.utterance_id}` **{u.speaker.display_name}**: {u.text}"
            )
    with tab2:
        for d in detail.decisions:
            with st.container(border=True):
                st.markdown(f"**{d.statement}**")
                st.markdown(
                    f"类型: `{d.decision_type}` · 置信: {d.confidence:.2f} · "
                    f"决策方: {', '.join(d.made_by)}"
                )
    with tab3:
        for c in detail.commitments:
            with st.container(border=True):
                st.markdown(f"**{c.owner}** → {c.action}")
                st.markdown(
                    f"Deadline: {c.deadline or '未指定'} · 置信: {c.confidence:.2f}"
                )


if __name__ == "__main__":
    main()