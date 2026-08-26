"""Web meeting query facade tests."""

from __future__ import annotations

import asyncio
import threading

import pytest

from apps.web.services.meetings import (
    complete_commitment,
    copy_meeting,
    create_project,
    delete_commitment,
    delete_decision,
    get_meeting_detail,
    list_all_commitments,
    list_contradictions,
    list_decision_paths,
    list_projects,
    list_ready_meetings,
    set_contradiction_status,
    update_commitment,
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


def test_create_project_persists_and_is_idempotent(tmp_path) -> None:
    """create_project 入库 (list_projects 可见, 0 ready 会议也返回), 重复创建幂等, 空 id 拒绝."""
    conn = open_database(tmp_path)
    try:
        lock = threading.RLock()
        assert create_project(conn, project_id="proj-new", lock=lock) is True
        # 已入库: list_projects 可见, name 缺省等于 id, 空项目 meeting_count=0
        projects = list_projects(conn, lock=lock)
        assert [p.id for p in projects] == ["proj-new"]
        assert projects[0].name == "proj-new"
        assert projects[0].meeting_count == 0
        # 幂等: 再建同 id 返回 False, 不报错, 不覆盖已有 name
        assert create_project(conn, project_id="proj-new", name="改名", lock=lock) is False
        assert [p.id for p in list_projects(conn, lock=lock)] == ["proj-new"]
        assert list_projects(conn, lock=lock)[0].name == "proj-new"
        # 空 / 全空白 id 拒绝
        with pytest.raises(ValueError):
            create_project(conn, project_id="   ", lock=lock)
    finally:
        close_database(conn)


def test_create_project_custom_name(tmp_path) -> None:
    conn = open_database(tmp_path)
    try:
        lock = threading.RLock()
        assert create_project(conn, project_id="proj-x", name="显示名", lock=lock) is True
        by_id = {p.id: p for p in list_projects(conn, lock=lock)}
        assert by_id["proj-x"].name == "显示名"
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


def test_project_summary_roundtrip(tmp_path, pipeline_output) -> None:
    """upsert_project_summary -> get_project_summary round-trip."""
    from datetime import UTC, datetime
    from mb_storage.sqlite_repo import (
        get_project_summary as _get_ps,
        upsert_project_summary as _upsert_ps,
    )

    conn = open_database(tmp_path)
    try:
        # 先建项目 + 一场会议
        conn.execute("INSERT INTO projects (id, name) VALUES ('proj1', 'proj1')")
        conn.commit()
        insert_meeting(conn, pipeline_output, project_id="proj1")
        compare_and_set_meeting_status(
            conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
        )

        # 项目总结初始为空
        ps = _get_ps(conn, "proj1")
        assert ps is not None
        assert ps.summary is None
        assert ps.tldr == []

        # 写入
        now = datetime.now(UTC)
        _upsert_ps(
            conn, "proj1",
            summary="项目概况测试内容" * 50,  # >300 字
            tldr=["要点1", "要点2"],
            updated_at=now,
        )
        # 读回
        ps = _get_ps(conn, "proj1")
        assert ps is not None
        assert ps.summary is not None and len(ps.summary) >= 300
        assert ps.tldr == ["要点1", "要点2"]
        assert ps.updated_at is not None
    finally:
        close_database(conn)


def test_service_get_project_summary(tmp_path, pipeline_output) -> None:
    """service facade get_project_summary with lock."""
    from datetime import UTC, datetime
    from mb_storage.sqlite_repo import upsert_project_summary as _upsert_ps

    conn = open_database(tmp_path)
    try:
        conn.execute("INSERT INTO projects (id, name) VALUES ('proj1', 'proj1')")
        conn.commit()
        _upsert_ps(conn, "proj1", summary="x" * 300, tldr=["a"], updated_at=datetime.now(UTC))
        from apps.web.services.meetings import get_project_summary as svc_get

        ps = svc_get(conn, project_id="proj1", lock=threading.RLock())
        assert ps is not None
        assert ps.summary == "x" * 300
        assert ps.tldr == ["a"]

        # 不存在的项目
        assert svc_get(conn, project_id="no-such", lock=threading.RLock()) is None
    finally:
        close_database(conn)


def test_list_project_timeline(tmp_path, pipeline_output) -> None:
    """timeline 返回会议级事件 (每 meeting + decisions/commitments 聚合)."""
    conn = open_database(tmp_path)
    try:
        conn.execute("INSERT INTO projects (id, name) VALUES ('proj1', 'proj1')")
        conn.commit()
        insert_meeting(conn, pipeline_output, project_id="proj1")
        compare_and_set_meeting_status(
            conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
        )
        from mb_storage.sqlite_repo import list_project_timeline as _timeline

        events = _timeline(conn, "proj1", limit=20)
        assert len(events) >= 1
        assert events[0].meeting_id == pipeline_output.raw.meeting_id
        assert len(events[0].decisions) >= 1
        assert len(events[0].pending_commitments) >= 1
    finally:
        close_database(conn)


def test_run_project_summary_aggregates(tmp_path, pipeline_output) -> None:
    """run_project_summary 读项目会议数据 -> LLM 聚合 (FakeLLM 注入 ProjectSummary)."""
    import asyncio
    from mb_core.passes.project_summary import run_project_summary
    from mb_core.schemas import ProjectSummary
    from mb_llm.testing import FakeLLM

    conn = open_database(tmp_path)
    try:
        conn.execute("INSERT INTO projects (id, name) VALUES ('proj1', 'proj1')")
        conn.commit()
        insert_meeting(conn, pipeline_output, project_id="proj1")
        compare_and_set_meeting_status(
            conn, pipeline_output.raw.meeting_id, expected="ingested", desired="ready"
        )
        fake_summary = ProjectSummary(
            project_summary="项目概况聚合结果" * 50,  # >300
            project_tldr=["要点1", "要点2"],
            key_decisions=["决策A"],
            open_commitments=["待办B"],
        )
        fake = FakeLLM(structured_responses=[fake_summary])
        result = asyncio.run(run_project_summary(conn, "proj1", fake))
        assert result.project_summary == fake_summary.project_summary
        assert result.project_tldr == ["要点1", "要点2"]
        assert result.key_decisions == ["决策A"]
    finally:
        close_database(conn)


def test_run_project_summary_empty_project_raises(tmp_path) -> None:
    """空项目 (无 ready 会议) raise ValueError."""
    import asyncio
    from mb_core.passes.project_summary import run_project_summary
    from mb_llm.testing import FakeLLM

    conn = open_database(tmp_path)
    try:
        conn.execute("INSERT INTO projects (id, name) VALUES ('empty', 'empty')")
        conn.commit()
        fake = FakeLLM(structured_responses=[])
        try:
            asyncio.run(run_project_summary(conn, "empty", fake))
            raise AssertionError("应抛 ValueError")
        except ValueError:
            pass  # expected
    finally:
        close_database(conn)


def test_complete_commitment_marks_done_and_idempotent(tmp_path, pipeline_output) -> None:
    """complete_commitment: PENDING→DONE 记 MANUAL transition; 已 DONE/不存在幂等返回 False."""
    from mb_storage.sqlite_repo import get_transitions_for_commitment

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")
        cid = get_commitments_by_meeting(conn, mid)[0].commitment.id
        lock = threading.RLock()

        assert complete_commitment(conn, commitment_id=cid, lock=lock) is True
        assert get_commitments_by_meeting(conn, mid)[0].current_state == "DONE"

        history = get_transitions_for_commitment(conn, cid)
        assert len(history) == 1
        assert history[0].transition.trigger == "MANUAL"
        assert history[0].transition.to_state == "DONE"
        assert history[0].transition.confidence == 1.0
        assert history[0].transition.evidence_meeting_id is None

        # 已 DONE -> False, 不追加第二条 transition
        assert complete_commitment(conn, commitment_id=cid, lock=lock) is False
        assert len(get_transitions_for_commitment(conn, cid)) == 1
        # 不存在 -> False
        assert (
            complete_commitment(
                conn, commitment_id="ffffffffffffffff#com#00001", lock=lock
            )
            is False
        )
    finally:
        close_database(conn)


def test_update_commitment_edits_fields(tmp_path, pipeline_output) -> None:
    """update_commitment: 改 content/owner/deadline; 空 content 抛 ValueError; 不存在 False."""
    from datetime import UTC, datetime

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")
        cid = get_commitments_by_meeting(conn, mid)[0].commitment.id
        lock = threading.RLock()

        new_deadline = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
        assert (
            update_commitment(
                conn,
                commitment_id=cid,
                content="更新后的待办",
                owner="新负责人",
                deadline=new_deadline,
                lock=lock,
            )
            is True
        )
        updated = get_commitments_by_meeting(conn, mid)[0]
        assert updated.commitment.action == "更新后的待办"
        assert updated.commitment.owner == "新负责人"
        assert updated.commitment.deadline == new_deadline

        # 空 content -> ValueError
        with pytest.raises(ValueError):
            update_commitment(
                conn, commitment_id=cid, content="   ", owner="x", deadline=None, lock=lock
            )

        # 不存在 -> False
        assert (
            update_commitment(
                conn,
                commitment_id="ffffffffffffffff#com#00001",
                content="x",
                owner="y",
                deadline=None,
                lock=lock,
            )
            is False
        )
    finally:
        close_database(conn)


def test_list_all_commitments_groups_by_state(tmp_path, pipeline_output) -> None:
    """Kanban 数据源: list_all_commitments 按 current_state 分组, DONE 也返回."""
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")
        cid = get_commitments_by_meeting(conn, mid)[0].commitment.id
        lock = threading.RLock()

        grouped = list_all_commitments(conn, lock=lock)
        assert len(grouped["PENDING"]) == 1
        assert len(grouped["DONE"]) == 0

        complete_commitment(conn, commitment_id=cid, lock=lock)
        grouped = list_all_commitments(conn, lock=lock)
        assert len(grouped["PENDING"]) == 0
        assert len(grouped["DONE"]) == 1
        assert grouped["DONE"][0].commitment.id == cid
    finally:
        close_database(conn)


def test_contradiction_list_and_status_roundtrip(tmp_path, pipeline_output) -> None:
    """list_contradictions facade + set_contradiction_status round-trip (project/status 过滤)."""
    from mb_core.schemas import Contradiction
    from mb_shared.ids import make_contradiction_id
    from mb_storage.sqlite_repo import insert_contradiction as _insert_contradiction

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, pipeline_output, project_id="proj1")
        mid = pipeline_output.raw.meeting_id
        compare_and_set_meeting_status(conn, mid, expected="ingested", desired="ready")
        lock = threading.RLock()

        contradiction = Contradiction(
            id=make_contradiction_id(
                "decision_reversal", mid + "#dec#00001", mid + "#dec#00002", mid
            ),
            type="decision_reversal",
            severity="major",
            status="open",
            description="后来会议推翻了早先决策",
            entity_kind_a="decision",
            entity_id_a=mid + "#dec#00001",
            entity_kind_b="decision",
            entity_id_b=mid + "#dec#00002",
            detected_meeting_id=mid,
            evidence_chunk_id=pipeline_output.l2_chunks[0].chunk_id,
            reasoning="测试判据",
            confidence=0.8,
        )
        assert _insert_contradiction(conn, contradiction, project_id="proj1") is True

        listed = list_contradictions(conn, lock=lock, project_id="proj1")
        assert [c.id for c in listed] == [contradiction.id]
        # 其他项目过滤为空
        assert list_contradictions(conn, lock=lock, project_id="other") == []
        # status 过滤
        assert list_contradictions(conn, lock=lock, project_id="proj1", status="resolved") == []

        assert (
            set_contradiction_status(
                conn, contradiction_id=contradiction.id, status="resolved", lock=lock
            )
            is True
        )
        listed = list_contradictions(conn, lock=lock, project_id="proj1")
        assert listed[0].status == "resolved"
        assert list_contradictions(conn, lock=lock, project_id="proj1", status="open") == []
        # 不存在的 id -> False
        assert (
            set_contradiction_status(
                conn, contradiction_id="ffffffffffffffff", status="resolved", lock=lock
            )
            is False
        )
    finally:
        close_database(conn)


def test_list_decision_paths_builds_reversal_chain(
    tmp_path,
    tiny_srt_multi: str,
    tiny_srt_monologue: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    """list_decision_paths: 决策反转链 = [父, 子]; 孤立决策不列; 项目过滤生效."""
    from mb_shared.ids import make_meeting_id, make_utterance_id
    from mb_storage.sqlite_repo import set_decision_parent as _set_decision_parent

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
        out_parent = asyncio.run(_make(tiny_srt_multi, 4))
        out_child = asyncio.run(_make(tiny_srt_monologue, 4))
        insert_meeting(conn, out_parent, project_id="proj1")
        insert_meeting(conn, out_child, project_id="proj1")
        compare_and_set_meeting_status(
            conn, out_parent.raw.meeting_id, expected="ingested", desired="ready"
        )
        compare_and_set_meeting_status(
            conn, out_child.raw.meeting_id, expected="ingested", desired="ready"
        )

        parent_id = get_decisions_by_meeting(conn, out_parent.raw.meeting_id)[0].id
        child_id = get_decisions_by_meeting(conn, out_child.raw.meeting_id)[0].id

        # 未建链 -> 无 parent -> 空
        assert list_decision_paths(conn, lock=threading.RLock(), project_id="proj1") == []

        assert _set_decision_parent(conn, child_id, parent_id) is True

        paths = list_decision_paths(conn, lock=threading.RLock(), project_id="proj1")
        assert len(paths) == 1
        assert [d.id for d in paths[0]] == [parent_id, child_id]

        # 其他项目 -> 空
        assert list_decision_paths(conn, lock=threading.RLock(), project_id="other") == []
    finally:
        close_database(conn)
