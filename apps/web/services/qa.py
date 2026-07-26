"""QA application service for Streamlit pages — cross-meeting retrieval + answer generation."""

from __future__ import annotations

import asyncio
import logging
import textwrap

import threading

import sqlite3

from mb_core.schemas import Answer, AnswerDraft, RetrievedChunk, SourceRef
from mb_llm.client import LLMClient
from mb_retrieval.hybrid import hybrid_retrieve
from mb_shared.config import Settings
from mb_shared.embedding import SiliconFlowEmbedding
from mb_storage.chroma_repo import ChromaRepo

_log = logging.getLogger(__name__)

_CITATION_RETRY_MAX = 2


def _build_qa_prompt(question: str, context: list[RetrievedChunk]) -> str:
    """Build a prompt that maps each chunk to a numbered reference and requires JSON output."""
    context_blocks = []
    for i, chunk in enumerate(context):
        context_blocks.append(
            "[ref_%d] chunk_id=%s meeting=%s speaker=%s date=%s\n%s"
            % (
                i,
                chunk.chunk_id,
                chunk.meeting_title,
                chunk.speaker,
                chunk.meeting_date or "unknown",
                chunk.text,
            )
        )
    context_text = "\n\n".join(context_blocks)

    return textwrap.dedent(
        """\
    你是会议分析助手。根据以下会议片段回答问题。每条片段都有唯一 chunk_id。

    **必须以 JSON 输出**，严格匹配 schema。
    - answer_md: 用 markdown 回答，引用时用 `[ref_N]` 标注来源
    - sources: 每条 SourceRef 包含 chunk_id（必须来自下方片段），meeting_id，meeting_title，
      timestamp_sec (int 或 null)，speaker，snippet (<=200 字的原文摘录)
    - confidence: 0-1 float，反映答案可信度
    - degraded: true 仅当无相关证据时；有证据则 false
    - 若片段不足以回答问题，degraded=true, sources=[]，answer_md 如实说明

    ## 问题

    {question}

    ## 检索到的会议片段

    {context_text}

    请输出 JSON:
    """
    ).format(question=question, context_text=context_text)


def _enforce_citations(
    draft: AnswerDraft,
    *,
    context: list[RetrievedChunk],
) -> list[SourceRef] | None:
    """Verify every source chunk_id exists in the retrieval context.

    Returns the validated sources list, or None if any chunk_id is hallucinated.
    """
    valid_chunk_ids = {c.chunk_id for c in context}
    for source in draft.sources:
        if source.chunk_id not in valid_chunk_ids:
            _log.warning(
                "qa.citation_enforcer.hallucinated chunk_id=%r meeting_id=%r",
                source.chunk_id,
                source.meeting_id,
            )
            return None
    return draft.sources


async def _ask_async(
    question: str,
    *,
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    emb: SiliconFlowEmbedding,
    settings: Settings,
    project_id: str | None = None,
) -> Answer:
    """Async core: retrieve → LLM generate → enforce → retry or degrade."""
    embedding = emb.embed_cached(question)
    context = hybrid_retrieve(
        query=question,
        chroma=chroma,
        conn=conn,
        query_embedding=embedding.tolist(),
        embedder_version=settings.siliconflow_embed_model,
        project_id=project_id,
        k=8,
    )

    if not context:
        return Answer(
            answer_md="未找到相关会议片段，无法回答此问题。请导入更多会议记录后重试。",
            sources=[],
            confidence=0.0,
            degraded=True,
        )

    llm = LLMClient(settings)
    try:
        prompt = _build_qa_prompt(question, context)
        remaining = _CITATION_RETRY_MAX
        while True:
            draft: AnswerDraft = await llm.structured(
                prompt,
                AnswerDraft,
                pass_name="qa",
                model=settings.deepseek_model,
                max_tokens=4000,
            )
            validated = _enforce_citations(draft, context=context)
            if validated is not None:
                return Answer(
                    answer_md=draft.answer_md,
                    sources=validated,
                    confidence=draft.confidence,
                    degraded=draft.degraded,
                )
            if remaining <= 0:
                _log.warning(
                    "qa.citation_enforcer.exhausted retries=%d",
                    _CITATION_RETRY_MAX,
                )
                return Answer(
                    answer_md=(
                        "AI 回答的引用验证失败（引用了不存在的会议片段）。"
                        "请重新提问，或导入更多会议记录后重试。"
                    ),
                    sources=[],
                    confidence=0.0,
                    degraded=True,
                )
            remaining -= 1
            # Inject error into prompt for retry
            prompt = (
                prompt
                + "\n\n**上轮输出引用校验失败：sources 中出现了不属于 [ref_N] 列表中"
                "的 chunk_id。请确保每个 chunk_id 都来自检索片段，重新输出。**"
            )
    finally:
        try:
            await llm.aclose()
        except (AttributeError, NotImplementedError):
            pass  # FakeLLM doesn't have aclose


def ask_question(
    question: str,
    *,
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    emb: SiliconFlowEmbedding,
    settings: Settings,
    lock: threading.RLock,
    project_id: str | None = None,
) -> Answer:
    """Run the full QA pipeline synchronously (callable from Streamlit background threads)."""
    normalized = question.strip()
    if not normalized:
        return Answer(
            answer_md="请输入有效问题。",
            sources=[],
            confidence=0.0,
            degraded=True,
        )

    with lock:
        return asyncio.run(
            _ask_async(
                normalized,
                conn=conn,
                chroma=chroma,
                emb=emb,
                settings=settings,
                project_id=project_id,
            )
        )
