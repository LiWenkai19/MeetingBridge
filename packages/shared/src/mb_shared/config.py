"""
mb_shared.config — MeetingBridge 全局配置单例
=============================================

架构文档 §4.8 line 465 权威: 用 pydantic-settings v2, 支持 `.env.local` / `.env.demo`
两环境, 不做 dev/demo/local 三环境。

## 前缀契约 (Task 0 已冻结在 .env.example)

所有环境变量统一 `MB_` 前缀; `.env.example` 顶部已明说。

## 数据根目录护栏 (架构 §4.1 line 227)

启动时校验 `data_root` 不在 OneDrive / 坚果云 / iCloud 等云盘同步路径下,
否则拒绝启动 (架构原话: "SQLite 云盘同步锁库")。

## 使用方式

```python
from mb_shared.config import get_settings

settings = get_settings()  # 单例, 首次调用加载 .env.local (若存在) 或 .env.demo
print(settings.data_root)
```

进程内 lru_cache 缓存 (线程/异步安全: 只读对象, 无 mutation)。
测试可通过 `get_settings.cache_clear()` + monkeypatch env vars 重新加载。
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# 项目根目录 (绝对路径, 避免 pydantic-settings 按 CWD 相对解析 .env 文件)。
# 层级: packages/shared/src/mb_shared/config.py → parents[4] = meetingbridge/
_PROJECT_ROOT = Path(__file__).resolve().parents[4]


# 云盘同步路径的启发式黑名单 (架构 §4.1 line 227 明确要挡这些)。
# 用正则 (case-insensitive) 而非精确路径匹配, 兼容不同 Windows 用户名 / 盘符。
_CLOUD_SYNC_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"onedrive", re.IGNORECASE),
    re.compile(r"nutstore|坚果云", re.IGNORECASE),
    re.compile(r"icloud", re.IGNORECASE),
    re.compile(r"dropbox", re.IGNORECASE),
    re.compile(r"google.?drive", re.IGNORECASE),
    re.compile(r"baidunetdisk|百度网盘", re.IGNORECASE),
    re.compile(r"weiyun|腾讯微云", re.IGNORECASE),
)


class Settings(BaseSettings):
    """MeetingBridge 全局配置。

    加载顺序 (pydantic-settings v2 语义: env_file 元组**后者覆盖前者**):
    1. 模型字段的 default 兜底
    2. `.env.demo` (演示环境 fallback,先加载)
    3. `.env.local` (开发环境,后加载覆盖 demo)
    4. 环境变量 (`MB_*`, 最高优先级)

    因此 `.env.local` 里的值优先于 `.env.demo`, 与直觉一致。

    **字段命名契约** (`.env.example` Task 0 冻结):
    - 所有环境变量 `MB_` 前缀 (env_prefix="MB_")
    - 字段名 lower_snake_case, 环境变量 upper snake_case (`data_root` <-> `MB_DATA_ROOT`)
    """

    model_config = SettingsConfigDict(
        env_prefix="MB_",
        # 用绝对路径, 避免从 packages/shared 子目录或 site-packages 启动时相对解析失败
        env_file=(_PROJECT_ROOT / ".env.demo", _PROJECT_ROOT / ".env.local"),
        env_file_encoding="utf-8",
        extra="ignore",  # 允许 .env 里放其他工具的变量, 不 crash
        case_sensitive=False,
    )

    # ── 环境 ────────────────────────────────────────────────────
    env: Literal["local", "demo"] = Field(default="local")
    log_level: Literal["DEBUG", "INFO", "WARN", "ERROR"] = Field(default="INFO")

    # ── 数据根目录 (架构 §4.1 line 227 硬约束) ───────────────────
    # 默认 D:\meetingbridge-data (D 盘规则, CLAUDE.md 全局偏好);
    # 启动时校验不在云盘同步路径下, 且父目录存在。
    data_root: Path = Field(default=Path("D:/meetingbridge-data"))

    # ── LLM Provider (W1 只对接 DeepSeek) ────────────────────────
    llm_provider: Literal["deepseek", "openai", "anthropic"] = Field(default="deepseek")
    # W1 允许空 key 跑 FakeLLM 单测;真实调用时 provider client 层会 fail-fast。
    deepseek_api_key: str = Field(default="")
    deepseek_base_url: str = Field(default="https://api.deepseek.com")
    deepseek_model: str = Field(default="deepseek-chat")
    # LLMClient.structured() 的 response_format 策略开关。
    # W1 默认 False (走 json_object + Pydantic 反哺重试), 因 DeepSeek 对 json_schema
    # strict 支持不完整; 阶段二切 OpenAI/Anthropic 时可置 True 走严格模式。
    deepseek_use_json_schema_strict: bool = Field(default=False)

    # ── Embedding Provider (W1 SiliconFlow API) ──────────────────
    embedding_provider: Literal["siliconflow", "bge_local"] = Field(default="siliconflow")
    siliconflow_api_key: str = Field(default="")
    siliconflow_base_url: str = Field(default="https://api.siliconflow.cn/v1")
    siliconflow_embed_model: str = Field(default="BAAI/bge-m3")

    # ── 成本 guardrail (架构 §4.3 line 284) ──────────────────────
    monthly_budget_usd: float = Field(default=20.0, ge=0.0)

    # ── 时间语义 (ADR-009) ──────────────────────────────────────
    # 未带精确时区的会议日期/deadline 语义按此 IANA timezone 解释；Web ingest 将其
    # 显式传给 Pipeline 并随会议持久化，避免后续修改全局设置改变历史结果。
    default_meeting_timezone: str = Field(default="Asia/Shanghai")

    # ── 校验器 ────────────────────────────────────────────────────
    @field_validator("data_root", mode="after")
    @classmethod
    def _check_data_root_not_on_cloud_sync(cls, v: Path) -> Path:
        """架构 §4.1 line 227: SQLite 云盘同步锁库, 启动时拒绝在云盘路径下运行。

        校验 data_root 的字符串表示不含云盘同步目录关键词 (OneDrive / 坚果云 /
        iCloud / Dropbox / Google Drive / 百度网盘 / 腾讯微云)。
        路径不需要存在 (第一次运行会被创建), 只检字符串。
        """
        path_str = str(v)
        for pattern in _CLOUD_SYNC_PATH_PATTERNS:
            if pattern.search(path_str):
                raise ValueError(
                    f"data_root={v!r} 落在云盘同步路径下 (匹配 {pattern.pattern!r}), "
                    f"会导致 SQLite/ChromaDB 文件锁冲突。请改用非同步的本地路径 "
                    f"(推荐 D:\\meetingbridge-data)。"
                )
        return v

    @field_validator("default_meeting_timezone", mode="after")
    @classmethod
    def _check_default_meeting_timezone(cls, v: str) -> str:
        """ADR-009: 默认会议时区必须是可解析的 IANA timezone。"""
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"default_meeting_timezone={v!r} 不是有效 IANA timezone"
            ) from exc
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内 Settings 单例。

    首次调用加载 .env 文件 + 环境变量; 后续调用返回同一对象 (lru_cache)。
    测试重置: `get_settings.cache_clear()`。
    """
    return Settings()


__all__ = ["Settings", "get_settings"]
