"""Contradiction storage tests — SQLite repo 层 (Step 2, ADR-012).

覆盖 5 个 repo 函数 (insert/list/set_status/list_decisions/set_decision_parent)
+ contradictions 表 5 处 CHECK 约束拒绝非法枚举。
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_core.schemas import Contradiction, ContradictionSeverity, ContradictionType
from mb_shared.ids import make_contradiction_id, make_decision_id, make_meeting_id, make_utterance_id
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    get_decisions_by_meeting,
    insert_contradiction,
    insert_meeting,
    list_contradictions,
    list_decisions_by_project,
    set_contradiction_status,
    set_decision_parent,
)


@pytest.fixture
def pipeline_output(
    tiny_srt_multi,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> PipelineOutput:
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


def _contradiction(
    meeting_id: str,
    *,
    type_: ContradictionType = "decision_reversal",
    severity: ContradictionSeverity = "major",
    entity_id_b: str | None = None,
) -> Contradiction:
    a = make_decision_id(meeting_id, 1)
    b = entity_id_b or make_decision_id(meeting_id, 2)
    return Contradiction(
        id=make_contradiction_id(type_, a, b, meeting_id),
        type=type_,
        severity=severity,
        status="open",
        description="测试矛盾",
        entity_kind_a="decision",
        entity_id_a=a,
        entity_kind_b="decision",
        entity_id_b=b,
        detected_meeting_id=meeting_id,
        evidence_chunk_id=None,
        reasoning="测试判据",
        confidence=0.8,
    )


def _ready(conn: sqlite3.Connection, output: PipelineOutput, project_id: str) -> None:
    insert_meeting(conn, output, project_id=project_id)
    compare_and_set_meeting_status(
        conn, output.raw.meeting_id, expected="ingested", desired="ready"
    )


def test_insert_contradiction_idempotent(tmp_path, pipeline_output) -> None:
    """INSERT OR IGNORE: 同 id 重插返回 False, 只落 1 行。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        c = _contradiction(pipeline_output.raw.meeting_id)

        assert insert_contradiction(conn, c, project_id="proj1") is True
        assert insert_contradiction(conn, c, project_id="proj1") is False  # 幂等
        assert len(list_contradictions(conn)) == 1
    finally:
        close_database(conn)


def test_list_contradictions_filters_and_sort(tmp_path, pipeline_output) -> None:
    """project/status 过滤 + severity 排序 (critical > major > minor)。

    注: make_contradiction_id 哈希不含 severity, 同实体对不同 severity 会撞 id,
    故用不同 entity_id_b 区分三条矛盾。
    """
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        mid = pipeline_output.raw.meeting_id
        insert_contradiction(
            conn, _contradiction(mid, severity="minor", entity_id_b=make_decision_id(mid, 2)),
            project_id="proj1",
        )
        insert_contradiction(
            conn, _contradiction(mid, severity="critical", entity_id_b=make_decision_id(mid, 3)),
            project_id="proj1",
        )
        insert_contradiction(
            conn, _contradiction(mid, severity="major", entity_id_b=make_decision_id(mid, 4)),
            project_id="proj1",
        )

        # project 过滤
        assert len(list_contradictions(conn, project_id="proj1")) == 3
        assert list_contradictions(conn, project_id="nonexistent") == []

        # severity 排序: critical > major > minor
        sev = [c.severity for c in list_contradictions(conn, project_id="proj1")]
        assert sev == ["critical", "major", "minor"]

        # status 过滤
        assert list_contradictions(conn, project_id="proj1", status="resolved") == []
    finally:
        close_database(conn)


def test_set_contradiction_status_roundtrip(tmp_path, pipeline_output) -> None:
    """set_contradiction_status: resolved round-trip; 不存在 id 返回 False。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        c = _contradiction(pipeline_output.raw.meeting_id)
        insert_contradiction(conn, c, project_id="proj1")

        assert set_contradiction_status(conn, c.id, "resolved") is True
        assert list_contradictions(conn)[0].status == "resolved"
        assert set_contradiction_status(conn, "ffffffffffffffff", "resolved") is False
    finally:
        close_database(conn)


def test_contradiction_check_rejects_invalid_enum(tmp_path, pipeline_output) -> None:
    """contradictions 表 CHECK 约束拒绝非法 type / severity / status。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        mid = pipeline_output.raw.meeting_id

        def _raw(type_: str, severity: str, status: str) -> None:
            conn.execute(
                "INSERT INTO contradictions "
                "(id, type, severity, status, description, entity_kind_a, entity_kind_b, "
                " detected_meeting_id, reasoning, confidence) "
                "VALUES ('a1b2c3d4e5f6a7b8', ?, ?, ?, 'x', 'decision', 'decision', ?, 'r', 0.5)",
                (type_, severity, status, mid),
            )

        with pytest.raises(sqlite3.IntegrityError):
            _raw("invalid_type", "major", "open")
        with pytest.raises(sqlite3.IntegrityError):
            _raw("decision_reversal", "invalid_severity", "open")
        with pytest.raises(sqlite3.IntegrityError):
            _raw("decision_reversal", "major", "invalid_status")
    finally:
        close_database(conn)


def test_list_decisions_by_project_filters(tmp_path, pipeline_output) -> None:
    """list_decisions_by_project: 跨会议列决策 + project 过滤 + 只 ready。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        mid = pipeline_output.raw.meeting_id

        assert len(list_decisions_by_project(conn, project_id="proj1")) == 1
        assert list_decisions_by_project(conn, project_id="other") == []
        assert list_decisions_by_project(conn, project_id="proj1")[0].id == make_decision_id(mid, 1)
    finally:
        close_database(conn)


def test_set_decision_parent_roundtrip_and_self_loop(
    tmp_path,
    tiny_srt_multi,
    tiny_srt_monologue,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    """set_decision_parent: 正常建链 + self-loop 拒绝 (CHECK) + 不存在返回 False。"""

    async def _make(raw_text: str) -> PipelineOutput:
        mid = make_meeting_id(raw_text.lstrip("﻿"))
        uids = [make_utterance_id(mid, i) for i in range(1, 5)]
        fake = make_fake_llm(
            structured_responses=[
                pass1_fixture_factory(mid, 4),
                pass2_fixture_factory(mid, uids),
                pass4_fixture,
            ]
        )
        return await run_pipeline(raw_text=raw_text, llm=fake)

    conn = open_database(tmp_path)
    try:
        out_parent = asyncio.run(_make(tiny_srt_multi))
        out_child = asyncio.run(_make(tiny_srt_monologue))
        _ready(conn, out_parent, "proj1")
        _ready(conn, out_child, "proj1")

        parent_id = get_decisions_by_meeting(conn, out_parent.raw.meeting_id)[0].id
        child_id = get_decisions_by_meeting(conn, out_child.raw.meeting_id)[0].id

        # 不存在 -> False
        assert set_decision_parent(conn, "ffffffffffffffff", parent_id) is False

        # self-loop -> CHECK 拒绝 (IntegrityError)
        with pytest.raises(sqlite3.IntegrityError):
            set_decision_parent(conn, child_id, child_id)

        # 正常建链
        assert set_decision_parent(conn, child_id, parent_id) is True
        updated = get_decisions_by_meeting(conn, out_child.raw.meeting_id)
        assert updated[0].parent_decision_id == parent_id
    finally:
        close_database(conn)
