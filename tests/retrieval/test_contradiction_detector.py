"""Contradiction detector tests — FakeLLM-driven, no real API calls."""

from __future__ import annotations

import asyncio

import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_core.schemas import ContradictionDraft
from mb_retrieval.contradiction_detector import (
    _build_detector_prompt,
    run_contradiction_detector,
)
from mb_shared.ids import make_decision_id, make_meeting_id, make_utterance_id
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import (
    compare_and_set_meeting_status,
    get_decisions_by_meeting,
    insert_meeting,
    list_contradictions,
)


# 会议 A (已有): 决策「从 v1 迁到 v2」; 会议 B (新): 决策「取消 v2 改 v3」。
# pass2_fixture_factory 是 scripted 的 (statement 固定「从 API v1 迁移到 v2」),
# 与文本内容无关; 两份文本只要都走 Pass1 多说话人分支即可。
_TEXT_EXISTING = """\
1
00:00:00,000 --> 00:00:03,000
Alice: 今天确定 API 从 v1 迁移到 v2。

2
00:00:03,500 --> 00:00:07,000
Bob: 同意，v2 性能更好。

3
00:00:07,500 --> 00:00:10,000
Alice: 好，张三下周三前提交测试报告。

4
00:00:10,500 --> 00:00:13,000
张三: 收到。
"""

_TEXT_NEW = """\
1
00:00:00,000 --> 00:00:03,000
Alice: 上次定的 v2 迁移方案取消。

2
00:00:03,500 --> 00:00:07,000
Bob: 对，直接上 v3 更稳。

3
00:00:07,500 --> 00:00:10,000
Alice: 那李四负责 v3 迁移。

4
00:00:10,500 --> 00:00:13,000
李四: 好的。
"""


def _run_pipeline(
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
    return asyncio.run(run_pipeline(raw_text=text, llm=fake))


@pytest.fixture
def ready_meetings(
    tmp_path,
    make_fake_llm,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
):
    """两个已 ready 会议 (同 project proj1), 各含 1 decision + 1 commitment。

    yield (conn, existing_out, new_out); 收尾 close_database。
    """
    existing_out = _run_pipeline(
        _TEXT_EXISTING, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture
    )
    new_out = _run_pipeline(
        _TEXT_NEW, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture
    )
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, existing_out, project_id="proj1")
        insert_meeting(conn, new_out, project_id="proj1")
        compare_and_set_meeting_status(
            conn, existing_out.raw.meeting_id, expected="ingested", desired="ready"
        )
        compare_and_set_meeting_status(
            conn, new_out.raw.meeting_id, expected="ingested", desired="ready"
        )
        yield conn, existing_out, new_out
    finally:
        close_database(conn)


def test_prompt_contains_json_and_entities(ready_meetings) -> None:
    """prompt 必须含「JSON」字样 (ADR-005 铁律) + 已有/新实体内容。"""
    conn, existing_out, new_out = ready_meetings
    existing_mid = existing_out.raw.meeting_id
    new_mid = new_out.raw.meeting_id

    from mb_core.schemas import Decision, Commitment

    existing_dec = [Decision(
        id=make_decision_id(existing_mid, 1),
        statement="从 API v1 迁移到 v2",
        decision_type="technical",
        made_by=["Alice"],
        utterance_ids=[f"{existing_mid}#00001"],
        quote="迁移",
        confidence=0.9,
    )]
    existing_com: list[Commitment] = []
    new_dec = [Decision(
        id=make_decision_id(new_mid, 1),
        statement="取消 v2 改 v3",
        decision_type="technical",
        made_by=["Bob"],
        utterance_ids=[f"{new_mid}#00001"],
        quote="改 v3",
        confidence=0.9,
    )]
    new_com: list[Commitment] = []

    prompt = _build_detector_prompt(
        existing_dec, existing_com, new_dec, new_com, new_out.l2_chunks
    )
    assert "JSON" in prompt.upper()
    assert make_decision_id(existing_mid, 1) in prompt
    assert make_decision_id(new_mid, 1) in prompt


async def test_no_pairing_early_return(ready_meetings, make_fake_llm) -> None:
    """已有侧为空 (project 不匹配) → 早退返回 [], 不触发 LLM。"""
    conn, _existing_out, new_out = ready_meetings
    fake = make_fake_llm()  # 空响应队列: 若真调 LLM 会 IndexError

    result = await run_contradiction_detector(
        conn,
        new_out.l2_chunks,
        new_out.raw.meeting_id,
        fake,
        project_id="proj_nonexistent",
    )
    assert result == []
    assert fake.calls == []  # 未触发任何 LLM 调用


async def test_decision_reversal_lands_and_links_parent(
    ready_meetings, make_fake_llm
) -> None:
    """合法 decision_reversal → 落 1 条矛盾 + 新决策 parent 指向旧决策。"""
    conn, existing_out, new_out = ready_meetings
    existing_mid = existing_out.raw.meeting_id
    new_mid = new_out.raw.meeting_id

    old_dec_id = make_decision_id(existing_mid, 1)
    new_dec_id = make_decision_id(new_mid, 1)
    evidence_chunk_id = new_out.l2_chunks[0].chunk_id

    draft = ContradictionDraft(
        type="decision_reversal",
        severity="major",
        description="新会议决策推翻了 v2 迁移方案",
        entity_kind_a="decision",
        entity_id_a=old_dec_id,
        entity_kind_b="decision",
        entity_id_b=new_dec_id,
        evidence_chunk_id=evidence_chunk_id,
        reasoning="新会议明确改为 v3",
        confidence=0.9,
    )
    fake = make_fake_llm(structured_responses=[{"objects": [draft]}])

    result = await run_contradiction_detector(
        conn, new_out.l2_chunks, new_mid, fake, project_id="proj1"
    )
    assert len(result) == 1
    assert result[0].type == "decision_reversal"
    assert result[0].detected_meeting_id == new_mid

    # 矛盾落库
    stored = list_contradictions(conn, project_id="proj1")
    assert len(stored) == 1
    assert stored[0].entity_id_a == old_dec_id
    assert stored[0].entity_id_b == new_dec_id

    # 决策路径副作用: 新决策 parent_decision_id 指向被推翻的旧决策
    new_decisions = get_decisions_by_meeting(conn, new_mid)
    assert len(new_decisions) == 1
    assert new_decisions[0].parent_decision_id == old_dec_id


async def test_hallucinated_ids_dropped(ready_meetings, make_fake_llm) -> None:
    """幻觉 entity_id / chunk_id → 该条丢弃, 不落库、不炸。"""
    conn, existing_out, new_out = ready_meetings
    existing_mid = existing_out.raw.meeting_id
    new_mid = new_out.raw.meeting_id

    old_dec_id = make_decision_id(existing_mid, 1)
    new_dec_id = make_decision_id(new_mid, 1)
    valid_chunk_id = new_out.l2_chunks[0].chunk_id

    good = ContradictionDraft(
        type="decision_reversal",
        severity="major",
        description="合法反转",
        entity_kind_a="decision",
        entity_id_a=old_dec_id,
        entity_kind_b="decision",
        entity_id_b=new_dec_id,
        evidence_chunk_id=valid_chunk_id,
        reasoning="合法",
        confidence=0.9,
    )
    bad_entity = good.model_copy(update={"entity_id_a": f"{new_mid}#dec#99999"})
    bad_chunk = good.model_copy(
        update={"evidence_chunk_id": f"{new_mid}#L2#99999"}
    )

    fake = make_fake_llm(structured_responses=[{"objects": [bad_entity, bad_chunk, good]}])

    result = await run_contradiction_detector(
        conn, new_out.l2_chunks, new_mid, fake, project_id="proj1"
    )
    # 只有合法的 good 落库
    assert len(result) == 1
    assert result[0].entity_id_a == old_dec_id
    assert len(list_contradictions(conn, project_id="proj1")) == 1


async def test_idempotent(ready_meetings, make_fake_llm) -> None:
    """同一组参数跑两次 → 只落 1 条 (make_contradiction_id 确定性 + INSERT OR IGNORE)。"""
    conn, existing_out, new_out = ready_meetings
    existing_mid = existing_out.raw.meeting_id
    new_mid = new_out.raw.meeting_id

    draft = ContradictionDraft(
        type="decision_reversal",
        severity="major",
        description="新会议决策推翻了 v2 迁移方案",
        entity_kind_a="decision",
        entity_id_a=make_decision_id(existing_mid, 1),
        entity_kind_b="decision",
        entity_id_b=make_decision_id(new_mid, 1),
        evidence_chunk_id=new_out.l2_chunks[0].chunk_id,
        reasoning="新会议明确改为 v3",
        confidence=0.9,
    )

    for _ in range(2):
        fake = make_fake_llm(structured_responses=[{"objects": [draft]}])
        await run_contradiction_detector(
            conn, new_out.l2_chunks, new_mid, fake, project_id="proj1"
        )

    assert len(list_contradictions(conn, project_id="proj1")) == 1


async def test_self_entity_excluded_from_existing(
    tmp_path, make_fake_llm, pass1_fixture_factory, pass2_fixture_factory, pass4_fixture
) -> None:
    """新会议自己的实体不进入「已有」侧 —— 单会议时早退, 不自配对、不调 LLM。"""
    mid = make_meeting_id(_TEXT_NEW.lstrip("﻿"))
    utterance_ids = [make_utterance_id(mid, i) for i in range(1, 5)]
    fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(mid, 4),
            pass2_fixture_factory(mid, utterance_ids),
            pass4_fixture,
        ]
    )
    new_out = await run_pipeline(raw_text=_TEXT_NEW, llm=fake)
    conn = open_database(tmp_path)
    try:
        insert_meeting(conn, new_out, project_id="proj1")
        compare_and_set_meeting_status(
            conn, new_out.raw.meeting_id, expected="ingested", desired="ready"
        )
        fake_empty = make_fake_llm()  # 空响应队列: 若真调 LLM 会 IndexError
        result = await run_contradiction_detector(
            conn, new_out.l2_chunks, new_out.raw.meeting_id, fake_empty, project_id="proj1"
        )
        assert result == []
        assert fake_empty.calls == []  # 早退, 未触发 LLM
    finally:
        close_database(conn)
