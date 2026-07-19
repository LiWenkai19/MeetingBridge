"""
mb_shared.logging — structlog 配置
==================================

架构文档 §4.8 line 467-470 权威:
- structlog 24.4 JSON 输出到 `{data_root}/logs/{env}/{date}.jsonl`
- INFO 级默认对 chunk 文本做 hash 脱敏 (架构 line 469)
- DEBUG 级才落原文

## 使用方式

```python
from mb_shared.logging import setup_logging
from mb_shared.config import get_settings

setup_logging(get_settings())
import structlog
log = structlog.get_logger()
log.info("meeting.ingested", meeting_id="a1b2...", text="会议内容...")
# INFO 级: {"event": "meeting.ingested", "meeting_id": "a1b2...", "text": "sha256:xxxx..."}
# DEBUG 级: {"event": "meeting.ingested", "meeting_id": "a1b2...", "text": "会议内容..."}
```

## 脱敏策略

架构 §4.8 line 481 声明"INFO 级默认脱敏"。本模块的 processor:
- 检查 event_dict 里 key 名匹配敏感字段模式 (text/content/quote/answer_md/...) 的值
- **DEBUG 级**: 保留原文 (用于本地开发排障)
- **INFO 及以上级别** (含 WARNING/ERROR/CRITICAL): 用 `sha256(text)[:16]` 替换为 `"sha256:<hex>"` 字符串

被脱敏的字段名白名单可扩展 (`_SENSITIVE_FIELD_NAMES`), 未来 Pass 输出加字段时同步。

## W1 已知边界 (阶段二再扩)

1. **date 在启动时确定,长跑进程跨 UTC 午夜后不切换文件**;
   若长跑演示跨过 00:00 UTC,日志继续写入前一日文件。阶段二可接
   `TimedRotatingFileHandler` 或 emit 前重算 date 修复。
2. **仅顶层 event_dict keys 参与脱敏**;调用方必须把敏感文本作为顶层 kwargs
   (`log.info("x", text=...)`) 而非嵌套 dict (`log.info("x", payload={"text": ...})`),
   否则原文会逃逸。阶段二可加递归遍历。
3. **仅正文类字段脱敏,人名字段视为非敏感** (Participant.name, Commitment.owner 等未在白名单);
   W1 Demo 用脱敏 fixture 演示无 PII 泄露风险,阶段二对企业客户需扩展。
4. **测试环境应 monkeypatch `settings.data_root` 为 tmp_path** 后再调用 setup_logging,
   避免污染真实 `D:\\meetingbridge-data\\logs\\` 目录 + CI 多机跑锁文件冲突。
"""

from __future__ import annotations

import hashlib
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import structlog
from structlog.typing import EventDict, WrappedLogger

if TYPE_CHECKING:
    from mb_shared.config import Settings


# 敏感字段名 (INFO 级脱敏, DEBUG 级原文)。key 名匹配任何一个都会被 hash。
# 未来 Pass 输出加新字段 (例如 pass1_prompt / decision_statement) 需同步扩展。
_SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset({
    "text",
    "text_original",
    "content",
    "quote",
    "statement",
    "action",
    "answer_md",
    "snippet",
    "meeting_summary",
    "reasoning",
    "prompt",
    "response",
})


def _hash_text(text: str) -> str:
    """把敏感文本替换为 sha256:<16 hex> 字符串。

    不用 blake3 (mb_shared.ids) —— 避免 logging 层依赖 ids 层, 减少循环风险;
    sha256 是 Python stdlib,零依赖。16 hex chars = 64 bit 熵, 日志溯源足够。
    """
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"sha256:{digest}"


def _redact_sensitive_fields(
    _logger: WrappedLogger,
    method_name: str,
    event_dict: EventDict,
) -> EventDict:
    """架构 §4.8 line 469: INFO 级默认对 chunk 文本做 hash 脱敏。

    - `method_name`: structlog 提供的方法名, **恒为 lowercase**
      (`"debug"` / `"info"` / `"warning"` / `"error"` / `"critical"`),
      与 stdlib logging.WARN 别名无关 (WARN 是 WARNING 的兼容别名, 落到 record 后仍是 warning)。
    - DEBUG 级完全跳过, 原文保留 (本地开发排障)。
    - INFO 及以上级别 (含 WARNING/ERROR/CRITICAL): 遍历 event_dict, 命中
      `_SENSITIVE_FIELD_NAMES` 的顶层 key 且值为 str, 替换为 sha256 hash。
      **限制**: 只扫顶层 key, 嵌套 dict 不递归 (模块 docstring 已声明)。
    """
    if method_name == "debug":
        return event_dict
    for key in list(event_dict.keys()):
        if key in _SENSITIVE_FIELD_NAMES:
            value = event_dict[key]
            if isinstance(value, str):
                event_dict[key] = _hash_text(value)
    return event_dict


def _get_log_file_path(data_root: Path, env: str) -> Path:
    """架构 §4.8 line 468 路径规则: `{data_root}/logs/{env}/{date}.jsonl`。"""
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return data_root / "logs" / env / f"{date_str}.jsonl"


def setup_logging(settings: Settings | None = None) -> None:
    """初始化 structlog + stdlib logging。

    - `settings`: 若传入,从中读取 `env`, `log_level`, `data_root`;
      不传则调用 `get_settings()` 加载。W1 允许两种用法。

    行为:
    - 日志文件路径: `{data_root}/logs/{env}/{date}.jsonl` (架构 §4.8 line 468)
    - 目录自动创建 (mkdir parents=True, exist_ok=True)
    - stdlib logging 也走同一处理链 (第三方库 (openai/chromadb) 的日志一起入文件)
    - stdout 只显示 log_level 及以上, 用 ConsoleRenderer (dev 友好)
    - 文件永远 JSON, 便于 pandas 读 (架构 §4.8 line 470 debug 面板)

    可重复调用: structlog.configure 是幂等的; 但请避免在测试里多次调用不同 settings。
    """
    # 延迟 import 避免循环 (config.py 不 import logging.py)
    if settings is None:
        from mb_shared.config import get_settings
        settings = get_settings()

    log_level_int = getattr(logging, settings.log_level, logging.INFO)

    # 确保日志目录存在 (架构 §4.8 line 468)
    log_file = _get_log_file_path(settings.data_root, settings.env)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    # structlog 的 shared processors: 先加时间戳/level, 再脱敏 (INFO+), 最后 render
    shared_processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _redact_sensitive_fields,
    ]

    # 文件 handler: JSON renderer
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(log_level_int)
    file_handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            processor=structlog.processors.JSONRenderer(),
            foreign_pre_chain=cast(Any, shared_processors),
        )
    )

    # stdout handler: ConsoleRenderer (dev 彩色友好)
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(log_level_int)
    stdout_handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            processor=structlog.dev.ConsoleRenderer(colors=False),
            foreign_pre_chain=cast(Any, shared_processors),
        )
    )

    root_logger = logging.getLogger()
    # 清掉已有 handlers 防止重复挂载 (setup_logging 被多次调用时)
    for h in root_logger.handlers[:]:
        root_logger.removeHandler(h)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(stdout_handler)
    root_logger.setLevel(log_level_int)

    structlog.configure(
        processors=shared_processors + [
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


__all__ = ["setup_logging"]
