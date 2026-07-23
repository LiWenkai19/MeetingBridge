"""Task 27 durable SQLite + Chroma saga integration and fault-injection tests."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.chroma_repo import (
    ChromaRepo,
    close_chroma_repo,
    count_chunks,
    get_chunk_ids,
    open_chroma_repo,
    preflight_upsert_chunks,
)
from mb_storage.saga import (
    MeetingRecoveryRequiredError,
    PersistenceConflictError,
    PersistenceFailedError,
    persist_meeting,
)
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    get_meeting,
    list_meetings,
    search_utterances,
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


def _persist(conn, chroma: ChromaRepo, output: PipelineOutput, *, project_id=None):
    return persist_meeting(
        conn,
        chroma,
        output,
        embeddings=_vectors_for(output),
        embedder_version="test-v1",
        project_id=project_id,
    )


def test_happy_path_commits_ready_and_all_chunks(stores, pipeline_output) -> None:
    conn, chroma = stores
    result = _persist(conn, chroma, pipeline_output, project_id="project-a")

    assert result.disposition == "created"
    assert result.status == "ready"
    assert result.upserted_chunks == len(_vectors_for(pipeline_output))
    meeting = get_meeting(conn, pipeline_output.raw.meeting_id)
    assert meeting is not None
    assert meeting.status == "ready"
    assert meeting.project_id == "project-a"
    assert set(get_chunk_ids(chroma, limit=100)) == set(_vectors_for(pipeline_output))
    assert conn.execute("SELECT COUNT(*) FROM utterances").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM commitments").fetchone()[0] == 1


def test_preflight_failure_has_no_side_effects(stores, pipeline_output) -> None:
    conn, chroma = stores
    vectors = _vectors_for(pipeline_output)
    vectors.pop(next(iter(vectors)))

    with pytest.raises(ValueError, match="embeddings keys"):
        persist_meeting(
            conn,
            chroma,
            pipeline_output,
            embeddings=vectors,
            embedder_version="test-v1",
        )

    assert get_meeting(conn, pipeline_output.raw.meeting_id) is None
    assert count_chunks(chroma) == 0


def test_preflight_is_side_effect_free(pipeline_output) -> None:
    expected = tuple(
        chunk.chunk_id for chunk in [*pipeline_output.l1_chunks, *pipeline_output.l2_chunks]
    )
    assert preflight_upsert_chunks(
        pipeline_output,
        embeddings=_vectors_for(pipeline_output),
        embedder_version="test-v1",
    ) == expected


def test_ready_duplicate_is_idempotent_without_chroma_calls(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores
    first = _persist(conn, chroma, pipeline_output)
    assert first.disposition == "created"

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("ready duplicate must not touch Chroma or CAS")

    monkeypatch.setattr("mb_storage.saga.upsert_prepared_chunks", forbidden)
    monkeypatch.setattr("mb_storage.saga.delete_chunks_by_ids", forbidden)
    monkeypatch.setattr("mb_storage.saga.compare_and_set_meeting_status", forbidden)

    duplicate = _persist(conn, chroma, pipeline_output)
    assert duplicate.disposition == "already_ready"
    assert duplicate.upserted_chunks == 0


def test_existing_project_mismatch_is_conflict(stores, pipeline_output) -> None:
    conn, chroma = stores
    _persist(conn, chroma, pipeline_output, project_id="project-a")

    with pytest.raises(PersistenceConflictError, match="project mismatch"):
        _persist(conn, chroma, pipeline_output, project_id="project-b")


def test_ingested_and_failed_require_reconcile(stores, pipeline_output) -> None:
    conn, chroma = stores
    from mb_storage.sqlite_repo import insert_meeting

    insert_meeting(conn, pipeline_output)
    with pytest.raises(MeetingRecoveryRequiredError) as pending:
        _persist(conn, chroma, pipeline_output)
    assert pending.value.status == "ingested"
    assert compare_and_set_meeting_status(
        conn, pipeline_output.raw.meeting_id, expected="ingested", desired="failed"
    )
    with pytest.raises(MeetingRecoveryRequiredError) as failed:
        _persist(conn, chroma, pipeline_output)
    assert failed.value.status == "failed"
    assert count_chunks(chroma) == 0


def test_upsert_failure_is_authorized_then_exactly_compensated(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores
    vectors = _vectors_for(pipeline_output)
    unrelated_id = "ffffffffffffffff#00001"
    chroma._collection.upsert(
        ids=[unrelated_id],
        embeddings=[[1.0, 0.0, 0.0, 0.0]],
        metadatas=[
            {
                "chunk_id": unrelated_id,
                "level": "L1",
                "project_id": "other",
                "meeting_id": "ffffffffffffffff",
                "meeting_started_at_ts": 0,
                "speaker_name": "Other",
                "seq": 1,
                "topic_labels_csv": "",
                "has_decision": False,
                "has_commitment": False,
                "embedder_version": "test-v1",
            }
        ],
        documents=["unrelated"],
    )

    def partial_then_fail(repo, prepared):
        chunk = pipeline_output.l1_chunks[0]
        repo._collection.upsert(
            ids=[chunk.chunk_id],
            embeddings=[vectors[chunk.chunk_id]],
            metadatas=[
                {
                    "chunk_id": chunk.chunk_id,
                    "level": "L1",
                    "project_id": "__mb_unassigned_project__",
                    "meeting_id": chunk.meeting_id,
                    "meeting_started_at_ts": 0,
                    "speaker_name": chunk.speakers[0],
                    "seq": 1,
                    "topic_labels_csv": "",
                    "has_decision": True,
                    "has_commitment": False,
                    "embedder_version": "test-v1",
                }
            ],
            documents=[chunk.text],
        )
        raise RuntimeError("secret transcript must not be logged")

    monkeypatch.setattr("mb_storage.saga.upsert_prepared_chunks", partial_then_fail)
    with pytest.raises(PersistenceFailedError) as caught:
        _persist(conn, chroma, pipeline_output)

    assert caught.value.phase == "upsert"
    assert caught.value.durable_status == "failed"
    assert caught.value.original_error_type == "RuntimeError"
    assert caught.value.compensation_succeeded is True
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "failed"
    assert get_chunk_ids(chroma, limit=100) == [unrelated_id]


def test_compensation_failure_preserves_failed_status_and_both_error_types(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores

    def fail_upsert(*args: Any, **kwargs: Any) -> int:
        raise OSError("raw body")

    def fail_delete(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError("raw cleanup body")

    monkeypatch.setattr("mb_storage.saga.upsert_prepared_chunks", fail_upsert)
    monkeypatch.setattr("mb_storage.saga.delete_chunks_by_ids", fail_delete)

    with pytest.raises(PersistenceFailedError) as caught:
        _persist(conn, chroma, pipeline_output)

    error = caught.value
    assert error.phase == "compensate"
    assert error.durable_status == "failed"
    assert error.original_error_type == "OSError"
    assert error.compensation_error_type == "TimeoutError"
    assert error.compensation_succeeded is False


def test_base_exception_is_not_caught_and_leaves_ingested(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores

    def interrupt(*args: Any, **kwargs: Any) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("mb_storage.saga.upsert_prepared_chunks", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _persist(conn, chroma, pipeline_output)

    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ingested"


def test_finalize_commit_then_raise_is_resolved_as_success(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores
    real_cas = compare_and_set_meeting_status

    def commit_then_raise(conn_arg, meeting_id, *, expected, desired):
        result = real_cas(
            conn_arg, meeting_id, expected=expected, desired=desired
        )
        if desired == "ready":
            raise sqlite3.OperationalError("ambiguous commit")
        return result

    monkeypatch.setattr("mb_storage.saga.compare_and_set_meeting_status", commit_then_raise)
    result = _persist(conn, chroma, pipeline_output)
    assert result.status == "ready"
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "ready"
    assert count_chunks(chroma) == len(_vectors_for(pipeline_output))


def test_finalize_failure_becomes_failed_and_compensates(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores
    real_cas = compare_and_set_meeting_status

    def fail_ready(conn_arg, meeting_id, *, expected, desired):
        if desired == "ready":
            raise RuntimeError("finalize broke")
        return real_cas(conn_arg, meeting_id, expected=expected, desired=desired)

    monkeypatch.setattr("mb_storage.saga.compare_and_set_meeting_status", fail_ready)
    with pytest.raises(PersistenceFailedError) as caught:
        _persist(conn, chroma, pipeline_output)
    assert caught.value.phase == "finalize"
    assert caught.value.compensation_succeeded is True
    assert get_meeting(conn, pipeline_output.raw.meeting_id).status == "failed"
    assert count_chunks(chroma) == 0


def test_indeterminate_finalize_never_deletes(
    stores, pipeline_output, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, chroma = stores
    deleted = False

    def fail_all_cas(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("status unavailable")

    def unreadable(*args: Any, **kwargs: Any):
        raise RuntimeError("read unavailable")

    def mark_deleted(*args: Any, **kwargs: Any) -> None:
        nonlocal deleted
        deleted = True

    monkeypatch.setattr("mb_storage.saga.compare_and_set_meeting_status", fail_all_cas)
    monkeypatch.setattr("mb_storage.saga._read_meeting_for_resolution", unreadable)
    monkeypatch.setattr("mb_storage.saga.delete_chunks_by_ids", mark_deleted)

    with pytest.raises(PersistenceFailedError) as caught:
        _persist(conn, chroma, pipeline_output)
    assert caught.value.durable_status is None
    assert caught.value.compensation_succeeded is None
    assert deleted is False
    assert count_chunks(chroma) == len(_vectors_for(pipeline_output))


def test_status_cas_guards_and_runtime_hydration(stores, pipeline_output) -> None:
    conn, _ = stores
    from mb_storage.sqlite_repo import insert_meeting

    insert_meeting(conn, pipeline_output)
    meeting_id = pipeline_output.raw.meeting_id
    assert compare_and_set_meeting_status(
        conn, meeting_id, expected="ingested", desired="ready"
    )
    assert not compare_and_set_meeting_status(
        conn, "ffffffffffffffff", expected="ingested", desired="failed"
    )
    with pytest.raises(ValueError, match="非法 meeting status transition"):
        compare_and_set_meeting_status(
            conn, meeting_id, expected="ready", desired="failed"
        )
    conn.execute("UPDATE meetings SET status='corrupt' WHERE id=?", (meeting_id,))
    conn.commit()
    with pytest.raises(ValueError, match="meetings.status"):
        get_meeting(conn, meeting_id)


def test_ready_only_list_and_search(stores, pipeline_output) -> None:
    conn, chroma = stores
    from mb_storage.sqlite_repo import insert_meeting

    insert_meeting(conn, pipeline_output)
    meeting_id = pipeline_output.raw.meeting_id
    assert list_meetings(conn) == []
    assert len(list_meetings(conn, statuses=("ingested",))) == 1
    assert search_utterances(conn, "API") == []

    assert compare_and_set_meeting_status(
        conn, meeting_id, expected="ingested", desired="ready"
    )
    assert [meeting.id for meeting in list_meetings(conn)] == [meeting_id]
    assert search_utterances(conn, "API")
    assert count_chunks(chroma) == 0  # read visibility is controlled by SQLite status


def test_failure_logs_redact_raw_exception_messages(
    stores,
    pipeline_output,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn, chroma = stores
    secret = "Alice secret transcript [1.0, 2.0, 3.0]"

    def fail(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError(secret)

    monkeypatch.setattr("mb_storage.saga.upsert_prepared_chunks", fail)
    caplog.set_level(logging.INFO)
    with pytest.raises(PersistenceFailedError) as caught:
        _persist(conn, chroma, pipeline_output)
    assert secret not in caplog.text
    assert caught.value.original_error_type == "RuntimeError"
    assert caught.value.compensation_succeeded is True
