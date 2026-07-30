"""
mb_storage.chroma_repo — ChromaDB 单 collection 具体读写函数 (Task 26, W2)
============================================================================

本模块只负责稳定 `mb_chunks` collection 的 CRUD、metadata 映射与查询结果规范化。
Embedding 在上游预计算后显式传入；本模块不会调用模型、网络或 Chroma 默认 embedding
function。SQLite/Chroma 双写顺序、补偿与 reconcile 分别留给 Task 27/28。

关键契约:
- PersistentClient 路径固定为 `{data_root}/chroma`，collection 固定为 `mb_chunks`；
- collection 使用 cosine distance，打开时显式 `embedding_function=None`；
- 生产写入只用 `upsert()`：Chroma 1.5.9 的 `add()` 遇重复 ID 会静默跳过；
- 多条件 metadata where 始终构造成显式 `$and`；
- 查询必须按 `embedder_version` 隔离，禁止混用不同向量空间；
- ChromaDB 1.5.9 支持幂等 `Client.close()`；调用方必须释放资源，尤其避免 Windows
  SQLite 文件锁残留。
"""

from __future__ import annotations

import csv
import io
import logging
import math
import numbers
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Literal, cast

import chromadb
from chromadb.api.client import Client
from chromadb.api.models.Collection import Collection
from chromadb.api.types import Include, Metadata, PyEmbeddings, Where

from mb_core.pipeline import PipelineOutput
from mb_core.schemas import Chunk

_log = logging.getLogger(__name__)

DEFAULT_COLLECTION_NAME: Final[str] = "mb_chunks"
_DEFAULT_HNSW_SPACE: Final[str] = "cosine"
_UNASSIGNED_PROJECT: Final[str] = "__mb_unassigned_project__"
_MAX_PAGE_LIMIT: Final[int] = 500
_INT64_MAX: Final[int] = (1 << 63) - 1
_UPSERT_BATCH_SIZE: Final[int] = 500


__all__ = [
    "DEFAULT_COLLECTION_NAME",
    "ChromaRepo",
    "ChromaResultError",
    "ChunkFilter",
    "ChunkMetadata",
    "DenseChunkHit",
    "PreparedChunkUpsert",
    "StoredChunk",
    "close_chroma_repo",
    "copy_chunks_by_meeting",
    "count_chunks",
    "delete_chunks_by_ids",
    "delete_chunks_by_meeting",
    "get_chunk_ids",
    "get_chunks",
    "open_chroma_repo",
    "preflight_upsert_chunks",
    "prepare_chunk_upsert",
    "query_chunks",
    "upsert_chunks",
    "upsert_prepared_chunks",
]


@dataclass(frozen=True, slots=True)
class ChromaRepo:
    """Chroma client + 固定 collection handle。

    字段带下划线，调用方应通过本模块函数操作，不直接依赖 Chroma API。
    使用 `close_chroma_repo()` 幂等释放 PersistentClient 资源；Windows 上这对解除
    SQLite 文件锁尤其重要。
    """

    _client: Client
    _collection: Collection


@dataclass(frozen=True, slots=True)
class ChunkFilter:
    """Chroma metadata 查询条件；多条件由本模块转换为显式 `$and`。"""

    project_id: str | None = None
    unassigned_project: bool = False
    meeting_id: str | None = None
    level: Literal["L1", "L2"] | None = None
    meeting_started_at_gte: int | None = None
    meeting_started_at_lt: int | None = None
    speaker_name: str | None = None
    has_decision: bool | None = None
    has_commitment: bool | None = None
    embedder_version: str | None = None


@dataclass(frozen=True, slots=True)
class ChunkMetadata:
    """项目自有的强类型 Chroma metadata，隔离第三方 Mapping 类型。"""

    chunk_id: str
    level: Literal["L1", "L2"]
    project_id: str | None
    meeting_id: str
    meeting_started_at_ts: int
    speaker_name: str
    seq: int
    topic_labels_csv: str
    has_decision: bool
    has_commitment: bool
    embedder_version: str


@dataclass(frozen=True, slots=True)
class StoredChunk:
    """`get_chunks` 返回的完整已存 chunk。"""

    chunk_id: str
    text: str
    metadata: ChunkMetadata


@dataclass(frozen=True, slots=True)
class DenseChunkHit:
    """Chroma dense 召回结果；distance 越小越近。"""

    chunk_id: str
    text: str
    metadata: ChunkMetadata
    distance: float


class ChromaResultError(RuntimeError):
    """Chroma 返回缺列、列长错位或 metadata 不符合本模块契约。"""


def _require_nonblank(name: str, value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} 必须是 str, 收到 {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{name} 不能为空或全空白")
    return value


def _validate_int(name: str, value: object, *, minimum: int, maximum: int) -> int:
    """严格校验整数；bool 是 int 子类，必须显式拒绝。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} 必须是 int (不接受 bool), 收到 {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须在 {minimum}..{maximum}, 收到 {value}")
    return value


def _validate_page(*, limit: int, offset: int = 0) -> None:
    _validate_int("limit", limit, minimum=1, maximum=_MAX_PAGE_LIMIT)
    _validate_int("offset", offset, minimum=0, maximum=_INT64_MAX)


def _project_to_storage(project_id: str | None) -> str:
    if project_id is None:
        return _UNASSIGNED_PROJECT
    value = _require_nonblank("project_id", project_id)
    if value == _UNASSIGNED_PROJECT:
        raise ValueError(f"project_id={value!r} 是 mb_storage 保留值")
    return value


def _project_from_storage(project_id: object) -> str | None:
    if not isinstance(project_id, str) or not project_id:
        raise ChromaResultError("metadata.project_id 必须是非空 str")
    return None if project_id == _UNASSIGNED_PROJECT else project_id


def _topic_to_csv(topic: str | None) -> str:
    if topic is None:
        return ""
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="").writerow([topic])
    return output.getvalue()


def _seq_from_chunk_id(chunk_id: str) -> int:
    _, separator, tail = chunk_id.rpartition("#")
    if not separator or not tail.isdigit():
        raise ValueError(f"chunk_id={chunk_id!r} 缺少数字序号后缀")
    return int(tail)


def _normalize_vector(name: str, values: Iterable[float]) -> list[float]:
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{name} 必须是数值 iterable, 不能是 str/bytes")
    try:
        raw_values = list(values)
    except TypeError as exc:
        raise TypeError(f"{name} 必须是可迭代数值向量") from exc
    if not raw_values:
        raise ValueError(f"{name} 不能为空向量")

    vector: list[float] = []
    for index, value in enumerate(raw_values):
        if isinstance(value, bool) or not isinstance(value, numbers.Real):
            raise TypeError(
                f"{name}[{index}] 必须是实数 (不接受 bool), "
                f"收到 {type(value).__name__}"
            )
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"{name}[{index}] 必须是有限数, 收到 {number}")
        vector.append(number)

    # Chroma 会把 Python list 转成 float32；必须在同一表示中验证，避免 1e100 溢出
    # 或 1e-50 下溢成零向量后才在 Chroma 内失败/污染 cosine index。
    vector_f32: list[float] = []
    for index, number in enumerate(vector):
        try:
            normalized = struct.unpack("<f", struct.pack("<f", number))[0]
        except OverflowError as exc:
            raise ValueError(f"{name}[{index}] 转为 float32 后溢出") from exc
        if not math.isfinite(normalized):
            raise ValueError(f"{name}[{index}] 转为 float32 后包含 NaN/Inf")
        if number != 0.0 and normalized == 0.0:
            raise ValueError(f"{name}[{index}] 非零值转为 float32 后下溢为 0")
        vector_f32.append(normalized)
    if not any(value != 0.0 for value in vector_f32):
        raise ValueError(f"{name} 转为 float32 后是零向量 (cosine distance 无定义)")
    return vector_f32


def _validate_chunks(output: PipelineOutput) -> list[Chunk]:
    chunks = [*output.l1_chunks, *output.l2_chunks]
    seen: set[str] = set()
    expected_meeting = output.raw.meeting_id
    if output.extraction.meeting_id != expected_meeting:
        raise ValueError(
            "PipelineOutput extraction/raw meeting_id 不一致: "
            f"{output.extraction.meeting_id!r} != {expected_meeting!r}"
        )
    raw_utterance_ids = [utterance.utterance_id for utterance in output.raw.utterances]
    raw_utterance_set = set(raw_utterance_ids)
    l1_ids = [chunk.chunk_id for chunk in output.l1_chunks]
    if l1_ids != raw_utterance_ids:
        raise ValueError("PipelineOutput.l1_chunks 必须按顺序一一对应 raw.utterances")
    raw_by_id = {utterance.utterance_id: utterance for utterance in output.raw.utterances}
    for chunk in chunks:
        if chunk.chunk_id in seen:
            raise ValueError(f"batch 内重复 chunk_id={chunk.chunk_id!r}")
        seen.add(chunk.chunk_id)
        if chunk.meeting_id != expected_meeting:
            raise ValueError(
                f"chunk_id={chunk.chunk_id!r} meeting_id={chunk.meeting_id!r} "
                f"与 output.raw.meeting_id={expected_meeting!r} 不一致"
            )
        if len(set(chunk.utterance_ids)) != len(chunk.utterance_ids):
            raise ValueError(f"chunk_id={chunk.chunk_id!r} 含重复 utterance_ids")
        invalid_utterances = set(chunk.utterance_ids) - raw_utterance_set
        if invalid_utterances:
            raise ValueError(
                f"chunk_id={chunk.chunk_id!r} 引用了 raw 外 utterance_ids: "
                f"{sorted(invalid_utterances)}"
            )
        source_utts = [raw_by_id[uid] for uid in chunk.utterance_ids]
        expected_text = source_utts[0].text if chunk.level == "L1" else "\n".join(
            utterance.text for utterance in source_utts
        )
        expected_speakers = list(
            dict.fromkeys(utterance.speaker.display_name for utterance in source_utts)
        )
        if chunk.text != expected_text:
            raise ValueError(f"chunk_id={chunk.chunk_id!r} text 与 raw utterances 不一致")
        if chunk.speakers != expected_speakers:
            raise ValueError(f"chunk_id={chunk.chunk_id!r} speakers 与 raw utterances 不一致")
        if chunk.start_ms != source_utts[0].start_ms or chunk.end_ms != source_utts[-1].end_ms:
            raise ValueError(f"chunk_id={chunk.chunk_id!r} 时间边界与 raw utterances 不一致")
        if not chunk.speakers or not chunk.speakers[0].strip():
            raise ValueError(f"chunk_id={chunk.chunk_id!r} 缺少有效首发言人")
        _seq_from_chunk_id(chunk.chunk_id)

    decision_ids: set[str] = set()
    commitment_ids: set[str] = set()
    for kind, entities, id_set in (
        ("decision", output.extraction.pass2.decisions, decision_ids),
        ("commitment", output.extraction.pass2.commitments, commitment_ids),
    ):
        for entity in entities:
            if entity.id in id_set:
                raise ValueError(f"PipelineOutput 含重复 {kind} id={entity.id!r}")
            id_set.add(entity.id)
            if not entity.id.startswith(expected_meeting + "#"):
                raise ValueError(f"{kind} id={entity.id!r} 不属于 meeting={expected_meeting!r}")
            invalid_citations = set(entity.utterance_ids) - raw_utterance_set
            if invalid_citations:
                raise ValueError(
                    f"{kind} id={entity.id!r} 引用了 raw 外 utterance_ids: "
                    f"{sorted(invalid_citations)}"
                )
    return chunks


def _metadata_for_chunk(
    chunk: Chunk,
    *,
    project_id: str,
    meeting_started_at_ts: int,
    embedder_version: str,
    decision_utterance_ids: set[str],
    commitment_utterance_ids: set[str],
) -> Metadata:
    utterance_ids = set(chunk.utterance_ids)
    metadata: dict[str, str | int | bool] = {
        "chunk_id": chunk.chunk_id,
        "level": chunk.level,
        "project_id": project_id,
        "meeting_id": chunk.meeting_id,
        "meeting_started_at_ts": meeting_started_at_ts,
        "speaker_name": chunk.speakers[0],
        "seq": _seq_from_chunk_id(chunk.chunk_id),
        "topic_labels_csv": _topic_to_csv(chunk.topic),
        "has_decision": bool(utterance_ids & decision_utterance_ids),
        "has_commitment": bool(utterance_ids & commitment_utterance_ids),
        "embedder_version": embedder_version,
    }
    return cast(Metadata, metadata)


def _condition(field: str, value: object) -> dict[str, object]:
    return {field: value}


def _build_where_filter(where: ChunkFilter | None) -> Where | None:
    if where is None:
        return None
    if where.project_id is not None and where.unassigned_project:
        raise ValueError("project_id 与 unassigned_project=True 互斥")

    conditions: list[dict[str, object]] = []
    if where.project_id is not None:
        conditions.append(_condition("project_id", _project_to_storage(where.project_id)))
    elif where.unassigned_project:
        conditions.append(_condition("project_id", _UNASSIGNED_PROJECT))

    if where.meeting_id is not None:
        conditions.append(_condition("meeting_id", _require_nonblank("meeting_id", where.meeting_id)))
    if where.level is not None:
        if where.level not in ("L1", "L2"):
            raise ValueError(f"level 只允许 L1/L2, 收到 {where.level!r}")
        conditions.append(_condition("level", where.level))

    gte = where.meeting_started_at_gte
    lt = where.meeting_started_at_lt
    if gte is not None:
        _validate_int("meeting_started_at_gte", gte, minimum=0, maximum=_INT64_MAX)
        conditions.append(_condition("meeting_started_at_ts", {"$gte": gte}))
    if lt is not None:
        _validate_int("meeting_started_at_lt", lt, minimum=0, maximum=_INT64_MAX)
        conditions.append(_condition("meeting_started_at_ts", {"$lt": lt}))
    if gte is not None and lt is not None and gte >= lt:
        raise ValueError(
            f"meeting_started_at_gte={gte} 必须小于 meeting_started_at_lt={lt}"
        )

    if where.speaker_name is not None:
        conditions.append(
            _condition("speaker_name", _require_nonblank("speaker_name", where.speaker_name))
        )
    if where.has_decision is not None:
        if not isinstance(where.has_decision, bool):
            raise TypeError("has_decision 必须是 bool")
        conditions.append(_condition("has_decision", where.has_decision))
    if where.has_commitment is not None:
        if not isinstance(where.has_commitment, bool):
            raise TypeError("has_commitment 必须是 bool")
        conditions.append(_condition("has_commitment", where.has_commitment))
    if where.embedder_version is not None:
        conditions.append(
            _condition(
                "embedder_version",
                _require_nonblank("embedder_version", where.embedder_version),
            )
        )

    if not conditions:
        return None
    if len(conditions) == 1:
        return cast(Where, conditions[0])
    return cast(Where, {"$and": conditions})


def _with_embedder_version(
    where: ChunkFilter | None,
    embedder_version: str,
) -> ChunkFilter:
    version = _require_nonblank("embedder_version", embedder_version)
    if where is not None and where.embedder_version is not None:
        if where.embedder_version != version:
            raise ValueError(
                "ChunkFilter.embedder_version 与 query embedder_version 冲突: "
                f"{where.embedder_version!r} != {version!r}"
            )
        return where
    return replace(where, embedder_version=version) if where is not None else ChunkFilter(
        embedder_version=version
    )


def _require_mapping_value(metadata: Mapping[str, Any], key: str) -> Any:
    if key not in metadata:
        raise ChromaResultError(f"metadata 缺少必需字段 {key!r}")
    return metadata[key]


def _require_str(metadata: Mapping[str, Any], key: str, *, allow_empty: bool = False) -> str:
    value = _require_mapping_value(metadata, key)
    if not isinstance(value, str) or (not allow_empty and not value):
        suffix = "str" if allow_empty else "非空 str"
        raise ChromaResultError(f"metadata.{key} 必须是 {suffix}, 收到 {value!r}")
    return value


def _require_int(metadata: Mapping[str, Any], key: str) -> int:
    value = _require_mapping_value(metadata, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ChromaResultError(f"metadata.{key} 必须是 int, 收到 {value!r}")
    return value


def _require_bool(metadata: Mapping[str, Any], key: str) -> bool:
    value = _require_mapping_value(metadata, key)
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ChromaResultError(f"metadata.{key} 必须是 bool/0/1, 收到 {value!r}")


def _hydrate_metadata(record_id: str, raw: Mapping[str, Any]) -> ChunkMetadata:
    chunk_id = _require_str(raw, "chunk_id")
    if chunk_id != record_id:
        raise ChromaResultError(
            f"Chroma id={record_id!r} 与 metadata.chunk_id={chunk_id!r} 不一致"
        )
    level_raw = _require_str(raw, "level")
    if level_raw not in ("L1", "L2"):
        raise ChromaResultError(f"metadata.level 只允许 L1/L2, 收到 {level_raw!r}")
    level = cast(Literal["L1", "L2"], level_raw)
    meeting_id = _require_str(raw, "meeting_id")
    if not record_id.startswith(meeting_id + "#"):
        raise ChromaResultError(
            f"record id={record_id!r} 不属于 metadata.meeting_id={meeting_id!r}"
        )
    if level == "L1" and "#L2#" in record_id:
        raise ChromaResultError(f"metadata.level=L1 但 record id={record_id!r} 是 L2 namespace")
    if level == "L2" and "#L2#" not in record_id:
        raise ChromaResultError(f"metadata.level=L2 但 record id={record_id!r} 不是 L2 namespace")
    seq = _require_int(raw, "seq")
    try:
        expected_seq = _seq_from_chunk_id(record_id)
    except ValueError as exc:
        raise ChromaResultError(str(exc)) from exc
    if seq != expected_seq:
        raise ChromaResultError(
            f"metadata.seq={seq} 与 record id 后缀 seq={expected_seq} 不一致"
        )
    meeting_started_at_ts = _require_int(raw, "meeting_started_at_ts")
    if meeting_started_at_ts < 0:
        raise ChromaResultError("metadata.meeting_started_at_ts 不能为负数")
    return ChunkMetadata(
        chunk_id=chunk_id,
        level=level,
        project_id=_project_from_storage(_require_mapping_value(raw, "project_id")),
        meeting_id=meeting_id,
        meeting_started_at_ts=meeting_started_at_ts,
        speaker_name=_require_str(raw, "speaker_name"),
        seq=seq,
        topic_labels_csv=_require_str(raw, "topic_labels_csv", allow_empty=True),
        has_decision=_require_bool(raw, "has_decision"),
        has_commitment=_require_bool(raw, "has_commitment"),
        embedder_version=_require_str(raw, "embedder_version"),
    )


def _normalize_get_result(result: object) -> list[StoredChunk]:
    if not isinstance(result, Mapping):
        raise ChromaResultError("get result 顶层必须是 Mapping")
    ids = result.get("ids")
    documents = result.get("documents")
    metadatas = result.get("metadatas")
    if not isinstance(ids, list):
        raise ChromaResultError("get result.ids 必须是 list")
    if documents is None or metadatas is None:
        raise ChromaResultError("get result 缺少 requested documents/metadatas")
    if not isinstance(documents, list) or not isinstance(metadatas, list):
        raise ChromaResultError("get result documents/metadatas 必须是 list")
    if not (len(ids) == len(documents) == len(metadatas)):
        raise ChromaResultError(
            "get result 列长不一致: "
            f"ids={len(ids)}, documents={len(documents)}, metadatas={len(metadatas)}"
        )

    chunks: list[StoredChunk] = []
    for index in range(len(ids)):
        record_id = ids[index]
        document = documents[index]
        metadata = metadatas[index]
        if not isinstance(record_id, str) or not record_id:
            raise ChromaResultError(f"get result ids[{index}] 必须是非空 str")
        if not isinstance(document, str) or not document:
            raise ChromaResultError(f"get result documents[{index}] 必须是非空 str")
        if not isinstance(metadata, Mapping):
            raise ChromaResultError(f"get result metadatas[{index}] 必须是 Mapping")
        chunks.append(
            StoredChunk(
                chunk_id=record_id,
                text=document,
                metadata=_hydrate_metadata(record_id, metadata),
            )
        )
    return chunks


def _normalize_query_result(result: object) -> list[DenseChunkHit]:
    if not isinstance(result, Mapping):
        raise ChromaResultError("query result 顶层必须是 Mapping")
    ids_outer = result.get("ids")
    documents_outer = result.get("documents")
    metadatas_outer = result.get("metadatas")
    distances_outer = result.get("distances")
    if not isinstance(ids_outer, list) or len(ids_outer) != 1:
        raise ChromaResultError("query result.ids 必须恰好包含一个 query 结果列表")
    if documents_outer is None or metadatas_outer is None or distances_outer is None:
        raise ChromaResultError("query result 缺少 requested documents/metadatas/distances")
    if not (
        isinstance(documents_outer, list)
        and isinstance(metadatas_outer, list)
        and isinstance(distances_outer, list)
        and len(documents_outer) == len(metadatas_outer) == len(distances_outer) == 1
    ):
        raise ChromaResultError("query result 外层列必须各恰好包含一个 query 列表")

    ids = ids_outer[0]
    documents = documents_outer[0]
    metadatas = metadatas_outer[0]
    distances = distances_outer[0]
    if not all(isinstance(column, list) for column in (ids, documents, metadatas, distances)):
        raise ChromaResultError("query result 内层列必须是 list")
    if not (len(ids) == len(documents) == len(metadatas) == len(distances)):
        raise ChromaResultError(
            "query result 列长不一致: "
            f"ids={len(ids)}, documents={len(documents)}, "
            f"metadatas={len(metadatas)}, distances={len(distances)}"
        )

    hits: list[DenseChunkHit] = []
    for index in range(len(ids)):
        record_id = ids[index]
        document = documents[index]
        metadata = metadatas[index]
        distance = distances[index]
        if not isinstance(record_id, str) or not record_id:
            raise ChromaResultError(f"query result ids[{index}] 必须是非空 str")
        if not isinstance(document, str) or not document:
            raise ChromaResultError(f"query result documents[{index}] 必须是非空 str")
        if not isinstance(metadata, Mapping):
            raise ChromaResultError(f"query result metadatas[{index}] 必须是 Mapping")
        if isinstance(distance, bool) or not isinstance(distance, (int, float)):
            raise ChromaResultError(f"query result distances[{index}] 必须是数值")
        distance_value = float(distance)
        if not math.isfinite(distance_value):
            raise ChromaResultError(f"query result distances[{index}] 必须是有限数")
        hits.append(
            DenseChunkHit(
                chunk_id=record_id,
                text=document,
                metadata=_hydrate_metadata(record_id, metadata),
                distance=distance_value,
            )
        )
    return hits


def open_chroma_repo(data_root: Path | str) -> ChromaRepo:
    """打开 `{data_root}/chroma` 下的固定 cosine `mb_chunks` collection。"""
    if isinstance(data_root, str) and not data_root.strip():
        raise ValueError("data_root 不能为空字符串")
    root = Path(data_root)
    chroma_path = root / "chroma"
    client = cast(Client, chromadb.PersistentClient(path=str(chroma_path)))
    try:
        collection = client.get_or_create_collection(
            name=DEFAULT_COLLECTION_NAME,
            metadata={"hnsw:space": _DEFAULT_HNSW_SPACE},
            embedding_function=None,
        )
        configuration = collection.configuration
        hnsw_config = configuration.get("hnsw") if isinstance(configuration, Mapping) else None
        if not isinstance(hnsw_config, Mapping):
            raise RuntimeError(
                f"collection={DEFAULT_COLLECTION_NAME!r} 缺少可验证的 HNSW configuration"
            )
        distance_space = hnsw_config.get("space")
        if distance_space != _DEFAULT_HNSW_SPACE:
            raise RuntimeError(
                f"collection={DEFAULT_COLLECTION_NAME!r} distance space={distance_space!r}, "
                f"期望 {_DEFAULT_HNSW_SPACE!r}"
            )
        legacy_space = (collection.metadata or {}).get("hnsw:space")
        if legacy_space not in (None, _DEFAULT_HNSW_SPACE):
            raise RuntimeError(
                f"collection metadata hnsw:space={legacy_space!r} 与 cosine contract 冲突"
            )
    except BaseException:
        client.close()
        raise
    return ChromaRepo(_client=client, _collection=collection)


def close_chroma_repo(repo: ChromaRepo) -> None:
    """幂等关闭 PersistentClient，释放共享 System 引用与 SQLite 文件锁。"""
    repo._client.close()


@dataclass(frozen=True, slots=True)
class PreparedChunkUpsert:
    """完整预校验后的不可变 Chroma request；可跨 SQLite commit 安全复用。"""

    meeting_id: str
    chunk_ids: tuple[str, ...]
    embeddings: tuple[tuple[float, ...], ...]
    metadatas: tuple[Metadata, ...]
    documents: tuple[str, ...]


def prepare_chunk_upsert(
    output: PipelineOutput,
    *,
    embeddings: Mapping[str, Iterable[float]],
    embedder_version: str,
    project_id: str | None = None,
) -> PreparedChunkUpsert:
    """在任何 store side effect 前冻结并校验完整 upsert request。"""
    version = _require_nonblank("embedder_version", embedder_version)
    project_storage = _project_to_storage(project_id)
    chunks = _validate_chunks(output)
    if not chunks:
        if embeddings:
            raise ValueError("chunks 为空时 embeddings 也必须为空")
        return PreparedChunkUpsert(
            meeting_id=output.raw.meeting_id,
            chunk_ids=(),
            embeddings=(),
            metadatas=(),
            documents=(),
        )

    chunk_ids = tuple(chunk.chunk_id for chunk in chunks)
    expected_ids = set(chunk_ids)
    actual_ids = set(embeddings.keys())
    missing = expected_ids - actual_ids
    extra = actual_ids - expected_ids
    if missing or extra:
        raise ValueError(
            "embeddings keys 必须与 chunk IDs 完全一致; "
            f"missing={sorted(missing)}, extra={sorted(extra)}"
        )

    normalized_embeddings: list[list[float]] = []
    dimension: int | None = None
    for chunk_id in chunk_ids:
        vector = _normalize_vector(f"embeddings[{chunk_id!r}]", embeddings[chunk_id])
        if dimension is None:
            dimension = len(vector)
        elif len(vector) != dimension:
            raise ValueError(
                f"embedding 维度不一致: chunk_id={chunk_id!r} dim={len(vector)}, "
                f"期望 {dimension}"
            )
        normalized_embeddings.append(vector)

    started_at = output.raw.meta.started_at
    meeting_started_at_ts = int(started_at.timestamp()) if started_at is not None else 0
    pass2 = output.extraction.pass2
    decision_utterance_ids = {
        str(uid) for decision in pass2.decisions for uid in decision.utterance_ids
    }
    commitment_utterance_ids = {
        str(uid) for commitment in pass2.commitments for uid in commitment.utterance_ids
    }
    metadatas = [
        _metadata_for_chunk(
            chunk,
            project_id=project_storage,
            meeting_started_at_ts=meeting_started_at_ts,
            embedder_version=version,
            decision_utterance_ids=decision_utterance_ids,
            commitment_utterance_ids=commitment_utterance_ids,
        )
        for chunk in chunks
    ]
    return PreparedChunkUpsert(
        meeting_id=output.raw.meeting_id,
        chunk_ids=chunk_ids,
        embeddings=tuple(tuple(v) for v in normalized_embeddings),
        metadatas=tuple(metadatas),
        documents=tuple(chunk.text for chunk in chunks),
    )


def preflight_upsert_chunks(
    output: PipelineOutput,
    *,
    embeddings: Mapping[str, Iterable[float]],
    embedder_version: str,
    project_id: str | None = None,
) -> tuple[str, ...]:
    """Saga 在 SQLite commit 前调用的无副作用简化校验，仅返回 chunk IDs。"""
    return prepare_chunk_upsert(
        output,
        embeddings=embeddings,
        embedder_version=embedder_version,
        project_id=project_id,
    ).chunk_ids


def _upsert_prepared(repo: ChromaRepo, prepared: PreparedChunkUpsert) -> int:
    """Write one immutable prepared request without re-reading caller-owned PipelineOutput."""
    if not prepared.chunk_ids:
        return 0
    _log.info(
        "chroma.upsert_chunks.start meeting_id=%s chunks=%d",
        prepared.meeting_id,
        len(prepared.chunk_ids),
    )
    for start in range(0, len(prepared.chunk_ids), _UPSERT_BATCH_SIZE):
        stop = start + _UPSERT_BATCH_SIZE
        repo._collection.upsert(
            ids=list(prepared.chunk_ids[start:stop]),
            embeddings=cast(
                PyEmbeddings,
                [list(vector) for vector in prepared.embeddings[start:stop]],
            ),
            metadatas=list(prepared.metadatas[start:stop]),
            documents=list(prepared.documents[start:stop]),
        )
    _log.info(
        "chroma.upsert_chunks.done meeting_id=%s chunks=%d",
        prepared.meeting_id,
        len(prepared.chunk_ids),
    )
    return len(prepared.chunk_ids)


def upsert_prepared_chunks(repo: ChromaRepo, prepared: PreparedChunkUpsert) -> int:
    """写入已冻结的 PreparedChunkUpsert，不重新读取 PipelineOutput。"""
    return _upsert_prepared(repo, prepared)


def upsert_chunks(
    repo: ChromaRepo,
    output: PipelineOutput,
    *,
    embeddings: Mapping[str, Iterable[float]],
    embedder_version: str,
    project_id: str | None = None,
) -> int:
    """校验并 upsert PipelineOutput 的全部 L1/L2 chunks，返回写入条数。

    所有应用层验证在第一次 Chroma 写前完成。若后续某批 Chroma 调用失败，先前批次可能
    已写入；本函数不自行补偿，Task 27/28 负责跨批/跨库存储恢复。
    """
    prepared = prepare_chunk_upsert(
        output,
        embeddings=embeddings,
        embedder_version=embedder_version,
        project_id=project_id,
    )
    return _upsert_prepared(repo, prepared)


def query_chunks(
    repo: ChromaRepo,
    query_embedding: Iterable[float],
    *,
    embedder_version: str,
    n_results: int = 10,
    where: ChunkFilter | None = None,
) -> list[DenseChunkHit]:
    """执行单向量 cosine 查询，并返回规范化 dense hits。"""
    _validate_int("n_results", n_results, minimum=1, maximum=_MAX_PAGE_LIMIT)
    vector = _normalize_vector("query_embedding", query_embedding)
    effective_where = _with_embedder_version(where, embedder_version)
    built_where = _build_where_filter(effective_where)
    include: Include = ["documents", "metadatas", "distances"]
    result = repo._collection.query(
        query_embeddings=cast(PyEmbeddings, [vector]),
        n_results=n_results,
        where=built_where,
        include=include,
    )
    return _normalize_query_result(result)


def get_chunks(
    repo: ChromaRepo,
    *,
    ids: Sequence[str] | None = None,
    where: ChunkFilter | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[StoredChunk]:
    """按 IDs/metadata 分页读取完整 chunk；不改变 collection 状态。"""
    _validate_page(limit=limit, offset=offset)
    normalized_ids: list[str] | None = None
    if ids is not None:
        if isinstance(ids, (str, bytes)):
            raise TypeError("ids 必须是字符串 Sequence, 不能是单个 str/bytes")
        normalized_ids = list(ids)
        if not normalized_ids:
            raise ValueError("ids 不能是空列表")
        for index, chunk_id in enumerate(normalized_ids):
            _require_nonblank(f"ids[{index}]", chunk_id)
        if len(set(normalized_ids)) != len(normalized_ids):
            raise ValueError("ids 不能包含重复值")
    include: Include = ["documents", "metadatas"]
    result = repo._collection.get(
        ids=normalized_ids,
        where=_build_where_filter(where),
        limit=limit,
        offset=offset,
        include=include,
    )
    return _normalize_get_result(result)


def get_chunk_ids(
    repo: ChromaRepo,
    *,
    where: ChunkFilter | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[str]:
    """分页扫描 record IDs；collection 并发变化时不提供 snapshot 保证。"""
    _validate_page(limit=limit, offset=offset)
    result = repo._collection.get(
        where=_build_where_filter(where),
        limit=limit,
        offset=offset,
        include=[],
    )
    ids = result.get("ids")
    if not isinstance(ids, list) or any(not isinstance(item, str) or not item for item in ids):
        raise ChromaResultError("get_chunk_ids result.ids 必须是非空字符串 list")
    return cast(list[str], ids)


def count_chunks(repo: ChromaRepo) -> int:
    """返回 `mb_chunks` 总记录数。"""
    return int(repo._collection.count())


def delete_chunks_by_ids(repo: ChromaRepo, ids: Sequence[str]) -> None:
    """按精确 chunk IDs 删除，供未来 operation-scoped compensation 使用。"""
    if isinstance(ids, (str, bytes)):
        raise TypeError("ids 必须是字符串 Sequence, 不能是单个 str/bytes")
    normalized_ids = list(ids)
    if not normalized_ids:
        raise ValueError("ids 不能是空列表")
    for index, chunk_id in enumerate(normalized_ids):
        _require_nonblank(f"ids[{index}]", chunk_id)
    if len(set(normalized_ids)) != len(normalized_ids):
        raise ValueError("ids 不能包含重复值")
    repo._collection.delete(ids=normalized_ids)


def delete_chunks_by_meeting(repo: ChromaRepo, meeting_id: str) -> None:
    """按 meeting_id 删除所有 Chroma chunks；这是显式破坏性原语，不是默认补偿。"""
    meeting = _require_nonblank("meeting_id", meeting_id)
    repo._collection.delete(where=cast(Where, {"meeting_id": meeting}))


def copy_chunks_by_meeting(
    repo: ChromaRepo,
    source_meeting_id: str,
    new_meeting_id: str,
    new_project_id: str | None = None,
) -> int:
    """把源 meeting 的所有 Chroma chunks 复制到新 meeting_id (向量值不变, 不调 SiliconFlow)。

    Task 39 会议复制方案 (ADR-010 Superseded): 与 sqlite_repo.copy_meeting_to_project 配对,
    SQLite 行复制后由 caller 调本函数复制向量。省 SiliconFlow embedding 重算成本。

    - 读源: collection.get(where={meeting_id: source}) 含 embeddings/metadatas/documents
    - 改 ID: chunk_id 前缀 source -> new (REPLACE); metadata.meeting_id -> new;
      metadata.project_id -> new_project_id (若提供)
    - 向量值不变: 直接复用源 embedding (np.ndarray 不重算)
    - upsert 新 chunk_id (新 meeting_id 下 ID 唯一, 不会与源冲突)

    幂等: 同源同 new_meeting_id 二次调用 -> chunk_id 相同 -> upsert 覆盖 (无副作用)。
    返回复制条数。
    """
    src = _require_nonblank("source_meeting_id", source_meeting_id)
    new = _require_nonblank("new_meeting_id", new_meeting_id)
    # 读源 chunks (含 embeddings)
    result = repo._collection.get(
        where=cast(Where, {"meeting_id": src}),
        include=["embeddings", "metadatas", "documents"],
    )
    ids = result.get("ids") or []
    if not ids:
        _log.info(
            "chroma.copy_chunks.empty source_meeting_id=%s (无 chunks, 可能是旧库或已删)",
            src,
        )
        return 0
    # embeddings 可能是 ndarray (chroma 返回), `arr or []` 会 ValueError, 用显式 None 检查
    embeddings = result.get("embeddings")
    if embeddings is None:
        embeddings = []
    metadatas = result.get("metadatas") or []
    documents = result.get("documents") or []
    if not (len(ids) == len(embeddings) == len(metadatas) == len(documents)):
        raise ChromaResultError(
            f"chroma copy 长度错位: ids={len(ids)} emb={len(embeddings)} "
            f"meta={len(metadatas)} docs={len(documents)}"
        )

    # 改 ID 前缀 + metadata (向量和 document 不变)
    new_ids: list[str] = [cid.replace(src, new) for cid in ids]
    new_metadatas: list[dict[str, Any]] = []
    for meta in metadatas:
        m = dict(meta) if not isinstance(meta, dict) else meta.copy()
        # chunk_id 不在 metadata 里 (是 record id), 但 meeting_id 在; 换前缀
        m["meeting_id"] = new
        if new_project_id is not None:
            m["project_id"] = new_project_id
        new_metadatas.append(m)

    for start in range(0, len(new_ids), _UPSERT_BATCH_SIZE):
        stop = start + _UPSERT_BATCH_SIZE
        repo._collection.upsert(
            ids=new_ids[start:stop],
            embeddings=cast(PyEmbeddings, [list(v) for v in embeddings[start:stop]]),
            metadatas=new_metadatas[start:stop],  # type: ignore[arg-type]  # dict[str,Any] vs chroma Metadata Mapping
            documents=list(documents[start:stop]),
        )
    _log.info(
        "chroma.copy_chunks.done source_meeting_id=%s new_meeting_id=%s count=%d",
        src, new, len(new_ids),
    )
    return len(new_ids)
