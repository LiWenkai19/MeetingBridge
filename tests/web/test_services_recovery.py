"""Recovery service tests — reset_meeting (stuck) + delete_meeting (ready)."""

from __future__ import annotations

import threading

import pytest

from apps.web.services.recovery import delete_meeting, reset_meeting
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.chroma_repo import close_chroma_repo, open_chroma_repo
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    delete_meeting as _delete_meeting_gated,
    delete_meeting_any,
    get_meeting,
    get_utterances_by_meeting,
    insert_meeting,
)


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


# ─── delete_meeting (service, ready 会议) ──────────────────────


def test_delete_meeting_removes_ready(tmp_path, pipeline_output) -> None:
    """service delete_meeting 删 ready 会议 (SQLite 级联), 返回 True."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")
        assert get_meeting(conn, mid) is not None

        ok = delete_meeting(conn, chroma, mid, lock=threading.RLock())
        assert ok is True
        # 会议 + 级联子表全删
        assert get_meeting(conn, mid) is None
        assert get_utterances_by_meeting(conn, mid) == []
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_delete_meeting_refuses_non_ready(tmp_path, pipeline_output) -> None:
    """非 ready (ingested) 会议 service delete_meeting 拒绝, 返回 False, 不删."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id  # status = 'ingested'

        ok = delete_meeting(conn, chroma, mid, lock=threading.RLock())
        assert ok is False
        assert get_meeting(conn, mid) is not None
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_delete_meeting_not_found(tmp_path) -> None:
    """不存在的会议 -> 返回 False."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        assert delete_meeting(conn, chroma, "ffffffffffffffff", lock=threading.RLock()) is False
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


# ─── 存储层 delete_meeting (恢复路径 gate) vs delete_meeting_any ──


def test_delete_meeting_storage_gate_refuses_ready(tmp_path, pipeline_output) -> None:
    """存储层 delete_meeting 拒绝 ready (恢复路径契约不变)."""
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")

        with pytest.raises(ValueError):
            _delete_meeting_gated(conn, mid)
        assert get_meeting(conn, mid) is not None
    finally:
        close_database(conn)


def test_delete_meeting_storage_gate_allows_stuck(tmp_path, pipeline_output) -> None:
    """存储层 delete_meeting 仍允许删 ingested/failed (reset 路径)."""
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id  # status = 'ingested'

        _delete_meeting_gated(conn, mid)
        assert get_meeting(conn, mid) is None
    finally:
        close_database(conn)


def test_delete_meeting_any_removes_ready_and_idempotent(tmp_path, pipeline_output) -> None:
    """delete_meeting_any 删任意 status (含 ready), 二次调用 no-op."""
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")

        delete_meeting_any(conn, mid)
        assert get_meeting(conn, mid) is None
        delete_meeting_any(conn, mid)  # 幂等 no-op
    finally:
        close_database(conn)


# ─── reset_meeting (stuck) 回归: 重构后仍可用 ─────────────────


def test_reset_meeting_stuck(tmp_path, pipeline_output) -> None:
    """reset_meeting 删 stuck (ingested) 会议 (SQLite + Chroma)."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id  # status = 'ingested'

        ok = reset_meeting(conn, chroma, mid, lock=threading.RLock())
        assert ok is True
        assert get_meeting(conn, mid) is None
    finally:
        close_chroma_repo(chroma)
        close_database(conn)
