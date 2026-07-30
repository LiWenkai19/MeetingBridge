"""MeetingBridge Meeting Detail page — shows one meeting's persisted data."""

from __future__ import annotations

import streamlit as st

from apps.web.services import (
    ResourceContext,
    copy_meeting,
    get_meeting_detail,
    list_projects,
)


def main() -> None:
    st.title("会议详情")
    st.caption("从本地数据库读取的已持久化数据")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    meeting_id = st.query_params.get("meeting_id")
    if not meeting_id:
        meeting_id = st.text_input("会议 ID", placeholder="输入 16 位 meeting_id")
        if not meeting_id:
            st.info("输入 meeting_id，或在导入页面完成导入后自动填入。")
            return

    detail = get_meeting_detail(ctx.conn, meeting_id, lock=ctx.lock)
    if detail is None:
        st.warning(f"未找到 `{meeting_id}` 对应的会议，或会议尚未就绪。请先导入。")
        return

    rec = detail.record
    st.markdown(f"## {rec.title or '未命名会议'}")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("会议 ID", rec.id[:8] + "…")
    m2.metric("状态", rec.status)
    m3.metric("发言条数", len(detail.utterances))
    m4.metric("决议", len(detail.decisions))

    # ── 复制到其他项目 (复用 LLM 结果 + 向量, 不跑 pipeline) ──
    with st.expander("复制到其他项目", expanded=False):
        existing = list_projects(ctx.conn, lock=ctx.lock)
        other_projects = [p.id for p in existing if p.id != rec.project_id]
        if not other_projects:
            st.caption("暂无其他项目可复制。先去导入页新建项目。")
        else:
            target = st.selectbox("目标项目", other_projects, key="copy_target_project")
            if st.button("复制", type="secondary"):
                try:
                    new_mid = copy_meeting(
                        ctx.conn,
                        ctx.chroma,
                        source_meeting_id=meeting_id,
                        target_project_id=target,
                        lock=ctx.lock,
                    )
                    st.success(f"已复制到项目 `{target}`，新会议 ID: `{new_mid}`")
                except Exception as exc:
                    st.error(f"复制失败: {type(exc).__name__}: {exc}")

    tab1, tab2, tab3 = st.tabs(["转写", "决议", "承诺"])
    with tab1:
        for u in detail.utterances:
            st.markdown(
                f"`{u.utterance_id}` **{u.speaker.display_name}**: {u.text}"
            )
    with tab2:
        for d in detail.decisions:
            with st.container(border=True):
                st.markdown(f"**{d.statement}**")
                st.caption(
                    f"类型: `{d.decision_type}` · 置信: {d.confidence:.2f} · "
                    f"做出方: {', '.join(d.made_by)}"
                )
    with tab3:
        for c in detail.commitments:
            with st.container(border=True):
                cmt = c.commitment
                st.markdown(f"**{cmt.owner}** → {cmt.action}")
                st.caption(
                    f"截止: {cmt.deadline or '未指定'} · 置信: {cmt.confidence:.2f}"
                )

    # ── 底部全局摘要 (架构 §4.7 line 448) ──
    st.divider()
    if detail.tldr:
        st.subheader("TL;DR")
        for item in detail.tldr:
            st.markdown(f"- {item}")
    if detail.meeting_summary:
        st.subheader("全文摘要")
        st.markdown(detail.meeting_summary)
    elif not detail.tldr:
        st.caption("旧数据未保存摘要（Pass4 尚未持久化时产生的记录）。")


if __name__ == "__main__":
    main()