"""Task 26 顺手落地的 Pipeline/Pass2 provenance 完整性回归测试。"""

from __future__ import annotations

import pytest

from mb_core.passes.pass2_extract import run_pass2
from mb_core.pipeline import _assemble_l2_chunks_from_pass1
from mb_core.schemas import Pass1ChunkDraft, Pass1Result
from mb_shared.ids import make_commitment_id


async def test_pass2_rejects_citation_outside_chunk(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    from mb_core.pipeline import run_pipeline
    from mb_shared.ids import make_meeting_id, make_utterance_id

    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, 5)]
    pass1 = pass1_fixture_factory(meeting_id, 4)
    pass2 = pass2_fixture_factory(meeting_id, utterance_ids)
    fake = make_fake_llm(structured_responses=[pass1, pass2, pass4_fixture])
    output = await run_pipeline(raw_text=tiny_srt_multi, llm=fake)
    chunk = output.l2_chunks[0].model_copy(
        update={"utterance_ids": utterance_ids[:2], "text": "first\nsecond"}
    )
    bad_decision = pass2.decisions[0].model_copy(update={"utterance_ids": [utterance_ids[2]]})
    bad_result = pass2.model_copy(update={"decisions": [bad_decision], "commitments": []})
    bad_fake = make_fake_llm(structured_responses=[bad_result])

    with pytest.raises(ValueError, match="chunk 外 utterance_ids"):
        await run_pass2(
            chunk,
            output.raw,
            output.temporal_context,
            bad_fake,
        )


async def test_pass2_rejects_entity_from_other_meeting(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    from mb_core.pipeline import run_pipeline
    from mb_shared.ids import make_meeting_id, make_utterance_id

    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, 5)]
    pass1 = pass1_fixture_factory(meeting_id, 4)
    pass2 = pass2_fixture_factory(meeting_id, utterance_ids)
    output = await run_pipeline(
        raw_text=tiny_srt_multi,
        llm=make_fake_llm(structured_responses=[pass1, pass2, pass4_fixture]),
    )
    other_meeting = "f" * 16
    bad_commitment = pass2.commitments[0].model_copy(
        update={"id": make_commitment_id(other_meeting, 1)}
    )
    bad_result = pass2.model_copy(update={"decisions": [], "commitments": [bad_commitment]})

    with pytest.raises(ValueError, match="不属于"):
        await run_pass2(
            output.l2_chunks[0],
            output.raw,
            output.temporal_context,
            make_fake_llm(structured_responses=[bad_result]),
        )


async def test_pass1_assembly_rejects_any_missing_utterance(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    # 先复用 UploadAdapter/pipeline 得到合法 RawTranscript。
    from mb_core.pipeline import run_pipeline
    from mb_shared.ids import make_meeting_id, make_utterance_id

    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, 5)]
    pass1 = pass1_fixture_factory(meeting_id, 4)
    pass2 = pass2_fixture_factory(meeting_id, utterance_ids)
    output = await run_pipeline(
        raw_text=tiny_srt_multi,
        llm=make_fake_llm(structured_responses=[pass1, pass2, pass4_fixture]),
    )
    missing_same_meeting = make_utterance_id(meeting_id, 999)
    draft = Pass1ChunkDraft(
        chunk_id=pass1.chunks[0].chunk_id,
        level="L2",
        utterance_ids=[utterance_ids[0], utterance_ids[1], missing_same_meeting],
        topic="bad provenance",
    )
    bad_pass1 = Pass1Result(
        meeting_id=meeting_id,
        title="bad",
        meeting_date=None,
        meeting_date_expression=None,
        participants=pass1.participants,
        agenda=[],
        chunks=[draft],
        language="zh",
        confidence=0.9,
    )

    assert _assemble_l2_chunks_from_pass1(bad_pass1, output.raw) == []
