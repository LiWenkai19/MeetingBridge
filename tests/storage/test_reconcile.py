"""Task 28 startup reconciliation tests with real SQLite and Chroma stores."""

from __future__ import annotations

from typing import Any

import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.chroma_repo import (
    close_chroma_repo,
    count_chunks,
    open_chroma_repo,
    prepare_chunk_upsert,
    upsert_prepared_chunks,
)
from mb_storage.reconcile import ReconcileResult, reconcile_all, reconcile_meeting
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    get_meeting,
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
def stores(tmp_path):
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        yield conn, chroma
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def _prepare(output: PipelineOutput):
    return prepare_chunk_upsert(
        output,
        embeddings=_vectors_for(output),
        embedder_version="test-v1",
    )


def _insert_ingested(conn, output: PipelineOutput) -> None:
    insert_meeting(conn, output)


def _insert_failed(conn, output: PipelineOutput) -> None:
    insert_meeting(conn, output)
    assert compare_and_set_meeting_status(
        conn, output.raw.meeting_id, expected="ingested", desired="failed"
    )


def test_result_addition_and_dry_run_guard() -> None:
    assert ReconcileResult(scanned=1) + ReconcileResult(chroma_cleaned=1) == ReconcileResult(
        scanned=1, chroma_cleaned=1
    )
    with pytest.raises(ValueError, match="dry_run"):
        _ = ReconcileResult() + ReconcileResult(dry_run=True)


def test_ingested_zero_chroma_is_clean_noop(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_ingested(conn, pipeline_output)

    result = reconcile_meeting(conn, chroma, pipeline_output.raw.meeting_id)

    assert result == ReconcileResult(scanned=1)
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ingested"
    assert count_chunks(chroma) == 0


def test_ingested_partial_chroma_is_cleaned(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_ingested(conn, pipeline_output)
    prepared = _prepare(pipeline_output)
    first = prepared.chunk_ids[0]
    chroma._collection.upsert(
        ids=[first],
        embeddings=[list(prepared.embeddings[0])],
        metadatas=[prepared.metadatas[0]],
        documents=[prepared.documents[0]],
    )

    result = reconcile_meeting(conn, chroma, pipeline_output.raw.meeting_id)

    assert result == ReconcileResult(scanned=1, chroma_cleaned=1)
    assert count_chunks(chroma) == 0
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ingested"


def test_ingested_complete_chroma_is_conservatively_cleaned(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_ingested(conn, pipeline_output)
    assert upsert_prepared_chunks(chroma, _prepare(pipeline_output)) > 0

    result = reconcile_meeting(conn, chroma, pipeline_output.raw.meeting_id)

    assert result.chroma_cleaned == 1
    assert count_chunks(chroma) == 0
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ingested"


def test_failed_complete_chroma_is_cleaned(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_failed(conn, pipeline_output)
    upsert_prepared_chunks(chroma, _prepare(pipeline_output))

    result = reconcile_meeting(conn, chroma, pipeline_output.raw.meeting_id)

    assert result == ReconcileResult(scanned=1, chroma_cleaned=1)
    assert count_chunks(chroma) == 0
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "failed"


def test_failed_zero_chroma_is_noop(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_failed(conn, pipeline_output)

    assert reconcile_meeting(conn, chroma, pipeline_output.raw.meeting_id) == ReconcileResult(
        scanned=1
    )


def test_dry_run_reports_but_does_not_modify(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_failed(conn, pipeline_output)
    expected = upsert_prepared_chunks(chroma, _prepare(pipeline_output))

    result = reconcile_meeting(conn, chroma, pipeline_output.raw.meeting_id, dry_run=True)

    assert result == ReconcileResult(scanned=1, dry_run=True)
    assert count_chunks(chroma) == expected
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "failed"


def test_ready_and_missing_meetings_are_skipped(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_ingested(conn, pipeline_output)
    assert compare_and_set_meeting_status(
        conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
    )

    assert reconcile_meeting(conn, chroma, pipeline_output.raw.meeting_id) == ReconcileResult()
    assert reconcile_meeting(conn, chroma, "ffffffffffffffff") == ReconcileResult()


def test_reconcile_all_scans_non_ready_only(stores, pipeline_output) -> None:
    conn, chroma = stores
    _insert_failed(conn, pipeline_output)
    upsert_prepared_chunks(chroma, _prepare(pipeline_output))

    result = reconcile_all(conn, chroma)

    assert result == ReconcileResult(scanned=1, chroma_cleaned=1)
    assert count_chunks(chroma) == 0


def test_chroma_error_is_counted_and_scan_continues(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores
    _insert_ingested(conn, pipeline_output)

    def fail(*args: Any, **kwargs: Any) -> list[str]:
        raise RuntimeError("raw secret must not escape")

    monkeypatch.setattr("mb_storage.reconcile.get_chunk_ids", fail)
    result = reconcile_all(conn, chroma)
    assert result == ReconcileResult(errors=1)


def test_dry_run_type_guard(stores) -> None:
    conn, chroma = stores
    with pytest.raises(TypeError, match="dry_run"):
        reconcile_all(conn, chroma, dry_run=1)  # type: ignore[arg-type]
