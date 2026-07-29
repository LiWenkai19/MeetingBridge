"""Durable ingest application service for Streamlit pages."""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import sqlite3

from mb_core.ingest.base import IngestionRejectedError
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_llm.client import LLMClient
from mb_shared.config import Settings
from mb_shared.embedding import EmbeddingError, SiliconFlowEmbedding
from mb_storage.chroma_repo import ChromaRepo
from mb_storage.saga import (
    MeetingRecoveryRequiredError,
    PersistMeetingResult,
    PersistenceConflictError,
    PersistenceFailedError,
    persist_meeting,
)

from apps.web.services.models import IngestProgress

_log = logging.getLogger(__name__)


def _emit(
    events: queue.Queue[IngestProgress],
    *,
    phase: str,
    message: str,
    started_at: float,
    error: str | None = None,
) -> None:
    events.put(
        IngestProgress(
            phase=phase,
            message=message,
            elapsed_s=time.monotonic() - started_at,
            error=error,
        )
    )


def _error_message(exc: Exception) -> str:
    if isinstance(exc, IngestionRejectedError):
        return "转写格式无法识别或内容不符合摄入要求。"
    if isinstance(exc, EmbeddingError):
        return "文本向量化失败，请检查 SiliconFlow 配置或网络。"
    if isinstance(exc, MeetingRecoveryRequiredError):
        return f"会议处于 {exc.status} 状态，需要先执行恢复。"
    if isinstance(exc, PersistenceConflictError):
        return "会议与已有记录冲突，请检查项目归属。"
    if isinstance(exc, PersistenceFailedError):
        return (
            f"持久化失败（阶段 {exc.phase}，状态 {exc.durable_status or '未知'}）。"
        )
    if isinstance(exc, ValueError):
        return f"参数无效：{exc}"
    return f"处理失败（{type(exc).__name__}: {exc!s}）。"


def run_ingest_pipeline(
    text: str,
    *,
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    emb: SiliconFlowEmbedding,
    settings: Settings,
    lock: threading.RLock,
    events: queue.Queue[IngestProgress],
    project_id: str | None = None,
    pipeline_runner: Callable[..., Awaitable[Any]] | None = None,
    result_container: list[tuple[PersistMeetingResult | None, PipelineOutput | None]] | None = None,
) -> None:
    """Run Pipeline, embed every L1/L2 chunk, and persist both stores.

    This synchronous function is designed to run in one background thread. The caller must
    serialize concurrent ingests that share `conn`/`emb`. Progress is coarse because
    `run_pipeline` currently has no callback; the next visible boundary is embedding.

    The optional `result_container` (mutable list of length 1) is written by the function
    and read by the calling thread after the thread exits, avoiding shared-memory races.
    """
    started_at = time.monotonic()
    normalized_text = text.strip()
    if not normalized_text:
        _emit(
            events,
            phase="error",
            message="请输入或上传转写文本。",
            started_at=started_at,
            error="empty_input",
        )
        if result_container is not None:
            result_container.append((None, None))
        return

    normalized_project_id = project_id.strip() if project_id is not None else None
    if normalized_project_id == "":
        normalized_project_id = None

    try:
        with lock:
            _emit(
                events,
                phase="pipeline",
                message="正在解析转写…",
                started_at=started_at,
            )

            def _pipeline_progress(phase: str, message: str) -> None:
                _emit(events, phase=phase, message=message, started_at=started_at)

            runner = pipeline_runner or run_pipeline
            # A fresh LLMClient belongs to this asyncio.run event loop. It is closed before
            # the loop exits so no loop-bound httpx pool leaks into a later ingest.
            llm = LLMClient(settings) if pipeline_runner is None else None

            async def _run_and_close() -> Any:
                try:
                    return await runner(
                        raw_text=normalized_text,
                        llm=llm,
                        progress_callback=_pipeline_progress,
                    )
                finally:
                    if llm is not None:
                        await llm.aclose()

            output_obj: Any = asyncio.run(_run_and_close())
            if not isinstance(output_obj, PipelineOutput):
                raise TypeError("pipeline_runner 必须返回 PipelineOutput")
            output = output_obj

            chunks = [*output.l1_chunks, *output.l2_chunks]
            _emit(
                events,
                phase="embedding",
                message=f"正在生成 {len(chunks)} 个文本向量…",
                started_at=started_at,
            )
            # Batch: SiliconFlow supports up to 16 inputs per call.
            embeddings: dict[str, object] = {}
            batch_size = 16
            chunk_ids = [c.chunk_id for c in chunks]
            texts = [c.text for c in chunks]
            for i in range(0, len(chunk_ids), batch_size):
                batch_ids = chunk_ids[i : i + batch_size]
                batch_texts = texts[i : i + batch_size]
                vectors = emb.embed_batch_cached(batch_texts)
                embeddings.update(dict(zip(batch_ids, vectors, strict=True)))

            _emit(
                events,
                phase="persist",
                message="正在写入本地 SQLite 与 Chroma 索引…",
                started_at=started_at,
            )
            result = persist_meeting(
                conn,
                chroma,
                output,
                embeddings=embeddings,  # type: ignore[arg-type]  # np.ndarray satisfies Iterable[float] at runtime; stub mismatch
                embedder_version=settings.siliconflow_embed_model,
                project_id=normalized_project_id,
            )
        message = "会议已持久化。" if result.disposition == "created" else "会议已存在，已复用。"
        _emit(
            events,
            phase="done",
            message=message,
            started_at=started_at,
        )
        if result_container is not None:
            result_container.append((result, output))
    except Exception as exc:
        _log.error(
            "web_ingest.failed error=%s", type(exc).__name__
        )
        _emit(
            events,
            phase="error",
            message=_error_message(exc),
            started_at=started_at,
            error=type(exc).__name__,
        )
        if result_container is not None:
            result_container.append((None, None))
    except BaseException:
        _emit(
            events,
            phase="error",
            message="处理被中断，可能需要运行存储恢复。",
            started_at=started_at,
            error="interrupted",
        )
        if result_container is not None:
            result_container.append((None, None))
        raise