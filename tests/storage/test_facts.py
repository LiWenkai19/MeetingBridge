"""Fact storage tests — SQLite repo 层 (阶段 B, ADR-013)."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import date

import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_core.schemas import Fact
from mb_shared.ids import make_fact_id, make_meeting_id, make_utterance_id
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    close_fact,
    compare_and_set_meeting_status,
    insert_fact,
    insert_meeting,
    list_facts,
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


def _fact(meeting_id: str, *, entity: str = "市场", attribute: str = "目标人群", value: str = "Z世代") -> Fact:
    return Fact(
        id=make_fact_id(entity, attribute, value, meeting_id),
        entity=entity,
        attribute=attribute,
        value=value,
        valid_from=date(2026, 7, 1),
        valid_to=None,
        source_meeting_id=meeting_id,
        quote="目标人群定位为 Z 世代",
        confidence=0.9,
    )


def _ready(conn: sqlite3.Connection, output: PipelineOutput, project_id: str) -> None:
    insert_meeting(conn, output, project_id=project_id)
    compare_and_set_meeting_status(
        conn, output.raw.meeting_id, expected="ingested", desired="ready"
    )


def test_insert_fact_idempotent(tmp_path, pipeline_output) -> None:
    """INSERT OR IGNORE: 同 id 重插返回 False, 只落 1 行。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        f = _fact(pipeline_output.raw.meeting_id)
        assert insert_fact(conn, f) is True
        assert insert_fact(conn, f) is False  # 幂等
        assert len(list_facts(conn)) == 1
    finally:
        close_database(conn)


def test_list_facts_filters(tmp_path, pipeline_output) -> None:
    """project 过滤 + active_only 过滤。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        mid = pipeline_output.raw.meeting_id
        f = _fact(mid)
        insert_fact(conn, f)

        assert len(list_facts(conn, project_id="proj1")) == 1
        assert list_facts(conn, project_id="other") == []
        # active_only: valid_to IS NULL 才列
        assert len(list_facts(conn, project_id="proj1", active_only=True)) == 1

        # close 后 active_only 不再列
        close_fact(conn, f.id, valid_to=date(2026, 8, 1))
        assert list_facts(conn, project_id="proj1", active_only=True) == []
        assert len(list_facts(conn, project_id="proj1")) == 1  # 全量仍列 (保留审计)
    finally:
        close_database(conn)


def test_close_fact_roundtrip(tmp_path, pipeline_output) -> None:
    """close_fact: valid_to 被置; 不存在返回 False。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        f = _fact(pipeline_output.raw.meeting_id)
        insert_fact(conn, f)

        assert close_fact(conn, f.id, valid_to=date(2026, 8, 1)) is True
        assert list_facts(conn)[0].valid_to == date(2026, 8, 1)
        assert close_fact(conn, "ffffffffffffffff", valid_to=date(2026, 8, 1)) is False
    finally:
        close_database(conn)


def test_fact_check_rejects_invalid_confidence(tmp_path, pipeline_output) -> None:
    """facts 表 CHECK 约束拒绝 confidence 越界 (0..1)。"""
    conn = open_database(tmp_path)
    try:
        _ready(conn, pipeline_output, "proj1")
        mid = pipeline_output.raw.meeting_id
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO facts (id, entity, attribute, value, valid_from, "
                " source_meeting_id, quote, confidence) "
                "VALUES ('a1b2c3d4e5f6a7b8', '市场', '目标人群', 'Z世代', '2026-07-01', ?, 'q', 1.5)",
                (mid,),
            )
        conn.rollback()
    finally:
        close_database(conn)
