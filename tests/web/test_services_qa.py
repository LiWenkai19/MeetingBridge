"""QA service integration tests — FakeLLM-driven, no real API calls."""

from __future__ import annotations

import threading


from mb_core.schemas import AnswerDraft, SourceRef
from mb_storage.chroma_repo import close_chroma_repo, open_chroma_repo
from mb_storage.schema import close_database, open_database

from apps.web.services.qa import ask_question, _build_qa_prompt, _enforce_citations


def _embedding_stub(_text: str):
    """Return a fixed 1024‑dim vector offset by text length for determinism."""
    import numpy as np

    seed = sum(ord(ch) for ch in _text)
    rng = np.random.RandomState(seed)
    vec = rng.randn(1024).astype(np.float32)
    vec /= np.linalg.norm(vec)
    return vec


def test_prompt_contains_json_keyword() -> None:
    from mb_core.schemas import RetrievedChunk
    from datetime import date

    chunk = RetrievedChunk(
        chunk_id="aaaaaaaaaaaaaaaa#00001",
        meeting_id="aaaaaaaaaaaaaaaa",
        meeting_title="测试会议",
        meeting_date=date(2026, 7, 26),
        speaker="Alice",
        text="我们需要在下周五之前完成 API 迁移。",
        rrf_score=0.5,
        final_score=0.5,
        time_weight=1.0,
    )
    prompt = _build_qa_prompt("什么时候完成 API 迁移？", [chunk])
    assert "JSON" in prompt.upper()


def test_citation_enforcer_accepts_valid_sources() -> None:
    from mb_core.schemas import RetrievedChunk
    from datetime import date

    chunk = RetrievedChunk(
        chunk_id="aaaaaaaaaaaaaaaa#00001",
        meeting_id="aaaaaaaaaaaaaaaa",
        meeting_title="测试会议",
        meeting_date=date(2026, 7, 26),
        speaker="Alice",
        text="测试内容。",
        rrf_score=0.5,
        final_score=0.5,
        time_weight=1.0,
    )
    draft = AnswerDraft(
        answer_md="测试回答。",
        sources=[
            SourceRef(
                chunk_id="aaaaaaaaaaaaaaaa#00001",
                meeting_id="aaaaaaaaaaaaaaaa",
                meeting_title="测试会议",
                speaker="Alice",
                snippet="测试内容。",
            )
        ],
        confidence=0.9,
        degraded=False,
    )
    validated = _enforce_citations(draft, context=[chunk])
    assert validated is not None
    assert len(validated) == 1


def test_source_ref_truncates_overlong_snippet() -> None:
    """超长 snippet (如整段 markdown 表格) 截断到 200 字而非校验失败。

    回归: LLM 曾把整段表格塞进 snippet 触发 max_length=200 校验失败,
    白跑 3 轮反哺后抛 ValueError。schema 层应静默截断。
    """
    long_snippet = "| 负责人 | 任务 | 截止时间 |" * 40  # 远超 200 字
    ref = SourceRef(
        chunk_id="aaaaaaaaaaaaaaaa#00001",
        meeting_id="aaaaaaaaaaaaaaaa",
        meeting_title="测试会议",
        speaker="Alice",
        snippet=long_snippet,
    )
    assert len(ref.snippet) == 200

    draft = AnswerDraft(
        answer_md="回答。",
        sources=[ref],
        confidence=0.9,
        degraded=False,
    )
    assert len(draft.sources[0].snippet) == 200


def test_citation_enforcer_rejects_hallucinated_chunk_id() -> None:
    from mb_core.schemas import RetrievedChunk
    from datetime import date

    chunk = RetrievedChunk(
        chunk_id="aaaaaaaaaaaaaaaa#00001",
        meeting_id="aaaaaaaaaaaaaaaa",
        meeting_title="测试会议",
        meeting_date=date(2026, 7, 26),
        speaker="Alice",
        text="测试内容。",
        rrf_score=0.5,
        final_score=0.5,
        time_weight=1.0,
    )
    draft = AnswerDraft(
        answer_md="测试回答。",
        sources=[
            SourceRef(
                chunk_id="bbbbbbbbbbbbbbbb#00099",
                meeting_id="bbbbbbbbbbbbbbbb",
                meeting_title="不存在的会议",
                speaker="Bob",
                snippet="幻觉引用。",
            )
        ],
        confidence=0.9,
        degraded=False,
    )
    validated = _enforce_citations(draft, context=[chunk])
    assert validated is None


def test_ask_question_empty_input(tmp_path, make_fake_llm) -> None:
    """Empty question returns degraded answer immediately."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    lock = threading.RLock()
    try:
        from mb_shared.config import get_settings

        get_settings.cache_clear()
        settings = get_settings()

        class FakeEmb:
            def embed_cached(self, _text):
                import numpy as np

                return np.zeros(1024, dtype=np.float32)

        result = ask_question(
            "   ",
            conn=conn,
            chroma=chroma,
            emb=FakeEmb(),
            settings=settings,
            lock=lock,
        )
        assert result.degraded is True
        assert result.sources == []
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_ask_question_empty_corpus(tmp_path, make_fake_llm) -> None:
    """No ready meetings → degraded answer."""
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    lock = threading.RLock()
    try:
        from mb_shared.config import get_settings

        get_settings.cache_clear()
        settings = get_settings()

        class FakeEmb:
            def embed_cached(self, _text):
                import numpy as np

                return np.ones(1024, dtype=np.float32)

        result = ask_question(
            "test question",
            conn=conn,
            chroma=chroma,
            emb=FakeEmb(),
            settings=settings,
            lock=lock,
        )
        assert result.degraded is True
        assert "未找到" in result.answer_md
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_ask_question_with_valid_answer(
    tmp_path,
    tiny_srt_multi,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> None:
    """Full QA pipeline with a valid AnswerDraft from FakeLLM."""
    from mb_core.pipeline import run_pipeline
    from mb_shared.ids import make_meeting_id, make_utterance_id
    from mb_storage.sqlite_repo import compare_and_set_meeting_status, insert_meeting
    from mb_shared.config import get_settings

    get_settings.cache_clear()

    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    n_utt = 4
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, n_utt + 1)]
    pipeline_fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(meeting_id, n_utt),
            pass2_fixture_factory(meeting_id, utterance_ids),
            pass4_fixture,
        ]
    )
    output = asyncio_run(run_pipeline(raw_text=tiny_srt_multi, llm=pipeline_fake))

    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    lock = threading.RLock()
    try:
        # Persist the meeting
        settings = get_settings()

        insert_meeting(conn, output)

        # Manually insert utterances so FTS5 has content — only if not already inserted
        existing = conn.execute(
            "SELECT COUNT(*) FROM utterances WHERE meeting_id = ?", (meeting_id,)
        ).fetchone()
        if existing and existing[0] == 0:
            from mb_storage.sqlite_repo import (
                seq_from_utterance_id,
                utterance_to_row,
            )


            speaker_names = {u.speaker.display_name for u in output.raw.utterances}

            pmap: dict[str, str] = {}
            seq = 1
            for name in sorted(speaker_names):
                if name == "unknown":
                    continue
                pid = f"{meeting_id}#p#{seq}"
                conn.execute(
                    "INSERT INTO participants (id, meeting_id, display_name, unified_person_id) "
                    "VALUES (?, ?, ?, ?)",
                    (pid, meeting_id, name, None),
                )
                pmap[name] = pid
                seq += 1

            rows = []
            for u in output.raw.utterances:
                sid = pmap.get(u.speaker.display_name)
                row = utterance_to_row(
                    u,
                    meeting_id=meeting_id,
                    speaker_id=sid,
                    seq=seq_from_utterance_id(u.utterance_id),
                )
                rows.append(row)
            conn.executemany(
                "INSERT INTO utterances (id, meeting_id, speaker_id, start_ts, end_ts, text, seq) "
                "VALUES (:id, :meeting_id, :speaker_id, :start_ts, :end_ts, :text, :seq)",
                rows,
            )
            conn.execute(
                "INSERT INTO utterances_fts (rowid, text) SELECT rowid, text FROM utterances WHERE meeting_id = ?",
                (meeting_id,),
        )

        assert compare_and_set_meeting_status(
            conn,
            meeting_id,
            expected="ingested",
            desired="ready",
        )

        class FakeEmb:
            def embed_cached(self, _text):
                import numpy as np

                return np.ones(1024, dtype=np.float32)

        # Build a valid AnswerDraft that references a real chunk
        l1_chunk = output.l1_chunks[0]
        valid_draft = AnswerDraft(
            answer_md="根据会议记录，API 迁移在下周五之前完成。",
            sources=[
                SourceRef(
                    chunk_id=l1_chunk.chunk_id,
                    meeting_id=meeting_id,
                    meeting_title="测试会议",
                    speaker="Alice",
                    snippet=l1_chunk.text[:200],
                )
            ],
            confidence=0.85,
            degraded=False,
        )
        qa_fake = make_fake_llm(structured_responses=[valid_draft])

        # Monkey-patch LLMClient creation — ask_question creates its own
        from unittest import mock
        import apps.web.services.qa as qa_module

        with mock.patch.object(qa_module, "LLMClient", return_value=qa_fake):
            result = ask_question(
                "API 迁移什么时候完成？",
                conn=conn,
                chroma=chroma,
                emb=FakeEmb(),
                settings=settings,
                lock=lock,
            )
        assert result.degraded is False
        assert len(result.sources) == 1
        assert result.sources[0].chunk_id == l1_chunk.chunk_id
        assert "周五" in result.answer_md
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
