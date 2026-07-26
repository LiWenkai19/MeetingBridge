"""
tests/storage/test_chroma_repo.py — 正式 Chroma Repository 测试 (Task 26, W2)
============================================================================

全部使用真实 PersistentClient + tmp_path + 显式确定性 4D vectors。
不调用 SiliconFlow、不使用 Chroma 默认 embedding function、不下载模型。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_storage.chroma_repo import (
    ChromaRepo,
    ChromaResultError,
    ChunkFilter,
    close_chroma_repo,
    count_chunks,
    delete_chunks_by_ids,
    delete_chunks_by_meeting,
    get_chunk_ids,
    get_chunks,
    open_chroma_repo,
    query_chunks,
    upsert_chunks,
)


def _vectors_for(output: PipelineOutput) -> dict[str, list[float]]:
    """给全部 chunks 生成同维、非零、确定性的 4D vectors。"""
    chunks = [*output.l1_chunks, *output.l2_chunks]
    basis = (
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    )
    return {chunk.chunk_id: list(basis[index % 4]) for index, chunk in enumerate(chunks)}


@pytest.fixture
async def pipeline_output(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture,
    make_fake_llm,
) -> PipelineOutput:
    from mb_shared.ids import make_meeting_id, make_utterance_id

    meeting_id = make_meeting_id(tiny_srt_multi.lstrip("﻿"))
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, 5)]
    fake = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(meeting_id, 4),
            pass2_fixture_factory(meeting_id, utterance_ids),
            pass4_fixture,
        ]
    )
    return await run_pipeline(raw_text=tiny_srt_multi, llm=fake)


@pytest.fixture
def repo(tmp_path):
    opened = open_chroma_repo(tmp_path)
    try:
        yield opened
    finally:
        close_chroma_repo(opened)


def test_open_fixed_collection_and_reopen(tmp_path) -> None:
    first = open_chroma_repo(tmp_path)
    assert first._collection.name == "mb_chunks"
    assert first._collection.metadata["hnsw:space"] == "cosine"
    assert count_chunks(first) == 0

    second = open_chroma_repo(tmp_path)
    try:
        assert second._collection.name == "mb_chunks"
        assert count_chunks(second) == 0
    finally:
        close_chroma_repo(second)
        close_chroma_repo(first)
        close_chroma_repo(first)  # idempotent


def test_pipeline_output_metadata_mapping(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = _vectors_for(pipeline_output)
    expected_count = len(pipeline_output.l1_chunks) + len(pipeline_output.l2_chunks)

    written = upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="bge-m3-v1",
        project_id=None,
    )

    assert written == expected_count
    assert count_chunks(repo) == expected_count
    stored = get_chunks(repo, limit=100)
    assert {chunk.chunk_id for chunk in stored} == set(vectors)
    by_id = {chunk.chunk_id: chunk for chunk in stored}

    # 上传 SRT 没真实开始时间，unknown 明确落 0；None project sentinel hydrate 回 None。
    assert all(chunk.metadata.meeting_started_at_ts == 0 for chunk in stored)
    assert all(chunk.metadata.project_id is None for chunk in stored)
    assert all(chunk.metadata.embedder_version == "bge-m3-v1" for chunk in stored)

    for domain_chunk in [*pipeline_output.l1_chunks, *pipeline_output.l2_chunks]:
        saved = by_id[domain_chunk.chunk_id]
        assert saved.text == domain_chunk.text
        assert saved.metadata.level == domain_chunk.level
        assert saved.metadata.speaker_name == domain_chunk.speakers[0]
        assert saved.metadata.seq == int(domain_chunk.chunk_id.rsplit("#", 1)[1])
        if domain_chunk.topic is None:
            assert saved.metadata.topic_labels_csv == ""
        else:
            assert domain_chunk.topic in saved.metadata.topic_labels_csv

    # fixture 的 decision 引用前 2 条、commitment 引用第 3 条；citation intersection
    # 会让对应 L1 及覆盖它们的 L2 标记为 True。
    first_l1 = by_id[pipeline_output.l1_chunks[0].chunk_id]
    third_l1 = by_id[pipeline_output.l1_chunks[2].chunk_id]
    fourth_l1 = by_id[pipeline_output.l1_chunks[3].chunk_id]
    assert first_l1.metadata.has_decision is True
    assert first_l1.metadata.has_commitment is False
    assert third_l1.metadata.has_commitment is True
    assert fourth_l1.metadata.has_decision is False
    assert fourth_l1.metadata.has_commitment is False
    assert all(by_id[chunk.chunk_id].metadata.has_decision for chunk in pipeline_output.l2_chunks)
    assert all(by_id[chunk.chunk_id].metadata.has_commitment for chunk in pipeline_output.l2_chunks)


def test_upsert_is_idempotent_and_replaces_records(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = _vectors_for(pipeline_output)
    expected_count = len(vectors)
    assert upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id="project-a",
    ) == expected_count
    assert upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id="project-a",
    ) == expected_count
    assert count_chunks(repo) == expected_count

    # 同 ID 用不同 project/version upsert 后必须覆盖 metadata（若误用 add 会保持旧值）。
    upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v2",
        project_id="project-b",
    )
    stored = get_chunks(repo, ids=[pipeline_output.l1_chunks[0].chunk_id])
    assert stored[0].metadata.project_id == "project-b"
    assert stored[0].metadata.embedder_version == "v2"


def test_dense_query_exact_vector_and_filters(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = _vectors_for(pipeline_output)
    upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id="project-a",
    )
    target = pipeline_output.l1_chunks[0]

    hits = query_chunks(
        repo,
        vectors[target.chunk_id],
        embedder_version="v1",
        n_results=1,
        where=ChunkFilter(
            project_id="project-a",
            level="L1",
            meeting_id=pipeline_output.raw.meeting_id,
            meeting_started_at_gte=0,
            meeting_started_at_lt=1,
            speaker_name=target.speakers[0],
            has_decision=True,
            has_commitment=False,
        ),
    )
    assert len(hits) == 1
    assert hits[0].chunk_id == target.chunk_id
    assert hits[0].distance == pytest.approx(0.0, abs=1e-6)

    assert query_chunks(
        repo,
        vectors[target.chunk_id],
        embedder_version="v1",
        where=ChunkFilter(project_id="does-not-exist"),
    ) == []


def test_unassigned_project_and_embedder_version_isolation(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = _vectors_for(pipeline_output)
    upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id=None,
    )
    target = pipeline_output.l1_chunks[0]
    assert query_chunks(
        repo,
        vectors[target.chunk_id],
        embedder_version="v1",
        where=ChunkFilter(unassigned_project=True),
        n_results=10,
    )
    assert query_chunks(
        repo,
        vectors[target.chunk_id],
        embedder_version="v2",
        n_results=10,
    ) == []

    with pytest.raises(ValueError, match="冲突"):
        query_chunks(
            repo,
            vectors[target.chunk_id],
            embedder_version="v1",
            where=ChunkFilter(embedder_version="v2"),
        )


def test_get_count_and_id_pagination(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = _vectors_for(pipeline_output)
    upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id="project-a",
    )
    expected = set(vectors)
    first_page = get_chunk_ids(repo, limit=2, offset=0)
    second_page = get_chunk_ids(repo, limit=2, offset=2)
    remainder = get_chunk_ids(repo, limit=100, offset=4)
    assert set(first_page).isdisjoint(second_page)
    assert set(first_page + second_page + remainder) == expected
    assert get_chunk_ids(repo, limit=10, offset=100) == []

    l2 = get_chunks(repo, where=ChunkFilter(level="L2"), limit=100)
    assert {chunk.chunk_id for chunk in l2} == {
        chunk.chunk_id for chunk in pipeline_output.l2_chunks
    }


def test_delete_by_meeting_is_idempotent(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = _vectors_for(pipeline_output)
    upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id="project-a",
    )
    unrelated_id = "ffffffffffffffff#00001"
    repo._collection.upsert(
        ids=[unrelated_id],
        embeddings=[[0.5, 0.5, 0.5, 0.5]],
        metadatas=[
            {
                "chunk_id": unrelated_id,
                "level": "L1",
                "project_id": "project-b",
                "meeting_id": "ffffffffffffffff",
                "meeting_started_at_ts": 1,
                "speaker_name": "Other",
                "seq": 1,
                "topic_labels_csv": "",
                "has_decision": False,
                "has_commitment": False,
                "embedder_version": "v1",
            }
        ],
        documents=["unrelated"],
    )

    delete_chunks_by_meeting(repo, pipeline_output.raw.meeting_id)
    assert count_chunks(repo) == 1
    assert get_chunk_ids(repo) == [unrelated_id]
    delete_chunks_by_meeting(repo, pipeline_output.raw.meeting_id)
    assert count_chunks(repo) == 1
    delete_chunks_by_ids(repo, [unrelated_id])
    assert count_chunks(repo) == 0


def test_delete_by_exact_ids_preserves_other_records(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = _vectors_for(pipeline_output)
    upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id="project-a",
    )
    target_ids = [pipeline_output.l1_chunks[0].chunk_id, pipeline_output.l1_chunks[1].chunk_id]
    delete_chunks_by_ids(repo, target_ids)
    remaining = set(get_chunk_ids(repo, limit=100))
    assert remaining == set(vectors) - set(target_ids)
    with pytest.raises(ValueError, match="空列表"):
        delete_chunks_by_ids(repo, [])


def test_persistence_reopen(tmp_path, pipeline_output: PipelineOutput) -> None:
    first = open_chroma_repo(tmp_path)
    vectors = _vectors_for(pipeline_output)
    upsert_chunks(
        first,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
        project_id="project-a",
    )
    expected_count = len(vectors)
    close_chroma_repo(first)

    second = open_chroma_repo(tmp_path)
    try:
        assert count_chunks(second) == expected_count
        assert set(get_chunk_ids(second, limit=100)) == set(vectors)
    finally:
        close_chroma_repo(second)


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda vectors, output: vectors.pop(next(iter(vectors))), "missing"),
        (lambda vectors, output: vectors.update({"extra": [1.0, 0.0, 0.0, 0.0]}), "extra"),
        (lambda vectors, output: vectors.__setitem__(next(iter(vectors)), []), "空向量"),
        (
            lambda vectors, output: vectors.__setitem__(next(iter(vectors)), [float("nan"), 1, 0, 0]),
            "有限数",
        ),
        (lambda vectors, output: vectors.__setitem__(next(iter(vectors)), [0, 0, 0, 0]), "零向量"),
        (
            lambda vectors, output: vectors.__setitem__(next(iter(vectors)), [1e100, 1, 0, 0]),
            "float32.*溢出",
        ),
        (
            lambda vectors, output: vectors.__setitem__(next(iter(vectors)), [1e-50, 0, 0, 0]),
            "float32 后下溢为 0",
        ),
        (
            lambda vectors, output: vectors.__setitem__(next(iter(vectors)), [1, 1e-50, 0, 0]),
            "float32 后下溢为 0",
        ),
        (lambda vectors, output: vectors.__setitem__(next(iter(vectors)), [1, 0]), "维度不一致"),
    ],
)
def test_invalid_embeddings_fail_before_write(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
    mutate,
    match: str,
) -> None:
    vectors = _vectors_for(pipeline_output)
    mutate(vectors, pipeline_output)
    with pytest.raises((TypeError, ValueError), match=match):
        upsert_chunks(
            repo,
            pipeline_output,
            embeddings=vectors,
            embedder_version="v1",
        )
    assert count_chunks(repo) == 0


def test_numpy_float32_vectors_match_production_embedder(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    vectors = {
        chunk_id: np.asarray(vector, dtype=np.float32)
        for chunk_id, vector in _vectors_for(pipeline_output).items()
    }
    assert upsert_chunks(
        repo,
        pipeline_output,
        embeddings=vectors,
        embedder_version="v1",
    ) == len(vectors)


def test_chunk_content_must_match_raw(
    repo: ChromaRepo,
    pipeline_output: PipelineOutput,
) -> None:
    bad_l1 = pipeline_output.l1_chunks[0].model_copy(update={"text": "tampered"})
    bad_output = PipelineOutput(
        extraction=pipeline_output.extraction,
        raw=pipeline_output.raw,
        temporal_context=pipeline_output.temporal_context,
        l1_chunks=[bad_l1, *pipeline_output.l1_chunks[1:]],
        l2_chunks=pipeline_output.l2_chunks,
    )
    with pytest.raises(ValueError, match="text 与 raw"):
        upsert_chunks(
            repo,
            bad_output,
            embeddings=_vectors_for(bad_output),
            embedder_version="v1",
        )
    assert count_chunks(repo) == 0


def test_validation_guards(repo: ChromaRepo, pipeline_output: PipelineOutput) -> None:
    vectors = _vectors_for(pipeline_output)
    with pytest.raises(ValueError, match="全空白"):
        upsert_chunks(repo, pipeline_output, embeddings=vectors, embedder_version=" ")
    with pytest.raises(ValueError, match="保留值"):
        upsert_chunks(
            repo,
            pipeline_output,
            embeddings=vectors,
            embedder_version="v1",
            project_id="__mb_unassigned_project__",
        )
    with pytest.raises((TypeError, ValueError), match="n_results"):
        query_chunks(repo, [1, 0, 0, 0], embedder_version="v1", n_results=True)
    with pytest.raises(ValueError, match="必须小于"):
        query_chunks(
            repo,
            [1, 0, 0, 0],
            embedder_version="v1",
            where=ChunkFilter(meeting_started_at_gte=10, meeting_started_at_lt=10),
        )
    with pytest.raises(ValueError, match="空向量"):
        query_chunks(repo, [], embedder_version="v1")
    with pytest.raises(ValueError, match="下溢"):
        query_chunks(repo, [1.0, 1e-50, 0.0, 0.0], embedder_version="v1")
    with pytest.raises(ValueError, match="空列表"):
        get_chunks(repo, ids=[])
    with pytest.raises(ValueError, match="互斥"):
        get_chunks(repo, where=ChunkFilter(project_id="p1", unassigned_project=True))


def test_corrupt_result_columns_raise() -> None:
    valid_metadata = {
        "chunk_id": "aaaaaaaaaaaaaaaa#00001",
        "level": "L1",
        "project_id": "p1",
        "meeting_id": "aaaaaaaaaaaaaaaa",
        "meeting_started_at_ts": 1,
        "speaker_name": "Alice",
        "seq": 1,
        "topic_labels_csv": "",
        "has_decision": False,
        "has_commitment": False,
        "embedder_version": "v1",
    }

    class FakeCollection:
        def get(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "ids": ["aaaaaaaaaaaaaaaa#00001"],
                "documents": [],
                "metadatas": [valid_metadata],
            }

    fake_repo = ChromaRepo(_client=SimpleNamespace(), _collection=FakeCollection())  # type: ignore[arg-type]
    with pytest.raises(ChromaResultError, match="列长不一致"):
        get_chunks(fake_repo)

    valid_metadata["chunk_id"] = "bbbbbbbbbbbbbbbb#00001"

    class FakeMismatchedCollection:
        def get(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "ids": ["aaaaaaaaaaaaaaaa#00001"],
                "documents": ["text"],
                "metadatas": [valid_metadata],
            }

    mismatched_repo = ChromaRepo(
        _client=SimpleNamespace(),  # type: ignore[arg-type]
        _collection=FakeMismatchedCollection(),  # type: ignore[arg-type]
    )
    with pytest.raises(ChromaResultError, match="不一致"):
        get_chunks(mismatched_repo)


def test_corrupt_metadata_cross_field_invariants() -> None:
    base = {
        "chunk_id": "aaaaaaaaaaaaaaaa#00001",
        "level": "L1",
        "project_id": "p1",
        "meeting_id": "aaaaaaaaaaaaaaaa",
        "meeting_started_at_ts": 1,
        "speaker_name": "Alice",
        "seq": 1,
        "topic_labels_csv": "",
        "has_decision": False,
        "has_commitment": False,
        "embedder_version": "v1",
    }

    class FakeCollection:
        def __init__(self, metadata: dict[str, Any]) -> None:
            self.metadata = metadata

        def get(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "ids": ["aaaaaaaaaaaaaaaa#00001"],
                "documents": ["text"],
                "metadatas": [self.metadata],
            }

    for patch, match in (
        ({"meeting_id": "bbbbbbbbbbbbbbbb"}, "不属于"),
        ({"seq": 2}, "seq=.*不一致"),
        ({"level": "L2"}, "不是 L2 namespace"),
        ({"meeting_started_at_ts": -1}, "不能为负数"),
    ):
        fake_repo = ChromaRepo(
            _client=SimpleNamespace(),  # type: ignore[arg-type]
            _collection=FakeCollection({**base, **patch}),  # type: ignore[arg-type]
        )
        with pytest.raises(ChromaResultError, match=match):
            get_chunks(fake_repo)


def test_corrupt_top_level_result_raises() -> None:
    class FakeCollection:
        def get(self, **kwargs: Any) -> None:
            return None

    fake_repo = ChromaRepo(
        _client=SimpleNamespace(),  # type: ignore[arg-type]
        _collection=FakeCollection(),  # type: ignore[arg-type]
    )
    with pytest.raises(ChromaResultError, match="顶层"):
        get_chunks(fake_repo)
