"""
mb_retrieval.hybrid — dense + FTS5 reciprocal-rank fusion (W3)
================================================================

Architecture §4.5.1:

query -> explicit embedding -> Chroma dense top-N
      -> jieba query       -> SQLite FTS5 BM25 top-N
      -> equal-weight RRF (k=60) -> 30-day half-life time decay -> top-k

Both channels operate on L1 chunk / utterance IDs. Chroma is explicitly filtered to L1,
which is the same identity as SQLite `utterances.id`; this avoids inventing an L2 mapping
that is not durable in SQLite. Query embeddings are computed by the caller so this module
never owns network-client or embedding-cache lifecycle.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

import jieba

from mb_core.schemas import RetrievedChunk
from mb_storage.chroma_repo import ChromaRepo, ChunkFilter, DenseChunkHit, query_chunks
from mb_storage.sqlite_repo import MeetingRecord, UtteranceSearchHit, get_meeting, search_utterances

_log = logging.getLogger(__name__)

_DEFAULT_TOP_K: Final[int] = 8
_DEFAULT_CHANNEL_LIMIT: Final[int] = 50
_DEFAULT_RRF_K: Final[int] = 60
_DEFAULT_HALFLIFE_DAYS: Final[float] = 30.0
_SECONDS_PER_DAY: Final[float] = 86_400.0
_MAX_QUERY_CHARS: Final[int] = 1_000

__all__ = ["hybrid_retrieve"]


@dataclass(frozen=True, slots=True)
class _RawSparseHit:
    chunk_id: str
    meeting_id: str
    meeting_title: str
    text: str
    speaker: str
    bm25_score: float
    meeting_started_at_ts: int | None


@dataclass(frozen=True, slots=True)
class _RawDenseHit:
    chunk_id: str
    meeting_id: str
    text: str
    speaker: str
    distance: float
    meeting_started_at_ts: int | None


def _validate_int(name: str, value: object, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} 必须是 int (不接受 bool), 收到 {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须在 {minimum}..{maximum}, 收到 {value}")
    return value


def _validate_positive_number(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} 必须是正数, 收到 {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{name} 必须是有限正数, 收到 {value!r}")
    return number


def _validate_query(query: object) -> str:
    if not isinstance(query, str):
        raise TypeError(f"query 必须是 str, 收到 {type(query).__name__}")
    normalized = query.strip()
    if not normalized:
        raise ValueError("query 不能为空或纯空白")
    if len(normalized) > _MAX_QUERY_CHARS:
        raise ValueError(f"query 最长 {_MAX_QUERY_CHARS} 字符, 收到 {len(normalized)}")
    return normalized


def _tokenize_query(normalized_query: str) -> str:
    """Convert user text to a safe OR-based FTS5 query within its 1000-char limit.

    Caller must pass a pre-validated (non-empty, stripped) query. Jieba provides Chinese
    segmentation; existing ASCII words remain intact. Tokens are double-quoted so user
    punctuation/operators cannot alter FTS5 MATCH syntax.
    """
    tokens = [token.strip() for token in jieba.lcut(normalized_query) if token.strip()]
    searchable = [token for token in tokens if any(char.isalnum() for char in token)]
    if not searchable:
        raise ValueError("query 分词后没有可检索 token")

    terms: list[str] = []
    current_length = 0
    separator_length = len(" OR ")
    for token in searchable:
        escaped = token.replace('"', '""')
        term = f'"{escaped}"'
        added_length = len(term) + (separator_length if terms else 0)
        if current_length + added_length > _MAX_QUERY_CHARS:
            break
        terms.append(term)
        current_length += added_length
    if not terms:
        # A single extremely long token: retain a bounded prefix rather than crashing the
        # sparse channel after the dense query has already run.
        max_payload = _MAX_QUERY_CHARS - 2
        terms.append(f'"{searchable[0][:max_payload]}"')
    return " OR ".join(terms)


def _speaker_name(name: str) -> str:
    return name if name.strip() else "unknown"


def _meeting_timestamp(record: MeetingRecord) -> int | None:
    """返回 epoch 秒用于时间衰减；未知日期返回 None。"""
    if record.meeting_date is not None:
        meeting_dt = datetime(
            record.meeting_date.year,
            record.meeting_date.month,
            record.meeting_date.day,
            tzinfo=UTC,
        )
        return int(meeting_dt.timestamp())
    if record.started_at is not None:
        return int(record.started_at.timestamp())
    return None


def _meeting_title(record: MeetingRecord, fallback: str | None) -> str:
    for candidate in (record.title, fallback):
        if candidate is not None and candidate.strip():
            return candidate.strip()
    return f"未命名会议 {record.id[:8]}"


def _dense_channel(hits: Sequence[DenseChunkHit]) -> dict[str, _RawDenseHit]:
    dense: dict[str, _RawDenseHit] = {}
    for hit in hits:
        if hit.metadata.level != "L1":
            raise ValueError(
                f"dense hit={hit.chunk_id!r} level={hit.metadata.level!r}, 期望 L1"
            )
        if hit.chunk_id in dense:
            raise ValueError(f"dense channel 含重复 chunk_id={hit.chunk_id!r}")
        # ADR-009: 忽略 Chroma 的 meeting_started_at_ts（可能陈旧或为 0），
        # 最终时间衰减由 SQLite canonical meeting_date 决定。
        dense[hit.chunk_id] = _RawDenseHit(
            chunk_id=hit.chunk_id,
            meeting_id=hit.metadata.meeting_id,
            text=hit.text,
            speaker=_speaker_name(hit.metadata.speaker_name),
            distance=hit.distance,
            meeting_started_at_ts=None,
        )
    return dense


def _sparse_channel(
    conn: sqlite3.Connection,
    hits: Sequence[UtteranceSearchHit],
    *,
    project_id: str | None,
    meeting_cache: dict[str, MeetingRecord | None],
) -> dict[str, _RawSparseHit]:
    sparse: dict[str, _RawSparseHit] = {}
    for hit in hits:
        record = meeting_cache.get(hit.meeting_id)
        if hit.meeting_id not in meeting_cache:
            record = get_meeting(conn, hit.meeting_id)
            meeting_cache[hit.meeting_id] = record
        if record is None or record.status != "ready":
            continue
        if project_id is not None and record.project_id != project_id:
            continue
        chunk_id = hit.utterance.utterance_id
        existing = sparse.get(chunk_id)
        if existing is not None and existing.bm25_score <= hit.bm25_score:
            continue
        sparse[chunk_id] = _RawSparseHit(
            chunk_id=chunk_id,
            meeting_id=hit.meeting_id,
            meeting_title=_meeting_title(record, hit.meeting_title),
            text=hit.utterance.text,
            speaker=_speaker_name(hit.utterance.speaker.display_name),
            bm25_score=hit.bm25_score,
            meeting_started_at_ts=_meeting_timestamp(record),
        )
    return sparse


def _ranked_ids_by_dense(hits: dict[str, _RawDenseHit]) -> list[str]:
    return sorted(hits, key=lambda chunk_id: (hits[chunk_id].distance, chunk_id))


def _ranked_ids_by_sparse(hits: dict[str, _RawSparseHit]) -> list[str]:
    return sorted(hits, key=lambda chunk_id: (hits[chunk_id].bm25_score, chunk_id))


def _rrf_fuse(
    dense_ids: Sequence[str],
    sparse_ids: Sequence[str],
    *,
    rrf_k: int = _DEFAULT_RRF_K,
) -> dict[str, float]:
    """Equal-weight Reciprocal Rank Fusion; ranks are one-based."""
    checked_k = _validate_int("rrf_k", rrf_k, minimum=1, maximum=1_000_000)
    scores: dict[str, float] = {}
    for ranked_ids in (dense_ids, sparse_ids):
        if len(set(ranked_ids)) != len(ranked_ids):
            raise ValueError("RRF channel 不能包含重复 chunk_id")
        for rank, chunk_id in enumerate(ranked_ids, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (checked_k + rank)
    return scores


def _time_weight(
    meeting_started_at_ts: int | None,
    *,
    now_ts: int,
    halflife_days: float,
) -> float:
    if meeting_started_at_ts is None or meeting_started_at_ts <= 0:
        return 1.0
    age_seconds = max(0, now_ts - meeting_started_at_ts)
    age_days = age_seconds / _SECONDS_PER_DAY
    return math.exp(-math.log(2.0) * age_days / halflife_days)


def hybrid_retrieve(
    *,
    query: str,
    chroma: ChromaRepo,
    conn: sqlite3.Connection,
    query_embedding: Sequence[float],
    embedder_version: str,
    project_id: str | None = None,
    k: int = _DEFAULT_TOP_K,
    rrf_k: int = _DEFAULT_RRF_K,
    dense_n: int = _DEFAULT_CHANNEL_LIMIT,
    sparse_n: int = _DEFAULT_CHANNEL_LIMIT,
    time_decay_halflife_days: float = _DEFAULT_HALFLIFE_DAYS,
    now_ts: int | None = None,
) -> list[RetrievedChunk]:
    """Retrieve ready L1 chunks by dense + FTS5 RRF and time decay."""
    normalized_query = _validate_query(query)
    top_k = _validate_int("k", k, minimum=1, maximum=100)
    dense_limit = _validate_int("dense_n", dense_n, minimum=1, maximum=500)
    sparse_limit = _validate_int("sparse_n", sparse_n, minimum=1, maximum=500)
    checked_rrf_k = _validate_int("rrf_k", rrf_k, minimum=1, maximum=1_000_000)
    halflife = _validate_positive_number(
        "time_decay_halflife_days", time_decay_halflife_days
    )
    if now_ts is None:
        effective_now_ts = int(time.time())
    else:
        effective_now_ts = _validate_int("now_ts", now_ts, minimum=0, maximum=(1 << 63) - 1)

    where = ChunkFilter(project_id=project_id, level="L1")
    dense_hits = _dense_channel(
        query_chunks(
            chroma,
            query_embedding,
            embedder_version=embedder_version,
            n_results=dense_limit,
            where=where,
        )
    )

    tokenized = _tokenize_query(normalized_query)
    try:
        sparse_raw = search_utterances(conn, tokenized, limit=sparse_limit)
    except (sqlite3.OperationalError, ValueError) as exc:
        _log.warning(
            "hybrid_retrieve.sparse_failed error=%s query_chars=%d",
            type(exc).__name__,
            len(normalized_query),
        )
        sparse_raw = []

    meeting_cache: dict[str, MeetingRecord | None] = {}
    sparse_hits = _sparse_channel(
        conn,
        sparse_raw,
        project_id=project_id,
        meeting_cache=meeting_cache,
    )
    dense_ids = _ranked_ids_by_dense(dense_hits)
    sparse_ids = _ranked_ids_by_sparse(sparse_hits)
    rrf_scores = _rrf_fuse(dense_ids, sparse_ids, rrf_k=checked_rrf_k)

    ranked: list[RetrievedChunk] = []
    for chunk_id, rrf_score in rrf_scores.items():
        dense = dense_hits.get(chunk_id)
        sparse = sparse_hits.get(chunk_id)
        meeting_id = dense.meeting_id if dense is not None else sparse.meeting_id  # type: ignore[union-attr]
        record = meeting_cache.get(meeting_id)
        if meeting_id not in meeting_cache:
            record = get_meeting(conn, meeting_id)
            meeting_cache[meeting_id] = record
        if record is None or record.status != "ready":
            continue
        if project_id is not None and record.project_id != project_id:
            continue

        text = dense.text if dense is not None else sparse.text  # type: ignore[union-attr]
        speaker = dense.speaker if dense is not None else sparse.speaker  # type: ignore[union-attr]
        decay_ts = _meeting_timestamp(record)
        weight = _time_weight(
            decay_ts,
            now_ts=effective_now_ts,
            halflife_days=halflife,
        )
        ranked.append(
            RetrievedChunk(
                chunk_id=chunk_id,
                meeting_id=meeting_id,
                meeting_title=_meeting_title(
                    record,
                    sparse.meeting_title if sparse is not None else None,
                ),
                meeting_date=record.meeting_date,
                speaker=speaker,
                text=text,
                dense_score=(1.0 / (1.0 + dense.distance)) if dense is not None else None,
                bm25_score=sparse.bm25_score if sparse is not None else None,
                time_weight=weight,
                rrf_score=rrf_score,
                final_score=rrf_score * weight,
            )
        )

    ranked.sort(key=lambda hit: (-hit.final_score, -hit.rrf_score, hit.chunk_id))
    return ranked[:top_k]
