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


# W1 prompt (含 "JSON" 字样, ADR-005 硬要求)。
# 字数契约: schema min_length=300 max_length=2500 (冻结, W1 永久基座)。DeepSeek 对短会议
# 倾向于返回 < 300 字的精炼摘要触发反哺重试 (且重试不会凑字数, 仍失败)。prompt 必须把
# "至少 300 字"作为硬要求点破, 并给目标区间 400-600 字 + 结构提示让 LLM 有内容可写。
_PASS4_PROMPT_TEMPLATE = """\
你是会议分析助手。请对以下会议转写做全局摘要, 输出严格符合 schema 的 JSON。

- **meeting_summary**: 会议全局摘要。**硬性要求: 字数必须在 300 到 2500 字之间
  (schema 强制, 低于 300 字会被拒绝并重试)。** 目标 400-600 字。摘要应包含:
  会议背景与主题、主要讨论的几个议题 (每议题一两句)、达成的关键决议、遗留问题与后续。
  可以适当展开议题的来龙去脉, 不要为了精炼而写得过短; 宁可详细也不要低于 300 字。
- **tldr**: **恰好 3 条**要点 (每条 20-80 字), 简洁提炼会议最重要的 3 个信息

**必须以 JSON 输出**, 严格匹配 schema。

## 会议信息

- meeting_id: {meeting_id}
- 语言: {language}
- 总 utterance 数: {utterance_count}

## 转写内容

{utterances_block}

请输出 JSON (meeting_summary 务必达到 300 字以上):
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
