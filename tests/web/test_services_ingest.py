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
            result_container=result_container,  # type: ignore[arg-type]
        )
        phases = []
        while not events.empty():
            phases.append(events.get().phase)
        assert phases == ["pipeline", "embedding", "persist", "done"]
        result, output = result_container[0]
        assert result is not None
        assert output is pipeline_output
        assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ready"
        assert count_chunks(chroma) == len(pipeline_output.l1_chunks) + len(pipeline_output.l2_chunks)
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