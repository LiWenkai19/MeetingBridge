"""MeetingBridge Projects page - project list + per-project view + import-from-other-project."""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from apps.web.services import (
    ResourceContext,
    copy_meeting,
    create_project,
    get_project_summary,
    list_all_commitments,
    list_project_timeline,
    list_projects,
    list_ready_meetings,
)

_DETAIL_PAGE = Path(__file__).resolve().parent / "3_meeting_detail.py"


def _escape(s: str) -> str:
    """转义 SVG/HTML 特殊字符 (防注入 + tooltip 正确显示)."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _short(s: str, n: int = 16) -> str:
    """截断到 n 字, 超长加 …。"""
    s = s.strip()
    return s if len(s) <= n else s[:n] + "…"


def _render_timeline_svg(events: list) -> None:
    """渲染横向进度轴 SVG: 每标记 = 一场会议, 节点下方直接画 1-2 条简短决策/承诺。

    按 meeting_date 比例分布。零日期项目等距分布。
    """
    if not events:
        return
    evs = sorted(events, key=lambda e: e.event_time)
    times = [e.event_time for e in evs]
    start_t, end_t = times[0], times[-1]
    span = (end_t - start_t).total_seconds()

    x_min, x_max = 50, 720  # 右边留出箭头空间, 避免最新节点压住箭头头
    axis_y = 50
    n = len(evs)
    fills = ["#4a90d9", "#5cb85c", "#f0ad4e", "#d9534f", "#8e44ad", "#e67e22", "#2ecc71", "#3498db"]
    marks: list[str] = []
    for i, e in enumerate(evs):
        if span == 0:
            x = x_min + (i / (n - 1) * (x_max - x_min)) if n > 1 else (x_min + x_max) / 2
        else:
            ratio = (e.event_time - start_t).total_seconds() / span
            # 缩到 0..0.92, 最新节点不顶到箭头末端, 给箭头头留空间
            x = x_min + ratio * (x_max - x_min) * 0.92
        date_str = e.meeting_date.strftime("%m-%d") if e.meeting_date else "未知"
        color = fills[i % len(fills)]
        # 节点圆
        marks.append(
            f'<circle cx="{x:.0f}" cy="{axis_y}" r="8" fill="{color}" stroke="#fff" stroke-width="2"/>'
        )
        # 日期标签 (节点上方, 居中)
        marks.append(f'<text x="{x:.0f}" y="32" font-size="10" fill="#666" text-anchor="middle" font-weight="bold">{_escape(date_str)}</text>')
        # 节点下方 1-2 条简短内容 (纯文字, 左对齐, 截断 ~16 字)
        items: list[str] = []
        for d in e.decisions[:1]:
            items.append("决策: " + _short(d))
        for c in e.pending_commitments[:1]:
            items.append("待办: " + _short(c))
        if not items and e.done_commitments:
            items.append("已完成: " + _short(e.done_commitments[0]))
        for j, item in enumerate(items[:2]):
            y = 70 + j * 16
            marks.append(f'<text x="{x:.0f}" y="{y}" font-size="9" fill="#555" text-anchor="start">{_escape(item)}</text>')

    marks_str = "\n".join(marks)
    svg = f"""
    <div style="overflow-x:auto; padding:8px 0;">
    <svg viewBox="0 0 800 110" style="width:100%;height:140px;font-family:sans-serif;">
      <line x1="{x_min}" y1="{axis_y}" x2="{x_max-6}" y2="{axis_y}" stroke="#6c757d" stroke-width="3"/>
      <circle cx="{x_min}" cy="{axis_y}" r="4" fill="#6c757d"/>
      <polygon points="{x_max-6},{axis_y-6} {x_max+4},{axis_y} {x_max-6},{axis_y+6}" fill="#4a90d9"/>
      {marks_str}
    </svg>
    </div>
    """
    st.markdown(svg, unsafe_allow_html=True)


def _render_project_list(ctx: ResourceContext) -> None:
    """项目列表视图: 新建项目 + 项目卡片 grid (进入 / 从其他项目导入)."""
    st.title("项目")
    st.caption("按项目组织会议; 可从其他项目导入已有会议 (复用分析结果, 不重跑 pipeline)。")

    projects = list_projects(ctx.conn, lock=ctx.lock)

    # ── 新建项目 ──
    with st.expander("➕ 新建项目", expanded=False):
        new_name = st.text_input("项目名称", placeholder="如 proj-q3", key="new_project_id")
        if st.button("创建", type="primary"):
            pid = new_name.strip() if new_name else ""
            if not pid:
                st.error("项目名称不能为空")
            else:
                # 真正写入 projects 表 (此前只改 query_params, 项目是"幽灵"——
                # list_projects 查不到, 详情页永远是空). create_project 幂等, 重复建同名 no-op.
                create_project(ctx.conn, project_id=pid, lock=ctx.lock)
                st.toast(f"已创建项目 `{pid}`")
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
    """项目详情视图: 概况 + 仪表盘 + 时间线 + 从其他项目导入 + 会议列表."""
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

    # ── 进度时间线 (SVG 进度轴, 每标记一场会议) ─────────────────
    events = list_project_timeline(ctx.conn, project_id=project_id, lock=ctx.lock)
    if events:
        st.subheader("📅 项目时间线")
        _render_timeline_svg(events)
        # 每场会议展开显示当天的决策/承诺/进展 (默认展开, 直接看到内容)
        for e in sorted(events, key=lambda x: x.event_time, reverse=True):
            date_str = e.meeting_date.strftime("%Y-%m-%d") if e.meeting_date else "日期未知"
            title = e.title or "未命名会议"
            header = f"📍 {date_str} · {title} (决策 {len(e.decisions)} · 待办 {len(e.pending_commitments)} · 已完成 {len(e.done_commitments)})"
            with st.expander(header, expanded=True):
                if e.decisions:
                    st.markdown("**⚖️ 决策**")
                    for d in e.decisions:
                        st.markdown(f"- {d}")
                if e.pending_commitments:
                    st.markdown("**⏳ 待办承诺**")
                    for c in e.pending_commitments:
                        st.markdown(f"- {c}")
                if e.done_commitments:
                    st.markdown("**✅ 已完成承诺**")
                    for c in e.done_commitments:
                        st.markdown(f"- {c}")
                if not (e.decisions or e.pending_commitments or e.done_commitments):
                    st.caption("本场会议无决策/承诺记录。")

    # ── 从其他项目导入 (展开区, 或 query_params show_import=1 自动展开) ──
    auto_open = st.query_params.get("show_import") == "1"
    with st.expander("从其他项目导入", expanded=auto_open):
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
