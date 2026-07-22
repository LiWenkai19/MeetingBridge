# ADR 006: mb_storage.schema DDL 补齐架构 §4.4 与 Pydantic schema 的漂移

- 状态: Accepted
- 决策日期: 2026-07-20
- 决策者: A 同学 + Task 21 review agents (契约维度)

## 上下文

Task 21 落地 `packages/storage/src/mb_storage/schema.py` 时, 忠实照抄架构文档
§4.4 line 297-307 的 8 张表 DDL. 契约维度审查者立刻定位到系统性漂移:

**架构 §4.4 DDL 与 mb_core.schemas (W1 Task 1c/1d 冻结) 的字段对不上**:

| Pydantic 字段 (已冻结) | 架构 §4.4 DDL | 影响 |
|---|---|---|
| `Decision.made_by: list[str]` (min_length=1) | ❌ 缺列 | mapper 层无法双向 hydrate, 反向 ValidationError |
| `Decision.quote: str` (required) | ❌ 缺列 | 同上 |
| `Commitment.utterance_ids: list[UtteranceId]` | 只有 `source_utterance_id` 单列 | 溯源锚丢失, UI [n] 引用缺证据 |
| `Commitment.quote: str` (required) | ❌ 缺列 | 反向 ValidationError |
| `Commitment.confidence: float` (required) | ❌ 缺列 | 同上 |
| `StateTransition.confidence: float` (required) | ❌ 缺列 | 同上 |

ADR-003 决策 2 假设 "SQL 列名/字段名解耦, mapping 集中在 mb_storage" —— 前提是
SQL 侧有列可映射, 而以上字段**根本没列**. 若维持"照抄架构"路线, 下一 Task
`mb_storage.mappers` 必然阻塞.

## 决策

**在 Task 21 DDL 落地阶段一次性补齐缺失列**, 让 SQL 侧字段全集能承载 Pydantic 侧
所有 required 字段, 保持 ADR-003 决策 2 "mapping 集中在 storage" 的语义前提.

### 补齐的列 (7 列, 分 3 张表)

**decisions**:
- `made_by TEXT NOT NULL` — JSON array 序列化 (与 supporting_utterance_ids 同处理)
- `quote TEXT NOT NULL`

**commitments**:
- `supporting_utterance_ids TEXT NOT NULL` — JSON array (新增, 与 Decision 风格对齐)
- `quote TEXT NOT NULL`
- `confidence REAL NOT NULL`
- `source_utterance_id TEXT` **保留** — Pydantic 侧无此字段, 但作为主要溯源锚
  (承诺"说出这句话的原句"), UI [n] 引用时用. mapper 层在写库时取
  `Commitment.utterance_ids[0]` 填, 反向 hydrate 时忽略 (Pydantic 侧不需要).

**state_transitions**:
- `confidence REAL NOT NULL`

### 保持不变的映射 (ADR-003 决策 2)

字段名 mapping 仍在下一 Task `mb_storage.mappers` 落地. 已知 mapping:
- `Decision.statement` ↔ `decisions.content`
- `Commitment.action` ↔ `commitments.content`
- `Commitment.deadline` ↔ `commitments.due_date`
- `Utterance.start_ms / end_ms` ↔ `utterances.start_ts / end_ts` (改名不改单位)

### 5 处 CHECK 约束 (审查 A 强烈建议加)

DDL 侧不 gate 值集等于把 Pydantic 侧的类型安全从写入路径整个泄漏出去. 补:

- `commitments.current_state CHECK IN ('PENDING','DONE','MODIFIED','UNKNOWN')`
- `decisions.decision_type CHECK IN ('technical','process','resource','product','other')`
- `state_transitions.trigger CHECK IN ('RULE','LLM','MANUAL')`
- `state_transitions.from_state / to_state CHECK IN ('PENDING','DONE','MODIFIED','UNKNOWN')`

值集与 `mb_core.schemas` Literal **一一对齐**. schema.py 顶部用私有常量元组承载
(`_COMMITMENT_STATES` / `_DECISION_TYPES` / `_TRIGGERS`), docstring 声明
"改一处改两处" —— 不 from mb_core import 避免 storage→core 依赖反转 (ADR-003 分层意图).

### 5 处 FK ON DELETE SET NULL (审查 A/B)

原架构 §4.4 DDL 5 处 FK 全走默认 NO ACTION, 与"删 meetings CASCADE 到派生"契约冲突:

- `utterances.speaker_id → participants` → SET NULL (unknown speaker 契约本就 nullable)
- `commitments.owner_participant_id → participants` → SET NULL (未消解 owner 契约)
- `commitments.source_utterance_id → utterances` → SET NULL (原句删除承诺保留)
- `decisions.parent_decision_id → decisions` → SET NULL (删父决策子决策变根)
- `state_transitions.evidence_meeting_id → meetings` → SET NULL (证据会议删除 transition 保留)

W6 项目实体消解/UI 单会议删除场景不再阻塞.

## 架构文档需要的更新

`E:\25-26summer\会议分析Agent\docs\ARCHITECTURE.md` §4.4 line 297-307 的 SQL
DDL 代码块应同步:
1. `decisions` 加 `made_by TEXT, quote TEXT`
2. `commitments` 加 `supporting_utterance_ids TEXT, quote TEXT, confidence REAL`
3. `state_transitions` 加 `confidence REAL`
4. 5 处 FK 加 ON DELETE SET NULL
5. 5 处枚举列加 CHECK 约束

架构文档修订不阻塞 W2 后续 Task; TECHNICAL.md §7.2 追加一条漂移记录.

## 后果

- Task 21 (本 Task) DDL 一次性完备, 下一 Task mapper 无阻塞
- 架构文档 §4.4 已知漂移, 修订单独提交
- 阶段二迁 Postgres 时: TEXT (JSON array) 列改 JSONB, 语义无变

## 保留的开放问题

- **`Commitment.source_utterance_id` vs `supporting_utterance_ids` 冗余**: mapper 层
  从 `utterance_ids[0]` 填 source, 若 Pydantic 侧未来加 primary anchor 字段
  (如 `Commitment.primary_utterance_id`) 可去冗余. W2 mapper 落地时评估.
- **JSON array TEXT 列查询能力**: SQLite 无原生 array containment 操作符, 未来
  "查询包含某 utterance_id 的所有决策"需 `LIKE '%utterance_id%'` 或应用层反查.
  W3 检索层落地时评估是否引入独立 join 表 (decision_utterances / commitment_utterances).
