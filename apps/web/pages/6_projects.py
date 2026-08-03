"""MeetingBridge Projects page - project list + per-project view + import-from-other-project."""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from apps.web.services import (
    ResourceContext,
    copy_meeting,
    get_project_summary,
    list_all_commitments,
    list_project_timeline,
    list_projects,
    list_ready_meetings,
)

_DETAIL_PAGE = Path(__file__).resolve().parent / "3_meeting_detail.py"


def _render_project_list(ctx: ResourceContext) -> None:
    """项目列表视图: 新建项目 + 项目卡片 grid (进入 / 从其他项目导入)."""
    st.title("项目")
    st.caption("按项目组织会议; 可从其他项目导入已有会议 (复用分析结果, 不重跑 pipeline)。")

    projects = list_projects(ctx.conn, lock=ctx.lock)

    # ── 新建项目 ──
    with st.expander("➕ 新建项目", expanded=False):
        new_name = st.text_input("项目 ID", placeholder="如 proj-q3", key="new_project_id")
        if st.button("创建", type="primary"):
            pid = new_name.strip() if new_name else ""
            if not pid:
                st.error("项目 ID 不能为空")
            else:
                # 直接进项目详情视图 (新建空项目: 用 query_params 进, 即便没会议也显示)
                st.query_params["project_id"] = pid
                st.rerun()

    if not projects:
        st.info("还没有项目。点上方「新建项目」创建, 或先去导入页导入会议时选项目。")
        return

    # ── 项目卡片 grid ──
    cols = st.columns(min(len(projects), 4))
    for i, proj in enumerate(projects):
        col = cols[i % len(cols)]
        with col:
            with st.container(border=True):
                st.markdown(f"**{proj.name}**")
                st.metric("会议数", proj.meeting_count)
                st.caption(f"`{proj.id}`")
                c1, c2 = st.columns(2)
                if c1.button("进入", key=f"enter_{proj.id}"):
                    st.query_params["project_id"] = proj.id
                    st.rerun()
                if c2.button("导入", key=f"import_{proj.id}", type="secondary"):
                    st.query_params["project_id"] = proj.id
                    st.query_params["show_import"] = "1"
                    st.rerun()


def _render_project_detail(ctx: ResourceContext, project_id: str) -> None:
    """项目详情视图: 该项目会议列表 + 从其他项目导入."""
    # 顶栏: 返回项目列表 + 标题
    if st.button("← 返回项目列表"):
        st.query_params.clear()
        st.rerun()
    st.title(f"项目: {project_id}")

    # ── 项目概况 (LLM 聚合, 导入会议后自动更新) ──────────────────
    ps = get_project_summary(ctx.conn, project_id=project_id, lock=ctx.lock)
    with st.container(border=True):
        st.subheader("📋 项目概况")
        if ps and ps.summary:
            st.caption(f"更新于: {ps.updated_at.strftime('%Y-%m-%d %H:%M') if ps.updated_at else '未知'}")
            st.markdown(ps.summary)
            if ps.tldr:
                st.markdown("**要点:**")
                for t in ps.tldr:
                    st.markdown(f"- {t}")
        else:
            st.caption("暂未生成项目概况。导入新会议后会自动生成。")

    # ── 仪表盘 ──────────────────────────────────────────────────
    meetings = list_ready_meetings(ctx.conn, lock=ctx.lock, project_id=project_id)
    commitments = list_all_commitments(ctx.conn, lock=ctx.lock, project_id=project_id)
    pending = len(commitments.get("PENDING", []))
    done = len(commitments.get("DONE", []))
    unknown = len(commitments.get("UNKNOWN", []))
    d1, d2, d3, d4 = st.columns(4)
    d1.metric("会议数", len(meetings))
    d2.metric("待办", pending)
    d3.metric("已完成", done)
    d4.metric("超期/未知", unknown)

    # ── 进度时间线 ──────────────────────────────────────────────
    events = list_project_timeline(ctx.conn, project_id=project_id, lock=ctx.lock)
    if events:
        st.subheader("📅 项目时间线")
        for e in events:
            time_str = e.event_time.strftime("%Y-%m-%d %H:%M") if e.event_time else "?"
            icon = {"meeting": "📥", "decision": "⚖️", "transition": "🔄"}.get(e.event_type, "•")
            desc = e.description if len(e.description) <= 80 else e.description[:80] + "…"
            st.caption(f"{icon} {time_str} · {desc}")

    # ── 从其他项目导入 (展开区, 或 query_params show_import=1 自动展开) ──
    auto_open = st.query_params.get("show_import") == "1"
    with st.expander("从其他项目导入", expanded=auto_open):
        # 列出所有 ready 会议, 排除当前项目
        all_meetings = list_ready_meetings(ctx.conn, lock=ctx.lock)
        others = [m for m in all_meetings if m.project_id != project_id]
        if not others:
            st.caption("其他项目暂无会议可导入。先在其他项目下导入会议。")
        else:
            options = [
                f"{(m.title or '未命名')[:24]} · {m.project_id or '无'} · {m.meeting_date or '-'}"
                for m in others
            ]
            idx = st.selectbox("选择源会议", range(len(others)), format_func=lambda i: options[i], key="import_src_idx")
            if st.button("复制到本项目", type="primary"):
                src = others[idx]
                try:
                    new_mid = copy_meeting(
                        ctx.conn,
                        ctx.chroma,
                        source_meeting_id=src.id,
                        target_project_id=project_id,
                        lock=ctx.lock,
                    )
                    st.success(f"已导入: 新会议 ID `{new_mid}`")
                    st.query_params.pop("show_import", None)
                    st.rerun()
                except Exception as exc:
                    st.error(f"导入失败: {type(exc).__name__}: {exc}")

    st.divider()

    # ── 本项目会议列表 (点击进详情) ──
    st.subheader("本项目会议")
    meetings = list_ready_meetings(ctx.conn, lock=ctx.lock, project_id=project_id)
    if not meetings:
        st.info("本项目暂无会议。可点上方「从其他项目导入」, 或去导入页直接导入新会议选本项目。")
    for meeting in meetings:
        with st.container(border=True):
            col1, col2, col3 = st.columns([4, 1, 1])
            if col1.button(meeting.title or "未命名会议", key=f"proj_open_{meeting.id}", use_container_width=True):
                st.session_state["pending_meeting_id"] = meeting.id
                st.query_params["meeting_id"] = meeting.id
                st.switch_page(str(_DETAIL_PAGE))
            col2.markdown(f"`{meeting.id[:8]}…`")
            col3.caption(f"日期: {meeting.meeting_date or '-'}")


def main() -> None:
    ctx: ResourceContext = st.session_state["resource_ctx"]
    project_id = st.query_params.get("project_id")
    if project_id:
        _render_project_detail(ctx, project_id)
    else:
        _render_project_list(ctx)


if __name__ == "__main__":
    main()
