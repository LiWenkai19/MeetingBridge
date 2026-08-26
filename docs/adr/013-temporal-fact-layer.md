# ADR-013: 时序事实层 + 规则型 factual/stance 检测

- Status: Accepted
- Date: 2026-08-26
- Task: 阶段 B (路线图 Step 0-6)

## Context

阶段 A 只做了 `decision_reversal` / `commitment_conflict` 两类矛盾（ADR-012 §2，纯 LLM 增量配对），把另两类 —— `factual_contradiction`（事实矛盾）/ `stance_drift`（立场漂移）—— 明确推迟到阶段 B（ADR-012 §3：facts 表留到阶段 B，届时由「同 entity+attribute、不同 value、区间重叠」的 SQL 规则产出，甚至不需要 LLM）。

阶段 B 要回答的是**事实级**问题，例如「目标人群 7 月是 Z 世代、8 月改 25–35 岁，是哪次会议定的」。这类问题的载体不是「决策被推翻」「承诺冲突」，而是**某个领域维度上的取值随时间如何演化**。为此需要一张 `facts` 轻量表 + 纯 SQL 规则。

关键判断：**不引 Neo4j / graphiti**。路线图 §11 的结论是「借它的『有效区间 + 冲突作废』范式」，落在现有 SQLite 上，而非引入图数据库或图检索。阶段 A 已经把「坑」都留好了：`ContradictionType` 4 值一次写全、`ContradictionEntityKind` 含 `"fact"`、contradictions 表的 `_CONTRADICTION_ENTITY_KINDS` CHECK 已含 `"fact"`、第 7 页的 `_TYPE_LABELS` / `_ENTITY_KIND` 已含「事实矛盾 / 立场漂移 / 事实」。所以本阶段几乎不用改 contradictions 的 DDL 和枚举，**唯一的新表是 `facts`**。

## Decision

### 1. 事实抽取走 post-ingest LLM，不是新 pipeline pass

镜像 tracker/detector 的「增强、失败不阻断」契约。`facts` 表带 `source_meeting_id`，是独立轻量表；抽取挂在新会议 ingest 之后（`run_ingest_pipeline` 的 post-ingest 链），不动冻结的 `MeetingExtraction`。

### 2. 事实来源 = 该会议已落库的 decisions/commitments，不需要 chunks

`run_fact_extractor` 读 `get_decisions_by_meeting` + `get_commitments_by_meeting`（路线图 §11 原话「从 Pass2 的决策/承诺里额外抽」）。facts 锚到 `source_meeting_id` + `quote`，`quote` 直接从 decision/commitment 的 `statement`/`quote` 取，无 chunk 级锚点，所以输入只需 `conn + meeting_id + llm`，比 detector 更简。

三元组约定（规则匹配的键）：`entity`=领域/主题、`attribute`=维度、`value`=取值；`attribute` 无子维度时填固定哨兵 `"整体"`。

### 3. `valid_from` = source 会议的 `meeting_date`，不是 created_at

对齐 ADR-009 的时间语义 + 路线图约束 #10「禁止用导入时间冒充会议日期」。`meeting_date` 未知时 `valid_from=NULL`，这类 fact **不参与**区间矛盾检测（不编造日期）。

### 4. 两类矛盾纯规则（无 LLM），用半开区间 `[valid_from, valid_to)` 区分

- `stance_drift`：同 `(entity, attribute)`、不同 value、**区间不重叠**（干净演进）
- `factual_contradiction`：同 `(entity, attribute)`、不同 value、**区间重叠**（真冲突）

半开区间保证「对账刚关掉旧事实（旧 `valid_to` == 新 `valid_from`）」算 drift 不算 contradiction。`factual_contradiction` 在实践中仍会发生（对账只能关掉精确匹配上 (entity, attribute) 的旧事实；命名不一致漏配对、同会议内冲突、`meeting_date` 未知都会留下重叠区间），规则把它们顶出来是**特性不是 bug**。

### 5. 事实「身份键」= `(entity, attribute)` 精确匹配；MVP 不做实体消解

匹配用 strip + casefold。实体归一化是后续工作，MVP 诚实标为已知局限。

### 6. fact id = blake3 内容哈希 + INSERT OR IGNORE

`make_fact_id(entity, attribute, value, source_meeting_id)` = `blake3(entity + NUL + attribute + NUL + value + NUL + source_meeting_id)[:16]`，复用 `MEETING_ID_PATTERN`（16 hex）。幂等：同会议重跑同内容去重。value 是自由文本，跨轮措辞变化（「100万」vs「100万元」）会产生近似重复 —— 与 contradiction 的 description 同理，MVP 接受。

### 7. facts 表不加 project_id；不参与 copy_meeting_to_project

项目过滤靠 `source_meeting_id → meetings.project_id` JOIN（镜像 `list_decisions_by_project`）。每个 fact 唯一归属一个会议，无歧义，加列反而冗余；复制会议不复制 facts，列为已知缺口（MVP 局限，flag）。

## Consequences

- 唯一新表是 `facts`，走 `_DDL_STATEMENTS`（`CREATE TABLE IF NOT EXISTS`，不 bump `_SCHEMA_VERSION`）；无枚举 CHECK，仅 `confidence` 一条 `0..1` 范围 CHECK。
- `mb_core.schemas`（frozen base, additive）：新增 `Fact` / `FactDraft` + `FactId` 别名。→ Step 1
- `mb_shared.ids`：新增 `make_fact_id`。→ Step 1
- `mb_storage`：新增 facts DDL + `fact_to_row`/`row_to_fact` mapper + `insert_fact`/`list_facts`/`close_fact` 三个 repo 函数。→ Step 2
- `mb_retrieval`：新增 `run_fact_extractor`（LLM 抽取）+ `_reconcile_facts`（关旧事实 + 落 stance_drift）+ `_detect_fact_contradictions`（区间重叠 → factual_contradiction），复用现有 `insert_contradiction` + `make_contradiction_id`（`entity_kind="fact"` 已被 CHECK 接受）。→ Step 3
- `apps/web`：ingest post-ingest 接线 + `fact_extractor_runner` 注入（失败不阻断）；新增第 8 页事实时间线。→ Step 4 / 5
- 已知局限（MVP 明确接受）：facts 不参与 `copy_meeting_to_project`（D7）；`(entity, attribute)` 精确匹配不做实体消解（D5）；value 自由文本跨轮措辞产生近似重复（D6）；`meeting_date` 未知的 fact 不参与区间检测（D3）。
- 关联：复用 ADR-009（时间语义：`valid_from` 锚 meeting_date）；复用 ADR-012（增量骨架 + `entity_kind="fact"` 已留好 + facts 表推迟到此）；复用 ADR-011（post-ingest 增强、失败不阻断契约）。
