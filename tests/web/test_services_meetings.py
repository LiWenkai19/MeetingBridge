"""Web meeting query facade tests."""

from __future__ import annotations

import asyncio
import threading

import pytest

from apps.web.services.meetings import (
    copy_meeting,
    delete_commitment,
    delete_decision,
    get_meeting_detail,
    list_projects,
    list_ready_meetings,
)
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.chroma_repo import close_chroma_repo, count_chunks, open_chroma_repo
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    get_commitments_by_meeting,
    get_decisions_by_meeting,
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

def test_copy_meeting_to_other_project(tmp_path, pipeline_output) -> None:
    """复制源会议到其他项目: 新 meeting_id 不同, 内容一致, 幂等, 跨项目独立."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        # 源会议 ready, 归 proj1
        src_mid = pipeline_output.raw.meeting_id
        insert_meeting(conn, pipeline_output, project_id="proj1")
        compare_and_set_meeting_status(conn, src_mid, expected="ingested", desired="ready")
        src_uts = [u.text for u in get_utterances_by_meeting(conn, src_mid)]

        # 复制到 proj2
        new_mid = copy_meeting(
            conn, chroma,
            source_meeting_id=src_mid,
            target_project_id="proj2",
            lock=threading.RLock(),
        )
        assert new_mid != src_mid  # 不同 meeting_id
        detail = get_meeting_detail(conn, new_mid, lock=threading.RLock())
        assert detail is not None
        assert detail.record.project_id == "proj2"
        assert detail.record.status == "ready"  # 直接就绪
        # 内容一致
        new_uts = [u.text for u in get_utterances_by_meeting(conn, new_mid)]
        assert new_uts == src_uts
        # utterance id 前缀换成新 meeting_id
        assert all(uid.startswith(new_mid) for uid in [u.utterance_id for u in get_utterances_by_meeting(conn, new_mid)])

        # 幂等: 同源同 target 二次复制 -> 同 new_mid (不重复插入)
        new_mid2 = copy_meeting(
            conn, chroma,
            source_meeting_id=src_mid,
            target_project_id="proj2",
            lock=threading.RLock(),
        )
        assert new_mid2 == new_mid

        # 跨项目独立: proj2 列表有复制副本
        proj2_meetings = list_ready_meetings(conn, lock=threading.RLock(), project_id="proj2")
        assert [m.id for m in proj2_meetings] == [new_mid]
        # Chroma: 源没走 saga persist (测试用 insert_meeting 只写 SQLite), 源 chunks=0;
        # copy_chunks_by_meeting 读源空 -> 副本也 0 (不报错, 返回 0).
        assert count_chunks(chroma) == 0
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_delete_commitment_cascades_history(tmp_path, pipeline_output) -> None:
    """删一条 commitment 连带删它的 state_transitions; 不影响其他 commitment."""
    from mb_storage.sqlite_repo import (
        append_state_transition,
        get_transitions_for_commitment,
    )
    from mb_shared.ids import make_transition_id
    from mb_core.schemas import StateTransition
    from datetime import UTC, datetime

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")
        comms = get_commitments_by_meeting(conn, mid)
        assert len(comms) == 1
        cid = comms[0].commitment.id

        # 给它加一条 state_transition (LLM trigger 需 evidence_chunk_id, 用 pipeline 的 L2 chunk)
        st = StateTransition(
            commitment_id=cid,
            from_state="PENDING",
            to_state="DONE",
            transition_time=datetime.now(UTC),
            trigger="LLM",
            confidence=0.9,
            evidence_meeting_id=mid,
            evidence_chunk_id=pipeline_output.l2_chunks[0].chunk_id,
            reasoning="test",
        )
        append_state_transition(conn, st, transition_id=make_transition_id(cid, 1), new_state="DONE")
        assert len(get_transitions_for_commitment(conn, cid)) == 1

        # 删 commitment
        deleted = delete_commitment(conn, commitment_id=cid, lock=threading.RLock())
        assert deleted is True
        # commitment 没了
        assert get_commitments_by_meeting(conn, mid) == []
        # state_transitions 也连带删了
        assert get_transitions_for_commitment(conn, cid) == []
        # decisions 不受影响
        assert len(get_decisions_by_meeting(conn, mid)) == 1

        # 幂等: 再删同一 id -> False
        assert delete_commitment(conn, commitment_id=cid, lock=threading.RLock()) is False
    finally:
        close_database(conn)


def test_delete_decision(tmp_path, pipeline_output) -> None:
    """删一条 decision; 不影响 commitment."""
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")
        decs = get_decisions_by_meeting(conn, mid)
        assert len(decs) == 1
        did = decs[0].id

        deleted = delete_decision(conn, decision_id=did, lock=threading.RLock())
        assert deleted is True
        assert get_decisions_by_meeting(conn, mid) == []
        # commitment 不受影响
        assert len(get_commitments_by_meeting(conn, mid)) == 1

        # 幂等
        assert delete_decision(conn, decision_id=did, lock=threading.RLock()) is False
    finally:
        close_database(conn)
