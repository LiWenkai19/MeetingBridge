# ADR 008: Durable Storage Saga — Status, Compensation, and Crash Semantics

- 状态: Accepted
- 决策日期: 2026-07-23
- 决策者: Task 27 实现 + 双 agent 对抗性审查

## 上下文

ADR-007 固定了稳定单例 `mb_chunks` collection 并拒绝 staging→rename，
同时把以下设计留给 Task 27：

1. SQLite → Chroma 双写顺序与 durable ingest status；
2. 写入失败时的补偿权威与补偿粒度；
3. 进程崩溃留下的中间态恢复策略；
4. 重复/重试/幂等语义。

## 决策

### 1. 状态机

使用现有 `meetings.status TEXT NOT NULL DEFAULT 'ingested'` 列，
不新增 CHECK 约束、迁移框架或 saga 表。

```
new row ──SQLite commit──→ ingested
                              │
                              ├─ Chroma upsert + ready CAS ──→ ready
                              │
                              └─ 普通异常 → failed CAS ───→ failed
```

- `ingested`：SQLite 已完整提交，Chroma 写入可能为零/部分/完整，正常业务读不可见。
- `ready`：Chroma upsert 完成且 SQLite 最终状态确认，正常业务读可见。
- `failed`：本次入库失败，Chroma records 不具业务权威，等待补偿或 Task 28 清理。

仅允许 `ingested → ready`、`ingested → failed`。`ready` 为终态。

### 2. 写入编排

1. 在 SQLite 落库前冻结完整 upsert request（`PreparedChunkUpsert`），消除 TOCTOU。
2. 调用 `sqlite_repo.insert_meeting()` 事务提交完整业务数据为 `ingested`。
3. 调用 `chroma_repo.upsert_prepared_chunks()` 写入冻结的 request。
4. 成功时 CAS `ingested → ready`；若 commit 后报错，重新读取状态消除歧义。
5. 普通异常时先尝试 CAS `ingested → failed`；仅重新读取确认 durable `failed` 后才调用精确 ID 删除补偿。
6. `BaseException`（`KeyboardInterrupt`、`SystemExit`）直接透传，保留 `ingested` + 零/部分/完整的 Chroma 中间态。

### 3. 对已有会议的处理

Task 27 不重写已存在会议：
- `ready` 且 project 一致 → 幂等返回，不触碰 Chroma。
- `ingested` 或 `failed` → 抛出 `MeetingRecoveryRequiredError`，不猜测是否过期，不自动重试。
- project 不一致 → 抛出 `PersistenceConflictError`，两个 store 均未被修改。

### 4. 补偿权威

只有 SQLite 状态可确认是 `failed` 时才删除 preflight 阶段冻结的精确 chunk IDs。
绝不因不确定状态删除 records。补偿使用 `delete_chunks_by_ids`（精确 ID），
不使用 meeting-wide 删除。

### 5. 业务读可见性

- `list_meetings()` 默认只返回 `ready` 会议；`statuses` 参数支持显式筛选。
- `search_utterances()` SQL 加 `m.status = 'ready'`。
- `get_utterances_by_meeting()` 等 hydrate 函数默认 JOIN `meetings` 校验 `status = 'ready'`；
  诊断路径可通过 `include_non_ready=True` 绕过。
- `get_meeting()` 可读取任意状态，供 ingest/reconcile 诊断。

### 6. Task 28 恢复接口

Task 28 在 exclusive startup/reconciliation ownership 下扫描 `ingested` 和 `failed` 行：
- `ingested`：Chroma 可能为零/部分/完整 records，需确认或清理。
- `failed`：Chroma records 不具业务权威，可安全清理。

Task 27 不实现扫描器、不猜测过期、不自动重试。

## 被否决方案

### A. 使用 saga 操作表

否决：新增表需要确认迁移兼容性，目前回退路径足够且保证 fail-closed。

### B. 使用 meeting-wide delete 作为默认补偿

否决：精确 ID 删除在已知状态时足够安全，meeting-wide 留给 Task 28 做批量清理。

### C. 重试/覆盖已有 `ingested` 会议

否决：Task 27 没有 lease 或 `updated_at` 证明该行是废弃的，自动重试可能破坏另一活跃 writer 的状态。

## 后果

- Task 27 可以独立测试，不依赖 Task 28 reconcile。
- 无 CHECK 约束意味着运行态状态验证由 `sqlite_repo._validate_ingest_status` 执行，旧数据库中的未知状态在 hydration 时 fail-fast。
- 补偿只删除已知该写入的 chunk IDs，不会误删其他会议 records。
- 进程中断留下 `ingested` 中间态，Task 28 必须处理。
- 已有 `ready` 会议不可变；重编索引或替换是未来操作。
- 每次读取都 JOIN `meetings` 表，对 `get_utterances_by_meeting` 等高频查询引入小开销，在 Demo 规模下可忽略。