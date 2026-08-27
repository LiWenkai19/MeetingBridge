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
from datetime import date

from mb_core.ingest.base import IngestionRejectedError
from mb_core.passes.project_summary import run_project_summary
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_llm.client import LLMClient
from mb_retrieval.commitment_tracker import run_commitment_tracker
from mb_retrieval.contradiction_detector import run_contradiction_detector
from mb_retrieval.fact_extractor import run_fact_extractor
from mb_shared.config import Settings
from mb_shared.embedding import EmbeddingError, SiliconFlowEmbedding
from mb_shared.ids import make_meeting_id
from mb_storage.chroma_repo import ChromaRepo
from mb_storage.saga import (
    MeetingRecoveryRequiredError,
    PersistMeetingResult,
    PersistenceConflictError,
    PersistenceFailedError,
    persist_meeting,
)
from mb_storage.sqlite_repo import get_meeting as _get_meeting
from mb_storage.sqlite_repo import upsert_project_summary as _upsert_project_summary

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
    tracker_runner: Callable[..., Awaitable[Any]] | None = None,
    project_summary_runner: Callable[..., Awaitable[Any]] | None = None,
    contradiction_runner: Callable[..., Awaitable[Any]] | None = None,
    fact_extractor_runner: Callable[..., Awaitable[Any]] | None = None,
    meeting_date_override: date | None = None,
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

    # ── 前置查重 (Task 39): pipeline 跑之前算 meeting_id 查库 ──────
    # meeting_id = blake3(转写文本去 BOM), 与 UploadAdapter.fetch 一致。命中 ready -> 跳过
    # 整个 pipeline (省 ~3 分钟 LLM); ingested/failed -> 提示 reset; 未命中 -> 跑 pipeline。
    # 注: meetings.id 是全局 PK (blake3 文本哈希), 同文本只能属一个项目; 跨项目需用"复制"。
    try:
        canonical = normalized_text.lstrip("﻿")
        content_id = make_meeting_id(canonical)
        with lock:
            existing = _get_meeting(conn, content_id)
        if existing is not None:
            if existing.status == "ready":
                _emit(
                    events,
                    phase="done",
                    message=(
                        f"此转写已存在 (meeting_id={content_id[:8]}…, "
                        f"项目={existing.project_id or '无'})，跳过处理。"
                        "如需归入其他项目，请在会议详情页用「复制」功能。"
                    ),
                    started_at=started_at,
                )
            else:
                _emit(
                    events,
                    phase="error",
                    message=(
                        f"此转写已存在但状态为 {existing.status!r}，"
                        "请前往会议列表页重置后重新导入。"
                    ),
                    started_at=started_at,
                    error="duplicate_non_ready",
                )
            if result_container is not None:
                result_container.append((None, None))
            return
    except Exception as exc:
        _log.warning("web_ingest.preflight_check_failed error=%s", type(exc).__name__)
        # 查重失败不阻断: 继续 pipeline (最坏情况是 pipeline 后 saga 再判一次)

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
                        meeting_date_override=meeting_date_override,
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

            # ─── Commitment tracker (Task 35 -> ingest 接通) ───────────────
            # 新会议持久化成功后, 把同项目 open commitments 配对新会议 L2 chunks,
            # LLM 判断是否有状态变化 (DONE/MODIFIED)。只在 created 时跑 (already_ready
            # 幂等命中不重复产生 StateTransition)。tracker 失败不阻断 ingest (persist
            # 已成功=业务成功), 仅 log.warning。对称 pipeline_runner: 默认新建独立
            # LLMClient + asyncio.run + aclose; 注入时 (测试) 跳过 LLMClient, 零真实 API。
            if result.disposition == "created":
                _emit(
                    events,
                    phase="tracker",
                    message="正在检测跨会议承诺更新…",
                    started_at=started_at,
                )
                tracker = tracker_runner or run_commitment_tracker
                llm_t: LLMClient | None = (
                    LLMClient(settings) if tracker_runner is None else None
                )

                async def _tracker_and_close() -> None:
                    try:
                        await tracker(
                            conn=conn,
                            chroma=chroma,
                            chunks=output.l2_chunks,
                            meeting_id=result.meeting_id,
                            llm=llm_t,
                            project_id=normalized_project_id,
                        )
                    finally:
                        if llm_t is not None:
                            await llm_t.aclose()

                try:
                    asyncio.run(_tracker_and_close())
                except Exception as exc:  # noqa: BLE001
                    _log.warning(
                        "web_ingest.tracker_failed meeting_id=%s error=%s",
                        result.meeting_id,
                        type(exc).__name__,
                    )

            # ─── Project summary (Task 42, ADR-011) ────────────────────
            # 新会议持久化 + tracker 后, 聚合项目下所有会议摘要 -> 项目概况, 写回 projects。
            # 只在 created 且有 project_id 时跑 (无项目或 already_ready 不跑)。
            # 失败不阻断 ingest (persist 已成功), 仅 log.warning。对称 tracker 注入。
            if result.disposition == "created" and normalized_project_id:
                _emit(
                    events,
                    phase="project_summary",
                    message="正在更新项目概况…",
                    started_at=started_at,
                )
                psum = project_summary_runner or run_project_summary
                llm_p: LLMClient | None = (
                    LLMClient(settings) if project_summary_runner is None else None
                )

                async def _psum_and_close() -> None:
                    try:
                        summary = await psum(
                            conn=conn,
                            project_id=normalized_project_id,
                            llm=llm_p,
                        )
                        from datetime import UTC, datetime

                        _upsert_project_summary(
                            conn,
                            normalized_project_id,
                            summary=summary.project_summary,
                            tldr=summary.project_tldr,
                            updated_at=datetime.now(UTC),
                        )
                    finally:
                        if llm_p is not None:
                            await llm_p.aclose()

                try:
                    asyncio.run(_psum_and_close())
                except Exception as exc:  # noqa: BLE001
                    _log.warning(
                        "web_ingest.project_summary_failed project_id=%s error=%s",
                        normalized_project_id,
                        type(exc).__name__,
                    )

            # ─── Contradiction detector (ADR-012) ─────────────────────
            # 新会议持久化 + tracker 后, 把新会议决策/承诺与项目内已有实体配对,
            # LLM 检测矛盾 (decision_reversal / commitment_conflict), 幂等落 contradictions。
            # 只在 created 时跑 (already_ready 幂等命中不重复检测)。失败不阻断 ingest
            # (persist 已成功), 仅 log.warning。对称 tracker 注入。project_id=None 时全局配对。
            if result.disposition == "created":
                _emit(
                    events,
                    phase="contradiction",
                    message="正在检测跨会议矛盾…",
                    started_at=started_at,
                )
                detector = contradiction_runner or run_contradiction_detector
                llm_c: LLMClient | None = (
                    LLMClient(settings) if contradiction_runner is None else None
                )

                async def _detector_and_close() -> None:
                    try:
                        await detector(
                            conn=conn,
                            chunks=output.l2_chunks,
                            meeting_id=result.meeting_id,
                            llm=llm_c,
                            project_id=normalized_project_id,
                        )
                    finally:
                        if llm_c is not None:
                            await llm_c.aclose()

                try:
                    asyncio.run(_detector_and_close())
                except Exception as exc:  # noqa: BLE001
                    _log.warning(
                        "web_ingest.contradiction_failed meeting_id=%s error=%s",
                        result.meeting_id,
                        type(exc).__name__,
                    )

            # ─── Fact extractor (ADR-013) ─────────────────────────────
            # 新会议持久化 + 矛盾检测后, 从决策/承诺里抽「可量化/可变更的事实」落 facts 表,
            # 并做规则对账 (作废旧事实 valid_to + 落 factual_contradiction/stance_drift)。
            # 只在 created 时跑 (already_ready 幂等命中不重复抽取)。失败不阻断 ingest
            # (persist 已成功), 仅 log.warning。对称 contradiction 注入。注意: 不需要
            # chunks (facts 锚 source_meeting_id + quote, 无 chunk 级锚点, ADR-013 D2)。
            if result.disposition == "created":
                _emit(
                    events,
                    phase="facts",
                    message="正在抽取时序事实…",
                    started_at=started_at,
                )
                extractor = fact_extractor_runner or run_fact_extractor
                llm_f: LLMClient | None = (
                    LLMClient(settings) if fact_extractor_runner is None else None
                )

                async def _facts_and_close() -> None:
                    try:
                        await extractor(
                            conn=conn,
                            meeting_id=result.meeting_id,
                            llm=llm_f,
                            project_id=normalized_project_id,
                        )
                    finally:
                        if llm_f is not None:
                            await llm_f.aclose()

                try:
                    asyncio.run(_facts_and_close())
                except Exception as exc:  # noqa: BLE001
                    _log.warning(
                        "web_ingest.facts_failed meeting_id=%s error=%s",
                        result.meeting_id,
                        type(exc).__name__,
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