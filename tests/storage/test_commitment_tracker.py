"""Commitment tracker integration tests — FakeLLM-driven, no real API calls."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_core.schemas import Chunk, Commitment, StateTransition
from mb_retrieval.commitment_tracker import (
    _build_tracker_prompt,
    run_due_date_scan,
)
from mb_storage.chroma_repo import close_chroma_repo, open_chroma_repo
from mb_storage.mappers import CommitmentWithState
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    append_state_transition,
    compare_and_set_meeting_status,
    get_commitments_by_meeting,
    get_transitions_for_commitment,
    insert_meeting,
    list_open_commitments,
)
from mb_shared.ids import make_commitment_id, make_meeting_id, make_transition_id, make_utterance_id


@pytest.fixture
def pipeline_output(
    tmp_path,
    tiny_srt_multi,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> PipelineOutput:
    import asyncio

    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, 5)]
    fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(meeting_id, 4),
            pass2_fixture_factory(meeting_id, utterance_ids),
            pass4_fixture,
        ]
    )
    return asyncio.run(run_pipeline(raw_text=tiny_srt_multi, llm=fake))


def test_list_open_commitments_empty(tmp_path, pipeline_output) -> None:
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output)
        result = list_open_commitments(conn)
        # commitments exist in the meeting but not yet promoted to ready
        assert len(result) == 0
    finally:
        close_database(conn)


def test_list_open_commitments_after_ready(
    tmp_path, pipeline_output
) -> None:
    from mb_storage.sqlite_repo import compare_and_set_meeting_status

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output)
        assert compare_and_set_meeting_status(
            conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
        )
        result = list_open_commitments(conn)
        assert len(result) == 1
        c, state = result[0].commitment, result[0].current_state
        assert c.owner == "张三"
        assert state == "PENDING"
    finally:
        close_database(conn)


def test_append_and_read_transition(tmp_path, pipeline_output) -> None:
    from mb_storage.sqlite_repo import compare_and_set_meeting_status, get_commitments_by_meeting
    from mb_shared.ids import make_transition_id

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output)
        compare_and_set_meeting_status(
            conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
        )
        commits = get_commitments_by_meeting(conn, pipeline_output.raw.meeting_id)
        assert len(commits) == 1
        cid = commits[0].commitment.id

        now = datetime.now(UTC)
        transition_id = make_transition_id(cid, 1)
        st = StateTransition(
            commitment_id=cid,
            from_state="PENDING",
            to_state="DONE",
            transition_time=now,
            trigger="LLM",
            confidence=0.9,
            evidence_meeting_id=pipeline_output.raw.meeting_id,
            evidence_chunk_id=pipeline_output.l1_chunks[0].chunk_id,
            reasoning="新会议确认登录重构已完成",
        )
        append_state_transition(
            conn, st, transition_id=transition_id, new_state="DONE"
        )
        history = get_transitions_for_commitment(conn, cid)
        assert len(history) == 1
        assert history[0].transition.to_state == "DONE"
        assert history[0].transition.trigger == "LLM"

        # current_state should now be DONE
        updated = get_commitments_by_meeting(conn, pipeline_output.raw.meeting_id)
        assert updated[0].current_state == "DONE"
    finally:
        close_database(conn)


def test_due_date_scan_updates_overdue(tmp_path, pipeline_output) -> None:
    from mb_storage.sqlite_repo import compare_and_set_meeting_status, get_commitments_by_meeting

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output)
        compare_and_set_meeting_status(
            conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
        )
        commits = get_commitments_by_meeting(conn, pipeline_output.raw.meeting_id)
        cid = commits[0].commitment.id
        conn.execute(
            "UPDATE commitments SET due_date = ? WHERE id = ?",
            ("2020-01-01T00:00:00.000Z", cid),
        )
        conn.commit()

        transitions = run_due_date_scan(conn)
        assert len(transitions) == 1
        assert transitions[0].to_state == "UNKNOWN"
        assert transitions[0].trigger == "RULE"

        # current_state should now be UNKNOWN
        updated = get_commitments_by_meeting(conn, pipeline_output.raw.meeting_id)
        assert updated[0].current_state == "UNKNOWN"
    finally:
        close_database(conn)


def test_tracker_prompt_contains_json_keyword() -> None:
    from mb_shared.ids import make_meeting_id

    meeting_id = make_meeting_id("test prompt")
    open_commits = [
        CommitmentWithState(
            commitment=Commitment(
                id=f"{meeting_id}#com#00001",
                owner="张三",
                action="完成登录重构",
                deadline=datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC),
                utterance_ids=[f"{meeting_id}#00001"],
                quote="我来改登录模块",
                confidence=0.85,
            ),
            current_state="PENDING",
        )
    ]
    chunks = [
        Chunk(
            chunk_id=f"{meeting_id}#00001",
            meeting_id=meeting_id,
            level="L1",
            utterance_ids=[f"{meeting_id}#00001"],
            text="登录重构已经完成，今天上线了。",
            text_span=None,
            token_count=10,
            speakers=["张三"],
            start_ms=0,
            end_ms=5000,
            topic=None,
            chunk_source="heuristic",
        )
    ]
    prompt = _build_tracker_prompt(open_commits, chunks)
    assert "JSON" in prompt.upper()
    assert "张三" in prompt
    assert "登录重构" in prompt
