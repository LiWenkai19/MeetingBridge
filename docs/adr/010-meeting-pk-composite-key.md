# ADR-010: 合成主键 meeting_pk + meeting_id 降级为内容指纹

- Status: **Superseded** (2026-07-29)
- Date: 2026-07-29
- Task: 39
- Superseded by: 复制方案 (Task 39 落地, 见下文 "Superseded by" 节)

## Superseded by

原设计的合成主键 (meetings 重建表 + 6 表外键改 + 110 处查询改 + 200+ 测试改) 风险过高,
深入 schema 后发现 SQLite FK 必须指向唯一列, meetings.id 降级后子表 FK 全部失效需重建 6 表。
改用**会议复制方案**实现"同会议多项目"需求:

- 不动 schema 主键 (meetings.id 仍是 blake3 文本 PK, 全局唯一)
- 新增 `sqlite_repo.copy_meeting_to_project` + `chroma_repo.copy_chunks_by_meeting`
- 复制时生成新 meeting_id (blake3(目标project+文本)), 两套数据独立
- 复用 LLM 结果 + 向量 (不跑 pipeline / 不调 SiliconFlow, 省成本)
- 顺带 ingest 前置查重 (pipeline 前算 meeting_id 查库, 命中跳过省 3 分钟)

**保留的设计沉淀** (本 ADR 仍 Accepted 部分被复用):
- `mb_shared.ids.make_meeting_pk` 函数保留 (复制方案未用, 但设计有效, 留作参考)
- `RawTranscript.meeting_pk` 字段保留 (additive, None, 不影响现有代码)

## 原设计 (Superseded, 仅作记录)

用户发现处理一场会议 ~3 分钟 (pipeline 真实 LLM), 跑完才发现与已有会议冲突很浪费;
且新需求: **同一段会议转写可以加入不同项目** (同内容不同项目是不同业务实例)。

当前数据模型的根本矛盾:
- `meetings.id` 是 PRIMARY KEY, 且 `id = blake3(转写文本)` (内容寻址, 全局唯一)
- saga `_classify_existing`: 同 meeting_id 再来, project_id 不同 -> `PersistenceConflictError`
- 所以**同一段转写物理上只能存一行、属一个项目**, 无法满足"同会议多项目"

meeting_id (blake3 内容哈希) 被全系统当唯一标识用:
SQLite `meetings.id` PK + 所有子表外键 + Chroma metadata/delete 锚点 +
CitationEnforcer 引用反查 + saga 幂等键。同 meeting_id 多行 -> 全系统歧义。

## Decision

### meeting_id 降级为内容指纹

`meeting_id` (blake3(转写文本)[:16]) 不再作 DB 主键, 改为内容指纹:
- chunk_id / utterance_id / decision_id 前缀仍用它 (格式不变, 不依赖 DB 主键)
- Chroma metadata 仍存它 (检索锚点, 但 delete 改用 meeting_pk)
- 前置查重仍用它算 (配 project_id 合成 pk)

### 新增合成业务主键 meeting_pk

`meeting_pk = blake3(project_id + NUL + meeting_id)[:16]`:
- 同转写不同项目 -> 不同 pk -> 各存一行 (支持"同会议多项目")
- 同项目同转写 -> 同 pk -> 前置查重命中 (省 3 分钟 pipeline)
- project_id=None 与 "" 归一 (空串占位)

### 子表外键改用 meeting_pk

utterances/decisions/commitments/state_transitions/participants 的外键列
从 meeting_id 改 meeting_pk (加列 + 新查询用 pk; 保留 meeting_id 列做显示向后兼容)。
**chunk_id 等内部 ID 不变** (仍 `meeting_id#seq` 格式, 不依赖 DB 主键)。

### 前置查重 (ingest service)

pipeline 跑之前:
1. `content_id = make_meeting_id(text.lstrip(BOM))` (毫秒级)
2. `pk = make_meeting_pk(project_id, content_id)` (毫秒级)
3. 查 `meetings WHERE meeting_pk = ?`
4. 命中 ready -> 跳过 pipeline (省 3 分钟); ingested/failed -> 提示 reset; 未命中 -> 跑 pipeline

### meeting_pk 透传

pipeline 不算 meeting_pk (不知 project_id), 仍产出 meeting_id (内容指纹)。
ingest service 在 pipeline 后、persist 前合成 pk, 传给 saga。

## Schema 变更 (v2 -> v3)

SQLite 不能 ALTER 改已有表 PRIMARY KEY, 故 v3:
- `meetings`: 加 `meeting_pk TEXT NOT NULL DEFAULT ''` + `UNIQUE(project_id, meeting_id)`
  (id/meeting_id 列保留为内容指纹; meeting_pk 作逻辑主键, 应用层保证唯一)
- 子表: 加 `meeting_pk TEXT` 列 + 索引 (保留 meeting_id 列)
- 回填: 已有行 `meeting_pk = make_meeting_pk(project_id, id)`

## Consequences

- **授权 schema 加字段**: `RawTranscript.meeting_pk: str | None = None` (additive, 符合
  冻结规则"加字段允许")。`MeetingRecord` dataclass 加 meeting_pk。
- **Chroma 重建**: metadata 加 meeting_pk 后旧记录无此字段, where 不命中 -> 清空重建
  (用户已同意, 现有 3 场数据可丢弃)。
- **saga 删 PersistenceConflictError project mismatch 分支**: pk 合成保证不跨项目冲突。
- **get_meeting(meeting_id) 歧义**: 同 meeting_id 多行 -> 改用 get_meeting_by_pk。
- **测试面广**: 几乎所有 storage/web 测试改签名 (机械)。
- **chunk_id 不变**: utterance_id/chunk_id/decision_id 格式仍含原 meeting_id 前缀。
