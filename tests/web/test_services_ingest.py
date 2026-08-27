"""Web service tests for durable ingest orchestration."""

from __future__ import annotations

import queue
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from apps.web.services.ingest import run_ingest_pipeline
from apps.web.services.models import IngestProgress
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.chroma_repo import close_chroma_repo, count_chunks, open_chroma_repo
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import get_meeting


class FakeEmbedding:
    def embed_cached(self, text: str) -> np.ndarray:
        assert text
        return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)

    def embed_batch_cached(self, texts: list[str]) -> list[np.ndarray]:
        return [self.embed_cached(t) for t in texts]


@pytest.fixture
async def pipeline_output(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> PipelineOutput:
    from mb_shared.ids import make_meeting_id, make_utterance_id

    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, 5)]
    fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(meeting_id, 4),
            pass2_fixture_factory(meeting_id, utterance_ids),
            pass4_fixture,
        ]
    )
    return await run_pipeline(raw_text=tiny_srt_multi, llm=fake)


def test_run_ingest_pipeline_happy_path(tmp_path, pipeline_output) -> None:
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    events: queue.Queue[IngestProgress] = queue.Queue()
    result_container: list[tuple[object | None, object | None]] = []

    async def runner(**kwargs):
        return pipeline_output

    tracker_calls: list[dict] = []

    async def tracker(**kwargs):
        tracker_calls.append(kwargs)

    try:
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events,
            pipeline_runner=runner,
            tracker_runner=tracker,
            result_container=result_container,  # type: ignore[arg-type]
        )
        phases = []
        while not events.empty():
            phases.append(events.get().phase)
        assert phases == ["pipeline", "embedding", "persist", "tracker", "contradiction", "facts", "done"]
        result, output = result_container[0]
        assert result is not None
        assert output is pipeline_output
        assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ready"
        assert count_chunks(chroma) == len(pipeline_output.l1_chunks) + len(pipeline_output.l2_chunks)
        # tracker was invoked once with created meeting + l2_chunks + correct project_id
        assert len(tracker_calls) == 1
        call = tracker_calls[0]
        assert call["chunks"] == pipeline_output.l2_chunks
        assert call["meeting_id"] == pipeline_output.raw.meeting_id
        assert call["project_id"] is None
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_empty_input(tmp_path) -> None:
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    events: queue.Queue[IngestProgress] = queue.Queue()
    result_container: list[tuple[object | None, object | None]] = []
    try:
        run_ingest_pipeline(
            "  ",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events,
            result_container=result_container,  # type: ignore[arg-type]
        )
        event = events.get_nowait()
        assert event.phase == "error"
        assert result_container == [(None, None)]
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_pipeline_failure_is_safe(tmp_path) -> None:
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    events: queue.Queue[IngestProgress] = queue.Queue()

    async def fail(**kwargs):
        raise ValueError("sensitive raw content")

    try:
        run_ingest_pipeline(
            "valid",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events,
            pipeline_runner=fail,
        )
        emitted = [events.get_nowait(), events.get_nowait()]
        assert emitted[-1].phase == "error"
        assert count_chunks(chroma) == 0
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_tracker_skipped_on_already_ready(tmp_path, pipeline_output) -> None:
    """Second ingest of the same transcript hits already_ready; tracker must NOT run."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)

    async def runner(**kwargs):
        return pipeline_output

    tracker_calls: list[dict] = []

    async def tracker(**kwargs):
        tracker_calls.append(kwargs)

    try:
        # First ingest: created -> tracker runs once.
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=queue.Queue(),
            pipeline_runner=runner,
            tracker_runner=tracker,
        )
        assert len(tracker_calls) == 1

        # Second ingest: already_ready -> tracker must not run again.
        events2: queue.Queue[IngestProgress] = queue.Queue()
        result_container: list[tuple[object | None, object | None]] = []
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events2,
            pipeline_runner=runner,
            tracker_runner=tracker,
            result_container=result_container,  # type: ignore[arg-type]
        )
        phases: list[str] = []
        while not events2.empty():
            phases.append(events2.get().phase)
        # already_ready: no tracker phase
        assert phases == ["pipeline", "embedding", "persist", "done"]
        assert len(tracker_calls) == 1  # unchanged
        result, _ = result_container[0]
        assert result is not None
        assert result.disposition == "already_ready"  # type: ignore[attr-defined]
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_tracker_failure_does_not_block(tmp_path, pipeline_output) -> None:
    """tracker raising must not turn ingest into an error; persist already succeeded."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    events: queue.Queue[IngestProgress] = queue.Queue()
    result_container: list[tuple[object | None, object | None]] = []

    async def runner(**kwargs):
        return pipeline_output

    async def failing_tracker(**kwargs):
        raise RuntimeError("tracker exploded")

    try:
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events,
            pipeline_runner=runner,
            tracker_runner=failing_tracker,
            result_container=result_container,  # type: ignore[arg-type]
        )
        phases: list[str] = []
        while not events.empty():
            phases.append(events.get().phase)
        # tracker phase emitted, but done still follows (not error)
        assert phases == ["pipeline", "embedding", "persist", "tracker", "contradiction", "facts", "done"]
        result, _ = result_container[0]
        assert result is not None  # ingest still succeeded
        assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ready"
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_passes_project_id_to_tracker(tmp_path, pipeline_output) -> None:
    """tracker receives the normalized project_id so it only pairs same-project commitments."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)

    async def runner(**kwargs):
        return pipeline_output

    tracker_calls: list[dict] = []

    async def tracker(**kwargs):
        tracker_calls.append(kwargs)

    try:
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=queue.Queue(),
            pipeline_runner=runner,
            tracker_runner=tracker,
            project_id="  proj-1  ",  # whitespace to exercise normalize
        )
        assert len(tracker_calls) == 1
        assert tracker_calls[0]["project_id"] == "proj-1"
    finally:
        close_chroma_repo(chroma)
        close_database(conn)

def test_run_ingest_pipeline_preflight_skips_existing(tmp_path, pipeline_output) -> None:
    """前置查重: 同文本已存在 ready 会议 -> 跳过 pipeline (pipeline_runner 不被调用)."""
    from mb_shared.ids import make_meeting_id

    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        # 先插一场 ready 会议 (用真实文本算 meeting_id, 与 ingest 前置查重一致)
        text = "preflight dedup test transcript"
        # pipeline_output fixture 的 meeting_id 基于 tiny_srt_multi, 与 text 不同;
        # 这里直接 insert 这场会议, meeting_id 用 make_meeting_id(text) 让前置查重能命中
        # (pipeline_output 的内容不重要, 我们只关心 meeting_id 能被前置查重匹配)
        # 改 pipeline_output 的 meeting_id 不现实; 改用: insert 一场, meeting_id = make_meeting_id(text)
        mid = make_meeting_id(text.lstrip("\ufeff"))
        conn.execute("INSERT INTO projects (id, name) VALUES ('proj1', 'proj1')")
        # 直接 SQL 插一行 ready 会议 (最小合法)
        conn.execute(
            "INSERT INTO meetings (id, project_id, title, status, meeting_summary, tldr_json, meeting_date_source) "
            "VALUES (?, 'proj1', 'existing', 'ready', '', '[]', 'unknown')",
            (mid,),
        )
        conn.commit()

        events: queue.Queue[IngestProgress] = queue.Queue()
        result_container: list[tuple[object | None, object | None]] = []

        runner_called = []

        async def runner(**kwargs):
            runner_called.append(True)
            return pipeline_output

        run_ingest_pipeline(
            text,
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events,
            pipeline_runner=runner,
            result_container=result_container,  # type: ignore[arg-type]
        )
        # pipeline 未跑
        assert runner_called == []
        # done 事件 + 提示已存在
        phases = []
        while not events.empty():
            phases.append(events.get())
        assert phases[0].phase == "done"
        assert "已存在" in phases[0].message
        assert result_container == [(None, None)]
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_contradiction_called_and_passes_project_id(
    tmp_path, pipeline_output
) -> None:
    """contradiction_runner 注入后 post-ingest 被调用, 收到 l2_chunks + meeting_id + project_id。"""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)

    async def runner(**kwargs):
        return pipeline_output

    async def noop(**kwargs):
        pass

    detector_calls: list[dict] = []

    async def detector(**kwargs):
        detector_calls.append(kwargs)

    try:
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=queue.Queue(),
            pipeline_runner=runner,
            tracker_runner=noop,
            project_summary_runner=noop,
            contradiction_runner=detector,
            project_id="  proj-2  ",  # whitespace to exercise normalize
        )
        assert len(detector_calls) == 1
        call = detector_calls[0]
        assert call["chunks"] == pipeline_output.l2_chunks
        assert call["meeting_id"] == pipeline_output.raw.meeting_id
        assert call["project_id"] == "proj-2"
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_contradiction_failure_does_not_block(
    tmp_path, pipeline_output
) -> None:
    """contradiction_runner 抛异常不阻断 ingest (persist 已成功, 仅 log.warning)。"""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    events: queue.Queue[IngestProgress] = queue.Queue()
    result_container: list[tuple[object | None, object | None]] = []

    async def runner(**kwargs):
        return pipeline_output

    async def noop(**kwargs):
        pass

    async def failing_detector(**kwargs):
        raise RuntimeError("detector exploded")

    try:
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events,
            pipeline_runner=runner,
            tracker_runner=noop,
            contradiction_runner=failing_detector,
            result_container=result_container,  # type: ignore[arg-type]
        )
        phases = []
        while not events.empty():
            phases.append(events.get().phase)
        # contradiction phase emitted, but done still follows (not error)
        assert phases == ["pipeline", "embedding", "persist", "tracker", "contradiction", "facts", "done"]
        result, _ = result_container[0]
        assert result is not None  # ingest still succeeded
        assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ready"
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_fact_extractor_called_and_passes_project_id(
    tmp_path, pipeline_output
) -> None:
    """fact_extractor_runner 注入后 post-ingest 被调用, 收到 meeting_id + project_id (无 chunks)。"""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)

    async def runner(**kwargs):
        return pipeline_output

    async def noop(**kwargs):
        pass

    extractor_calls: list[dict] = []

    async def extractor(**kwargs):
        extractor_calls.append(kwargs)

    try:
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=queue.Queue(),
            pipeline_runner=runner,
            tracker_runner=noop,
            project_summary_runner=noop,
            contradiction_runner=noop,
            fact_extractor_runner=extractor,
            project_id="  proj-2  ",
        )
        assert len(extractor_calls) == 1
        call = extractor_calls[0]
        assert call["meeting_id"] == pipeline_output.raw.meeting_id
        assert call["project_id"] == "proj-2"
        assert "chunks" not in call  # fact extractor 不需要 chunks (ADR-013 D2)
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_run_ingest_pipeline_fact_extractor_failure_does_not_block(
    tmp_path, pipeline_output
) -> None:
    """fact_extractor_runner 抛异常不阻断 ingest (persist 已成功, 仅 log.warning)。"""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    events: queue.Queue[IngestProgress] = queue.Queue()
    result_container: list[tuple[object | None, object | None]] = []

    async def runner(**kwargs):
        return pipeline_output

    async def noop(**kwargs):
        pass

    async def failing_extractor(**kwargs):
        raise RuntimeError("extractor exploded")

    try:
        run_ingest_pipeline(
            "valid transcript",
            conn=conn,
            chroma=chroma,
            emb=FakeEmbedding(),  # type: ignore[arg-type]
            settings=SimpleNamespace(siliconflow_embed_model="test-v1"),  # type: ignore[arg-type]
            lock=threading.RLock(),
            events=events,
            pipeline_runner=runner,
            tracker_runner=noop,
            contradiction_runner=noop,
            fact_extractor_runner=failing_extractor,
            result_container=result_container,  # type: ignore[arg-type]
        )
        phases = []
        while not events.empty():
            phases.append(events.get().phase)
        # facts phase emitted, but done still follows (not error)
        assert phases == ["pipeline", "embedding", "persist", "tracker", "contradiction", "facts", "done"]
        result, _ = result_container[0]
        assert result is not None  # ingest still succeeded
        assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ready"
    finally:
        close_chroma_repo(chroma)
        close_database(conn)
