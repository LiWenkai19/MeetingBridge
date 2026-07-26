"""Web meeting query facade tests."""

from __future__ import annotations

import threading

import pytest

from apps.web.services.meetings import get_meeting_detail, list_ready_meetings
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import compare_and_set_meeting_status, insert_meeting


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


def test_list_and_detail_hide_non_ready(tmp_path, pipeline_output) -> None:
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output)
        lock = threading.RLock()
        assert list_ready_meetings(conn, lock=lock) == []
        assert get_meeting_detail(conn, pipeline_output.raw.meeting_id, lock=lock) is None

        assert compare_and_set_meeting_status(
            conn,
            pipeline_output.raw.meeting_id,
            expected="ingested",
            desired="ready",
        )
        meetings = list_ready_meetings(conn, lock=lock)
        assert [meeting.id for meeting in meetings] == [pipeline_output.raw.meeting_id]
        detail = get_meeting_detail(conn, pipeline_output.raw.meeting_id, lock=lock)
        assert detail is not None
        assert len(detail.utterances) == 4
        assert len(detail.decisions) == 1
        assert len(detail.commitments) == 1
        # Pass4 摘要持久化断言
        assert isinstance(detail.meeting_summary, str)
        assert len(detail.meeting_summary) >= 300
        assert len(detail.tldr) == 3
        assert all(isinstance(item, str) and len(item) > 0 for item in detail.tldr)
    finally:
        close_database(conn)


def test_get_meeting_detail_not_found(tmp_path) -> None:
    conn = open_database(tmp_path)
    try:
        lock = threading.RLock()
        assert get_meeting_detail(conn, "ffffffffffffffff", lock=lock) is None
    finally:
        close_database(conn)