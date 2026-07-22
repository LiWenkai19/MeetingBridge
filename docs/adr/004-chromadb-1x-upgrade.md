# ADR 004: chromadb 从 0.5.* 升级到 1.x

- 状态: Accepted
- 决策日期: 2026-07-18
- 决策者: 用户 + Task 5 review agent

## 上下文

架构文档 §4.4 line 313 明写 `chromadb 0.5` 作为向量库选择。Task 5 依赖钉版时,
review agent 指出:

- **chromadb 0.5.\*** 系列最后一个 patch 是 0.5.23 (2024-12-05)
- **0.6.0** 于 2024-12-30 发布,**1.0.0** 于 2025-04-03 发布,当前 latest 1.5.9 (2026-05)
- 0.5.\* 在 2026-07 已停止安全补丁 **19 个月**
- 0.5.\* 依赖的 onnxruntime/tokenizers 老版 wheel 对 Py3.13/3.14 不完整

## 决策

**升级到 `chromadb>=1.0,<2.0`**,与架构文档 §4.4 line 313 的 `chromadb 0.5` 声明产生偏移。

### 理由

1. **安全性**: 19 个月无补丁,chromadb 历史上多次披露 client/server CVE。
2. **Windows 兼容**: 1.x 对 Py3.13 wheel 完整,与本项目 `requires-python = ">=3.11,<3.14"` 匹配。
3. **迁移成本**: W1 阶段没有任何 storage 代码,现在改比 W6 落地后改代价小得多。
4. **API 变化可控**: 1.x 的 breaking 集中在 client 构造 (旧 `chromadb.Client()` → 新 `chromadb.PersistentClient(path=)` 或 `chromadb.HttpClient()`);单 collection metadata schema 语义未变;架构 §4.4 line 313-329 的 `add/query/where` API 面在 1.x 稳定。

### Task 12 (mb-storage 落地) 前的验证清单

Task 12 首先要跑一个 spike 确认:
- `chromadb.PersistentClient(path=data_root / "chroma")` 能持久化到 D 盘
- `collection.add(ids=..., embeddings=..., metadatas=..., documents=...)` 参数签名与 0.5 相同
- `collection.query(query_embeddings=..., where={...}, n_results=...)` 参数签名与 0.5 相同
- metadata `where` 仍不支持 list 值 (要用 CSV 字符串, 架构 §4.4 line 324 声明)
- 单 collection 模式 (架构 §4.4 line 314 "mb_chunks") 在 1.x 无强制多 collection 要求

若 spike 发现无法接受的 API 差异,回退到 `chromadb>=0.5.23,<0.6` 并接受 EOL 风险
(再写一个 ADR-005 记录回退)。

## 架构文档需要的更新

architecture.md §4.4 line 313 应从 `chromadb 单 collection` 改为
`chromadb 1.x 单 collection (0.5 已 EOL, 见 ADR-004)`, 保留其他 metadata 声明不变。
这是文档层小改,不动 §4.4 SQL DDL 与 metadata schema。

## 后果

- Task 5 pyproject.toml (storage) 已改为 `chromadb>=1.0,<2.0`
- Task 12 (mb-storage) 落地前跑一次 API spike, 验证清单见上
- 若 spike 失败,写 ADR-005 回退到 0.5.23 并接受 EOL 风险

## Task 25 spike 验证结论 (2026-07-22)

`chromadb==1.5.9` 在 `tests/storage/test_chromadb_1x_spike.py` 中 7/7 测试通过:

| 验证项 | 结果 | 备注 |
|--------|------|------|
| `PersistentClient(path=...)` 持久化 | ✅ | 磁盘生成 .sqlite3 文件, `close()` 后重启可查；1.5.9 close 幂等并释放 shared System/SQLite locks |
| `collection.add(ids, embeddings, metadatas, documents)` | ✅ | 参数签名与 0.5 兼容 |
| `collection.query(query_embeddings, where, n_results)` | ✅ | 参数签名与 0.5 兼容, `$and`/`$or`/`$gte`/`$contains` 均正常；**多字段必须显式 `$and`**, 架构 §4.4 同级多 key 示例会报错 |
| metadata `where` 对 list 值 | ✅ **改进** | 1.x **支持** list 值 + `$contains` 操作符 (架构文档"不支持 list"基于 0.5, 可更新) |
| 单 collection 模式 (`mb_chunks`) | ✅ | L1/L2 混合写入, `level` metadata 过滤正常 |
| 重复 ID `add()` 行为 | ⚠️ **注意** | `add()` 重复 ID **静默跳过** (不覆盖); 需 upsert 语义时用 `collection.upsert()` |
| 空结果 / 超出 n_results / 边界 | ✅ | 全部符合预期 |

**新发现**:

1. 架构 `metadata_schema` 的 `topic_labels_csv` 字段可改用 list 原生类型 + `$contains` 查询, 减少 CSV 解析开销。但与 Qdrant/pgvector 的兼容层仍需 CSV 方案。
2. 架构 §4.4 line 328 的同级多 key `where={"project_id": pid, "level": "L2", ...}` 在 1.5.9 非法；必须改为 `where={"$and": [{"project_id": pid}, {"level": "L2"}, ...]}`。
3. `add()` 对重复 ID 静默跳过而非覆盖；正式 `chroma_repo` 必须明确使用 `upsert()` 才能更新已有 chunk。
