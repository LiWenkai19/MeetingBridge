"""
mb_core.passes.pass2_extract — Pass2 (决策 + 承诺) 空壳
========================================================

架构 §4.3 line 267-269: Pass2 对**每 L2 chunk 独立调用**一次 LLM,
产 Pass2Result (decisions[] / commitments[list[CommitmentDraft]])。

Pipeline (Task 18) 合并所有 chunk 的 Pass2Result 后:
1. 从 CommitmentDraft 组装完整 Commitment (加 initial_state="PENDING", 见 ADR-003)
2. 校验 decision.utterance_ids / commitment.utterance_ids 是所属 chunk 的子集 (架构 §4.3 line 278);
   W1 只加字段, 校验器 W2 落地

## W1 落地范围 (Task 17)

**空壳**: 签名 + LLM 调用骨架 + 占位 prompt; 真实 few-shot W2 补。
本函数**只处理单 chunk**, Pipeline 层负责遍历 L2 chunks 并合并结果。
"""

from __future__ import annotations

from datetime import UTC, date
import re
from typing import Any
from zoneinfo import ZoneInfo

from mb_core.schemas import (
    Chunk,
    CommitmentDraft,
    MeetingTemporalContext,
    Pass2Result,
    RawTranscript,
)


# W1 单 chunk char 上限 (Pass2 是 chunk-level, 通常 300-600 char, 5000 char hard_max)
_PASS2_CHUNK_CHAR_LIMIT = 5000

_ABSOLUTE_DATE_PATTERNS = (
    re.compile(r"(?P<year>\d{4})-(?P<month>\d{1,2})-(?P<day>\d{1,2})"),
    re.compile(r"(?P<year>\d{4})/(?P<month>\d{1,2})/(?P<day>\d{1,2})"),
    re.compile(r"(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})[日号]"),
)


def _absolute_date_in_expression(expression: str) -> date | None:
    for pattern in _ABSOLUTE_DATE_PATTERNS:
        match = pattern.search(expression)
        if match is None:
            continue
        try:
            return date(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        except ValueError:
            return None
    return None


def _validate_commitment_deadline(
    draft: CommitmentDraft,
    *,
    raw: RawTranscript,
    temporal_context: MeetingTemporalContext,
) -> CommitmentDraft:
    """校验 deadline 的原文锚点与日历依据；失败只清时间字段。"""
    expression = draft.deadline_expression
    if expression is None:
        if draft.deadline is None:
            return draft
        return draft.model_copy(update={"deadline": None})

    utterance_by_id = {u.utterance_id: u for u in raw.utterances}
    cited_texts = [
        utterance_by_id[uid].text
        for uid in draft.utterance_ids
        if uid in utterance_by_id
    ]
    if not any(expression in text for text in cited_texts):
        return draft.model_copy(
            update={"deadline": None, "deadline_expression": None}
        )
    if draft.deadline is None:
        return draft

    absolute_date = _absolute_date_in_expression(expression)
    if temporal_context.meeting_date is None and absolute_date is None:
        return draft.model_copy(update={"deadline": None})

    deadline_utc = draft.deadline.astimezone(UTC)
    if absolute_date is not None:
        local_date = deadline_utc.astimezone(
            ZoneInfo(temporal_context.timezone_name)
        ).date()
        if local_date != absolute_date:
            return draft.model_copy(update={"deadline": None})
    return draft.model_copy(update={"deadline": deadline_utc})


# W1 占位 prompt template (含 "JSON" 字样, ADR-005 硬要求)
_PASS2_PROMPT_TEMPLATE = """\
你是会议分析助手。请从以下 L2 语义段中抽取**决策**和**承诺**, 输出严格符合 schema 的 JSON。

**关键约束 — 只提取当前 chunk 的内容**:
- 每个 L2 chunk 会被独立处理，跨 chunk 的全局决策/承诺将由 Pipeline 层去重合并
- **只提取在当前 chunk 的 utterance 中首次提出或主要讨论的决议和承诺**
- 如果某个决议/承诺在本段只是被提及/引用，而其主要讨论在会议的其他部分，请不要提取
- 这可以避免跨 chunk 重复提取，节省 LLM tokens 并减少去重丢弃

- **决策 (decisions)**: 每条 Decision {{
    id (格式 `{meeting_id}#dec#<5-10 位数字>`, 如 `{meeting_id}#dec#00001`),
    statement (<=1000 字),
    decision_type (technical/process/resource/product/other),
    made_by (list[str], 参与决策者 name, 至少 1 条),
    utterance_ids (list, 至少 1 条; **必须**来自本段 chunk 的 utterance_ids),
    quote (原文引用, <=2000 字, 允许意译),
    parent_decision_id (跨会议引用, W1 通常 null),
    confidence (0-1 float)
  }}
- **承诺 (commitments)**: 每条 CommitmentDraft {{
    id (格式 `{meeting_id}#com#<5-10 位数字>`),
    owner (承诺方 name, 必须在会议参会人内),
    action (动词开头, <=1000 字),
    deadline (已安全解析的 UTC ISO datetime；无法安全解析填 null),
    deadline_expression (逐字复制引用 utterance 中的最小时间表达；无 deadline 填 null),
    utterance_ids (list, 至少 1 条; **必须**来自本段 chunk 的 utterance_ids),
    quote, confidence
  }}
  (initial_state="PENDING" 由 Pipeline 层填, LLM 不需输出)
- **utterance_ids 白名单**: 本 chunk 允许使用的 utterance_id 严格限制为上面列出的 [{utterance_ids_block}]。
  任何 decision/commitment 的 utterance_ids 若包含列表外的 ID 将直接丢弃。
  不要提取仅在其他 chunk 中首次提出的决策或承诺。
- deadline 规则：
  - deadline_expression 必须逐字来自本条 commitment 引用的 utterance
  - 会议日期已知时，可按会议时区解析相对表达，再输出 UTC deadline
  - 会议日期 unknown 时，"下周三/月底前"等相对表达必须保留 expression 且 deadline=null
  - 含完整年月日的绝对表达可直接解析；不得使用当前时间、抓取/导入时间或猜测年份
  - 只有 expression 不足以确定时分时，日期型 deadline 按会议当地 23:59:59 解释
- **无决策/承诺时输出空数组** `[]`, 不要省略字段

**必须以 JSON 输出**, 严格匹配 schema。

## 会议信息

- meeting_id: {meeting_id}
- 当前 chunk_id: {chunk_id}
- chunk 语言: {language}
- canonical meeting_date: {meeting_date}
- meeting_date_source: {meeting_date_source}
- meeting timezone: {timezone_name}

## 本段 chunk 的 utterance 明细

{utterances_block}

## 本段 chunk 全文

{chunk_text}

请输出 JSON:
"""


def _build_pass2_prompt(
    chunk: Chunk,
    raw: RawTranscript,
    temporal_context: MeetingTemporalContext,
) -> str:
    """构造 Pass2 prompt (W1 占位版)。

    - `utterances_block`: 本 chunk 内每 utterance 一行, 让 LLM 引用 utterance_id
    - `chunk_text`: 完整 chunk.text (已在 chunker 层用 "\\n" 拼好)
    """
    utt_by_id = {u.utterance_id: u for u in raw.utterances}
    utterances_lines = []
    for uid in chunk.utterance_ids:
        u = utt_by_id.get(uid)
        if u is None:
            continue  # utterance_id 不在 raw (罕见, Pipeline 保证一致)
        utterances_lines.append(f"[{uid}] {u.speaker.display_name}: {u.text}")
    utterances_block = "\n".join(utterances_lines)

    return _PASS2_PROMPT_TEMPLATE.format(
        meeting_id=chunk.meeting_id,
        chunk_id=chunk.chunk_id,
        language=raw.meta.language,
        utterance_ids_block=", ".join(chunk.utterance_ids),
        meeting_date=(
            temporal_context.meeting_date.isoformat()
            if temporal_context.meeting_date is not None
            else "unknown"
        ),
        meeting_date_source=temporal_context.source,
        timezone_name=temporal_context.timezone_name,
        utterances_block=utterances_block,
        chunk_text=chunk.text,
    )


async def run_pass2(
    chunk: Chunk,
    raw: RawTranscript,
    temporal_context: MeetingTemporalContext,
    llm: Any,
    *,
    model: str | None = None,
) -> Pass2Result:
    """架构 §4.3 line 267-269: Pass2 = 决策 + 承诺 (**单 chunk 级别**)。

    Pipeline (Task 18) 遍历 L2 chunks 逐个调用:
    ```python
    all_decisions, all_commitment_drafts = [], []
    for chunk in l2_chunks:
        p2 = await run_pass2(chunk, raw, llm)
        all_decisions.extend(p2.decisions)
        all_commitment_drafts.extend(p2.commitments)
    # Pipeline 组装完整 Commitment (加 initial_state="PENDING"):
    all_commitments = [Commitment(**d.model_dump()) for d in all_commitment_drafts]
    pass2 = Pass2Result(decisions=all_decisions, commitments=all_commitment_drafts)
    ```

    **W2 citation validator**: LLM 返回后立即校验每条 Decision/CommitmentDraft 的
    `utterance_ids` 都是当前 chunk.utterance_ids 的子集，且 entity id 属于当前 meeting。
    违反时 raise ValueError，由 Pipeline 单 chunk 失败降级路径跳过该 chunk，禁止坏引用进入
    SQLite/Chroma。

    **参数**:
    - `chunk`: L2 Chunk (由 chunker 或 Pass1 组装; chunk_source="pass1"/"heuristic"/etc)
    - `raw`: 完整 RawTranscript, 用于查 utterance_ids → utterance 明细
    - `llm`: duck-typing (structured 签名), 见 run_pass1 docstring
    - `model`: 覆盖默认 model_id

    **W1 长度守卫**: chunk.text > 5000 char 抛 ValueError (chunker 保证 L2 <=5000, 但
    caller 若传 L1 chunk 可能超; L1 chunk 不应走 Pass2)。

    **错误**:
    - ValueError: chunk 超上限或 L1 误传
    - LLM 调用/schema 失败: LLMClient.structured 透传
    """
    if chunk.level != "L2":
        raise ValueError(
            f"run_pass2 只接受 L2 chunk, 收到 level={chunk.level!r} chunk_id={chunk.chunk_id!r}"
        )
    if len(chunk.text) > _PASS2_CHUNK_CHAR_LIMIT:
        raise ValueError(
            f"run_pass2 chunk.text 超上限 {_PASS2_CHUNK_CHAR_LIMIT}, "
            f"chunk_id={chunk.chunk_id!r} len={len(chunk.text)}"
        )

    prompt = _build_pass2_prompt(chunk, raw, temporal_context)
    result: Pass2Result = await llm.structured(
        prompt,
        Pass2Result,
        model=model,
        pass_name="pass2",
        meeting_id=chunk.meeting_id,
    )
    allowed_utterance_ids = set(chunk.utterance_ids)
    expected_prefix = chunk.meeting_id + "#"
    for entity_kind, entities in (
        ("decision", result.decisions),
        ("commitment", result.commitments),
    ):
        for entity in entities:
            if not entity.id.startswith(expected_prefix):
                raise ValueError(
                    f"Pass2 {entity_kind} id={entity.id!r} 不属于 "
                    f"meeting_id={chunk.meeting_id!r}"
                )
            cited_ids = set(entity.utterance_ids)
            invalid_ids = cited_ids - allowed_utterance_ids
            if invalid_ids:
                raise ValueError(
                    f"Pass2 {entity_kind} id={entity.id!r} 引用了 chunk 外 utterance_ids: "
                    f"{sorted(invalid_ids)}"
                )
    validated_commitments = [
        _validate_commitment_deadline(
            draft,
            raw=raw,
            temporal_context=temporal_context,
        )
        for draft in result.commitments
    ]
    return result.model_copy(update={"commitments": validated_commitments})


__all__ = ["run_pass2"]
