"""
mb_core.ingest.mock — MockAdapter (从本地 fixture 读转写, 走 UploadAdapter 复用)
=============================================================================

架构 §4.1 line 209: `MockAdapter` 从 `evals/datasets/golden_meetings/*/transcript.txt`
读取, 提供测试/评测的稳定输入源。

## 契约

- **实现 IngestionAdapter Protocol** (Task 9): source_platform="mock" + fetch()
- **委托给 UploadAdapter**: 读文件后走 `UploadAdapter(raw_text).fetch()`,
  复用解析 + Provenance + degradations 计算, 保证 Mock 与生产 Upload 行为一致
- **source_platform="mock"**: 覆盖 UploadAdapter 的 "upload", 便于日志/评测按 source 区分

## 使用

```python
from pathlib import Path
from mb_core.ingest.mock import MockAdapter

adapter = MockAdapter(fixture_path=Path("evals/datasets/golden_meetings/001/transcript.txt"))
transcript = adapter.fetch()
```

## 错误

- 文件不存在: raise `FileNotFoundError` (Python stdlib, 不用 IngestionRejectedError,
  因这是 mis-usage 而非解析失败)
- 文件读取失败 (权限 / 编码): raise `OSError` / `UnicodeDecodeError`
- 解析失败 (utterances 空): `UploadAdapter` 层抛 `IngestionRejectedError`, 透传
"""

from __future__ import annotations

from pathlib import Path

from mb_core.ingest.upload import UploadAdapter
from mb_core.schemas import RawTranscript


class MockAdapter:
    """从本地 fixture 文件读转写, 复用 UploadAdapter 解析逻辑。

    **实现 IngestionAdapter Protocol** (duck typing, 不显式继承)。

    **单例语义**: 每个 fixture 一个实例; 生产不用, 只在测试/评测调用。

    **fetched_at 差异**: 每次 fetch() 生成新 fetched_at (当前时刻);
    若测试需要确定性时间戳, 应 monkeypatch datetime.now 或走 conftest fixture。
    """

    source_platform: str = "mock"

    def __init__(self, fixture_path: str | Path, encoding: str = "utf-8") -> None:
        """构造 MockAdapter。

        - `fixture_path`: 本地转写文件路径 (通常在 `evals/datasets/golden_meetings/*/`);
          支持 str 或 Path。
        - `encoding`: 文件编码, 默认 UTF-8; 若 fixture 是 GBK 等其他编码可调整。
        """
        self._fixture_path = Path(fixture_path)
        self._encoding = encoding

    def fetch(self) -> RawTranscript:
        """读文件 → 委托 UploadAdapter → 覆盖 source_platform 为 "mock"。

        与 UploadAdapter.fetch() 行为一致 (含 BOM 剥离/detect_format/parse_*/组装),
        差别仅在 `SourceInfo.platform = "mock"` 便于评测/日志区分。

        **external_id 语义**: 存 fixture 相对文件名 (通过 `Path.as_posix()` 保证跨平台
        一致的正斜杠), 而非绝对路径 —— 避免:
        - 长绝对路径 (pytest tmp_path / 深嵌套) 超 SourceInfo.external_id max_length=256
        - Windows 反斜杠 vs Linux 正斜杠导致同 fixture 在不同平台 external_id 不同
          (影响评测 dashboard 的 dedup / grouping)

        **SourceInfo 覆盖策略**: 用 `model_copy(update=...)` 只改 platform + external_id,
        其他字段 (adapter_version / fetched_at / raw_payload_ref) 自动 carry-over,
        未来 SourceInfo 加字段时 MockAdapter 零改动。

        错误:
        - `FileNotFoundError`: fixture_path 不存在
        - `UnicodeDecodeError` / `OSError`: 文件读取失败
        - `IngestionRejectedError`: UploadAdapter 解析失败 (透传)
        """
        raw_text = self._fixture_path.read_text(encoding=self._encoding)
        # 委托 UploadAdapter, 获得完整 RawTranscript (utterances/provenance/degradations/metrics)
        transcript = UploadAdapter(raw_text=raw_text).fetch()
        # 覆盖 SourceInfo.platform = "mock" + external_id;
        # external_id 用 fixture 文件名 (POSIX 正斜杠) 保证跨平台稳定 + 不超 max_length=256
        return transcript.model_copy(
            update={
                "source": transcript.source.model_copy(
                    update={
                        "platform": self.source_platform,
                        "external_id": self._fixture_path.name,
                    }
                )
            }
        )


__all__ = ["MockAdapter"]
