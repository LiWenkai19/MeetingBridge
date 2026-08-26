# ADR-012: 矛盾检测 (增量配对) + 决策路径

- Status: Accepted
- Date: 2026-08-26
- Task: 阶段 A (Pass3 落地)

## Context

`跨会议分析AI_Agent_API_Prompt.md` 描述的是「把 N 场会议全部塞进一个 `<meetings>` XML、一次
LLM 出 Pass1→Pass4」的全量分析。其中 Pass3（矛盾检测）和「决策路径」是规格书里价值密度最高、
但当前代码完全没落地的两块。

照规格书原样实现不可行，原因有三：

1. **上下文窗口塞不下**：多场长会议全量塞进一次请求，超 DeepSeek 上限。
2. **不可增量**：每次查询都要全量重推，导入一场新会议就得把历史全部重算一遍，成本线性爆炸。
3. **依赖 Claude 强模型**：规格书写给 Claude 的（强模型 + 长上下文），实际接的是 DeepSeek。

正确的落点是把 Pass3 的「全量分析」拆成「新会议 × 已有实体」的增量配对，镜像仓库已验证过的
`run_commitment_tracker` 结构。

## Decision

### 核心一：矛盾检测走「增量配对」，不走「一次性全量分析」

Pass3 拆成 `run_contradiction_detector`：把「新会议决策/承诺」与「项目内已有决策/承诺」配对，
LLM 判定矛盾，产出 `Contradiction` 追加落库。结构完全镜像 `run_commitment_tracker`
（新会议实体 × 已有实体 → LLM 判定 → 追加新行）。

这与规格书「一次 LLM 出 Pass1→Pass4」的分歧，正是本 ADR 要固化的「代码偏离文档」决策——后续
reviewer 不得拿 prompt 规格书当实现蓝图。

### 核心二：MVP 只做 2 类矛盾，但枚举 4 值一次写全

Pass3 的 4 类矛盾里：

- ✅ `decision_reversal`（决策反转）—— 本阶段实现
- ✅ `commitment_conflict`（承诺冲突）—— 本阶段实现
- ⏸️ `factual_contradiction`（事实矛盾）—— 依赖阶段 B 的「时序事实层」（实体-属性-值 + 有效区间）
- ⏸️ `stance_drift`（立场漂移）—— 同上

前两类用「决策/承诺配对 + LLM」就能判；后两类需要「事实在某个时间区间内是否成立」的语义，
是阶段 B（时序事实层）的产物，本阶段不做。

但 `ContradictionType` 枚举值 **4 个一次写全**，让 `contradictions` 表的 CHECK 约束现在就建全，
阶段 B 加 factual/stance 时**不用再 ALTER 迁移**。

### 支撑决策（与已有仓库范式对齐）

- **Draft / 完整拆分**：`ContradictionDraft`（LLM 输出，无 id/status/detected_meeting_id）
  → `Contradiction`（持久化，repo 层填 id/status），对称 `Commitment` / `CommitmentDraft`。
- **entity_id 多态软引用**：`entity_id_a/b` 无 FK（可能指向 decision 或 commitment，两个 pattern
  不同），由 `entity_kind_a/b` 列承载「指向哪张表」。与 `state_transitions.evidence_chunk_id`
  无 FK 同理。
- **幂等 id**：`make_contradiction_id` = `blake3(type + NUL + a + NUL + b + NUL + detected_meeting_id)[:16]`，
  确定性生成；repo 层 `INSERT OR IGNORE` 去重。矛盾检测会随每次导入反复跑，**必须**幂等，
  不能用 tracker 的 `make_transition_id(x, 1)` 硬编码 seq 模式（那会撞 PK）。
- **幻觉护栏**：LLM 返回的 `entity_id_a/b` / `evidence_chunk_id` 必须校验存在于对应集合，
  越界丢弃、绝不落库（镜像 tracker 的 `commit_map` / `valid_chunk_ids`）。
- **决策路径 side-effect**：检出 `decision_reversal` 时，额外把新决策的 `parent_decision_id`
  指向被推翻的旧决策（`set_decision_parent`）。检测器是唯一「知道两条决策有关系」的组件，
  由它填链接是唯一合理位置。
- **存储**：`contradictions` 是新表，走 `_DDL_STATEMENTS`（`CREATE TABLE IF NOT EXISTS`），
  **不** bump `_SCHEMA_VERSION`、不写 migration。

## Consequences

- `mb_core.schemas` 新增 7 个类型/别名（`Contradiction` / `ContradictionDraft` /
  `ContradictionType` / `ContradictionSeverity` / `ContradictionStatus` /
  `ContradictionEntityKind` / `ContradictionId`），均 additive，不动现有类型。
- `mb_shared.ids` 新增 `make_contradiction_id`。
- `mb_storage` 新增 `contradictions` 表 + CHECK 常量 + mapper + repo 读写 +
  `list_decisions_by_project` + `set_decision_parent`。
- `mb_retrieval` 新增 `contradiction_detector.py`（`run_contradiction_detector`）。
- ingest post-ingest 接线（`contradiction_runner` 注入，失败不阻断）；第 7 页可视化矛盾 + 决策链。
- `factual_contradiction` / `stance_drift` 的检测留待阶段 B（时序事实层），本阶段仅占枚举值。
