# ADR 003: schema 字段名与 SQL 列名解耦 + Pass1 LLM output 用轻量 Draft

- 状态: Accepted
- 决策日期: 2026-07-18
- 决策者: A 同学 + Task 1c review agents (契约 + 跨 schema)

## 上下文

Task 1c 落地 10 个 Pass schema (Chunk/Pass1/2/4/MeetingExtraction 等) 时,两位审查者
一致标出:

1. **架构 §4.4 SQL 表列名**与 Task 1c schema **字段名不一致**:
   - Decision.statement ↔ SQL decisions.content
   - Commitment.deadline ↔ SQL commitments.due_date
2. **架构 §4.4 SQL 有 decision_type 列, Task 1c schema 缺此字段** —— 命名不一致 + 字段缺失
   两问题叠加。
3. **Pass1Result.chunks: list[Chunk]** 让 LLM 输出**完整 Chunk** (含 token_count/
   text_span/speakers/chunk_source),这些是**物理量**,LLM 无法可靠产生:
   - `token_count`: 需要 BGE-M3 tokenizer 才能算,LLM 会幻觉
   - `text_span`: 需要原文字符 offset,LLM 无法计算
   - `speakers`: 从 utterance_ids 反查 utterance.speaker 更可靠
   - `chunk_source`: LLM 输出的必然是 'pass1',是 tautology
4. **default_factory=list 与 OpenAI strict 模式冲突**: strict 要求所有 property 都在
   required 里, `default_factory` 生成的 schema 不带 required,strict 校验 400 拒收。

## 决策 (五件事)

### 决策 1: `decision_type` 补进 Decision schema

采用 review agent B-1 建议:

```python
DecisionType: TypeAlias = Literal["technical", "process", "resource", "product", "other"]

class Decision(MBBaseModel):
    ...
    decision_type: DecisionType = Field(...)  # required, LLM 从 5 类选一
    ...
```

架构 §4.4 SQL decisions.decision_type 列有映射。5 类枚举是 W1 试探性设计,
阶段二可扩枚举值 (additive)。

### 决策 2: SQL 列名与 schema 字段名解耦,storage 层显式 mapping

不改架构 §4.4 DDL,不改 schema 字段名,mapping 责任在 mb_storage 层:

```python
# packages/storage/src/mb_storage/mappers.py (W2+ 落地)
DECISION_FIELD_TO_COLUMN = {
    "statement": "content",
    # 其他字段名字段名一致
}
COMMITMENT_FIELD_TO_COLUMN = {
    "deadline": "due_date",
}
```

理由:
- schema 字段名保持业务语义 (statement 比 content 更精准)
- SQL DDL 保持架构文档权威
- storage 层集中 mapping,不散落业务代码
- 双向 hydrate (SQL → schema) 也走同一映射表

Decision/Commitment docstring 明确标注 "SQL 列名 mapping"。

### 决策 3: Pass1 LLM output 用轻量 `Pass1ChunkDraft`

新增类型:

```python
class Pass1ChunkDraft(MBBaseModel):
    chunk_id: ChunkId
    level: Literal["L2"] = "L2"  # Pass1 只出 L2
    utterance_ids: list[UtteranceId] = Field(..., min_length=2)
    topic: str
```

Pass1Result.chunks 类型改为 `list[Pass1ChunkDraft]`。Pipeline (Task 18) 层拿到
Pass1Result 后,遍历 draft, 从 RawTranscript.utterances 组装完整 Chunk:
- `text` = "\n".join(u.text for u in utterance_ids)
- `token_count` = mb_shared.embedding.count_tokens(text)
- `speakers` = list(dict.fromkeys(u.speaker.display_name for u in ...))  # 去重保序
- `text_span` = (first_utterance.text_original_offset, last...) 或 None
- `chunk_source` = "pass1"

L1 chunk 由 chunker (Task 13) 直接从 Utterance 派生,`chunk_source="l1_from_utterance"`,
不经 LLM。

架构 §4.3 line 264-266 原本就是这样描述的:"Pass1 输出的是 `{chunk_id, topic, utterance_range}`",
Task 1c v1 让 LLM 输出完整 Chunk 是我落地时的误读,本决策纠正。

### 决策 4: Pass 层 schema 所有 collection 字段改 required

从 `Field(default_factory=list)` 改为 `Field(...)`。LLM 无对应内容时**必须**显式传 `[]`。

影响字段:
- `Pass1Result.participants` / `agenda` / `chunks`
- `Pass2Result.decisions` / `commitments`
- `Decision.made_by` (改 `min_length=1` — 集体决策用显式 'collective' sentinel)

理由:
- OpenAI Structured Outputs strict 模式所有 property 都 required, `default` 值不识别
- Anthropic tool_use 更宽松但为跨 provider 兼容,统一走 required
- Pipeline 层测试构造 fixture 时显式 `[]` 比 default 更清晰

Prompt (Task 16-17) 里明确指令 "无内容传空数组 `[]`, 不要省略字段"。

### 决策 5: 引入 ID 命名空间的 typed-string aliases

新增 4 个 TypeAlias:

```python
UtteranceId: TypeAlias = Annotated[str, StringConstraints(pattern=UTTERANCE_ID_PATTERN)]
ChunkId: TypeAlias = Annotated[str, StringConstraints(pattern=CHUNK_ID_PATTERN)]
DecisionId: TypeAlias = Annotated[str, StringConstraints(pattern=DECISION_ID_PATTERN)]
CommitmentId: TypeAlias = Annotated[str, StringConstraints(pattern=COMMITMENT_ID_PATTERN)]
```

配套 pattern:
- `DECISION_ID_PATTERN = r"^[a-f0-9]{16}#dec#\d{5,10}$"`
- `COMMITMENT_ID_PATTERN = r"^[a-f0-9]{16}#com#\d{5,10}$"`

（seq 位数 5-10 与 utterance/chunk 对齐,mb_shared.ids Task 3 一套 zero-pad 逻辑复用。）

`list[UtteranceId]` 自动对每个 element 应用 pattern —— 消除 LLM 幻觉出非法 ID 字符串
的漏洞 (review B-3)。

## 影响到的其他决策 (顺手一起改)

- **Chunk 加 `_check_ids_and_level` model_validator**: 校验 chunk_id[:16]==meeting_id +
  每条 utterance_id 前缀 + L1 恰好 1 条 + L2 至少 2 条 + L2 text ≤ 5000 字。
- **`chunk_source` Literal 扩展 `l1_from_utterance`**: 显式区分三种来源,避免统计误算。
- **`Chunk.text max_length` 收紧**: 顶层 20000 (L1 上限), model_validator 里 L2 卡 5000。
- **`Pass4Result.meeting_summary` 收紧**: min=300 (兜住 LLM 严重欠交付), max=2500
  (兜住英文 3-4x 长度)。
- **`Participant.aliases` model_validator**: 去重 + 移除 name 本身。
- **`MeetingExtraction` 加一致性 validator**: `meeting_id == pass1.meeting_id`。
- **CHUNK_ID_PATTERN 里 L2 seq 从 3-10 改 5-10**: 与 utterance seq 位数对齐,`make_chunk_id_L2`
  使用 5 位 zero-pad (mb_shared.ids Task 3 落地)。

## 后果

- Task 3 (mb_shared/ids.py) 需要落地 4 个工厂函数: `make_utterance_id / make_chunk_id_l2 /
  make_decision_id / make_commitment_id`, 生成的 str 必须匹配对应 pattern。
- Task 7c (LLMClient.structured) 可安全走 OpenAI strict 路径 —— 所有 Pass schema 无 default。
- Task 13-15 (chunker) 生成 L1 chunk 时 `chunk_source="l1_from_utterance"` 而非 "pass1"。
- Task 16 (Pass1) 用 `Pass1Result` schema,Pipeline 层 (Task 18) 组装完整 Chunk 后写 storage。
- Task 后期 mb_storage 落库时按本 ADR 决策 2 的 mapping 表转换字段名。

## 保留的开放问题

- **`CommitmentDraft` (剥离 initial_state)**: 已在 Task 1c 收敛审查阶段引入 (与
  `Pass1ChunkDraft` 对称)。`Pass2Result.commitments: list[CommitmentDraft]`,
  Pipeline 层 (Task 18) 用 `Commitment(**draft.model_dump())` 组装完整 Commitment
  (default `initial_state="PENDING"` 自动填入)。
- **Decision.utterance_ids 与所属 chunk.utterance_ids 的子集校验**: W2 校验器落地,
  W1 只保证元素格式合法。
- **AgendaItem.chunk_ids 允许 L1 fallback**: docstring 说明,不加 schema 层枚举约束。
- **decision_type "other" 桶膨胀风险**: 若 W2 观察到 other 占比 >30%,考虑扩枚举
  (ADR-003 决策 1 声明 additive)。
