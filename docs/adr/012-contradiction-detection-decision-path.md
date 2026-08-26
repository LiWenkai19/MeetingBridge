# ADR-012: 矛盾检测 (Pass3) 走增量配对 + 决策路径由检测器回填

- Status: Accepted
- Date: 2026-08-26
- Task: 阶段 A (路线图 Step 0-6)

## Context

竞品调研结论 (`竞品调研与实现方案.md`): "跨会议智能分析" —— 承诺追踪 / 矛盾检测 / 决策路径 / 立场漂移 —— 是开源空白, MeetingBridge 卡位在此, 但产品愿景里最有差异化的"矛盾检测 / 决策路径"在代码里还是零。

仓库里有两套互相冲突的架构哲学:

- `docs/跨会议分析AI_Agent_API_Prompt.md` = **一次性大上下文全量分析**: 把 N 场会议塞进一个 `<meetings>` XML, 一次 LLM 出 Pass1→Pass4 全报告, 依赖 Claude 强模型 + 低温度 + "引用铁律"。
- `packages/*` 实际代码 = **增量抽取 + 持久化 + 检索**: 每场会议单独跑 pipeline 落 SQLite/Chroma, 跨会议能力靠 `commitment_tracker` / `project_summary` / QA 检索增量实现。

前者不可扩展 (上下文窗口塞不下多场长会议、每次查询全量重推、贵、不可增量、依赖强模型 —— 而实际接的是 DeepSeek)。后者可扩展但尚未覆盖 Pass3。

本 ADR 决定: 把 prompt 文档当**能力规格书**, 而非实现蓝图; 把 Pass3 (矛盾检测) 拆成可增量维护的组件, 落到现有"增量 + 持久化"骨架上 (镜像 `run_commitment_tracker`)。

## Decision

### 1. 增量配对, 非一次性全量分析

新会议导入时, `run_contradiction_detector` 把「新会议决策/承诺」与「项目内已有决策/承诺」配对, LLM 判定矛盾, 落 `contradictions` 表。结构与 `run_commitment_tracker` 完全一致: 新会议实体 × 已有实体 → LLM 判定 → 追加新行。

检测器放 `mb_retrieval/contradiction_detector.py` (tracker 的兄弟), 不在 `mb_core.passes` —— 因为它是**跨会议有状态 LLM 操作**, 而 passes 是「单会议 pipeline」的领域。

理由: 增量、幂等、省 token、不依赖强模型、每次导入只增量扫新会议, 不重推历史。

### 2. MVP 只产出 decision_reversal + commitment_conflict

Pass3 的 4 类矛盾里, **MVP 只实现**:

- `decision_reversal` —— 决策反转: 后来会议推翻了早先决策
- `commitment_conflict` —— 承诺冲突: 新承诺与旧承诺内容/deadline 冲突

`factual_contradiction` (事实矛盾) 和 `stance_drift` (立场漂移) 依赖阶段 B 的**时序事实层** (实体-属性-值 + 有效区间), 本阶段不做。但 `ContradictionType` 枚举 4 值**一次写全**, 让 `schema.py` 的 CHECK 约束现在就能建全, 阶段 B 加 factual/stance 时不用再 ALTER 迁移。

### 3. facts 表推迟到阶段 B (本次评审确认)

`检索与向量架构决策.md` §7.3 曾建议「在矛盾检测时就按 SQL 规则优先、LLM 复核兜底设计 facts 表」。**本次评审决定: facts 表留到阶段 B**, 阶段 A 的矛盾检测是纯 LLM 增量配对, 不建 `facts` 表。

后果: `factual_contradiction` / `stance_drift` 在阶段 A 数据层仍不可做, 继续留在阶段 B (路线图 §11)。阶段 B 引入 facts 表后, 这两类矛盾由「同 entity+attribute、不同 value、区间重叠」的 SQL 规则产出 (甚至不需要 LLM), 本 ADR 的增量配对仍只用于 decision_reversal / commitment_conflict。

### 4. ID 幂等: blake3 内容哈希 + INSERT OR IGNORE

`make_contradiction_id(type_, entity_id_a, entity_id_b, detected_meeting_id)` = `blake3(type + NUL + a + NUL + b + NUL + detected_meeting_id)[:16]`, 复用 `MEETING_ID_PATTERN` (16 hex)。

同内容重跑得到相同 id, repo 层 `INSERT OR IGNORE` 去重 —— 对齐 meeting_id 的「同一内容 = 同一 id」哲学。

**区别于** tracker 的 `make_transition_id(commitment_id, 1)` 硬编码 seq=1 (重跑会撞 PK 的已知简化)。矛盾检测每次导入新会议都会反复扫, **必须**幂等, 否则同一矛盾每次导入都重复插入。

### 5. entity_id_a/b 多态软引用 (无 FK)

`entity_id_a/b` 指向 decision **或** commitment (由 `entity_kind_*` 承载指向), 两种 id pattern (`#dec#` / `#com#`) 不同, 类型系统表达不了「二选一」。

- 用 `str | None` 而非 typed pattern, **不加 FK** —— 与 `state_transitions.evidence_chunk_id` 无 FK 同理。
- 真正的 pattern 校验放在检测器 (Step 3) 的**幻觉护栏**里: `entity_id_a` 必须 ∈ 已有 decision/commitment id 集合, `entity_id_b` 必须 ∈ 新会议 id 集合, 越界丢弃 (镜像 tracker 的 `commit_map` 守卫)。
- `evidence_chunk_id` 无 FK 同理 (chunk 存 Chroma 不在 SQLite)。

### 6. FK 设计 (contradictions 第 9 张表)

- `detected_meeting_id → meetings ON DELETE CASCADE`: 矛盾是「某次会议引入的」, 删会议跟着走 (对齐 decisions/commitments 的 meeting_id CASCADE)。
- `project_id → projects ON DELETE SET NULL`: 矛盾保留, 仅脱离项目 (对齐 meetings.project_id 可空语义)。
- `entity_id_a/b`、`evidence_chunk_id` 无 FK (软引用, 见 §5)。

### 7. 决策路径: parent_decision_id 由检测器回填

`decision_reversal` 检测到时, 除了落一条矛盾, 检测器还要 `set_decision_parent(新决策, 被推翻的旧决策)`, 把新决策的 `parent_decision_id` 指向旧决策。

- 检测器是唯一「知道两条决策有关系」的组件 —— `parent_decision_id` 目前永远 null (Pass2 单会议抽不到跨会议链接), 决策路径是空的。
- MVP 的「决策路径」= 反转链, 用已有 `get_decision_ancestors` (递归 CTE + 防环) 渲染。
- **不做**完整「提出→质疑→反转→定稿」生命周期 (那需要额外一次 LLM「决策定稿/最终态」判定), 价值密度低, 后续再议。

### 8. 表 & 枚举同步

- 新表走 `_DDL_STATEMENTS` (CREATE TABLE IF NOT EXISTS, 每次 open 自动补), **不 bump `_SCHEMA_VERSION`** (只有给已有表加列才写 `_MIGRATIONS`)。
- 4 组 CHECK 值集 (`type` / `severity` / `status` / `entity_kind`) 在 `mb_core.schemas` 的 Literal 与 `mb_storage.schema` 的常量**两处同步** (mapper 薄透传, 不重复校验)。

## Consequences

- `mb_core.schemas` (frozen base, additive): 新增 `Contradiction` / `ContradictionDraft` + 5 个别名 (`ContradictionType` / `ContradictionSeverity` / `ContradictionStatus` / `ContradictionEntityKind` / `ContradictionId`)。→ Step 1 (已合并, PR #9)
- `mb_shared.ids`: 新增 `make_contradiction_id`。→ Step 1 (已合并, PR #9)
- `mb_storage`: 新增 `contradictions` 表 (第 9 张) + mapper + 5 个 repo 函数 (`insert_contradiction` / `list_contradictions` / `set_contradiction_status` / `list_decisions_by_project` / `set_decision_parent`)。→ Step 2 (PR #10)
- `mb_retrieval`: 新增 `run_contradiction_detector` (带幻觉护栏 + 幂等 + `set_decision_parent` 副作用)。→ Step 3 (后续)
- `apps/web`: ingest post-ingest 接线 + `contradiction_runner` 注入 (失败不阻断); 第 7 页展示矛盾列表 + 决策路径。→ Step 4.1 / 5 (后续)
- 阶段 B 引入 facts 表时, `factual_contradiction` / `stance_drift` 改为 SQL 规则产出, 本 ADR 的纯 LLM 增量配对仍只覆盖 decision_reversal / commitment_conflict (见 §3)。
- 关联: 复用 ADR-009 (时序语义) 的 `detected_meeting_id` 日期语义; 复用 ADR-011 (项目级聚合) 的「post-ingest 增强、失败不阻断」契约。
