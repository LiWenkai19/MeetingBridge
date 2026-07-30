"""Web meeting query facade tests."""

from __future__ import annotations

import asyncio
import threading

import pytest

from apps.web.services.meetings import get_meeting_detail, list_projects, list_ready_meetings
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


def test_list_projects_empty(tmp_path) -> None:
    conn = open_database(tmp_path)
    try:
        assert list_projects(conn, lock=threading.RLock()) == []
    finally:
        close_database(conn)


def test_list_projects_counts_only_ready(
    tmp_path,
    tiny_srt_multi: str,
    tiny_srt_monologue: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    """meeting_count only counts status='ready'; ingested/failed excluded."""
    from mb_shared.ids import make_meeting_id, make_utterance_id

    async def _make(raw_text: str, n_utter: int) -> PipelineOutput:
        mid = make_meeting_id(raw_text.lstrip("﻿"))
        uids = [make_utterance_id(mid, i) for i in range(1, n_utter + 1)]
        fake = make_fake_llm(
            structured_responses=[
                pass1_fixture_factory(mid, n_utter),
                pass2_fixture_factory(mid, uids),
                pass4_fixture,
            ]
        )
        return await run_pipeline(raw_text=raw_text, llm=fake)

    conn = open_database(tmp_path)
    try:
        out_a = asyncio.run(_make(tiny_srt_multi, 4))
        out_b = asyncio.run(_make(tiny_srt_monologue, 4))

        # project "proj-a": ready -> count 1
        insert_meeting(conn, out_a, project_id="proj-a")
        compare_and_set_meeting_status(
            conn, out_a.raw.meeting_id, expected="ingested", desired="ready"
        )
        # project "proj-b": still ingested (not ready) -> count 0
        insert_meeting(conn, out_b, project_id="proj-b")
        projects = list_projects(conn, lock=threading.RLock())
        by_id = {p.id: p for p in projects}
        assert by_id["proj-a"].meeting_count == 1
        assert by_id["proj-b"].meeting_count == 0  # ingested not counted
        # name defaults to id (Task 23 _ensure_project behavior)
        assert by_id["proj-a"].name == "proj-a"
    finally:
        close_database(conn)


def test_list_projects_ordering_desc(
    tmp_path,
    tiny_srt_multi: str,
    tiny_srt_monologue: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    """Projects ordered by created_at DESC (newest first)."""
    from mb_shared.ids import make_meeting_id, make_utterance_id

    async def _make(raw_text: str, n_utter: int) -> PipelineOutput:
        mid = make_meeting_id(raw_text.lstrip("﻿"))
        uids = [make_utterance_id(mid, i) for i in range(1, n_utter + 1)]
        fake = make_fake_llm(
            structured_responses=[
                pass1_fixture_factory(mid, n_utter),
                pass2_fixture_factory(mid, uids),
                pass4_fixture,
            ]
        )
        return await run_pipeline(raw_text=raw_text, llm=fake)

    conn = open_database(tmp_path)
    try:
        out_first = asyncio.run(_make(tiny_srt_multi, 4))
        out_second = asyncio.run(_make(tiny_srt_monologue, 4))
        # Insert in order; proj-second row written later (newer created_at).
        insert_meeting(conn, out_first, project_id="proj-first")
        insert_meeting(conn, out_second, project_id="proj-second")
        projects = list_projects(conn, lock=threading.RLock())
        ids = [p.id for p in projects]
        # newest-first means proj-second before proj-first.
        assert ids.index("proj-second") < ids.index("proj-first")
    finally:
        close_database(conn)