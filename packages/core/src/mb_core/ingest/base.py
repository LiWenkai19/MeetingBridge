"""
mb_core.ingest.base — IngestionAdapter Protocol
================================================

架构 §4.1 line 213-219 定义的 Protocol; 是**永久基座 #2**
(架构 §3 TL;DR line 32):

```python
class IngestionAdapter(Protocol):
    @property
    def source_platform(self) -> str: ...
    def fetch(self) -> RawTranscript: ...
```

## 契约 (阶段二不改)

- **`source_platform`**: 静态标签, 例 `'upload'` / `'paste'` / `'mock'` /
  阶段二 `'feishu'` / `'tencent'`。填入 `SourceInfo.platform`。
- **`fetch() -> RawTranscript`**: 单次调用返回归一化后的完整转写。
  - 返回的 `RawTranscript` 已含所有 utterances (unpacked)、provenance、
    degradations 结构化上报、metrics (含 elapsed_ms)。
  - 幂等: 同一 adapter 实例多次调 fetch() 应返回等价 RawTranscript
    (blake3(canonical) 相同 → 相同 meeting_id)。

## 无法解析场景 (ADR-002)

Adapter 若彻底无法解析 raw payload (例: 非文本文件 / 编码错乱 / 空 payload),
必须抛 `IngestionRejectedError`, 不允许返回 utterances=[] 的空 RawTranscript。
这与 RawTranscript.utterances 是 required (非 default_factory=list) 契约一致。

若只是部分解析失败 (例: 12 行时间戳解析失败但内容可读), adapter 应:
1. 保留可解析的 utterances (可能只有部分)
2. 在 RawTranscript.degradations 记录结构化事件
3. 正常返回 RawTranscript

## 阶段二扩展

阶段二加飞书/腾讯 API 对接时:
- 新增 `feishu_adapter.py` / `tencent_adapter.py` 实现同 Protocol
- 不重用当前 Upload adapter 的 stub (契约必然不匹配)
- Pipeline 层通过依赖注入选 adapter, 签名 `fetch() -> RawTranscript` 不变
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from mb_core.schemas import RawTranscript


class IngestionRejectedError(RuntimeError):
    """Adapter 无法解析 raw payload 时抛出 (ADR-002)。

    与 `EmbeddingError` / `LLMCallTrace.error` 一致的顶层业务异常;
    Pipeline 层 catch 后应记录 degradation 并向 UI 返回 "拒收" 提示,
    而不是继续跑空 transcript。

    典型触发场景:
    - 非文本文件 (二进制 / 空 payload)
    - 非文本字符 > 30% (架构 §4.1 line 226 硬规则)
    - 编码检测失败无法解为 UTF-8
    - 全部行都无法匹配任何启发式 (utterances 全空)
    """


@runtime_checkable
class IngestionAdapter(Protocol):
    """架构 §4.1 line 215-218 的 adapter Protocol。

    实现约定 (由 §5.1 RawTranscript schema 强制):
    - `fetch()` 返回的 `RawTranscript.meeting_id` 必须是 blake3(canonical)[:16]
    - `fetch()` 返回的每条 `Utterance.utterance_id` 前缀必须是 `meeting_id + '#'`
      (由 RawTranscript model_validator 兜底)
    - `SourceInfo.platform` 必须等于 `self.source_platform`
    - `SourceInfo.fetched_at` 是 adapter **开始处理 raw payload 的时刻** (UTC)

    **runtime_checkable**: 允许 `isinstance(x, IngestionAdapter)` 检查; 用于
    Pipeline 层的 adapter 注册 / 测试断言 (但 duck typing 优先, 不强制继承)。
    """

    @property
    def source_platform(self) -> str:
        """静态标签, 例 'upload' / 'paste' / 'mock' / 阶段二 'feishu'。"""
        ...

    def fetch(self) -> RawTranscript:
        """摄入并归一化, 返回完整 RawTranscript。

        错误契约:
        - 无法解析: raise `IngestionRejectedError`
        - 部分失败: 记 degradations 后正常返回
        - schema 校验失败 (罕见): 让 Pydantic ValidationError 向外抛
        """
        ...


__all__ = [
    "IngestionAdapter",
    "IngestionRejectedError",
]
