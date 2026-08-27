"""Long-meeting map-reduce tests (阶段 C-1): >40k 转写不再 fail-fast。"""

from __future__ import annotations

from mb_core.pipeline import run_pipeline
from mb_shared.ids import make_meeting_id


def _make_long_text(n: int, chars_per_utt: int) -> str:
    """构造 n 条 utterance 的多说话人 SRT, 每条 chars_per_utt 字符 (用「内」填充)。"""
    lines = []
    for i in range(1, n + 1):
        mm = i // 60
        ss = i % 60
        lines.append(
            f"{i}\n"
            f"00:{mm:02d}:{ss:02d},000 --> 00:{mm:02d}:{ss:02d},500\n"
            f"Speaker{i % 3}: " + "内" * (chars_per_utt // 2)
        )
    return "\n\n".join(lines)


async def test_long_meeting_map_reduce_does_not_fail_fast(make_fake_llm, pass4_fixture) -> None:
    """>40k 转写走 map-reduce 而非 raise ValueError, meeting_id 保持 blake3(全文)。"""
    text = _make_long_text(60, 1000)  # ~60k 字符 > 40k 上限
    mid = make_meeting_id(text.lstrip("﻿"))

    # 每段 Pass1/Pass2 会因类型不匹配走 fallback (placeholder/空), Pass4 成功;
    # 用足够多的 pass4 响应保证 map-reduce 各段不 IndexError。
    fake = make_fake_llm(structured_responses=[pass4_fixture] * 200)

    out = await run_pipeline(raw_text=text, llm=fake)

    # 关键: 不 raise, 且 meeting_id 幂等 (blake3 全文, 不受分段影响)
    assert out.raw.meeting_id == mid
    assert out.extraction.meeting_id == mid
    # 分段后 L1 chunks 仍覆盖全部 utterances (全局 seq 不重编)
    assert len(out.l1_chunks) == 60


async def test_short_meeting_still_single_segment(make_fake_llm, pass4_fixture) -> None:
    """<40k 转写走原路径 (单段), 行为不变。"""
    text = _make_long_text(5, 100)  # ~500 字符 < 40k
    mid = make_meeting_id(text.lstrip("﻿"))
    fake = make_fake_llm(structured_responses=[pass4_fixture] * 10)
    out = await run_pipeline(raw_text=text, llm=fake)
    assert out.raw.meeting_id == mid
    assert len(out.l1_chunks) == 5


async def test_reduce_segments_merges_and_renumbers(
    tiny_srt_multi,
    tiny_srt_monologue,
    make_fake_llm,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
) -> None:
    """_reduce_segments: 合并多段 decisions/commitments + 全局重编 id。"""
    from mb_core.pipeline import _reduce_segments
    from mb_shared.ids import make_utterance_id

    async def _make(text: str):
        mid = make_meeting_id(text.lstrip("﻿"))
        uids = [make_utterance_id(mid, i) for i in range(1, 5)]
        fake = make_fake_llm(
            structured_responses=[
                pass1_fixture_factory(mid, 4),
                pass2_fixture_factory(mid, uids),
                pass4_fixture,
            ]
        )
        return await run_pipeline(raw_text=text, llm=fake)

    out_a = await _make(tiny_srt_multi)
    out_b = await _make(tiny_srt_monologue)
    raw = out_a.raw  # 以 out_a 的 raw 作为「全文」

    result = _reduce_segments(raw, [out_a, out_b])

    # 两段各 1 条 decision -> 合并 2 条, 全局重编 #dec#00001 / #dec#00002
    assert len(result.extraction.pass2.decisions) == 2
    assert [d.id for d in result.extraction.pass2.decisions] == [
        f"{raw.meeting_id}#dec#00001",
        f"{raw.meeting_id}#dec#00002",
    ]
    # 两段各 1 条 commitment -> 2 条, 全局重编
    assert len(result.extraction.pass2.commitments) == 2
    assert [c.id for c in result.extraction.pass2.commitments] == [
        f"{raw.meeting_id}#com#00001",
        f"{raw.meeting_id}#com#00002",
    ]
    # meeting_id 一致 (MeetingExtraction validator)
    assert result.extraction.meeting_id == raw.meeting_id
