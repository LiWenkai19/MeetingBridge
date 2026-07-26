"""MeetingBridge QA Chat page — cross-meeting question answering with citations."""

from __future__ import annotations

import streamlit as st

from apps.web.services import ResourceContext, ask_question


def main() -> None:
    st.title("问答")
    st.caption("跨会议智能问答，所有回答均附可溯源引用。")

    ctx: ResourceContext = st.session_state["resource_ctx"]

    # ── Project filter ──
    project_id = st.sidebar.text_input(
        "项目 ID（可选）",
        placeholder="限定项目范围",
        key="qa_project_id",
    )
    normalized_project = project_id.strip() if project_id else None
    if normalized_project == "":
        normalized_project = None

    # ── Chat history ──
    session_key = f"qa_history_{normalized_project or '_all'}"
    if session_key not in st.session_state:
        st.session_state[session_key] = []

    for turn in st.session_state[session_key]:
        with st.chat_message("user"):
            st.markdown(turn["question"])
        with st.chat_message("assistant"):
            st.markdown(turn["answer_md"])
            if turn.get("sources"):
                _render_sources(turn["sources"])

    # ── Input ──
    question = st.chat_input("输入问题，搜索所有已导入会议…")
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
                project_id=normalized_project,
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
            "sources": [s.model_dump() for s in answer.sources],
        }
    )


def _render_sources(sources: list) -> None:
    with st.expander(f"📎 {len(sources)} 条引用来源"):
        for i, s in enumerate(sources):
            with st.popover(f"[{i + 1}] {s['meeting_title'][:20]}… · {s.get('speaker', '')}"):
                st.caption(
                    f"meeting_id: `{s['meeting_id']}` · "
                    f"chunk_id: `{s['chunk_id']}`"
                )
                st.markdown(f"> {s.get('snippet', '')}")


if __name__ == "__main__":
    main()
