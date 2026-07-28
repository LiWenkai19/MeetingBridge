"""
mb_core.passes.pass4_summary — Pass4-lite (全局摘要) 空壳
==========================================================

架构 §4.3 line 270-273: Pass4-lite 单 LLM 调用, 产 Pass4Result
(meeting_summary 500-800 字 + tldr[3])。

Demo 期只保留全局摘要, 阶段二再加 chunk_summaries[] 和 key_quotes[]。

## W1 落地范围 (Task 17)

**空壳**: 签名 + LLM 调用骨架 + 占位 prompt。
"""

from __future__ import annotations

from typing import Any

from mb_core.schemas import Pass4Result, RawTranscript


# W1 单次调用总 char 上限 (与 Pass1 一致, 阶段二可 shard summarize)
_PASS4_RAW_CHAR_LIMIT = 40_000


# W1 占位 prompt template (含 "JSON" 字样, ADR-005 硬要求)
_PASS4_PROMPT_TEMPLATE = """\
你是会议分析助手。请对以下会议转写做全局摘要, 输出严格符合 schema 的 JSON:

- **meeting_summary**: 300-500 字精炼摘要 (**必须 300-2500 字**, schema 硬约束);
  用最少的字覆盖: 会议主题、1-2 个关键决议、主要遗留问题。不要复述议程或逐段总结。
- **tldr**: **恰好 3 条**要点 (每条 20-80 字), 简洁提炼会议最重要的 3 个信息

**必须以 JSON 输出**, 严格匹配 schema。

## 会议信息

- meeting_id: {meeting_id}
- 语言: {language}
- 总 utterance 数: {utterance_count}

## 转写内容

{utterances_block}

请输出 JSON:
"""


def _build_pass4_prompt(raw: RawTranscript) -> str:
    """构造 Pass4 prompt (W1 占位版)。"""
    utterances_lines = [
        f"{u.speaker.display_name}: {u.text}" for u in raw.utterances
    ]
    utterances_block = "\n".join(utterances_lines)
    return _PASS4_PROMPT_TEMPLATE.format(
        meeting_id=raw.meeting_id,
        language=raw.meta.language,
        utterance_count=len(raw.utterances),
        utterances_block=utterances_block,
    )


async def run_pass4(
    raw: RawTranscript,
    llm: Any,
    *,
    model: str | None = None,
) -> Pass4Result:
    """架构 §4.3 line 270-273: Pass4-lite = 全局摘要 + 3 TL;DR。

    单 LLM 调用, 输入完整 utterances (不分 chunk); Pipeline (Task 18) 直接串接。

    **W1 空壳**: prompt 占位; W2 B 同学优化 (few-shot / role prompt)。

    **参数**:
    - `raw`: RawTranscript
    - `llm`: duck-typing structured 签名, 见 run_pass1
    - `model`: 覆盖默认

    **W1 长度守卫**: total_char > 40000 抛 ValueError (与 Pass1 一致);
    阶段二可 map-reduce (分段摘要 → 再合并)。

    **错误**: LLMClient 透传 (含反哺重试耗尽)。
    """
    total_char = sum(len(u.text) for u in raw.utterances)
    if total_char > _PASS4_RAW_CHAR_LIMIT:
        raise ValueError(
            f"run_pass4 W1 单次调用不支持 total_char={total_char} > "
            f"{_PASS4_RAW_CHAR_LIMIT}; W2 map-reduce 摘要待落地"
        )

    prompt = _build_pass4_prompt(raw)
    result: Pass4Result = await llm.structured(
        prompt,
        Pass4Result,
        model=model,
        pass_name="pass4",
        meeting_id=raw.meeting_id,
    )
    return result


__all__ = ["run_pass4"]
