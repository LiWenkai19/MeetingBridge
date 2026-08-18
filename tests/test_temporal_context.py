"""MeetingTemporalContext 校验 + user_input 时间来源回归测试。

回归背景: Task 43 新增「导入时手填日期」(source='user_input'), 但 validator 的
elif 兜底把 `user_input` 和 `transcript_inferred` 混为一谈, 要求 source_expression
必有值; 而 user_input 的 source_expression 恒为 null (用户手填, 无原文可引),
导致导入会议 (手填日期) 恒抛 ValidationError。
"""

from __future__ import annotations

from datetime import date

from mb_core.pipeline import run_pipeline
from mb_core.schemas import MeetingTemporalContext
from mb_shared.ids import make_meeting_id, make_utterance_id


def test_user_input_temporal_context_accepts_null_expression() -> None:
    """手填日期 (source=user_input) 时 source_expression=null 应通过校验。"""
    ctx = MeetingTemporalContext(
        meeting_date=date(2026, 7, 26),
        source="user_input",
        timezone_name="Asia/Shanghai",
        source_expression=None,
    )
    assert ctx.meeting_date == date(2026, 7, 26)
    assert ctx.source_expression is None


def test_user_input_requires_meeting_date() -> None:
    """user_input 必须有 meeting_date (无日期则校验失败), 语义与 source_started_at 对齐。"""
    import pytest

    with pytest.raises(ValueError):
        MeetingTemporalContext(
            meeting_date=None,
            source="user_input",
            timezone_name="Asia/Shanghai",
            source_expression=None,
        )


async def test_pipeline_user_input_override_resolves(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    """meeting_date_override 路径: run_pipeline 产出 source=user_input 且不抛 ValidationError。

    直接复现导入页手填日期 → 崩溃的现场 (此前在 _resolve_temporal_context 组装
    user_input context 时被 validator 拒绝)。
    """
    mid = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    n_utt = 4
    utterance_ids = [make_utterance_id(mid, i) for i in range(1, n_utt + 1)]
    fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(mid, n_utt),
            pass2_fixture_factory(mid, utterance_ids),
            pass4_fixture,
        ]
    )

    output = await run_pipeline(
        raw_text=tiny_srt_multi,
        llm=fake,
        meeting_date_override=date(2026, 7, 26),
    )

    assert output.temporal_context.source == "user_input"
    assert output.temporal_context.meeting_date == date(2026, 7, 26)
    assert output.temporal_context.source_expression is None
