"""
mb_llm.testing — FakeLLM 测桩
=============================

架构文档 §4.6 line 421-427: LLMClient 是唯一 LLM 入口, 测试需 mock 替代。
FakeLLM 与 LLMClient 走**结构上兼容的接口** (duck typing), 但**不继承** LLMClient
(避免 __init__ 依赖 Settings + AsyncOpenAI import), 供 pytest fixture / smoke test 用。

## 用法

```python
from mb_llm.testing import FakeLLM

# 走脚本响应
fake = FakeLLM(
    complete_responses=[
        "Hello, world",  # 首次 complete() 返回这个
        "Second response",
    ],
    structured_responses=[
        Pass1Result(...),  # 首次 structured() 返回这个
        {"decisions": [], "commitments": []},  # 或传 dict, FakeLLM 会走 schema.model_validate
    ],
)

resp = await fake.complete("hi")
assert resp.text == "Hello, world"
assert len(fake.calls) == 1  # 调用历史
assert fake.calls[0].mode == "complete"

result = await fake.structured("give me pass1", Pass1Result)
assert isinstance(result, Pass1Result)
```

## 契约

- **接口兼容**: `complete()` 返回 `LLMResponse`, `structured()` 返回 `_TSchema` 实例;
  签名与 LLMClient 完全一致 (async, 关键字参数)
- **脚本响应**: 顺序消费预设响应队列;耗尽后 raise `IndexError`
- **调用记录**: `fake.calls` 是 `list[FakeCall]`, 每次调用 append 一条
- **零 provider SDK 依赖**: 不 import openai / anthropic (与 mb_llm.client 的 lazy
  provider import 策略一致); 通过 `from mb_llm.client import ...` 拉到的 structlog /
  tenacity 是 mb_llm 包硬依赖, 已在 pyproject.toml 声明, 安装 mb-llm 时会同时装。

## W1 边界 (阶段二可扩)

- 不模拟 tenacity 重试语义 (脚本响应即最终结果)
- 不模拟 Pydantic 反哺重试 (structured 直接返 model_validate 结果)
- 不模拟 latency / cost_usd (固定 0)
- 不 emit LLMCallTrace 到 structlog (纯内存 calls list)
"""

from __future__ import annotations

from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from mb_core.schemas import MBBaseModel

from mb_llm.client import LLMResponse, LLMUsage

_TSchema = TypeVar("_TSchema", bound=BaseModel)


class FakeCall(MBBaseModel):
    """测试中记录的一次 FakeLLM 调用, 供 pytest 断言用。

    - `mode`: 'complete' | 'structured'
    - `prompt`: caller 传入的 prompt
    - `schema_name`: structured 时的目标 schema 类名 (complete 时 None)
    - `model` / `max_tokens` / `pass_name` / `meeting_id`: 关键字参数快照
    """

    mode: Literal["complete", "structured"]
    prompt: str
    schema_name: str | None = None
    model: str | None = None
    max_tokens: int
    pass_name: Literal[
        "pass1", "pass2", "pass4", "qa", "commitment_tracker",
        "project_summary", "contradiction", "fact_extractor", "other",
    ]
    meeting_id: str | None = None


class FakeLLM:
    """LLMClient 的测试替身, 走脚本响应而非真实 provider。

    **调用契约 (与 LLMClient 一致)**:
    - `await fake.complete(prompt, ...)` -> `LLMResponse`
    - `await fake.structured(prompt, schema, ...)` -> `schema` 实例

    **脚本响应 (顺序消费)**:
    - `complete_responses`: `list[str | LLMResponse]`;
      str 会被自动包裹成 LLMResponse (usage=0, finish_reason="stop")
    - `structured_responses`: `list[BaseModel | dict]`;
      dict 会走 `target_schema.model_validate(dict)`

    脚本耗尽时 raise `IndexError('FakeLLM 脚本响应已用完')`。
    """

    def __init__(
        self,
        complete_responses: list[str | LLMResponse] | None = None,
        structured_responses: list[BaseModel | dict[str, Any]] | None = None,
        default_model: str = "fake-llm",
    ) -> None:
        self._complete_queue: list[str | LLMResponse] = list(complete_responses or [])
        self._structured_queue: list[BaseModel | dict[str, Any]] = list(
            structured_responses or []
        )
        self._default_model = default_model
        self.calls: list[FakeCall] = []

    async def complete(
        self,
        prompt: str,
        *,
        model: str | None = None,
        max_tokens: int = 2000,
        timeout_s: int = 60,  # noqa: ARG002 (兼容 LLMClient 签名)
        pass_name: Literal[
            "pass1", "pass2", "pass4", "qa", "commitment_tracker",
            "contradiction", "fact_extractor", "other",
        ] = "other",
        meeting_id: str | None = None,
        temperature: float = 0.0,  # noqa: ARG002
    ) -> LLMResponse:
        """走脚本响应队列 (顺序消费)。

        队列元素为 str 时: 包裹成 LLMResponse (usage=0, finish_reason="stop", cost=0)。
        队列元素为 LLMResponse 时: 直接返回。
        """
        self.calls.append(
            FakeCall(
                mode="complete",
                prompt=prompt,
                schema_name=None,
                model=model,
                max_tokens=max_tokens,
                pass_name=pass_name,
                meeting_id=meeting_id,
            )
        )
        if not self._complete_queue:
            raise IndexError(
                f"FakeLLM.complete() 脚本响应已用完 (已调用 {len(self.calls)} 次)"
            )
        item = self._complete_queue.pop(0)
        if isinstance(item, LLMResponse):
            return item
        # str -> 包裹
        return LLMResponse(
            text=item,
            usage=LLMUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0),
            finish_reason="stop",
            model=model or self._default_model,
            latency_ms=0,
            cost_usd=0.0,
        )

    async def structured(
        self,
        prompt: str,
        schema: type[_TSchema],
        *,
        model: str | None = None,
        max_tokens: int = 4000,
        timeout_s: int = 60,  # noqa: ARG002
        max_retries: int = 3,  # noqa: ARG002
        pass_name: Literal[
            "pass1", "pass2", "pass4", "qa", "commitment_tracker",
            "contradiction", "fact_extractor", "other",
        ] = "other",
        meeting_id: str | None = None,
        temperature: float = 0.0,  # noqa: ARG002
    ) -> _TSchema:
        """走脚本响应队列 (顺序消费)。

        队列元素为 `schema` 实例时: 直接返回 (类型匹配才通过);
        队列元素为 dict 时: 走 `schema.model_validate(dict)`, 校验失败抛 ValidationError
        (与真实 LLMClient 反哺重试不同, 测试期望脚本已构造合法数据)。
        """
        self.calls.append(
            FakeCall(
                mode="structured",
                prompt=prompt,
                schema_name=schema.__name__,
                model=model,
                max_tokens=max_tokens,
                pass_name=pass_name,
                meeting_id=meeting_id,
            )
        )
        if not self._structured_queue:
            raise IndexError(
                f"FakeLLM.structured() 脚本响应已用完 (已调用 {len(self.calls)} 次)"
            )
        item = self._structured_queue.pop(0)
        if isinstance(item, dict):
            return schema.model_validate(item)
        if isinstance(item, schema):
            return item
        raise TypeError(
            f"FakeLLM.structured() 脚本响应类型不匹配: expected {schema.__name__} or dict, "
            f"got {type(item).__name__}"
        )

    def reset(self) -> None:
        """清空 calls 历史 (脚本响应队列不重填, 需构造时提供)。"""
        self.calls.clear()


__all__ = ["FakeCall", "FakeLLM"]
