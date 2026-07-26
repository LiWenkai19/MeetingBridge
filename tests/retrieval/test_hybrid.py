"""W3 HybridRetrieval unit and integration tests."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mb_core.schemas import RetrievedChunk
from mb_storage.chroma_repo import ChunkMetadata, DenseChunkHit, close_chroma_repo, open_chroma_repo
from mb_storage.schema import close_database, open_database
from mb_retrieval.hybrid import (
    _RawDenseHit,
    _RawSparseHit,
    _dense_channel,
    _ranked_ids_by_dense,
    _ranked_ids_by_sparse,
    _rrf_fuse,
    _time_weight,
    _tokenize_query,
    _validate_query,
    hybrid_retrieve,
)


def test_validate_query_rejects_empty() -> None:
    with pytest.raises(ValueError, match="不能为空"):
        _validate_query("")
    with pytest.raises(ValueError, match="不能为空"):
        _validate_query("   ")


def test_validate_query_rejects_non_string() -> None:
    with pytest.raises(TypeError, match="必须是 str"):
        _validate_query(123)  # type: ignore[arg-type]


def test_tokenize_query_produces_or_terms() -> None:
    result = _tokenize_query("API 升级方案")
    assert "OR" in result
    assert '"API"' in result or '"api"' in result.lower()


def test_tokenize_query_drops_punctuation_safely() -> None:
    result = _tokenize_query('hello "world"')
    assert '"hello"' in result
    assert '"world"' in result
    assert "OR" in result


def test_tokenize_query_is_bounded_for_long_segmented_input() -> None:
    result = _tokenize_query("测试" * 500)
    assert len(result) <= 1_000


def test_dense_channel_deduplicates_and_checks_level() -> None:
    meta = ChunkMetadata(
        chunk_id="a1b2c3d4e5f6g7h8#00001",
        level="L1",
        project_id=None,
        meeting_id="a1b2c3d4e5f6g7h8",
        meeting_started_at_ts=1_700_000_000,
        speaker_name="Alice",
        seq=1,
        topic_labels_csv="",
        has_decision=False,
        has_commitment=False,
        embedder_version="v1",
    )
    meta_l2 = ChunkMetadata(
        chunk_id="a1b2c3d4e5f6g7h8#L2#00001",
        level="L2",
        project_id=None,
        meeting_id="a1b2c3d4e5f6g7h8",
        meeting_started_at_ts=1_700_000_000,
        speaker_name="Alice",
        seq=1,
        topic_labels_csv="",
        has_decision=False,
        has_commitment=False,
        embedder_version="v1",
    )
    hits = _dense_channel(
        [
            DenseChunkHit(chunk_id="a1b2c3d4e5f6g7h8#00001", text="hello", metadata=meta, distance=0.1),
        ]
    )
    assert "a1b2c3d4e5f6g7h8#00001" in hits
    with pytest.raises(ValueError, match="L1"):
        _dense_channel(
            [DenseChunkHit(chunk_id="a1b2c3d4e5f6g7h8#L2#00001", text="hello", metadata=meta_l2, distance=0.1)]
        )


def test_ranked_ids_by_dense_orders_by_distance() -> None:
    hits = {
        "a#00001": _RawDenseHit(
            chunk_id="a#00001", meeting_id="m", text="x", speaker="A", distance=0.5, meeting_started_at_ts=0
        ),
        "a#00002": _RawDenseHit(
            chunk_id="a#00002", meeting_id="m", text="y", speaker="B", distance=0.1, meeting_started_at_ts=0
        ),
    }
    assert _ranked_ids_by_dense(hits) == ["a#00002", "a#00001"]


def test_ranked_ids_by_sparse_orders_by_bm25() -> None:
    hits = {
        "a#00001": _RawSparseHit(
            chunk_id="a#00001", meeting_id="m", meeting_title="T", text="x", speaker="A",
            bm25_score=-5.0, meeting_started_at_ts=0,
        ),
        "a#00002": _RawSparseHit(
            chunk_id="a#00002", meeting_id="m", meeting_title="T", text="y", speaker="B",
            bm25_score=-10.0, meeting_started_at_ts=0,
        ),
    }
    # bm25 越小越相关
    assert _ranked_ids_by_sparse(hits) == ["a#00002", "a#00001"]


def test_rrf_fuse_equal_weight() -> None:
    result = _rrf_fuse(["a", "b"], ["b", "c"], rrf_k=60)
    assert "a" in result
    assert "b" in result
    assert "c" in result
    # 'b' appears in both channels at rank 2
    assert result["b"] == (1.0 / 61.0 + 1.0 / 62.0)


def test_rrf_fuse_one_side_empty() -> None:
    result = _rrf_fuse(["a", "b"], [], rrf_k=60)
    assert result["a"] == 1.0 / 61.0
    assert result["b"] == 1.0 / 62.0


def test_rrf_fuse_no_overlap() -> None:
    result = _rrf_fuse(["a"], ["b"], rrf_k=60)
    assert set(result) == {"a", "b"}


def test_time_decay_fresh_meeting_is_almost_one() -> None:
    now = int(datetime.now(UTC).timestamp())
    ts = now - 60  # 1 minute ago
    weight = _time_weight(ts, now_ts=now, halflife_days=30.0)
    assert weight == pytest.approx(1.0, rel=1e-4)


def test_time_decay_one_halflife() -> None:
    now = int(datetime.now(UTC).timestamp())
    ts = now - int(30 * 86400)
    weight = _time_weight(ts, now_ts=now, halflife_days=30.0)
    assert weight == pytest.approx(0.5, rel=0.02)


def test_time_decay_unknown_time_is_one() -> None:
    weight = _time_weight(None, now_ts=1_700_000_000, halflife_days=30.0)
    assert weight == 1.0


def test_hybrid_retrieve_returns_ready_chunks(
    stores, query_embedding, meeting_id
) -> None:
    conn, chroma, _ = stores
    result = hybrid_retrieve(
        query="API 升级",
        chroma=chroma,
        conn=conn,
        query_embedding=query_embedding,
        embedder_version="test-v1",
        k=8,
    )
    assert isinstance(result, list)
    if result:
        for hit in result:
            assert isinstance(hit, RetrievedChunk)
            assert hit.meeting_id == meeting_id
            assert 0.0 <= hit.time_weight <= 1.0
            assert hit.rrf_score >= 0.0
            assert hit.final_score >= 0.0
            assert hit.chunk_id
            assert hit.text


def test_hybrid_retrieve_with_project_filter(
    stores, query_embedding,
) -> None:
    conn, chroma, _ = stores
    result = hybrid_retrieve(
        query="API",
        chroma=chroma,
        conn=conn,
        query_embedding=query_embedding,
        embedder_version="test-v1",
        project_id="nonexistent",
        k=8,
    )
    # No meetings belong to 'nonexistent' project, so the result should be empty
    assert result == []


def test_hybrid_retrieve_empty_corpus_does_not_crash(
    tmp_path, query_embedding,
) -> None:
    conn = open_database(tmp_path)
    chroma = open_chroma_repo(tmp_path)
    try:
        result = hybrid_retrieve(
            query="API 升级",
            chroma=chroma,
            conn=conn,
            query_embedding=query_embedding,
            embedder_version="test-v1",
            k=8,
        )
        assert result == []
    finally:
        close_chroma_repo(chroma)
        close_database(conn)


def test_hybrid_retrieve_empty_query_raises(stores, query_embedding) -> None:
    conn, chroma, _ = stores
    with pytest.raises(ValueError, match="不能为空"):
        hybrid_retrieve(
            query="",
            chroma=chroma,
            conn=conn,
            query_embedding=query_embedding,
            embedder_version="test-v1",
        )