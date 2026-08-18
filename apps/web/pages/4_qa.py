"""MeetingBridge QA Chat page — cross-meeting question answering with citations."""

from __future__ import annotations

import streamlit as st

from apps.web.services import (
    ResourceContext,
    SourceRef,
    ask_question,
    build_question_examples,
    list_projects,
    pick_question_round,
)

_EXAMPLE_ROUND_KEY = "qa_example_round"
_EXAMPLES_PER_ROUND = 3
_MAX_ROUNDS = 4  # "换一批"最多轮换 4 轮, 之后循环回第 1 轮


def main() -> None:
    st.title("问答")
    st.caption("跨会议智能问答，所有回答均附可溯源引用。")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    # ── Project filter (selectbox) ──
    project_id = _render_project_selector(ctx)

    # ── Chat history ──
    session_key = f"qa_history_{project_id or '_all'}"
    if session_key not in st.session_state:
        st.session_state[session_key] = []

    # ── 典型提问范例 (数据驱动, 点击即问, 可换一批) ──
    clicked_question = _render_question_examples(ctx, project_id)

    for turn in st.session_state[session_key]:
        with st.chat_message("user"):
            st.markdown(turn["question"])
        with st.chat_message("assistant"):
            st.markdown(turn["answer_md"])
            if turn.get("sources"):
                _render_sources(turn["sources"])

    # ── Input ──
    question = st.chat_input("输入问题，搜索所有已导入会议…") or clicked_question
    if not question:
        return

    with st.chat_message("user"):
        st.markdown(question)

    with st.chat_message("assistant"):
        with st.spinner("正在检索并生成回答…"):
            answer = ask_question(
                question,
                conn=ctx.conn,
                chroma=ctx.chroma,
                emb=ctx.emb,
                settings=ctx.settings,
                lock=ctx.lock,
                project_id=project_id,
            )
        st.markdown(answer.answer_md)
        if answer.sources:
            _render_sources(answer.sources)
        if answer.degraded:
            st.caption("⚠️ 回答已降级：引用验证失败或未找到相关证据。")
        with st.expander("调试信息"):
            st.json(
                {
                    "confidence": answer.confidence,
                    "degraded": answer.degraded,
                    "sources": [
                        {"chunk_id": s.chunk_id, "meeting_id": s.meeting_id}
                        for s in answer.sources
                    ],
                }
            )

    st.session_state[session_key].append(
        {
            "question": question,
            "answer_md": answer.answer_md,
            "sources": answer.sources,
        }
    )


def _render_project_selector(ctx: ResourceContext) -> str | None:
    """主面板顶部的项目范围选择: 下拉列表 (全部项目 + 各项目), 返回选中的 project_id 或 None。"""
    projects = list_projects(ctx.conn, lock=ctx.lock)
    label_to_id: dict[str, str | None] = {"全部项目（不限范围）": None}
    for p in projects:
        label_to_id[f"{p.name} · {p.meeting_count} 场会议"] = p.id
    choice = st.selectbox(
        "项目范围", list(label_to_id.keys()), key="qa_project_select"
    )
    return label_to_id[choice]


def _render_question_examples(
    ctx: ResourceContext, project_id: str | None
) -> str | None:
    """渲染一轮典型提问示例 (每轮 3 条, 数据驱动 + 可换一批)。

    返回被点击示例的完整问题文本; 无点击返回 None。抽取用固定 seed 保证同一轮内
    多次 rerun 稳定, 且各轮之间互不重复; "换一批" 在最多 _MAX_ROUNDS 轮内轮换,
    之后循环回第 1 轮。按钮显示短 label, 点击后提问完整 question。
    """
    if _EXAMPLE_ROUND_KEY not in st.session_state:
        st.session_state[_EXAMPLE_ROUND_KEY] = 0
    round_idx = st.session_state[_EXAMPLE_ROUND_KEY]

    pool = build_question_examples(ctx.conn, lock=ctx.lock, project_id=project_id)
    if not pool:
        return None

    examples = pick_question_round(pool, round_idx=round_idx, count=_EXAMPLES_PER_ROUND)

    # 紧凑标题行: 左侧小字说明 + 右侧"换一批"
    head_l, head_r = st.columns([4, 1])
    with head_l:
        st.caption(f"💡 试试这些问题（{round_idx + 1}/{_MAX_ROUNDS} 轮 · 点击直接提问）")
    with head_r:
        refresh_label = "↻ 换一批" if round_idx < _MAX_ROUNDS - 1 else "↻ 回到首轮"
        if st.button(
            refresh_label,
            key=f"qa_example_refresh_{round_idx}",
            use_container_width=True,
        ):
            st.session_state[_EXAMPLE_ROUND_KEY] = (round_idx + 1) % _MAX_ROUNDS
            st.rerun()

    clicked: str | None = None
    cols = st.columns(_EXAMPLES_PER_ROUND)
    for i, ex in enumerate(examples):
        label = ex.label or ex.question
        with cols[i]:
            if st.button(
                f"{ex.icon} {label}",
                key=f"qa_example_{round_idx}_{i}",
                use_container_width=True,
            ):
                clicked = ex.question

    return clicked


def _render_sources(sources: list[SourceRef]) -> None:
    with st.expander(f"📎 {len(sources)} 条引用来源"):
        for i, s in enumerate(sources):
            title = (s.meeting_title or "")[:20]
            with st.popover(f"[{i + 1}] {title}… · {s.speaker}"):
                st.caption(
                    f"meeting_id: `{s.meeting_id}` · "
                    f"chunk_id: `{s.chunk_id}`"
                )
                st.markdown(f"> {s.snippet}")


if __name__ == "__main__":
    main()
