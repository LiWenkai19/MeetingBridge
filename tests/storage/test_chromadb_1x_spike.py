"""
tests/storage/test_chromadb_1x_spike.py — ChromaDB 1.x API spike (Task 25, W2)
============================================================================

验证 ChromaDB 1.x 的真实 API 行为, 确认 ADR-004 的决策可落地。
不依赖真实 embedding provider (SiliconFlow), 使用固定随机种子生成的确定性向量。
显式传入 `embeddings=...`, 因而不会触发 Chroma 默认模型下载或网络请求。

**7 项测试**:

1. `test_persistent_client_create`: PersistentClient + get_or_create_collection 可工作
2. `test_collection_add_and_count`: add(ids, embeddings, metadatas, documents) + count()
3. `test_collection_query_basic`: query(query_embeddings, n_results) 返回结构正确
4. `test_collection_query_with_where`: 单字段 / 复合 where 过滤
5. `test_metadata_list_supported`: metadata list 值行为 + CSV 字符串替代
6. `test_reopen_persistence`: 关闭 client → 重建 → 数据可查
7. `test_boundary_behavior`: 重复 ID / 超出 n_results / 空 where / 空 embedding

## 设计约束

- 全部走 `tmp_path`, 不污染真实数据目录
- 使用固定随机种子生成的确定性向量, 零外部 API / 模型下载依赖
- 每次测试独立 chromadb 目录, 无状态串扰
- 所有向量均显式传入, 不触发 Chroma 默认 embedding function
"""

from __future__ import annotations

import shutil
from typing import Any

import chromadb
import numpy as np
import pytest

# ─── 架构文档 metadata schema (ARCHITECTURE.md §4.4) ────────────────
# 用于构造测试数据, 确保覆盖全部字段。

_METADATA_SCHEMA_FIELDS = frozenset({
    "chunk_id",
    "level",
    "project_id",
    "meeting_id",
    "meeting_started_at_ts",
    "speaker_name",
    "seq",
    "topic_labels_csv",
    "has_decision",
    "has_commitment",
    "embedder_version",
})

# 测试用 embedding 维度；API spike 只验证 shape 一致性，不绑定生产模型维度。
_EMBED_DIM = 384


def _make_embedding(dim: int = _EMBED_DIM, seed: int = 0) -> list[float]:
    """构造确定性 embedding 向量 (不依赖 chromadb 内置模型, 用于精确控制)。"""
    rng = np.random.default_rng(seed)
    vec = rng.standard_normal(dim).astype(np.float32)
    # 归一化到单位球面, 避免随机向量在 query 时马太效应
    norm = np.linalg.norm(vec)
    return (vec / norm).tolist()  # chromadb 接受 list[float]


def _make_batch_embeddings(
    n: int,
    dim: int = _EMBED_DIM,
    *,
    base_seed: int = 0,
) -> list[list[float]]:
    """构造 N 个确定性 embedding 向量。"""
    return [_make_embedding(dim, seed=base_seed + i) for i in range(n)]


# ─── 测试数据 ──────────────────────────────────────────────────────

_N_DOCS = 5

_DOCUMENTS = [
    "The API migration plan from v1 to v2 was discussed in detail.",
    "All team members agreed to adopt the new architecture.",
    "Zhang San will submit the test report by next Wednesday.",
    "The migration will be rolled out in two phases over two weeks.",
    "Monitoring and rollback procedures were confirmed for production.",
]

_IDS = [f"chunk_{i}" for i in range(_N_DOCS)]

_METADATAS: list[dict[str, Any]] = [
    {
        "chunk_id": f"mid001#L2#{i+1:05d}",
        "level": "L2",
        "project_id": "proj_api_upgrade",
        "meeting_id": "mid001",
        # 不同时间戳, 让 $gte/$lt 时间范围查询有意义
        "meeting_started_at_ts": 1721500000 + i * 3600,
        "speaker_name": "Alice",
        "seq": i + 1,
        "topic_labels_csv": "API,upgrade",
        "has_decision": True,
        "has_commitment": False,
        "embedder_version": "bge-m3-v1",
    }
    for i in range(_N_DOCS)
]
# 让第 3 条是 L1 粒度, 测试 level 过滤
_METADATAS[2]["level"] = "L1"
_METADATAS[2]["has_decision"] = False
_METADATAS[2]["has_commitment"] = False
# 让第 4 条是另一个 project, 测试 project_id 过滤
_METADATAS[3]["project_id"] = "proj_other"
_METADATAS[3]["meeting_id"] = "mid002"
_METADATAS[3]["speaker_name"] = "Bob"

# 确保每条 metadata 覆盖全部 schema 字段
for md in _METADATAS:
    assert set(md.keys()) == _METADATA_SCHEMA_FIELDS, (
        f"metadata 缺少架构字段: {_METADATA_SCHEMA_FIELDS - set(md.keys())}"
    )


# ─── Fixtures ──────────────────────────────────────────────────────


@pytest.fixture
def chroma_dir(tmp_path: Any) -> str:
    """临时 chromadb 持久化目录, test 完成后自动清理。"""
    d = tmp_path / "chroma"
    d.mkdir(parents=True, exist_ok=True)
    yield str(d)
    # 收尾清理 (tmp_path 最终会被 pytest 清理, 显式清理以防 chromadb 残留文件锁)
    shutil.rmtree(d, ignore_errors=True)


# ─── Test 1: PersistentClient 创建 + collection 创建 ──────────────


def test_persistent_client_create(chroma_dir: str) -> None:
    """PersistentClient 可创建, get_or_create_collection 返回有效 collection。

    ADR-004 清单第 1 项: `chromadb.PersistentClient(path=data_root / "chroma")`。
    """
    client = chromadb.PersistentClient(path=chroma_dir)
    assert client is not None

    # get_or_create_collection: 首次创建
    collection = client.get_or_create_collection(
        name="mb_chunks",
        metadata={"hnsw:space": "cosine"},
    )
    assert collection is not None
    assert collection.name == "mb_chunks"

    # 再次获取同一 collection (幂等)
    collection2 = client.get_or_create_collection(name="mb_chunks")
    assert collection2.name == "mb_chunks"
    # 1.x 的 get_or_create_collection 返回同一实例 (name 相同)
    assert collection2.name == collection.name

    # 列出所有 collection
    collections = client.list_collections()
    names = [c.name for c in collections]
    assert "mb_chunks" in names
    assert len(names) == 1

    # 持久化: chroma_dir 下应有 SQLite 文件
    import os
    lst = os.listdir(chroma_dir)
    assert any(f.endswith(".sqlite3") for f in lst), (
        f"chroma_dir 下没有 .sqlite3 文件, 内容: {lst}"
    )


# ─── Test 2: collection.add + count ────────────────────────────────


def test_collection_add_and_count(chroma_dir: str) -> None:
    """collection.add(ids, embeddings, metadatas, documents) 正常写入, count() 正确。

    ADR-004 清单第 2 项: add 参数签名与 0.5 兼容。
    """
    client = chromadb.PersistentClient(path=chroma_dir)
    collection = client.get_or_create_collection(name="mb_chunks")

    embeddings = _make_batch_embeddings(_N_DOCS)
    collection.add(
        ids=_IDS,
        embeddings=embeddings,
        metadatas=_METADATAS,
        documents=_DOCUMENTS,
    )

    count = collection.count()
    assert count == _N_DOCS, f"count 应为 {_N_DOCS}, 实际 {count}"


# ─── Test 3: collection.query 基本查询 ─────────────────────────────


def test_collection_query_basic(chroma_dir: str) -> None:
    """collection.query(query_embeddings, n_results) 返回正确结构。

    ADR-004 清单第 3 项: query 参数签名与 0.5 兼容。
    """
    client = chromadb.PersistentClient(path=chroma_dir)
    collection = client.get_or_create_collection(name="mb_chunks")

    embeddings = _make_batch_embeddings(_N_DOCS)
    collection.add(
        ids=_IDS,
        embeddings=embeddings,
        metadatas=_METADATAS,
        documents=_DOCUMENTS,
    )

    # 用第一条 embedding 作为查询向量
    query_emb = [_make_embedding(seed=0)]
    n_results = 3
    result = collection.query(
        query_embeddings=query_emb,
        n_results=n_results,
    )

    # 返回结构: 4 个顶层 key
    assert "ids" in result
    assert "distances" in result
    assert "metadatas" in result
    assert "documents" in result

    # ids: list[list[str]], 外层 1 个 query, 内层 <= n_results
    assert len(result["ids"]) == 1
    assert len(result["ids"][0]) <= n_results
    assert len(result["ids"][0]) >= 1

    # distances 与 ids 形状一致
    assert len(result["distances"]) == 1
    assert len(result["distances"][0]) == len(result["ids"][0])

    # metadatas 与 ids 形状一致
    assert len(result["metadatas"]) == 1
    assert len(result["metadatas"][0]) == len(result["ids"][0])

    # documents 与 ids 形状一致
    assert len(result["documents"]) == 1
    assert len(result["documents"][0]) == len(result["ids"][0])

    # 第一条结果应该是自身 (seed=0 与第 0 条 embedding 相同)
    assert result["ids"][0][0] == "chunk_0"


# ─── Test 4: collection.query 带 where 过滤 ────────────────────────


def test_collection_query_with_where(chroma_dir: str) -> None:
    """where 单字段过滤 + 复合 $and 过滤。

    ADR-004 清单第 3 项: where 参数签名与 0.5 兼容。
    """
    client = chromadb.PersistentClient(path=chroma_dir)
    collection = client.get_or_create_collection(name="mb_chunks")

    embeddings = _make_batch_embeddings(_N_DOCS)
    collection.add(
        ids=_IDS,
        embeddings=embeddings,
        metadatas=_METADATAS,
        documents=_DOCUMENTS,
    )

    query_emb = [_make_embedding(seed=0)]

    # 单字段 where: level == "L2"
    result_l2 = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={"level": "L2"},
    )
    # _METADATAS 中 level=L2 的有 4 条 (0,1,3,4), 索引 2 是 L1
    returned_ids_l2 = result_l2["ids"][0]
    assert len(returned_ids_l2) == 4
    assert "chunk_2" not in returned_ids_l2  # L1 不应出现

    # 单字段 where: meeting_id == "mid001"
    result_mid = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={"meeting_id": "mid001"},
    )
    # _METADATAS 中 meeting_id=mid001 的有 4 条 (0,1,2,4), 索引 3 是 mid002
    returned_ids_mid = result_mid["ids"][0]
    assert len(returned_ids_mid) == 4
    assert "chunk_3" not in returned_ids_mid  # mid002 不应出现

    # 复合 $and: level == "L2" AND meeting_id == "mid001"
    result_and = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={"$and": [{"level": "L2"}, {"meeting_id": "mid001"}]},
    )
    # 同时满足 L2 + mid001 的有 3 条 (0,1,4)
    returned_ids_and = result_and["ids"][0]
    assert len(returned_ids_and) == 3
    assert "chunk_2" not in returned_ids_and  # L1
    assert "chunk_3" not in returned_ids_and  # mid002

    # 数字范围 where: seq >= 3
    result_seq = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={"seq": {"$gte": 3}},
    )
    # seq >= 3 的有 3 条 (索引 2,3,4)
    assert len(result_seq["ids"][0]) == 3

    # 架构文档主查询模式 (ARCHITECTURE.md §4.4 line 328) 的同级多字段写法
    # 在 ChromaDB 1.5.9 **不合法**: where 必须恰好一个顶层 operator。
    legacy_where = {
        "project_id": "proj_api_upgrade",
        "level": "L2",
        "meeting_started_at_ts": {"$gte": 1721500000 + 1},
    }
    with pytest.raises(ValueError, match="exactly one operator"):
        collection.query(
            query_embeddings=query_emb,
            n_results=10,
            where=legacy_where,
        )

    # 1.x 正确写法: 显式 $and 包裹每个字段条件。
    result_combined = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={
            "$and": [
                {"project_id": "proj_api_upgrade"},
                {"level": "L2"},
                {"meeting_started_at_ts": {"$gte": 1721500000 + 1}},
            ]
        },
    )
    # 同时满足 proj_api_upgrade + L2 + ts>=... 的有 2 条 (索引 1,4)
    # 索引 0 ts < 阈值被排除, 索引 2 是 L1, 索引 3 是 proj_other
    returned_ids_combined = result_combined["ids"][0]
    assert len(returned_ids_combined) == 2
    assert "chunk_0" not in returned_ids_combined  # ts 不足
    assert "chunk_2" not in returned_ids_combined  # L1
    assert "chunk_3" not in returned_ids_combined  # proj_other

    # bool 字段 where: has_decision == True
    result_bool = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={"has_decision": True},
    )
    # _METADATAS 中 has_decision=True 的有 4 条 (0,1,3,4), 索引 2 是 False
    returned_ids_bool = result_bool["ids"][0]
    assert len(returned_ids_bool) == 4
    assert "chunk_2" not in returned_ids_bool

    # $or 操作符
    result_or = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={"$or": [{"level": "L1"}, {"project_id": "proj_other"}]},
    )
    # 满足 L1 或 proj_other 的有 2 条 (索引 2 是 L1, 索引 3 是 proj_other)
    assert len(result_or["ids"][0]) == 2


# ─── Test 5: metadata list 值行为 ─────────────────────────────────


def test_metadata_list_supported(chroma_dir: str) -> None:
    """验证 ChromaDB 1.5.9 对 metadata list 值的实际行为。

    **重要发现**: ChromaDB 1.5.9 **支持** metadata 中的 list 值,
    与架构文档 "不支持 list" 假设不同 (文档基于 chromadb 0.5 行为)。
    1.x 的改进: metadata 可接受 list, 并支持 `$contains` 操作符。

    但仍保留 CSV 字符串方案作为:
    - 与其他向量数据库 (Qdrant/pgvector) 的兼容层
    - 0.5 迁移场景的 fallback
    - where 精确匹配场景 (list 的 $contains 是部分匹配, 语义不同)
    """
    client = chromadb.PersistentClient(path=chroma_dir)
    collection = client.get_or_create_collection(name="mb_chunks")

    # 1.x 已支持 list 值 (不抛异常)
    collection.add(
        ids=["chunk_list_test"],
        embeddings=[_make_embedding(seed=99)],
        metadatas=[{"tags": ["api", "upgrade"]}],
        documents=["test"],
    )
    assert collection.count() == 1

    # 验证 list 值被完整保留
    result = collection.get(ids=["chunk_list_test"], include=["metadatas"])
    saved_tags = result["metadatas"][0]["tags"]
    # ChromaDB 存储时可能序列化/反序列化 list, 类型可能变
    assert isinstance(saved_tags, list), (
        f"metadata list 应为 list, 实际 {type(saved_tags)}: {saved_tags}"
    )
    assert sorted(saved_tags) == ["api", "upgrade"], (
        f"list 内容不匹配: {saved_tags}"
    )

    # 验证 $contains 操作符对 list 值可用
    result_contains = collection.query(
        query_embeddings=[_make_embedding(seed=99)],
        n_results=10,
        where={"tags": {"$contains": "api"}},
    )
    assert len(result_contains["ids"][0]) == 1, (
        "$contains 对 list 值应匹配, 实际 0 结果"
    )

    # CSV 字符串方式: 仍可用 (兼容层)
    collection.add(
        ids=["chunk_csv_test"],
        embeddings=[_make_embedding(seed=100)],
        metadatas=[{"topic_labels_csv": "API,upgrade"}],
        documents=["test"],
    )
    assert collection.count() == 2

    # CSV 字符串的 where 精确匹配: 只能匹配完整字符串
    result_exact = collection.query(
        query_embeddings=[_make_embedding(seed=100)],
        n_results=10,
        where={"topic_labels_csv": "API,upgrade"},
    )
    assert len(result_exact["ids"][0]) == 1

    # 部分匹配 (只搜 "API") 不应命中 —— 精确等值
    result_partial = collection.query(
        query_embeddings=[_make_embedding(seed=100)],
        n_results=10,
        where={"topic_labels_csv": "API"},
    )
    assert len(result_partial["ids"][0]) == 0, (
        "CSV 字符串的部分匹配不应命中"
    )


# ─── Test 6: 关闭后重新打开, 数据持久化 ───────────────────────────


def test_reopen_persistence(chroma_dir: str) -> None:
    """关闭 client → 新建 client 同路径 → 数据仍可查询。

    ADR-004 清单第 1 项: 持久化到磁盘后, 重启可查。
    """
    # 第一轮: 写入数据
    client1 = chromadb.PersistentClient(path=chroma_dir)
    collection1 = client1.get_or_create_collection(name="mb_chunks")

    embeddings = _make_batch_embeddings(_N_DOCS)
    collection1.add(
        ids=_IDS,
        embeddings=embeddings,
        metadatas=_METADATAS,
        documents=_DOCUMENTS,
    )
    assert collection1.count() == _N_DOCS

    # 1.5.9 提供幂等 close()；显式释放 shared System ref / SQLite 文件锁。
    client1.close()
    del collection1

    # 第二轮: 新建客户端, 打开同一路径
    client2 = chromadb.PersistentClient(path=chroma_dir)
    collection2 = client2.get_or_create_collection(name="mb_chunks")
    try:
        # 数据应持久化存在
        assert collection2.count() == _N_DOCS

        # 查询验证: 能搜到 chunk_0
        result = collection2.query(
            query_embeddings=[_make_embedding(seed=0)],
            n_results=1,
        )
        assert result["ids"][0][0] == "chunk_0"

        # get() 验证: 能通过 id 获取全部文档
        all_docs = collection2.get(ids=_IDS)
        assert len(all_docs["ids"]) == _N_DOCS
    finally:
        client2.close()


# ─── Test 7: 边界行为 ─────────────────────────────────────────────


def test_boundary_behavior(chroma_dir: str) -> None:
    """验证重复 ID / 超出 n_results / 空 where / 空 embedding 等边界。

    ADR-004 清单未显式列这些, 但架构文档假设这些行为与 0.5 一致。
    """
    client = chromadb.PersistentClient(path=chroma_dir)
    collection = client.get_or_create_collection(name="mb_chunks")

    embeddings = _make_batch_embeddings(_N_DOCS)
    collection.add(
        ids=_IDS,
        embeddings=embeddings,
        metadatas=_METADATAS,
        documents=_DOCUMENTS,
    )
    assert collection.count() == _N_DOCS

    # 1. 重复 ID: `add()` 再次用相同 ID 是**幂等跳过** (不覆盖, 不新增)。
    #    ChromaDB 1.x 的 add() 对重复 ID 静默跳过, 不是 upsert 语义。
    #    需要 upsert 语义时, 用 `collection.upsert()`。
    #    验证: 再次 add 相同 ID, count 不变, 文档内容不变。
    new_doc = "Updated document for chunk_0."
    collection.add(
        ids=["chunk_0"],
        embeddings=[_make_embedding(seed=999)],
        metadatas=[{**_METADATAS[0], "has_commitment": True}],
        documents=[new_doc],
    )
    assert collection.count() == _N_DOCS  # count 不变
    result = collection.get(ids=["chunk_0"])
    # add() 重复 ID 静默跳过, 文档保持原样
    assert result["documents"][0] == _DOCUMENTS[0], (
        "add() 重复 ID 不应覆盖, 应保持原文档"
    )

    # 验证: `upsert()` 可覆盖已有文档
    collection.upsert(
        ids=["chunk_0"],
        embeddings=[_make_embedding(seed=999)],
        metadatas=[{**_METADATAS[0], "has_commitment": True}],
        documents=[new_doc],
    )
    assert collection.count() == _N_DOCS  # count 仍不变
    result_upsert = collection.get(ids=["chunk_0"])
    assert result_upsert["documents"][0] == new_doc, (
        "upsert() 应覆盖已有文档"
    )

    # 2. n_results > count: 返回全部结果 (不抛异常)
    query_emb = [_make_embedding(seed=0)]
    result_all = collection.query(
        query_embeddings=query_emb,
        n_results=100,  # 远大于 count
    )
    assert len(result_all["ids"][0]) == _N_DOCS  # 返回全部, 不 crash

    # 3. where 无匹配: 返回空结果
    result_empty = collection.query(
        query_embeddings=query_emb,
        n_results=10,
        where={"meeting_id": "nonexistent"},
    )
    # 1.x 行为: 无匹配时 ids 为 [[]] (空内层列表), 不是空外层
    assert len(result_empty["ids"]) == 1
    assert len(result_empty["ids"][0]) == 0

    # 4. 空 embedding 列表: 应抛异常
    with pytest.raises((ValueError, TypeError)):
        collection.query(
            query_embeddings=[],  # 空列表
            n_results=10,
        )

    # 5. 空 documents 列表配非空 embeddings: 允许 (documents 可选)
    collection.add(
        ids=["chunk_no_doc"],
        embeddings=[_make_embedding(seed=200)],
        metadatas=[{**_METADATAS[0], "chunk_id": "mid001#L2#99999", "seq": 99}],
        # documents 不传
    )
    assert collection.count() == _N_DOCS + 1
    result_no_doc = collection.get(ids=["chunk_no_doc"])
    # ChromaDB 1.5.9 行为: add 时不传 documents, get() 返回 documents 为 None (整个字段 None)
    # 而不是 [None] 列表。记录此行为供 Task 26 chroma_repo 参考。
    if result_no_doc["documents"] is not None:
        # 如果未来版本改为返回 [None], 不 false-fail
        assert len(result_no_doc["documents"]) == 1
        assert result_no_doc["documents"][0] is None

    # 6. 纯数字 values 在 metadata 中的存储: int 保持 int
    int_val = collection.get(ids=["chunk_0"], include=["metadatas"])
    seq_from_db = int_val["metadatas"][0]["seq"]
    assert isinstance(seq_from_db, int), (
        f"metadata seq 应为 int, 实际 {type(seq_from_db)}: {seq_from_db}"
    )

    # 7. bool 值: ChromaDB 1.x 存储行为
    has_dec = int_val["metadatas"][0]["has_decision"]
    # ChromaDB 1.5.9 将 True/False 存为 int 0/1, 而非 Python bool。
    # 断言值为真 (truthy) 足够, 不绑死类型 (版本间可能变)
    assert has_dec, f"metadata has_decision 应为 truthy, 实际 {has_dec} ({type(has_dec)})"

    # 8. `get()` 支持 `where` 过滤 (批量获取无需预知 ID)
    result_get_where = collection.get(where={"level": "L2"})
    # 原 4 条 L2 + 本 test 新增的 chunk_no_doc (也是 L2)
    assert len(result_get_where["ids"]) == 5

    # 9. `update()` 可更新已有文档的 metadata 和 document
    collection.update(
        ids=["chunk_1"],
        metadatas=[{**_METADATAS[1], "has_commitment": True}],
        documents=["Updated: team agreed on new architecture."],
    )
    result_update = collection.get(ids=["chunk_1"])
    assert result_update["documents"][0] == "Updated: team agreed on new architecture."
    assert result_update["metadatas"][0]["has_commitment"] is True or (
        result_update["metadatas"][0]["has_commitment"] == 1
    )

    # 10. `delete()` 按 id 删除
    collection.delete(ids=["chunk_4"])
    assert collection.count() == _N_DOCS  # 加了 chunk_no_doc, 删了 chunk_4
    result_del = collection.get(ids=["chunk_4"])
    assert len(result_del["ids"]) == 0