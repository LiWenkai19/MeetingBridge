"""
mb_llm.client — LLMClient 骨架 + 记账 schema
============================================

架构文档 §4.6 line 419-437 权威:
- `LLMClient.complete(prompt, ...) -> LLMResponse`
- `LLMClient.structured(prompt, schema, ...) -> BaseModel`
- 每次调用产 `LLMCallTrace` 落 structlog JSONL

## Task 6 落地范围
本 Task 只加两个数据类:
- `LLMResponse` — complete() 返回值
- `LLMCallTrace` — 每次调用的记账事件 (结构化日志用)

## Task 7 后续
- 7a: `LLMClient.__init__ + _openai_client()`
- 7b: `LLMClient.complete()`
- 7c: `LLMClient.structured()`
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, TypeAlias, TypeVar

import structlog
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, model_validator
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from mb_core.schemas import MBBaseModel

if TYPE_CHECKING:
    from openai import AsyncOpenAI
    from openai.types.chat import ChatCompletion

    from mb_shared.config import Settings


_TSchema = TypeVar("_TSchema", bound=BaseModel)


_log = logging.getLogger(__name__)
_slog = structlog.get_logger(__name__)
_placeholder_warned = False  # 进程级去重, sk-placeholder 只 warn 一次


# tenacity 网络层重试策略 (架构 §4.6 line 432): 429/5xx 重试, 400/401 不重试。
# openai SDK 异常类型元组见 complete() 内的 retry_if_exception_type 参数。


# finish_reason 归一化: 把 SDK 返回值映射到 FinishReason 枚举, 未知值 -> "unknown"。
_KNOWN_FINISH_REASONS: frozenset[str] = frozenset({
    "stop", "length", "function_call", "tool_calls", "content_filter",
    "end_turn", "max_tokens", "stop_sequence", "tool_use",
})


def _normalize_finish_reason(raw: str | None) -> FinishReason:  # noqa: F821 (fwd ref)
    if raw is None or raw not in _KNOWN_FINISH_REASONS:
        return "unknown"
    return raw  # type: ignore[return-value]


class LLMUsage(MBBaseModel):
    """LLM 调用的 token 使用量。

    - `prompt_tokens`: 输入 token 数 (含系统消息 + few-shot + 用户消息)。
    - `completion_tokens`: 输出 token 数。
    - `total_tokens`: **必须** == prompt_tokens + completion_tokens (由 validator 强制);
      冗余但便于 pandas 聚合。

    **Task 7 构造契约**: OpenAI/DeepSeek SDK 的 `resp.usage` 常带
    `prompt_tokens_details` / `completion_tokens_details` / `cache_read_input_tokens`
    等扩展字段。因 MBBaseModel `extra="forbid"`, Task 7 落地时**必须**显式白名单
    pick 三字段构造 —— 不要 `LLMUsage.model_validate(sdk_usage.model_dump())` 或
    `LLMUsage(**sdk_usage)`, 否则会 ValidationError。
    正确写法:
    ```python
    LLMUsage(
        prompt_tokens=resp.usage.prompt_tokens,
        completion_tokens=resp.usage.completion_tokens,
        total_tokens=resp.usage.total_tokens,
    )
    ```
    provider cache hit 场景 (prompt 计费为 0 但 tokens 数不变) 只影响 cost_usd 层,
    不影响 token 数的算术恒等式。
    """

    prompt_tokens: int = Field(..., ge=0)
    completion_tokens: int = Field(..., ge=0)
    total_tokens: int = Field(..., ge=0)

    @model_validator(mode="after")
    def _check_totals_consistency(self) -> LLMUsage:
        expected = self.prompt_tokens + self.completion_tokens
        if self.total_tokens != expected:
            raise ValueError(
                f"LLMUsage.total_tokens={self.total_tokens} 必须 == "
                f"prompt_tokens + completion_tokens = {expected}"
            )
        return self


# LLM 调用的终止原因; 归并 OpenAI/DeepSeek/Anthropic 三家 SDK 的原生值,
# Task 7 shim 层需归一化 (未列举值 -> "unknown", 已列举值直传)。
#
# OpenAI / DeepSeek:
# - "stop":            正常自然停止
# - "length":          触及 max_tokens
# - "function_call":   旧版 function calling (deprecated 但仍可能返)
# - "tool_calls":      新版 tool_use / structured output
# - "content_filter":  provider 内容过滤
#
# Anthropic (架构 §4.6 line 429 保留 path):
# - "end_turn":        正常停止
# - "max_tokens":      触及 max_tokens
# - "stop_sequence":   命中 stop_sequences
# - "tool_use":        选择工具调用
#
# 兜底: "unknown" (SDK 未提供或返回不在上述枚举)。
FinishReason: TypeAlias = Literal[
    "stop",
    "length",
    "function_call",
    "tool_calls",
    "content_filter",
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "unknown",
]


class LLMResponse(MBBaseModel):
    """`LLMClient.complete()` 的返回值 (架构 §4.6 line 422)。

    - `text`: LLM 生成的原文 (structured() 会二次解析成 BaseModel, 但 complete() 只返回 str)。
    - `usage`: token 使用量。
    - `finish_reason`: 见 FinishReason。
    - `model`: 实际用到的 model_id (可能与请求不同 —— provider fallback / 别名解析)。
    - `latency_ms`: 从发请求到收完响应的墙钟毫秒。
    - `cost_usd`: 按 pricing.yaml 估算 (LLMClient 内部计算; Task 5 依赖钉版后再落 pricing);
      W1 无 pricing 表时可传 0.0, 后续补。
    """

    text: str = Field(..., min_length=0, max_length=200_000)
    usage: LLMUsage
    finish_reason: FinishReason = Field(...)
    model: str = Field(..., min_length=1, max_length=200)
    latency_ms: int = Field(..., ge=0)
    cost_usd: float = Field(..., ge=0.0)


class LLMCallTrace(MBBaseModel):
    """架构 §4.6 line 433 定义: 每次 LLM 调用产一条记账事件。

    **对架构 §4.6 line 433 comment 的偏离** (显性化):
    - comment 里 `tokens` 单字段, 本实现拆成 `input_tokens` + `output_tokens`,
      便于 pandas 按 in/out 聚合成本。`LLMUsage.total_tokens` 仍在 `LLMResponse` 里,
      trace 里可从 `input_tokens + output_tokens` 求和,不再冗余存。

    - `trace_id`: 单次调用唯一 ID (uuid4 hex 前 16 位, 由 LLMClient 生成)。
    - `meeting_id`: 关联的会议 (若在 Pass1/2/4 上下文中调用则填, 独立调用可 None)。
    - `pass_name`: 'pass1' / 'pass2' / 'pass4' / 'qa' / 'commitment_tracker' /
      'contradiction' / 'other'; 用于按用途聚合成本。
    - `model`: 实际 model_id (同 LLMResponse.model)。
    - `mode`: 'complete' (走 complete()) / 'structured' (走 structured())。
    - `input_tokens` / `output_tokens`: 见 LLMUsage;拆两字段方便 pandas 聚合。
    - `latency_ms`: 同 LLMResponse。
    - `cost_usd`: 同 LLMResponse。
    - `retry_count`: tenacity 网络层重试次数 (0 = 第一次成功;
      complete() 是单轮内计数, structured() 是**跨所有反哺轮累加**)。
    - `structured_retry_count`: structured() 里 Pydantic 校验失败反哺重试次数
      (与 retry_count 不同; 后者是网络层, 前者是 schema 层)。
      **语义**: 0 = 首轮即通过, N = 前 N 轮校验失败第 N+1 轮成功或耗尽。
      **W3 后可能合并进 retry_count + 加 retry_kind 字段**, 当前分开便于分层统计。
    - `error`: 若最终失败, 记录 exception 类型 + 消息前 200 字; None 表示成功。
      详细 traceback 由 structlog 自动加 exc_info 记录, 此处只留摘要。
    - `finish_reason`: 见 FinishReason。
    - `at`: 事件时间戳 (UTC, tz-aware); 由 LLMClient 在发日志时 stamp。
    """

    trace_id: str = Field(..., min_length=1, max_length=64)
    meeting_id: str | None = Field(default=None, max_length=64)
    pass_name: Literal[
        "pass1", "pass2", "pass4", "qa", "commitment_tracker", "project_summary",
        "contradiction", "fact_extractor", "other",
    ] = Field(...)
    model: str = Field(..., min_length=1, max_length=200)
    mode: Literal["complete", "structured"] = Field(...)
    input_tokens: int = Field(..., ge=0)
    output_tokens: int = Field(..., ge=0)
    latency_ms: int = Field(..., ge=0)
    cost_usd: float = Field(..., ge=0.0)
    retry_count: int = Field(default=0, ge=0)
    structured_retry_count: int = Field(default=0, ge=0)
    error: str | None = Field(default=None, max_length=200)
    finish_reason: FinishReason = Field(...)
    at: AwareDatetime = Field(...)


# ─────────────────────────────────────────────────────────────────────
# LLMClient (架构 §4.6 line 419-427 唯一 LLM 入口)
# ─────────────────────────────────────────────────────────────────────
class LLMClient:
    """架构 §4.6: MeetingBridge 全项目唯一 LLM 调用入口。

    **调用方约束**:
    - 不允许业务代码直接 `import openai` / `import anthropic`, 必须走本类。
    - 单例语义: 一个进程一个 LLMClient 实例, 由 `apps/web/services` 或
      tests conftest 构造后传递; W1 不做 dependency-injection 框架。

    **W1 只支持 DeepSeek** (架构 §4.6 line 430 走 openai SDK + `base_url` 切换);
    Task 7d 提供 `FakeLLM` 走同接口做单元测试, 生产/开发都不需要 mock LLMClient。

    **架构 §4.6 line 429 Anthropic path 保留**: 本 Task (7a) 只装 openai 分支,
    anthropic 分支留到阶段二 (ADR-000 声明 W1 不写 `anthropic_backend.py`)。

    ## 方法

    - `complete(prompt, ...)` → `LLMResponse` (Task 7b 落地)
    - `structured(prompt, schema, ...)` → `BaseModel` 实例 (Task 7c 落地)

    ## 使用

    ```python
    from mb_llm.client import LLMClient
    from mb_shared.config import get_settings

    client = LLMClient(get_settings())
    resp = await client.complete("hello", model=None, max_tokens=200)
    ```
    """

    def __init__(self, settings: Settings) -> None:
        """构造 LLMClient。

        - `settings`: mb_shared.config.Settings 实例; 读取 llm_provider /
          deepseek_api_key / deepseek_base_url / deepseek_model / monthly_budget_usd。

        **不在此处立即校验 api_key 非空** —— W1 测试可用 FakeLLM 无 key 也能跑;
        真实调用时 provider SDK 会 fail-fast (raise AuthenticationError)。
        """
        self._settings = settings
        # provider client 用延迟构造 (第一次 complete/structured 调用时才装), 让 __init__ 无 IO
        self._openai_lazy: AsyncOpenAI | None = None

    def _openai_client(self) -> AsyncOpenAI:
        """惰性构造 AsyncOpenAI 客户端。

        W1 只走 DeepSeek 分支 (openai SDK + `base_url=deepseek_base_url`);
        进程内单例, 复用 httpx connection pool。

        **max_retries=0**: 让 tenacity (Task 7b) 完全掌控重试策略, 避免 SDK 内层
        重试 (默认 2 次) × tenacity 重试 (3 次) 双重叠加导致 LLMCallTrace.retry_count
        失真 + 429 场景耗尽 quota。

        **并发**: asyncio 单事件循环内本方法无 await 抢占点 (import + AsyncOpenAI()
        都是同步), lazy init 天然原子; 多线程共享同一 LLMClient 需外部加锁。

        **保留 anthropic 分支**: 未来 llm_provider="anthropic" 时新增
        `_anthropic_client()`; 本 W1 只支持 "deepseek", 传入 "openai" / "anthropic"
        暂 raise NotImplementedError (Settings 尚未加 openai_api_key 字段)。
        """
        global _placeholder_warned

        if self._openai_lazy is not None:
            return self._openai_lazy

        provider = self._settings.llm_provider
        if provider != "deepseek":
            raise NotImplementedError(
                f"llm_provider={provider!r} W1 仅支持 'deepseek' (走 openai SDK + "
                f"base_url=deepseek_base_url); openai/anthropic 分支需先扩 Settings "
                f"独立 api_key 字段 (Task 2 后续) + 见 ADR-000 阶段二计划"
            )

        # 延迟 import openai, 让本模块顶部纯净 (FakeLLM 场景零 openai 依赖)
        from openai import AsyncOpenAI

        api_key = self._settings.deepseek_api_key
        if not api_key:
            # 空 key: 用 placeholder 让 __init__ 不 crash (FakeLLM/测试场景),
            # 但真实调用时 provider 会 401。首次触发时 warn 一次, 帮助定位 "忘配 key" 的 bug。
            api_key = "sk-placeholder"
            if not _placeholder_warned:
                _log.warning(
                    "deepseek_api_key 为空,使用 sk-placeholder 构造 AsyncOpenAI; "
                    "真实调用会 401 (请在 .env 设 MB_DEEPSEEK_API_KEY)"
                )
                _placeholder_warned = True

        self._openai_lazy = AsyncOpenAI(
            api_key=api_key,
            base_url=self._settings.deepseek_base_url,
            max_retries=0,  # 见 docstring: 重试由 tenacity 统一管
        )
        return self._openai_lazy

    async def aclose(self) -> None:
        """Close the lazily-created async provider transport, if any.

        A client created for a short-lived event loop must be closed before that loop exits;
        otherwise its httpx connection pool can retain loop-bound resources.
        """
        if self._openai_lazy is not None:
            await self._openai_lazy.close()
            self._openai_lazy = None

    async def complete(
        self,
        prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 2000,
        timeout_s: int = 60,
        pass_name: Literal[
            "pass1", "pass2", "pass4", "qa", "commitment_tracker",
            "contradiction", "fact_extractor", "other",
        ] = "other",
        meeting_id: str | None = None,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """架构 §4.6 line 422: 非结构化 LLM 调用 (纯文本响应)。

        - `prompt`: 单条 user 消息内容 (若需要 system message, W2 后再扩接口)。
        - `model`: model_id, None 时 fallback 到 `settings.deepseek_model`
          (架构 §4.6 line 431 tenacity + 单 provider 策略)。
        - `max_tokens`: 输出上限, 触及会返 finish_reason='length'。
        - `timeout_s`: 单次请求超时秒数; 交给 openai SDK 的 `timeout=` 参数。
        - `pass_name` / `meeting_id`: 记账用, 打进 LLMCallTrace 便于按用途聚合成本。
        - `temperature`: 默认 0.0 求确定性 (架构 §4.3 Pass 抽取需要低温度)。

        **重试**: tenacity 网络层, 白名单 4 类 (APIConnectionError / APITimeoutError /
        RateLimitError / InternalServerError) 重试; 400/401/403/404/422 不重试直接向外抛。
        tenacity 记数为 LLMCallTrace.retry_count。

        **记账**: 每次调用 (含失败) 都产 LLMCallTrace 落 structlog JSONL
        (`mb_shared.logging.setup_logging` 已配置文件 + 脱敏 processor)。
        `cost_usd` W1 固定 0.0, 阶段二加 pricing.yaml 后补真值。
        `latency_ms` 是**总墙钟耗时** (含 tenacity 重试 + wait_exponential 睡眠),
        非最后一次 attempt 耗时。

        **PII 风险 (W1 已知假设)**: `LLMCallTrace.error` 字段不在 logging 层
        `_SENSITIVE_FIELD_NAMES` 白名单内, 若 provider exception 消息回显 prompt
        片段会明文入 JSONL。W1 假设 DeepSeek/OpenAI 的 SDK 异常消息是短语句
        (rate-limit / invalid-api-key 类), 不含 prompt 原文。阶段二 hardening
        可加 error 字段的选择性 hash。
        """
        # 延迟 import openai exception 类型 (避免顶部导入)
        import openai

        client = self._openai_client()
        model_id = model or self._settings.deepseek_model
        trace_id = uuid.uuid4().hex[:16]
        start_ns = time.perf_counter_ns()

        retry_count = 0
        error_str: str | None = None
        finish_reason: FinishReason = "unknown"
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        text_out = ""
        latency_ms = 0
        resp: ChatCompletion | None = None

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(3),  # 首次 + 2 次重试
                wait=wait_exponential(multiplier=1, min=1, max=10),
                retry=retry_if_exception_type(
                    (
                        openai.APIConnectionError,
                        openai.APITimeoutError,
                        openai.RateLimitError,
                        openai.InternalServerError,
                    )
                ),
                reraise=True,
            ):
                with attempt:
                    if attempt.retry_state.attempt_number > 1:
                        retry_count = attempt.retry_state.attempt_number - 1
                    resp = await client.chat.completions.create(
                        model=model_id,
                        messages=[{"role": "user", "content": prompt}],
                        max_tokens=max_tokens,
                        temperature=temperature,
                        timeout=timeout_s,
                    )

            # 提取结果 (openai 1.x ChatCompletion 结构)
            assert resp is not None
            choice = resp.choices[0]
            text_out = choice.message.content or ""
            finish_reason = _normalize_finish_reason(choice.finish_reason)
            if resp.usage is not None:
                # clamp 到 >=0, 防 provider bug 返负数触发 LLMUsage 校验挂掉成功路径
                input_tokens = max(0, resp.usage.prompt_tokens)
                output_tokens = max(0, resp.usage.completion_tokens)
                total_tokens = max(0, resp.usage.total_tokens)
                # 若 provider 返 total != prompt + completion (罕见 cache 场景),
                # 强制修正满足 LLMUsage validator (契约: total = prompt + completion)
                if total_tokens != input_tokens + output_tokens:
                    total_tokens = input_tokens + output_tokens

        except Exception as exc:
            # 非重试类异常 or 重试耗尽; 记账后再抛出。
            # error_str 整体截断到 200 字符, 防止类型名前缀 + 消息 > LLMCallTrace.error
            # max_length=200 触发 ValidationError 覆盖原始 exception。
            error_str = f"{type(exc).__name__}: {exc!s}"[:200]
            raise
        finally:
            latency_ms = (time.perf_counter_ns() - start_ns) // 1_000_000
            # 用 try/except 保护 trace 构造 + emit, 避免记账层 bug 覆盖真正的业务异常
            try:
                trace = LLMCallTrace(
                    trace_id=trace_id,
                    meeting_id=meeting_id,
                    pass_name=pass_name,
                    model=model_id,
                    mode="complete",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=int(latency_ms),
                    cost_usd=0.0,  # W1 pricing 未落地, 见 docstring
                    retry_count=retry_count,
                    structured_retry_count=0,
                    error=error_str,
                    finish_reason=finish_reason,
                    at=datetime.now(timezone.utc),
                )
                _slog.info("llm.call", **trace.model_dump(mode="json"))
            except Exception as trace_exc:  # noqa: BLE001
                # 记账层 bug 不能遮蔽业务异常。fallback 到 stdlib logging.error。
                _log.error(
                    "LLMCallTrace 记账失败: %s (原调用 trace_id=%s error=%s)",
                    trace_exc, trace_id, error_str,
                )

        return LLMResponse(
            text=text_out,
            usage=LLMUsage(
                prompt_tokens=input_tokens,
                completion_tokens=output_tokens,
                total_tokens=total_tokens,
            ),
            finish_reason=finish_reason,
            model=model_id,
            latency_ms=int(latency_ms),
            cost_usd=0.0,
        )

    async def structured(
        self,
        prompt: str,
        schema: type[_TSchema],
        *,
        model: str | None = None,
        max_tokens: int = 4000,
        timeout_s: int = 60,
        max_retries: int = 3,
        pass_name: Literal[
            "pass1", "pass2", "pass4", "qa", "commitment_tracker",
            "contradiction", "fact_extractor", "other",
        ] = "other",
        meeting_id: str | None = None,
        temperature: float = 0.0,
    ) -> _TSchema:
        """架构 §4.6 line 424-431: 结构化 LLM 调用 (返回 Pydantic 实例)。

        - `prompt`: 用户消息 (系统消息通过首行指令注入; W2 后再扩接口)。
        - `schema`: 目标 Pydantic v2 BaseModel 子类; 必须继承 MBBaseModel。
        - `max_retries`: **Pydantic 二次校验反哺**重试次数 (默认 3, 架构 line 426)。
          首次 + max_retries 次反哺 = 最多 4 次 LLM 调用。
          与 complete() 的 tenacity 网络层重试独立
          (LLMCallTrace.retry_count vs structured_retry_count)。

        **W1 策略 (简化, 见 ADR-005)**:
        - 默认走 **json_object mode** (`response_format={"type":"json_object"}`);
          DeepSeek 完整支持, OpenAI/Anthropic 也兼容。
        - Pydantic v2 `model_validate(json.loads(text))` 二次校验;
          失败时把错误消息反哺回 prompt 让 LLM 修正。
        - `Settings.deepseek_use_json_schema_strict=True` 可切换到 json_schema strict
          主路径 (阶段二用, 需 provider 支持 + schema post-process 去 default 字段)。

        **Prompt 契约 (json_object 模式硬要求)**:
        - DeepSeek / OpenAI 的 json_object 模式在 provider 侧强校验 prompt 至少出现
          `"JSON"` 字样, 否则首轮 400 BadRequestError 无重试直抛 (tenacity 白名单不含
          BadRequestError)。
        - Task 16-18 Pass1/2/4 / Task 22 QA 的 prompt 模板必须自行保证含此关键字
          (例如 "请以 JSON 输出" / "return JSON matching...")。

        **反哺 prompt** (校验失败时):
        ```
        [原 prompt]

        上一次输出因下列 schema 校验失败, 请修正后重新输出 JSON:
        <error messages>
        ```

        **latency_ms**: 总墙钟耗时含所有反哺轮 + tenacity 重试 + wait_exponential 睡眠。

        **cost_usd**: W1 硬编码 0.0, 阶段二加 pricing.yaml 后按 total_tokens 累加。
        """
        import openai

        client = self._openai_client()
        model_id = model or self._settings.deepseek_model
        trace_id = uuid.uuid4().hex[:16]
        start_ns = time.perf_counter_ns()

        # W1 默认 json_object;strict 模式 (阶段二) 由 Settings 开关。
        use_strict = self._settings.deepseek_use_json_schema_strict
        if use_strict:
            schema_json = schema.model_json_schema()
            schema_name = schema.__name__
            # OpenAI strict 要求 name 匹配 /^[a-zA-Z0-9_-]{1,64}$/;
            # Task 1c schema 类名合规, 但防御性截断/清洗以防未来动态类型。
            import re
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", schema_name):
                schema_name = re.sub(r"[^a-zA-Z0-9_-]", "_", schema_name)[:64] or "Schema"
            response_format: dict[str, object] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "schema": schema_json,
                    "strict": True,
                },
            }
        else:
            response_format = {"type": "json_object"}

        retry_count = 0            # tenacity 网络层重试总次数 (跨反哺轮累加)
        structured_retry_count = 0 # Pydantic 反哺重试次数
        error_str: str | None = None
        finish_reason: FinishReason = "unknown"
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        latency_ms = 0
        current_prompt = prompt
        result: _TSchema | None = None
        resp: ChatCompletion | None = None
        last_validation_errors: str | None = None

        try:
            for structured_attempt in range(max_retries + 1):
                # 每轮反哺独立跑一次网络层 tenacity
                async for attempt in AsyncRetrying(
                    stop=stop_after_attempt(3),
                    wait=wait_exponential(multiplier=1, min=1, max=10),
                    retry=retry_if_exception_type(
                        (
                            openai.APIConnectionError,
                            openai.APITimeoutError,
                            openai.RateLimitError,
                            openai.InternalServerError,
                        )
                    ),
                    reraise=True,
                ):
                    with attempt:
                        # 累加语义: 记录跨所有反哺轮的 tenacity 总重试次数
                        # (架构 §4.6 line 432 观测性要求; 单轮 max 会低估 rate-limit 频率)
                        cur_retry = attempt.retry_state.attempt_number - 1
                        resp = await client.chat.completions.create(  # type: ignore[call-overload]
                            model=model_id,
                            messages=[{"role": "user", "content": current_prompt}],
                            max_tokens=max_tokens,
                            temperature=temperature,
                            timeout=timeout_s,
                            response_format=response_format,
                        )
                # tenacity 完成后累加本轮 attempt 数
                retry_count += cur_retry

                # tenacity 成功: 提取结果并 Pydantic 二次校验
                assert resp is not None
                choice = resp.choices[0]
                text_out = choice.message.content or ""
                finish_reason = _normalize_finish_reason(choice.finish_reason)
                if resp.usage is not None:
                    input_tokens = max(0, resp.usage.prompt_tokens)
                    output_tokens = max(0, resp.usage.completion_tokens)
                    total_tokens = max(0, resp.usage.total_tokens)
                    if total_tokens != input_tokens + output_tokens:
                        total_tokens = input_tokens + output_tokens

                try:
                    parsed_json = json.loads(text_out)
                    result = schema.model_validate(parsed_json)
                    break  # 成功, 跳出反哺 for
                except (json.JSONDecodeError, ValidationError) as ve:
                    last_validation_errors = str(ve)[:1000]
                    structured_retry_count = structured_attempt + 1
                    if structured_attempt >= max_retries:
                        raise ValueError(
                            f"structured() 反哺重试 {max_retries} 次后仍校验失败: "
                            f"{last_validation_errors[:200]}"
                        ) from ve
                    current_prompt = (
                        f"{prompt}\n\n"
                        f"上一次输出因下列 schema 校验失败, 请修正后重新输出 JSON:\n"
                        f"{last_validation_errors}"
                    )

        except Exception as exc:
            error_str = f"{type(exc).__name__}: {exc!s}"[:200]
            raise
        finally:
            latency_ms = (time.perf_counter_ns() - start_ns) // 1_000_000
            try:
                trace = LLMCallTrace(
                    trace_id=trace_id,
                    meeting_id=meeting_id,
                    pass_name=pass_name,
                    model=model_id,
                    mode="structured",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    latency_ms=int(latency_ms),
                    cost_usd=0.0,
                    retry_count=retry_count,
                    structured_retry_count=structured_retry_count,
                    error=error_str,
                    finish_reason=finish_reason,
                    at=datetime.now(timezone.utc),
                )
                _slog.info("llm.call", **trace.model_dump(mode="json"))
            except Exception as trace_exc:  # noqa: BLE001
                _log.error(
                    "LLMCallTrace 记账失败: %s (trace_id=%s error=%s)",
                    trace_exc, trace_id, error_str,
                )

        if result is None:
            raise AssertionError(
                "structured() 达到不可达路径: 反哺循环成功 break 但 result 未赋值"
            )
        return result


__all__ = [
    "FinishReason",
    "LLMCallTrace",
    "LLMClient",
    "LLMResponse",
    "LLMUsage",
]
