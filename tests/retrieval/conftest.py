"""W3 retrieval test fixtures — real SQLite + Chroma + deterministic vectors."""

from __future__ import annotations

import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.chroma_repo import (
    close_chroma_repo,
    open_chroma_repo,
    upsert_chunks,
)
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    insert_meeting,
)


def _vectors_for(output: PipelineOutput) -> dict[str, list[float]]:
    basis = (
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    )
    chunks = [*output.l1_chunks, *output.l2_chunks]
    return {chunk.chunk_id: list(basis[index % 4]) for index, chunk in enumerate(chunks)}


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
    llm = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(meeting_id, 4),
            pass2_fixture_factory(meeting_id, utterance_ids),
            pass4_fixture,
        ]
    )
    return await run_pipeline(raw_text=tiny_srt_multi, llm=llm)


@pytest.fixture
def stores(tmp_path, pipeline_output: PipelineOutput):
    """Return (conn, chroma, output) with one ready meeting."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        insert_meeting(conn, pipeline_output)
        assert compare_and_set_meeting_status(
            conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
        )
        upsert_chunks(
            chroma,
            pipeline_output,
            embeddings=_vectors_for(pipeline_output),
            embedder_version="test-v1",
        )
        yield conn, chroma, pipeline_output
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


@pytest.fixture
def meeting_id(pipeline_output: PipelineOutput) -> str:
    return pipeline_output.raw.meeting_id


@pytest.fixture
def query_embedding() -> list[float]:
    return [1.0, 0.0, 0.0, 0.0]