"""MeetingBridge 矛盾检测 + 决策路径 — 跨会议一致性分析页。"""

from __future__ import annotations

import streamlit as st

from apps.web.services import (
    ResourceContext,
    list_contradictions,
    list_decision_paths,
    list_projects,
    set_contradiction_status,
)


_TYPE_LABELS = {
    "factual_contradiction": "事实矛盾",
    "decision_reversal": "决策反转",
    "commitment_conflict": "承诺冲突",
    "stance_drift": "立场漂移",
}

_SEVERITY = {
    "critical": ("🔴 严重", "#d9534f"),
    "major": ("🟠 重要", "#f0ad4e"),
    "minor": ("🟡 次要", "#5bc0de"),
}

_STATUS = {
    "open": ("⏳ 待处理", "#d9534f"),
    "resolved": ("✅ 已解决", "#5cb85c"),
    "dismissed": ("🚫 已忽略", "#999999"),
}

_ENTITY_KIND = {
    "decision": "决策",
    "commitment": "承诺",
    "fact": "事实",
}


def _render_contradiction(ctx: ResourceContext, c) -> None:
    """渲染一条矛盾卡片：类型/严重度/状态/描述/两个实体引用/证据/判据。"""
    sev_label, sev_color = _SEVERITY.get(c.severity, (c.severity, "#666666"))
    status_label, status_color = _STATUS.get(c.status, (c.status, "#666666"))
    with st.container(border=True):
        st.markdown(
            f"**{_TYPE_LABELS.get(c.type, c.type)}** · "
            f"<span style='color:{sev_color};font-weight:bold'>{sev_label}</span> · "
            f"<span style='color:{status_color};font-weight:bold'>{status_label}</span>",
            unsafe_allow_html=True,
        )
        st.markdown(c.description)
        kind_a = _ENTITY_KIND.get(c.entity_kind_a, c.entity_kind_a)
        kind_b = _ENTITY_KIND.get(c.entity_kind_b, c.entity_kind_b)
        st.caption(f"{kind_a} A: `{c.entity_id_a or '—'}`")
        st.caption(f"{kind_b} B: `{c.entity_id_b or '—'}`")
        if c.evidence_chunk_id:
            st.caption(f"证据 chunk: `{c.evidence_chunk_id}`")
        if c.reasoning:
            st.caption(f"判据: {c.reasoning}")
        st.caption(f"置信度 {c.confidence:.2f} · 检测于会议 `{c.detected_meeting_id}`")
        if c.status == "open":
            b1, b2 = st.columns(2)
            if b1.button("解决", key=f"resolve_{c.id}", use_container_width=True):
                set_contradiction_status(
                    ctx.conn, contradiction_id=c.id, status="resolved", lock=ctx.lock
                )
                st.toast("已标记为已解决")
                st.rerun()
            if b2.button("忽略", key=f"dismiss_{c.id}", use_container_width=True):
                set_contradiction_status(
                    ctx.conn, contradiction_id=c.id, status="dismissed", lock=ctx.lock
                )
                st.toast("已忽略")
                st.rerun()


def _render_decision_path(path) -> None:
    """渲染一条决策反转链，纵向父 → 子（箭头表示「后来推翻」）。"""
    with st.container(border=True):
        for i, decision in enumerate(path):
            st.markdown(f"**{decision.statement}**")
            st.caption(
                f"`{decision.id}` · {decision.decision_type} · "
                f"由 {'、'.join(decision.made_by)} 提出"
            )
            if i < len(path) - 1:
                st.markdown("⬇️ 推翻")


def main() -> None:
    st.title("矛盾与决策路径")
    st.caption("跨会议一致性分析：决策反转 / 承诺冲突，以及决策被推翻的链路回溯。")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    projects = list_projects(ctx.conn, lock=ctx.lock)
    project_ids = [p.id for p in projects]
    filter_options = ["全部", *project_ids]
    prev = st.session_state.get("contradiction_project_choice", "全部")
    index = filter_options.index(prev) if prev in filter_options else 0
    choice = st.sidebar.selectbox(
        "项目筛选",
        filter_options,
        index=index,
        key="contradiction_project_choice",
    )
    normalized_project = None if choice == "全部" else choice

    tab_list, tab_path = st.tabs(["矛盾列表", "决策路径"])

    with tab_list:
        contradictions = list_contradictions(
            ctx.conn, lock=ctx.lock, project_id=normalized_project
        )
        if not contradictions:
            st.info(
                "还没有检测到矛盾。导入多场会议后，检测器会自动配对项目内的决策/承诺，"
                "标记决策反转或承诺冲突。"
            )
        else:
            for c in contradictions:
                _render_contradiction(ctx, c)

    with tab_path:
        paths = list_decision_paths(
            ctx.conn, lock=ctx.lock, project_id=normalized_project
        )
        if not paths:
            st.info("还没有决策路径。当新会议推翻早先决策时，这里会显示决策反转链。")
        else:
            for path in paths:
                _render_decision_path(path)


if __name__ == "__main__":
    main()
