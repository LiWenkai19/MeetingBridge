# ADR 007: Chroma 稳定单 collection 与 Saga 边界

- 状态: Accepted
- 决策日期: 2026-07-22
- 决策者: Task 26 实现 + 架构/Chroma API 探索审查

## 上下文

架构文档 §4.4 同时规定：

1. 所有 L1/L2 chunk 存进单一 `mb_chunks` collection；
2. 每场会议先写 staging collection；
3. 成功后把 staging collection rename 到主 collection。

Task 25 在 ChromaDB 1.5.9 上验证了 PersistentClient、upsert/query/filter/list metadata
等 API。Task 26 进一步检查 1.5.9 的 collection API 和本地 Rust backend，确认
`Collection.modify(name=...)` 支持 rename，但 rename 只是更改同一个 collection ID 的
名称，**不会把 staging records 合并进已有 collection**。

因此从第二场会议开始，`mb_chunks` 已存在，新 staging collection 无法 rename 成同名主
collection；即使重建“旧主库全部记录 + 新会议记录”后整体换名，也不能为 SQLite 与 Chroma
提供原子提交，且成本与并发风险都明显偏离 Demo 期单 collection 设计。

## 决策

### 1. 保持稳定单例 `mb_chunks`

Task 26 固定使用：

```python
chromadb.PersistentClient(path=data_root / "chroma")
client.get_or_create_collection(
    "mb_chunks",
    metadata={"hnsw:space": "cosine"},
    embedding_function=None,
)
```

所有会议记录按 deterministic `chunk_id` 写入该 collection，用 `level` metadata 区分 L1/L2。

### 2. 写入使用 record-level `upsert()`

- `add()` 对重复 ID 会静默跳过，不适合摄入/重跑；
- `upsert()` 既可插入新 chunk，也可覆盖同 ID chunk；
- embedding 由上游显式预计算并传给 repository；Chroma 不调用默认 embedding 模型；
- Task 26 在任一写入前完成 batch 全量校验，但 Chroma 多批次中后段失败仍可能留下已写前批；
- `PersistentClient.close()` 在 1.5.9 为公开幂等 API，调用方必须显式释放 shared System 引用和 Windows SQLite 文件锁。

后者是刻意保留给 Task 27/28 的一致性恢复问题，不在 repository CRUD 中伪装原子性。

### 3. Metadata 政策

| 字段 | 决策 |
|---|---|
| `project_id` | SQLite `NULL` 使用私有 sentinel `__mb_unassigned_project__` 存储，读取归一回 `None` |
| `meeting_started_at_ts` | 有真实开始时间取 epoch 秒；未知写 `0`，不把 ingest/fetched 时间冒充会议开始时间 |
| `speaker_name` | L1/L2 都取 `Chunk.speakers[0]`，与 `RetrievedChunk` 首发言人契约一致 |
| `seq` | 解析 chunk ID 最末数字段 |
| `topic_labels_csv` | 暂保留架构字段和跨向量库可迁移性；当前单 topic 用标准 CSV 序列化 |
| `has_decision` / `has_commitment` | 由 chunk utterance IDs 与 Pass2 citation IDs 是否有交集计算 |
| `embedder_version` | 每次写入和 dense query 均显式要求；查询自动过滤，防止不同向量空间混查 |
| `L2_summary` | 当前 `Chunk.level` 只有 L1/L2，Task 26 不预造 schema/ID |

### 4. Task 26/27/28 边界

Task 26 只提供：

- 打开稳定 collection；
- validated `upsert_chunks`；
- dense query 与结果规范化；
- get/count/paginated ID scan；
- 按 meeting 删除。

Task 26 **不提供**：

- staging collection 创建/清理；
- collection rename/promote；
- SQLite 事务编排；
- 何时触发 compensation；
- 孤儿判定、跨库扫描或自动修复。

Task 27 必须基于稳定主 collection 重新设计双写协议，不能照抄 staging→rename 图。优先设计方向：

1. SQLite 作为业务事实源，Chroma 作为可重建索引；
2. deterministic chunk IDs + record-level upsert；
3. 明确 durable ingest status；
4. 写失败时按 meeting_id 删除 Chroma records，或保留可恢复状态；
5. Task 28 reconcile 处理进程崩溃留下的中间态。

具体写入顺序、状态表、补偿权威和各 crash point 恢复行为在 Task 27 决定，本 ADR 不提前冻结。

## 被否决方案

### A. 每场 staging collection rename 成 `mb_chunks`

否决：rename 不是 merge；主 collection 已存在后名字冲突。

### B. 每场会议一个永久 collection

否决：违背已接受的单 collection + `level` metadata 设计，增加检索 fan-out 和一致性成本。

### C. 每次重建整个主 collection 后 rename swap

否决：写放大明显，仍不能和 SQLite 原子提交；长驻进程的旧 collection handle/cache 还有并发风险。

### D. 在 `sqlite_repo.insert_meeting()` 内直接调用 Chroma

否决：当前函数自行管理 SQLite BEGIN/COMMIT/ROLLBACK，把非事务性 Chroma 调用塞入其中会混淆
失败语义。保持独立 `saga.py` 编排两个 repository 原语。

## 后果

- Task 26 可以独立、离线、确定性测试；
- Chroma 主 collection 始终稳定，retrieval 无需跟踪 collection 版本名；
- 单批 repository 写不是跨库原子操作，必须由 Task 27 状态/补偿和 Task 28 reconcile 完成闭环；
- canonical `ARCHITECTURE.md` §4.4 staging→rename 图已产生已知漂移，按项目约定记录到
  `TECHNICAL.md` §7.2，不在本 Task 改写 canonical 文档；
- ADR-004 继续只记录 Chroma 版本/API 差异，本 ADR 负责存储拓扑与 saga 边界。
