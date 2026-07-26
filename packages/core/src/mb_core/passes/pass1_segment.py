"""
mb_core.passes.pass1_segment — Pass1 (分段 + 参会人) 空壳
===========================================================

架构 §4.3 line 262-266: Pass1 单 LLM 调用产 Pass1Result
(participants / agenda / chunks[Pass1ChunkDraft] / language / confidence)。

## W1 落地范围 (Task 16)

**空壳实现**: 只搭好函数签名 + LLM 调用骨架, prompt 是占位版。
真正 prompt tuning 与 few-shot 由 B 同学在 W2-W3 补;
本 Task 保证:
- 签名与 Task 18 Pipeline 契约一致 (`async run_pass1(raw, llm) -> Pass1Result`)
- 走 `llm.structured(schema=Pass1Result)` 主路径 (ADR-005 json_object mode)
- Pass1Result.chunks 是 `list[Pass1ChunkDraft]` (Task 1c ADR-003 决策,
  LLM 只出轻量边界, Pipeline 层组装完整 Chunk)
- 若 llm 是 FakeLLM (测试), 返回预定义 Pass1Result 直接跑通
- prompt 含 "JSON" 字样 (ADR-005 json_object mode 硬要求)

## Pipeline (Task 18) 集成示例

```python
# Task 18 Pipeline 组装完整 Chunk from Pass1ChunkDraft:
chunk_id_pool = [
    make_chunk_id_l2(mid, i)
    for i in range(1, max(3, len(raw.utterances) // 5) + 1)
]
pass1 = await run_pass1(raw, llm, chunk_id_pool=chunk_id_pool)

utt_by_id = {u.utterance_id: u for u in raw.utterances}
full_chunks: list[Chunk] = []
for draft in pass1.chunks:
    utts = [utt_by_id[uid] for uid in draft.utterance_ids if uid in utt_by_id]
    if len(utts) < 2:
        continue  # 跳过孤儿 utterance (L1 兜底)
    text = "\\n".join(u.text for u in utts)
    full_chunks.append(Chunk(
        chunk_id=draft.chunk_id,
        meeting_id=raw.meeting_id,
        level="L2",
        utterance_ids=draft.utterance_ids,
        text=text,
        token_count=estimate_tokens(text),
        speakers=list(dict.fromkeys(u.speaker.display_name for u in utts)),
        start_ms=utts[0].start_ms,
        end_ms=utts[-1].end_ms,
        topic=draft.topic,
        chunk_source="pass1",
    ))

# confidence 判定 (Pipeline 层): 若 < 0.6 走启发式兜底
if pass1.confidence < 0.6:
    full_chunks = to_l2_chunks(raw.utterances, raw.meeting_id)  # 架构 §4.3 line 281-283
```

## W2+ 演化

- 真实 few-shot prompt (B 同学 W2 起草, W3 迭代到 v3)
- confidence < 0.6 时 Pipeline 层触发启发式兜底 (架构 §4.3 line 281-283)
- 若 raw > 8k token 走分段并行 (架构 line 264 note); W1 用 char 阈值预检 fail-fast
- run_pass1 可加 max_tokens / temperature 参数 (W1 用 LLMClient default)

## Prompt 契约

- 系统消息通过 prompt 首行指令方式注入 (W2+ 加独立 system param)
- prompt 必须含 "JSON" 字样 (LLMClient.structured 默认 json_object mode)
- 输出必须匹配 Pass1Result schema (Pydantic 反哺重试兜底)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mb_core.schemas import Pass1Result, RawTranscript

if TYPE_CHECKING:
    # LLMClient / FakeLLM 走 duck typing (structured 方法签名一致);
    # W2 可抽 LLMClientProtocol 收窄类型 (Task 7d review 建议)
    pass


# raw.utterances 总 char 硬上限 (W1 单次调用守卫):
# - 超此阈值 raise ValueError, Pipeline 层应走启发式兜底 (to_l2_chunks) 而非 Pass1
# - 40k char ≈ 40k CJK token, 加 prompt overhead + output 4000 token 后接近 DeepSeek 32-64k context
# - 阶段二加分段并行 (架构 §4.3 line 264) 后可去除此守卫
_PASS1_RAW_CHAR_LIMIT = 40_000


# W1 占位 prompt template (B 同学 W2 起草真实版)。
# **必含 "JSON" 字样** (ADR-005 json_object mode 硬要求)。
_PASS1_PROMPT_TEMPLATE = """\
你是会议分析助手。请分析以下会议转写, 输出严格符合 schema 的 JSON:

- **元信息 (meeting_id / title / meeting_date / meeting_date_expression)**:
  - meeting_id 原样复用输入值 `{meeting_id}`
  - title 从议程归纳一句 (<=500 字符)
  - meeting_date 只能从转写中明确出现的完整年月日提取，JSON date 格式 `YYYY-MM-DD`
  - meeting_date_expression 必须逐字复制支持该日期的最小原文片段
  - 若没有含年份的明确日期，两个字段都填 null；禁止用“今天”、导入时间或当前年份猜测
  - 来源 started_at（若有）仅作为可信上下文；最终优先级由 Pipeline 决定
- **参会人 (participants)**: 每人一条 {{name, role, aliases}}
- **议程 (agenda)**: 每条 {{topic, chunk_ids}}, chunk_ids 引用下方 chunks
- **分段 (chunks)**: 每段一条 Pass1ChunkDraft {{chunk_id, level="L2", utterance_ids, topic}};
  **utterance_ids 每段至少 2 条** (单发言并入相邻段, 不允许单元素分段)
- **语言 (language)**: zh / en / mixed
- **置信度 (confidence)**: 0-1 float, 反映分段质量

**必须以 JSON 输出**, 严格匹配 schema。

## 会议信息

- meeting_id: {meeting_id}
- 总 utterance 数: {utterance_count}
- 语言 (adapter 检测): {language}
- 来源 started_at: {source_started_at}
- 会议默认时区: {timezone_name}

## 转写内容

{utterances_block}

## chunk_id 可选池

{chunk_id_pool_block}

请输出 JSON:
"""


def _build_pass1_prompt(
    raw: RawTranscript,
    chunk_id_pool: list[str],
    *,
    timezone_name: str,
) -> str:
    """构造 Pass1 prompt (W1 占位版)。

    - `utterances_block`: 逐行 `[<utterance_id>] <speaker>: <text>` 让 LLM 引用 utterance_id
    - `chunk_id_pool`: Pipeline (Task 18) 层预生成的 L2 chunk_id 列表,
      LLM 可挑选 (避免 LLM 幻觉 chunk_id 违反 ChunkId pattern)
    - 空池时给 LLM 格式示例 (fallback), 避免 LLM 自造违反 pattern 的 chunk_id
    - **W2 演化**: 加 few-shot / system prompt / task decomposition
    """
    utterances_lines = [
        f"[{u.utterance_id}] {u.speaker.display_name}: {u.text}"
        for u in raw.utterances
    ]
    utterances_block = "\n".join(utterances_lines)

    if chunk_id_pool:
        chunk_id_pool_block = (
            "以下 chunk_id 已由 chunker 预生成, LLM 可挑选组合到 "
            "Pass1ChunkDraft.chunk_id 字段:\n"
            + "\n".join(f"- {cid}" for cid in chunk_id_pool)
        )
    else:
        # 空池 fallback: 给 LLM ChunkId pattern 示例, 避免幻觉违反 schema pattern
        chunk_id_pool_block = (
            f"chunk_id 池为空, 请按格式 `{raw.meeting_id}#L2#<5-10 位数字>` 自造 chunk_id "
            f"(例 `{raw.meeting_id}#L2#00001`, 依次递增)"
        )

    return _PASS1_PROMPT_TEMPLATE.format(
        meeting_id=raw.meeting_id,
        utterance_count=len(raw.utterances),
        language=raw.meta.language,
        source_started_at=(
            raw.meta.started_at.isoformat() if raw.meta.started_at is not None else "unknown"
        ),
        timezone_name=timezone_name,
        utterances_block=utterances_block,
        chunk_id_pool_block=chunk_id_pool_block,
    )


async def run_pass1(
    raw: RawTranscript,
    llm: Any,
    *,
    chunk_id_pool: list[str] | None = None,
    model: str | None = None,
    timezone_name: str = "Asia/Shanghai",
) -> Pass1Result:
    """架构 §4.3 line 262-266: Pass1 = 分段 + 参会人。

    走 `llm.structured(prompt, Pass1Result)` 主路径 (ADR-005 json_object mode);
    返回的 Pass1Result 已通过 Pydantic 二次校验。

    **W1 空壳**: prompt 是占位版, 真实 few-shot 由 W2-W3 B 同学补;
    但函数签名与 Pipeline (Task 18) 契约稳定, prompt 迭代不改本函数接口。

    **参数**:
    - `raw`: 归一化的 RawTranscript (来自 UploadAdapter/MockAdapter.fetch())
    - `llm`: **duck-typing 契约**: 必须实现
      `async structured(prompt: str, schema: type[T], *, model, pass_name, meeting_id, ...) -> T`,
      签名与 `mb_llm.client.LLMClient.structured` / `mb_llm.testing.FakeLLM.structured`
      一致。W2 可抽 `LLMClientProtocol` 收窄类型。
    - `chunk_id_pool`: 预生成的 L2 chunk_id 列表 (Pipeline 层用 make_chunk_id_l2 生成 pool);
      **建议大小**: `max(3, len(raw.utterances) // 5)` (粗估每 5 utterance 一个 L2);
      None 时 prompt 给 LLM 格式示例 fallback (schema pattern 兜底)。
    - `model`: 覆盖默认 model_id (None 时用 settings.deepseek_model)

    **W1 长度守卫**: 若 `sum(len(u.text) for u in raw.utterances) > 40_000` 立即 raise
    ValueError (fail-fast 避免 provider 400); 阶段二加分段并行 (架构 §4.3 line 264)。

    **错误**:
    - `ValueError`: raw 超长 (W1 硬上限)
    - LLM 调用失败 (网络/schema): LLMClient.structured 抛异常, 本函数透传
    - 反哺重试耗尽 (structured max_retries=3 超): LLMClient 抛 ValueError, 透传
    - **不做 confidence < 0.6 判定**; Pipeline 层拿到 Pass1Result 后决定是否启发式兜底
    """
    # W1 长度守卫: 超 40k char 直接 fail-fast, 让 Pipeline 走启发式兜底
    total_char = sum(len(u.text) for u in raw.utterances)
    if total_char > _PASS1_RAW_CHAR_LIMIT:
        raise ValueError(
            f"run_pass1 W1 单次调用不支持 total_char={total_char} > "
            f"{_PASS1_RAW_CHAR_LIMIT} (架构 §4.3 line 264 note: W2 分段并行);"
            f" Pipeline 应走启发式兜底 to_l2_chunks 代替 Pass1"
        )

    prompt = _build_pass1_prompt(
        raw,
        chunk_id_pool or [],
        timezone_name=timezone_name,
    )
    result: Pass1Result = await llm.structured(
        prompt,
        Pass1Result,
        model=model,
        pass_name="pass1",
        meeting_id=raw.meeting_id,
    )
    return result


__all__ = ["run_pass1"]
