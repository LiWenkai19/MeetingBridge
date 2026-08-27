"""MeetingBridge 事实时间线 — 时序事实演化页 (阶段 B, ADR-013)。"""

from __future__ import annotations

from datetime import date

import streamlit as st

from apps.web.services import (
    ResourceContext,
    list_facts,
    list_projects,
)


def _fmt_date(d: date | None) -> str:
    return d.isoformat() if d else "未知"


def _render_fact_group(entity: str, attribute: str, items: list) -> None:
    """渲染一个 (entity, attribute) 分组的 value 演化时间线 (按 valid_from 排序)。"""
    with st.container(border=True):
        st.markdown(f"**{entity} · {attribute}**")
        # 按 valid_from 排序, None (日期未知) 放最后
        items = sorted(items, key=lambda f: (f.valid_from is None, f.valid_from or date.min))
        prev_value: str | None = None
        for f in items:
            drift = prev_value is not None and f.value != prev_value
            if drift:
                st.markdown("🔄 **立场漂移**")
            st.markdown(f"- **{f.value}**")
            st.caption(
                f"`{_fmt_date(f.valid_from)} → {_fmt_date(f.valid_to)}` · "
                f"会议 `{f.source_meeting_id[:8]}…` · 置信度 {f.confidence:.2f}"
            )
            if f.quote:
                st.caption(f"> {f.quote}")
            prev_value = f.value


def main() -> None:
    st.title("事实时间线")
    st.caption("时序事实层：某事实（领域·维度）在哪个会议定成什么值、何时被新值作废。")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    projects = list_projects(ctx.conn, lock=ctx.lock)
    project_ids = [p.id for p in projects]
    filter_options = ["全部", *project_ids]
    prev = st.session_state.get("facts_project_choice", "全部")
    index = filter_options.index(prev) if prev in filter_options else 0
    choice = st.sidebar.selectbox(
        "项目筛选",
        filter_options,
        index=index,
        key="facts_project_choice",
    )
    normalized_project = None if choice == "全部" else choice

    facts = list_facts(ctx.conn, lock=ctx.lock, project_id=normalized_project)
    if not facts:
        st.info(
            "还没有抽取到事实。导入会议后，事实抽取器会从决策/承诺里提取可量化/可变更的事实，"
            "并在这里展示它们在时间上的演化。"
        )
        return

    # 按 (entity, attribute) 分组
    groups: dict[tuple[str, str], list] = {}
    for f in facts:
        groups.setdefault((f.entity, f.attribute), []).append(f)

    for (entity, attribute), items in groups.items():
        _render_fact_group(entity, attribute, items)


if __name__ == "__main__":
    main()
