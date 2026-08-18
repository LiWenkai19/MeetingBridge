"""QA question-example builder tests (apps.web.services.qa_examples)."""

from __future__ import annotations

import threading

from apps.web.services.qa_examples import (
    QuestionExample,
    build_question_examples,
    pick_question_round,
)
from mb_core.pipeline import run_pipeline
from mb_shared.ids import make_meeting_id, make_utterance_id
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import compare_and_set_meeting_status, insert_meeting


async def test_build_question_examples_data_driven(
    tmp_path,
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    """指定项目时含针对该项目的具体化示例; 全部项目范围只含通用模板。"""
    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, 5)]
    fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(meeting_id, 4),
            pass2_fixture_factory(meeting_id, utterance_ids),
            pass4_fixture,
        ]
    )
    output = await run_pipeline(raw_text=tiny_srt_multi, llm=fake)

    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, output, project_id="proj-x")
        compare_and_set_meeting_status(
            conn,
            output.raw.meeting_id,
            expected="ingested",
            desired="ready",
        )

        # 指定项目 → 针对该项目的具体化示例 + 通用模板兜底
        pool = build_question_examples(conn, lock=threading.RLock(), project_id="proj-x")
        questions = [ex.question for ex in pool]
        assert pool, "示例池不应为空"
        assert all(q.strip() for q in questions), "示例问题文本不应为空"
        assert any("决策追溯报告" in q for q in questions), "通用模板应兜底"
        assert any("从 API v1 迁移到 v2" in q for q in questions), (
            "具体化示例应拼接该项目的真实 decision statement"
        )
        assert any(ex.is_concrete for ex in pool), "指定项目时应含具体化示例"

        # 全部项目 → 仅通用模板 (宽泛), 无具体化示例
        all_pool = build_question_examples(conn, lock=threading.RLock(), project_id=None)
        assert all_pool, "全部项目范围下示例池不应为空"
        assert all(not ex.is_concrete for ex in all_pool), (
            "全部项目范围下不应有具体化示例 (应宽泛通用)"
        )
    finally:
        close_database(conn)


def test_build_question_examples_empty_db(tmp_path) -> None:
    """无任何会议时, 仍返回通用模板兜底 (池永不为空)。"""
    conn = open_database(tmp_path)
    try:
        pool = build_question_examples(conn, lock=threading.RLock(), project_id=None)
        assert pool, "空库时也应返回通用模板示例"
        assert all(ex.question.strip() for ex in pool)
    finally:
        close_database(conn)


def test_pick_question_round_no_repeat() -> None:
    """连续多轮抽取互不重复, 且每轮数量正确 (支撑"换一批" 3~4 轮不重样)。"""
    pool = [QuestionExample(icon="x", question=f"q{i}") for i in range(12)]
    seen: set[str] = set()
    for r in range(4):
        picked = pick_question_round(pool, round_idx=r, count=3)
        assert len(picked) == 3, f"第 {r} 轮应恰好 3 条"
        for ex in picked:
            assert ex.question not in seen, f"第 {r} 轮出现重复示例 {ex.question}"
            seen.add(ex.question)
    assert len(seen) == 12  # 4 轮 × 3 条覆盖整个池子, 全程无重复


def test_pick_question_round_no_repeat_non_divisible() -> None:
    """非整除池 (13/17 条) 前 4 轮仍互不重复 — "不重复"不受池大小整除性影响。"""
    for size in (13, 17):
        pool = [QuestionExample(icon="x", question=f"q{i}") for i in range(size)]
        seen: set[str] = set()
        for r in range(4):
            picked = pick_question_round(pool, round_idx=r, count=3)
            assert len(picked) == 3, f"size={size} 第 {r} 轮应恰好 3 条"
            for ex in picked:
                assert (
                    ex.question not in seen
                ), f"size={size} 第 {r} 轮出现重复示例 {ex.question}"
                seen.add(ex.question)
        assert len(seen) == 12  # 4 轮 × 3 条全程无重复


def test_pick_question_round_concrete_first() -> None:
    """具体化示例排在前面的轮次, 不会被通用模板挤到看不见。"""
    concrete = [
        QuestionExample(icon="🔍", question=f"c{i}", is_concrete=True)
        for i in range(9)
    ]
    generic = [QuestionExample(icon="x", question=f"g{i}") for i in range(12)]
    pool = concrete + generic

    first_nine: list[str] = []
    for r in range(3):  # 前 3 轮 = 9 条槽位
        picked = pick_question_round(pool, round_idx=r, count=3)
        first_nine.extend(ex.question for ex in picked)

    assert set(first_nine) == {f"c{i}" for i in range(9)}, (
        "前 9 条应恰好覆盖全部 9 条具体化示例, 不被模板挤掉"
    )
