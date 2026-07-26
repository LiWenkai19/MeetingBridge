"""
tests/conftest.py — MeetingBridge W1 pytest fixtures
======================================================

提供跨 test 复用的 fixtures:

- `tiny_srt_multi`: 多说话人小 SRT 字符串 (走 Pass1 分支)
- `tiny_srt_monologue`: 单说话人 SRT 字符串 (走 fallback_hard_split 分支)
- `make_fake_llm`: FakeLLM factory, 接受 scripted responses 生成实例
- `pass1_fixture` / `pass2_fixture` / `pass4_fixture`: scripted Pydantic 实例, 供 FakeLLM 消费
- `test_settings`: pytest-scoped Settings, data_root 指向 tmp_path 避免污染真实数据目录

Task 19 (W1 冒烟测试骨架); Task 20 端到端测试消费这些 fixtures。

## W1 已知边界

- pytest-asyncio 依赖已在 Task 5 root pyproject 声明 (`pytest-asyncio>=0.24,<1.0`)
- 需 `asyncio_mode = "auto"` 让 `async def test_*` 自动跑 (通过 pytest.ini 或 pyproject 配)
- fixtures 不涉及真实 LLM/httpx 调用 (纯 FakeLLM), 可离线跑
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from mb_core.schemas import (
    AgendaItem,
    Decision,
    CommitmentDraft,
    Pass1ChunkDraft,
    Pass1Result,
    Pass2Result,
    Pass4Result,
    Participant,
)
from mb_llm.testing import FakeLLM
from mb_shared.ids import make_commitment_id, make_decision_id, make_meeting_id, make_utterance_id


# ─── SRT 文本 fixtures ──────────────────────────────────────────

_TINY_SRT_MULTI = """\
1
00:00:00,000 --> 00:00:03,000
Alice: 大家好, 今天讨论 API 升级方案。

2
00:00:03,500 --> 00:00:07,000
Bob: 我同意, 建议从 v1 迁到 v2。

3
00:00:07,500 --> 00:00:10,000
Alice: 好, 张三下周三前提交测试报告。

4
00:00:10,500 --> 00:00:13,000
张三: 收到, 我负责。
"""

_TINY_SRT_MONOLOGUE = """\
1
00:00:00,000 --> 00:00:03,000
Alice: 今天我一个人做技术分享。

2
00:00:03,500 --> 00:00:07,000
Alice: 首先讲讲我们的架构演进。

3
00:00:07,500 --> 00:00:10,000
Alice: 从单体到微服务的三个阶段。

4
00:00:10,500 --> 00:00:13,000
Alice: 每个阶段都有关键决策点。
"""


@pytest.fixture
def tiny_srt_multi() -> str:
    """4 utterance 多说话人 (Alice/Bob/张三) SRT, 走 Pass1 LLM 分支。"""
    return _TINY_SRT_MULTI


@pytest.fixture
def tiny_srt_monologue() -> str:
    """4 utterance 单说话人 (Alice) SRT, 走 fallback_hard_split 分支。"""
    return _TINY_SRT_MONOLOGUE


# ─── Pass Result fixtures (scripted for FakeLLM) ────────────────


def _make_pass1_fixture(
    meeting_id: str,
    n_utterances: int,
    *,
    confidence: float = 0.85,
) -> Pass1Result:
    """构造合法的 Pass1Result (含 1 个 Pass1ChunkDraft 覆盖全部 utterances)。

    **前置条件**: n_utterances >= 2 (Pass1ChunkDraft.utterance_ids min_length=2 schema 约束)。
    **confidence 参数化**: default 0.85 >= 0.6 (Pipeline 走 Pass1 结果分支);
    传 confidence=0.3 可造出低置信 Pass1Result 测试 Pipeline `pass1_low_confidence` fallback 分支
    (架构 §4.3 line 281-283, pipeline.py `_PASS1_CONFIDENCE_THRESHOLD`)。
    """
    if n_utterances < 2:
        raise ValueError(
            f"_make_pass1_fixture 需 n_utterances >= 2 (Pass1ChunkDraft schema 约束), 收到 {n_utterances}"
        )
    utterance_ids = [make_utterance_id(meeting_id, i) for i in range(1, n_utterances + 1)]
    chunk_id = f"{meeting_id}#L2#00001"
    return Pass1Result(
        meeting_id=meeting_id,
        title="测试会议",
        meeting_date=None,
        meeting_date_expression=None,
        participants=[
            Participant(name="Alice", role="主持人"),
            Participant(name="Bob"),
            Participant(name="张三"),
        ],
        agenda=[AgendaItem(topic="API 升级", chunk_ids=[chunk_id])],
        chunks=[
            Pass1ChunkDraft(
                chunk_id=chunk_id,
                level="L2",
                utterance_ids=utterance_ids,
                topic="API 升级讨论",
            )
        ],
        language="zh",
        confidence=confidence,
    )


def _make_pass2_fixture(meeting_id: str, utterance_ids: list[str]) -> Pass2Result:
    """构造合法的 Pass2Result (1 decision + 1 commitment draft)。

    **前置条件**: len(utterance_ids) >= 3 (硬编码切片 [:2] + [2])。
    <3 条 IndexError 排障成本高, 显式 raise ValueError 让契约违反更清晰。
    """
    if len(utterance_ids) < 3:
        raise ValueError(
            f"_make_pass2_fixture 需 utterance_ids 至少 3 条 (硬编码切片 [:2]+[2]), 收到 {len(utterance_ids)}"
        )
    return Pass2Result(
        decisions=[
            Decision(
                id=make_decision_id(meeting_id, 1),
                statement="从 API v1 迁移到 v2",
                decision_type="technical",
                made_by=["Alice", "Bob"],
                utterance_ids=utterance_ids[:2],
                quote="Alice 提议, Bob 同意",
                confidence=0.9,
            )
        ],
        commitments=[
            CommitmentDraft(
                id=make_commitment_id(meeting_id, 1),
                owner="张三",
                action="提交测试报告",
                deadline=None,
                deadline_expression="下周三前",
                utterance_ids=[utterance_ids[2]],
                quote="张三下周三前提交测试报告",
                confidence=0.85,
            )
        ],
    )


def _make_pass4_fixture() -> Pass4Result:
    """构造合法的 Pass4Result (meeting_summary >= 300 char + tldr 3 条)。

    **critical**: Pass4Result.meeting_summary schema `min_length=300`, 构造时 Pydantic
    立即校验; 字符串必须 >= 300 char 否则 fixture 阶段就 ValidationError, Task 20 端到端
    冒烟测试根本跑不起来。此处按 400+ char 留缓冲 (与 pipeline.py `_PASS4_PLACEHOLDER_SUMMARY`
    对齐)。
    """
    summary = (
        "本次会议主要讨论了 API 升级方案。Alice 作为主持人开场, 明确本次会议目标是"
        "确定从 API v1 迁移到 v2 的技术路径。Bob 从技术角度分析了迁移的必要性, "
        "包括性能提升 30%、开发效率翻倍、以及与新架构的兼容性。经过讨论, 会议达成"
        "共识: 采用分阶段迁移策略, 优先保证核心业务无缝切换。张三作为技术负责人, "
        "承诺在下周三前完成完整的测试报告, 覆盖单元测试、集成测试、性能测试三个维度。"
        "会议末尾, 各方就迁移时间表达成一致, 预计在两周内完成全量切换。"
        "议程回顾: 首先梳理 v1 现存痛点 (兼容性问题、性能瓶颈、维护成本高), "
        "接着评审 v2 设计草案 (新 schema、鉴权流程重构、错误码统一), "
        "最后确认迁移风险与回滚预案 (灰度发布、数据双写、监控告警)。"
        "会后各方将各自跟进承诺项, 下周例会同步进展。"
    )
    # 构造期自检 (fail-fast, 早于 Pydantic 校验), 便于 fixture 维护者直观定位。
    assert len(summary) >= 300, f"Pass4 fixture summary {len(summary)} < 300 char (schema 硬约束)"
    return Pass4Result(
        meeting_summary=summary,
        tldr=[
            "决议: 从 API v1 迁移到 v2, 采用分阶段策略确保核心业务不中断。",
            "承诺: 张三下周三前提交测试报告 (单元/集成/性能三维度覆盖)。",
            "时间表: 两周内完成全量迁移, 与新架构兼容并提升 30% 性能。",
        ],
    )


@pytest.fixture
def pass1_fixture_factory() -> Callable[..., Pass1Result]:
    """factory 生成 Pass1Result, 参数 meeting_id + n_utterances (>= 2), keyword confidence。

    用法: `pass1_fixture_factory(mid, 4)` (default confidence=0.85);
    低置信分支测试: `pass1_fixture_factory(mid, 4, confidence=0.3)`。
    """
    return _make_pass1_fixture


@pytest.fixture
def pass2_fixture_factory() -> Callable[[str, list[str]], Pass2Result]:
    """factory 生成 Pass2Result, 参数 meeting_id + utterance_ids。"""
    return _make_pass2_fixture


@pytest.fixture
def pass4_fixture() -> Pass4Result:
    """预构造的 Pass4Result (通用, 不依赖 meeting_id)。"""
    return _make_pass4_fixture()


# ─── FakeLLM factory ────────────────────────────────────────────


@pytest.fixture
def make_fake_llm() -> Callable[..., FakeLLM]:
    """factory: `make_fake_llm(structured_responses=[...])` → FakeLLM。

    scripted_responses 顺序消费; 详见 mb_llm.testing.FakeLLM。
    """

    def _factory(
        structured_responses: list[Any] | None = None,
        complete_responses: list[Any] | None = None,
    ) -> FakeLLM:
        return FakeLLM(
            structured_responses=structured_responses or [],
            complete_responses=complete_responses or [],
        )

    return _factory


# ─── Test Settings (data_root → tmp_path) ──────────────────────


@pytest.fixture
def test_settings(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """pytest fixture: Settings 单例, data_root → tmp_path 避免污染真实目录。

    需在 test 内先调 `get_settings.cache_clear()` 强制重载 (或用此 fixture 前 monkeypatch env)。
    W1 用 monkeypatch.setenv 走 pydantic-settings env_file → env 优先级, 让 Settings 首次
    构造时读到 tmp_path。

    **W1 边界**: 若 test 里已提前调 `get_settings()` (lru_cache 单例), 本 fixture 需要
    先 cache_clear。测试代码需注意先请 fixture 再调 get_settings。
    """
    from mb_shared.config import get_settings

    # monkeypatch 环境变量, 让 Settings 首次构造时读到 tmp_path
    monkeypatch.setenv("MB_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("MB_ENV", "local")
    monkeypatch.setenv("MB_LOG_LEVEL", "INFO")
    # LLM/Embedding key 留空 (测试用 FakeLLM, 无真实调用)
    monkeypatch.setenv("MB_DEEPSEEK_API_KEY", "")
    monkeypatch.setenv("MB_SILICONFLOW_API_KEY", "")

    # 清 lru_cache 强制重新加载
    get_settings.cache_clear()
    settings = get_settings()
    yield settings
    # 收尾: 再次 clear 避免跨 test 污染
    get_settings.cache_clear()


# ─── Meeting ID helper ─────────────────────────────────────────


@pytest.fixture
def make_meeting_id_helper() -> Callable[[str], str]:
    """factory: `make_meeting_id_helper(text)` → 16 hex mid; 与 UploadAdapter 内部一致。

    但注意: 若 test 通过 UploadAdapter 走完整路径, adapter 内部会剥 BOM 后 hash;
    测试若手动预算 meeting_id 应剥 BOM 后再 hash。
    """
    def _factory(text: str) -> str:
        return make_meeting_id(text.lstrip("﻿"))
    return _factory
