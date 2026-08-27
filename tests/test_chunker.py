"""Chunker unit tests — split_long_transcript (阶段 C-1 map-reduce 分段)."""

from __future__ import annotations

from mb_core.chunker import split_long_transcript
from mb_core.schemas import SpeakerInfo, Utterance
from mb_shared.ids import make_meeting_id, make_utterance_id


def _utt(meeting_id: str, seq: int, text: str, start_ms: int | None = None) -> Utterance:
    return Utterance(
        utterance_id=make_utterance_id(meeting_id, seq),
        speaker=SpeakerInfo(display_name="A"),
        text=text,
        start_ms=start_ms,
        end_ms=(start_ms + 1000) if start_ms is not None else None,
    )


def _make(meeting_id: str, n: int, chars: int) -> list[Utterance]:
    """n 条 utterance, 每条 chars 个字符 (用 'x' 填充)。"""
    return [_utt(meeting_id, i, "x" * chars) for i in range(1, n + 1)]


def test_empty_returns_empty() -> None:
    assert split_long_transcript([]) == []


def test_under_limit_single_segment() -> None:
    mid = make_meeting_id("short")
    utts = _make(mid, 5, 100)  # 5 * 100 = 500 char < 30000
    segments = split_long_transcript(utts)
    assert len(segments) == 1
    assert segments[0] == utts  # 全部 utterances, 保持顺序


def test_over_limit_splits_and_keeps_under_max() -> None:
    mid = make_meeting_id("long")
    # 每段目标 200 char, 每条 50 char -> 每段约 4 条
    utts = _make(mid, 20, 50)
    segments = split_long_transcript(utts, max_chars=200)
    assert len(segments) > 1
    # 每段累计字符 (含换行分隔) 不超过 max_chars
    for seg in segments:
        total = sum(len(u.text) for u in seg) + (len(seg) - 1)
        assert total <= 200
    # 所有段的 utterance 合并 (去 overlap) 应覆盖全部 20 条
    ids = [u.utterance_id for seg in segments for u in seg]
    assert set(ids) == {u.utterance_id for u in utts}


def test_overlap_between_segments() -> None:
    mid = make_meeting_id("overlap")
    utts = _make(mid, 10, 100)
    segments = split_long_transcript(utts, max_chars=300, overlap=1)
    assert len(segments) > 1
    # 相邻段: 后段首条 == 前段末条 (拖尾 overlap)
    for prev, nxt in zip(segments, segments[1:]):
        assert nxt[0].utterance_id == prev[-1].utterance_id


def test_single_oversized_utterance_no_infinite_loop() -> None:
    mid = make_meeting_id("oversize")
    # 一条 utterance 就超 max_chars, 独占一段且不死循环
    big = _utt(mid, 1, "y" * 100)
    utts = [big, _utt(mid, 2, "z" * 10)]
    segments = split_long_transcript(utts, max_chars=50)
    # 第一条独占一段, 第二条另一段
    assert len(segments) == 2
    assert segments[0] == [big]
    assert segments[1] == [utts[1]]


def test_utterance_ids_preserved_global() -> None:
    """分段不重新编号 utterance_id (meeting_id 幂等契约)。"""
    mid = make_meeting_id("preserve")
    utts = _make(mid, 15, 50)
    segments = split_long_transcript(utts, max_chars=200)
    # 收集所有段的 utterance_id, 应保持全局 seq (不含重新编号)
    flat = [u.utterance_id for seg in segments for u in seg]
    # overlap 会让部分 utterance 重复出现, 但每个 id 的 seq 必须仍是全局的
    for uid in flat:
        assert uid.startswith(f"{mid}#")
