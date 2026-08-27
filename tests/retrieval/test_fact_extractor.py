"""Fact extractor tests — FakeLLM-driven, no real API calls (阶段 B, ADR-013)."""

from __future__ import annotations

from datetime import date

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_core.schemas import FactDraft, Pass2Result
from mb_retrieval.fact_extractor import (
    _detect_fact_contradictions,
    run_fact_extractor,
)
from mb_shared.ids import make_fact_id, make_meeting_id, make_utterance_id
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    insert_fact,
    insert_meeting,
    list_contradictions,
    list_facts,
)


async def _run_pipeline(
    text: str,
    make_fake_llm,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
) -> PipelineOutput:
    mid = make_meeting_id(text.lstrip("﻿"))
    utterance_ids = [make_utterance_id(mid, i) for i in range(1, 5)]
    fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(mid, 4),
            pass2_fixture_factory(mid, utterance_ids),
            pass4_fixture,
        ]
    )
    return await run_pipeline(raw_text=text, llm=fake)


def _insert_ready(conn, output: PipelineOutput, project_id: str) -> None:
    insert_meeting(conn, output, project_id=project_id)
    compare_and_set_meeting_status(
        conn, output.raw.meeting_id, expected="ingested", desired="ready"
    )


def _set_date(conn, meeting_id: str, date_str: str) -> None:
    conn.execute(
        "UPDATE meetings SET meeting_date = ?, meeting_date_source = 'transcript_inferred' "
        "WHERE id = ?",
        (date_str, meeting_id),
    )
    conn.commit()


_TEXT_A = """\
1
00:00:00,000 --> 00:00:03,000
Alice: 目标人群定位为 Z 世代。

2
00:00:03,500 --> 00:00:07,000
Bob: 同意，预算 100 万。

3
00:00:07,500 --> 00:00:10,000
Alice: 好，张三下周三前提交测试报告。

4
00:00:10,500 --> 00:00:13,000
张三: 收到。
"""

_TEXT_B = """\
1
00:00:00,000 --> 00:00:03,000
Alice: 目标人群改成 25-35 岁。

2
00:00:03,500 --> 00:00:07,000
Bob: 预算涨到 150 万。

3
00:00:07,500 --> 00:00:10,000
Alice: 李四负责跟进。

4
00:00:10,500 --> 00:00:13,000
李四: 好的。
"""


def _draft(entity: str, attribute: str, value: str) -> FactDraft:
    return FactDraft(
        entity=entity,
        attribute=attribute,
        value=value,
        quote=f"{entity}.{attribute} = {value}",
        confidence=0.9,
    )


async def test_extract_facts_and_idempotent(
    tmp_path, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture
) -> None:
    """抽取落库 + 幂等: 同会议重跑只落 1 条 fact。"""
    out = await _run_pipeline(_TEXT_A, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture)
    conn = open_database(tmp_path)
    try:
        _insert_ready(conn, out, "proj1")
        _set_date(conn, out.raw.meeting_id, "2026-07-01")
        mid = out.raw.meeting_id

        fake1 = make_fake_llm(structured_responses=[{"objects": [_draft("市场", "目标人群", "Z世代")]}])
        result1 = await run_fact_extractor(conn, mid, fake1, project_id="proj1")
        fake2 = make_fake_llm(structured_responses=[{"objects": [_draft("市场", "目标人群", "Z世代")]}])
        result2 = await run_fact_extractor(conn, mid, fake2, project_id="proj1")
        assert len(result1) == 1
        assert result1[0].valid_from == date(2026, 7, 1)
        assert result2 == []  # 幂等: 第二次不重复插入
        assert len(list_facts(conn, project_id="proj1")) == 1
    finally:
        close_database(conn)


async def test_no_source_early_return(tmp_path, make_fake_llm) -> None:
    """空 decisions + commitments → 早退 []。"""
    # 构造一个无 decision/commitment 的会议
    mid = make_meeting_id(_TEXT_A.lstrip("﻿"))
    empty_pass2 = Pass2Result(decisions=[], commitments=[])
    from mb_core.schemas import Pass1Result, Pass4Result

    fake = make_fake_llm(
        structured_responses=[
            Pass1Result(
                meeting_id=mid,
                title="t",
                meeting_date=None,
                meeting_date_expression=None,
                participants=[],
                agenda=[],
                chunks=[],
                language="zh",
                confidence=0.9,
            ),
            empty_pass2,
            Pass4Result(
                meeting_summary="x" * 300,
                tldr=["a", "b", "c"],
            ),
        ]
    )
    out = await run_pipeline(raw_text=_TEXT_A, llm=fake)
    conn = open_database(tmp_path)
    try:
        _insert_ready(conn, out, "proj1")
        empty = make_fake_llm()  # 空响应: 若真调 LLM 会 IndexError
        result = await run_fact_extractor(conn, out.raw.meeting_id, empty, project_id="proj1")
        assert result == []
        assert empty.calls == []
    finally:
        close_database(conn)


async def test_reconcile_stance_drift(
    tmp_path, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture
) -> None:
    """对账: 新 fact value 不同 → 旧 fact valid_to 被置 + 落 1 条 stance_drift。"""
    out_a = await _run_pipeline(_TEXT_A, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture)
    out_b = await _run_pipeline(_TEXT_B, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture)
    conn = open_database(tmp_path)
    try:
        _insert_ready(conn, out_a, "proj1")
        _insert_ready(conn, out_b, "proj1")
        mid_a, mid_b = out_a.raw.meeting_id, out_b.raw.meeting_id
        _set_date(conn, mid_a, "2026-07-01")
        _set_date(conn, mid_b, "2026-08-01")

        # 旧 fact (会议 A, value=Z世代)
        from mb_core.schemas import Fact

        old = Fact(
            id=make_fact_id("市场", "目标人群", "Z世代", mid_a),
            entity="市场",
            attribute="目标人群",
            value="Z世代",
            valid_from=date(2026, 7, 1),
            valid_to=None,
            source_meeting_id=mid_a,
            quote="目标人群 Z 世代",
            confidence=0.9,
        )
        assert insert_fact(conn, old) is True

        # 新会议 B 抽取 value=25-35岁
        fake = make_fake_llm(structured_responses=[{"objects": [_draft("市场", "目标人群", "25-35岁")]}])
        await run_fact_extractor(conn, mid_b, fake, project_id="proj1")

        # 旧 fact valid_to 被置为新会议日期
        facts = {f.id: f for f in list_facts(conn, project_id="proj1")}
        assert facts[old.id].valid_to == date(2026, 8, 1)

        # 落 1 条 stance_drift
        drift = [c for c in list_contradictions(conn, project_id="proj1") if c.type == "stance_drift"]
        assert len(drift) == 1
        assert drift[0].entity_kind_a == "fact"
        assert drift[0].entity_id_a == old.id
    finally:
        close_database(conn)


async def test_reconcile_same_value_no_contradiction(
    tmp_path, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture
) -> None:
    """对账: 新 fact value 相同 (重申) → 旧 fact valid_to 被置、不落矛盾。"""
    out_a = await _run_pipeline(_TEXT_A, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture)
    out_b = await _run_pipeline(_TEXT_B, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture)
    conn = open_database(tmp_path)
    try:
        _insert_ready(conn, out_a, "proj1")
        _insert_ready(conn, out_b, "proj1")
        mid_a, mid_b = out_a.raw.meeting_id, out_b.raw.meeting_id
        _set_date(conn, mid_a, "2026-07-01")
        _set_date(conn, mid_b, "2026-08-01")

        from mb_core.schemas import Fact

        old = Fact(
            id=make_fact_id("市场", "目标人群", "Z世代", mid_a),
            entity="市场",
            attribute="目标人群",
            value="Z世代",
            valid_from=date(2026, 7, 1),
            valid_to=None,
            source_meeting_id=mid_a,
            quote="目标人群 Z 世代",
            confidence=0.9,
        )
        assert insert_fact(conn, old) is True

        fake = make_fake_llm(structured_responses=[{"objects": [_draft("市场", "目标人群", "Z世代")]}])
        await run_fact_extractor(conn, mid_b, fake, project_id="proj1")

        facts = {f.id: f for f in list_facts(conn, project_id="proj1")}
        assert facts[old.id].valid_to == date(2026, 8, 1)  # 重申也作废旧
        assert list_contradictions(conn, project_id="proj1") == []  # 不落矛盾
    finally:
        close_database(conn)


async def test_detect_factual_contradiction(
    tmp_path, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture
) -> None:
    """区间检测: 同会议两条冲突 fact (同 valid_from, 不同 value) → factual_contradiction。"""
    out = await _run_pipeline(_TEXT_A, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture)
    conn = open_database(tmp_path)
    try:
        _insert_ready(conn, out, "proj1")
        _set_date(conn, out.raw.meeting_id, "2026-07-01")
        mid = out.raw.meeting_id

        from mb_core.schemas import Fact

        f1 = Fact(
            id=make_fact_id("市场", "目标人群", "Z世代", mid),
            entity="市场", attribute="目标人群", value="Z世代",
            valid_from=date(2026, 7, 1), valid_to=None,
            source_meeting_id=mid, quote="Z 世代", confidence=0.9,
        )
        f2 = Fact(
            id=make_fact_id("市场", "目标人群", "25-35岁", mid),
            entity="市场", attribute="目标人群", value="25-35岁",
            valid_from=date(2026, 7, 1), valid_to=None,
            source_meeting_id=mid, quote="25-35 岁", confidence=0.9,
        )
        assert insert_fact(conn, f1) is True
        assert insert_fact(conn, f2) is True

        contradictions = _detect_fact_contradictions(conn, project_id="proj1")
        factual = [c for c in contradictions if c.type == "factual_contradiction"]
        assert len(factual) == 1
        # 排序后 old/new 顺序由 id 哈希决定, 断言集合而非顺序
        assert {factual[0].entity_id_a, factual[0].entity_id_b} == {f1.id, f2.id}
    finally:
        close_database(conn)
