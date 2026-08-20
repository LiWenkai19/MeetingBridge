"""
tests/integration/test_pipeline_smoke.py — W1 阶段 F 端到端冒烟测试 (Task 20)
============================================================================

跑通 `run_pipeline(tiny_srt, fake_llm)` 完整数据流, 断言:

- **多说话人分支** (`tiny_srt_multi`): Pass1 → 组装 → Pass2 (chunk-level 遍历) → Pass4;
  meeting_id 稳定, L1 数 = utterance 数, L2 数 <= L1 数, FakeLLM 调用序列符合预期。
- **独白分支** (`tiny_srt_monologue`): 检测 unique speaker == 1 走 fallback_hard_split,
  跳过 Pass1, 直接 Pass2 (每 L2 chunk 一次) + Pass4; FakeLLM.structured 调用数 =
  L2 chunk 数 + 1 (无 Pass1)。
- **Pass4 兜底**: FakeLLM structured 脚本给到 Pass4 时 raise, run_pipeline 应 log.warning
  后返回 placeholder Pass4Result (schema-valid), Pipeline 不 crash。
- **PipelineOutput contract**: extraction / raw / l1_chunks / l2_chunks 四字段齐备,
  MeetingExtraction.pipeline_meta 有 latency + version。

## 设计约束

- 全部走 FakeLLM (纯内存), 无外部网络 / API key 依赖;
- 断言侧重"结构完整 + FakeLLM 调用轨迹符合分支预期", 不校验 LLM 语义质量 (那是评测集
  Task 22+ 的活);
- 每 test 独立构造 FakeLLM 队列 (fixture make_fake_llm), 避免状态污染。

## W1 已知非目标

- 不测 Pass1 confidence < 0.6 兜底分支 (fixture 参数化已就绪, W2 补 test_pipeline_pass1_low_conf);
- 不测 Pass2 chunk 部分失败分支 (Pipeline 单 chunk 失败 skip 逻辑, W2 补);
- 不测超长 raw > 40k char 拒收 (Task 18 fail-fast 契约, 单测 pass1/2/4 层已覆盖)。
"""

from __future__ import annotations


from mb_core import __version__ as _MB_CORE_VERSION
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_core.schemas import Chunk, MeetingExtraction, Pass4Result, RawTranscript
from mb_shared.ids import make_meeting_id, make_utterance_id


# ─── 辅助: 从 SRT 文本预算 meeting_id (与 UploadAdapter.fetch 内部一致: BOM 剥后 hash) ─

def _predict_meeting_id(srt: str) -> str:
    return make_meeting_id(srt.lstrip("﻿"))


# ─── 多说话人主路径: Pass1 → 组装 → Pass2 → Pass4 ─────────────────


async def test_pipeline_multispeaker_happy_path(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture: Pass4Result,
    make_fake_llm,
) -> None:
    """多说话人 SRT: Pass1 分段成功 → Pass2 chunk 遍历 → Pass4 全局摘要。

    tiny_srt_multi = 4 utterance (Alice/Bob/Alice/张三)。Pipeline:
    - to_l1_chunks: 4 条 L1 chunk (每 utterance 一条)
    - unique_speakers=3 (>1) → 走 Pass1 LLM 分支
    - Pass1 return 1 个 Pass1ChunkDraft 覆盖 4 utt → 组装 1 个 L2 chunk
    - Pass2 遍历 1 个 L2 chunk → 1 次 structured call → 合并 decisions/commitments
    - Pass4 单次 structured call → 全局摘要
    - FakeLLM.structured 总调用数: 1 (Pass1) + 1 (Pass2) + 1 (Pass4) = 3
    """
    mid = _predict_meeting_id(tiny_srt_multi)
    n_utt = 4
    utterance_ids = [make_utterance_id(mid, i) for i in range(1, n_utt + 1)]

    pass1_result = pass1_fixture_factory(mid, n_utt)  # confidence=0.85, 不触发兜底
    pass2_result = pass2_fixture_factory(mid, utterance_ids)
    fake = make_fake_llm(structured_responses=[pass1_result, pass2_result, pass4_fixture])

    output = await run_pipeline(raw_text=tiny_srt_multi, llm=fake)

    # 顶层 contract
    assert isinstance(output, PipelineOutput)
    assert isinstance(output.extraction, MeetingExtraction)
    assert isinstance(output.raw, RawTranscript)

    # meeting_id 稳定, 16 hex
    assert output.extraction.meeting_id == mid
    assert len(mid) == 16
    assert output.raw.meeting_id == mid

    # L1 = utterance 数
    assert len(output.raw.utterances) == n_utt
    assert len(output.l1_chunks) == n_utt
    assert all(isinstance(c, Chunk) and c.level == "L1" for c in output.l1_chunks)

    # L2 数 <= L1 数
    assert len(output.l2_chunks) <= len(output.l1_chunks)
    assert len(output.l2_chunks) >= 1
    assert all(c.level == "L2" for c in output.l2_chunks)
    # Pass1 分支 → chunk_source="pass1"
    assert all(c.chunk_source == "pass1" for c in output.l2_chunks)

    # FakeLLM 调用轨迹: Pass1 + Pass2 + Pass4
    assert len(fake.calls) == 3
    call_pass_names = [c.pass_name for c in fake.calls]
    assert call_pass_names == ["pass1", "pass2", "pass4"]

    # 断言 pass_name / schema_name 顺序正确
    assert fake.calls[0].schema_name == "Pass1Result"
    assert fake.calls[1].schema_name == "Pass2Result"
    assert fake.calls[2].schema_name == "Pass4Result"

    # MeetingExtraction 内部结构
    ext = output.extraction
    assert ext.pass1.confidence == 0.85
    assert len(ext.pass2.decisions) == 1
    assert len(ext.pass2.commitments) == 1
    # 身份断言 (review major fix): 断长度 >= 300 无法区分真实 fixture vs placeholder,
    # 必须断内容相等否则 Pass4 静默走 placeholder 时测试全绿。
    assert ext.pass4.meeting_summary == pass4_fixture.meeting_summary
    assert ext.pass4.tldr == pass4_fixture.tldr
    # latency 范围断言 (review minor fix): >=0.0 恒成立无回归价值, 用有界断言让度量退化时红。
    assert 0.0 < ext.pipeline_meta.total_latency_s < 30.0
    assert ext.pipeline_meta.pipeline_version == _MB_CORE_VERSION


# ─── 独白分支: 跳过 Pass1, 走 fallback_hard_split ───────────────


async def test_pipeline_monologue_branch(
    tiny_srt_monologue: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture: Pass4Result,
    make_fake_llm,
) -> None:
    """独白 SRT (unique speaker=1): 运行 Pass1 取标题/日期, L2 走 fallback_hard_split → Pass2 → Pass4。

    tiny_srt_monologue = 4 utt 全 Alice。Pipeline:
    - unique_speakers=1 → 跳过 Pass1, 直接 fallback_hard_split
    - fallback_hard_split 4 短 utt (总 ~60 char) → 通常 1 个 L2 chunk (max_tokens=800 未撑满)
    - Pass2 遍历 L2 chunks → structured 调用数 = len(l2_chunks)
    - Pass4 单次 structured → 全局摘要
    - FakeLLM.structured 总调用数: 0 (Pass1) + N (Pass2, 每 L2 一次) + 1 (Pass4)
    - MeetingExtraction.pass1 是 _build_placeholder_pass1 兜底 (chunks=[], confidence=0.0)
    """
    mid = _predict_meeting_id(tiny_srt_monologue)
    n_utt = 4
    utterance_ids = [make_utterance_id(mid, i) for i in range(1, n_utt + 1)]

    # ADR-009: 独白现在也执行 Pass1，但 L2 仍走 fallback_hard_split。
    # FakeLLM 调用序列: 1 个 pass1 + 1 个 pass2 + 1 个 pass4 = 3
    pass1_result = pass1_fixture_factory(mid, n_utt)
    pass2_result = pass2_fixture_factory(mid, utterance_ids)
    fake = make_fake_llm(structured_responses=[pass1_result, pass2_result, pass4_fixture])

    output = await run_pipeline(raw_text=tiny_srt_monologue, llm=fake)

    # 顶层 contract
    assert output.extraction.meeting_id == mid
    assert len(output.raw.utterances) == n_utt
    assert len(output.l1_chunks) == n_utt

    # 独白: unique speakers = 1
    unique = {u.speaker.display_name for u in output.raw.utterances}
    assert unique == {"Alice"}

    # fallback_hard_split 对 4 短 utt 应产 1 个 L2 chunk (总 token ~30 << max_tokens=800)。
    assert len(output.l2_chunks) == 1
    assert output.l2_chunks[0].chunk_source == "heuristic"

    # FakeLLM 调用序列: pass1 + pass2 + pass4 (ADR-009 独白仍调 Pass1 取标题/日期)
    call_pass_names = [c.pass_name for c in fake.calls]
    assert "pass1" in call_pass_names, "独白分支 ADR-009 应运行 Pass1 (取标题/日期)"
    pass2_calls = [c for c in fake.calls if c.pass_name == "pass2"]
    pass4_calls = [c for c in fake.calls if c.pass_name == "pass4"]
    assert len(pass2_calls) == 1
    assert len(pass4_calls) == 1

    # 身份断言 (review major fix): Pass4 必须真走 fixture 而非静默 placeholder。
    assert output.extraction.pass4.meeting_summary == pass4_fixture.meeting_summary

    # MeetingExtraction.pass1 走真实 Pass1 结果 (独白 ADR-009 运行 Pass1)
    assert output.extraction.pass1.confidence == 0.85


# ─── Pass1 异常兜底: LLM 失败 → to_l2_chunks 启发式 ────────────


async def test_pipeline_pass1_llm_exception_fallback(
    tiny_srt_multi: str,
    make_fake_llm,
) -> None:
    """Pass1 LLM 调用抛异常 → run_pipeline log.warning 后走 to_l2_chunks 启发式兜底,
    Pipeline 不 crash (架构永不 crash 契约)。

    **review minor fix**: W1 pipeline.py 239-244 pipeline.pass1_failed 分支冒烟测试
    未覆盖 → 若 W2 重构让异常冒到顶层, "永不 crash 契约" 退化不会被 smoke 捕获。

    **构造**: structured_responses=[] 全空; Pass1 首次调用 pop 空队列 →
    FakeLLM raise IndexError; Pipeline `pass1_failed` 分支捕获后走 to_l2_chunks。
    Pass2 后续调用亦 IndexError (被 pass2_chunk_failed 静默跳过, decisions/commitments 空);
    Pass4 亦 IndexError → placeholder。整链验证 Pipeline 不 crash。
    """
    mid = _predict_meeting_id(tiny_srt_multi)
    fake = make_fake_llm(structured_responses=[])  # 全空, 每次 structured 都 IndexError

    output = await run_pipeline(raw_text=tiny_srt_multi, llm=fake)

    # Pipeline 未 crash, 拿到 PipelineOutput
    assert isinstance(output, PipelineOutput)
    assert output.extraction.meeting_id == mid

    # Pass1 兜底 → l2_chunks 走 to_l2_chunks, chunk_source="heuristic"
    assert len(output.l2_chunks) >= 1
    assert all(c.chunk_source == "heuristic" for c in output.l2_chunks)

    # MeetingExtraction.pass1 走 placeholder (Pass1 未成功)
    assert output.extraction.pass1.confidence == 0.0
    assert output.extraction.pass1.chunks == []

    # 会议名称兜底: Pass1+Pass4 都失败时, 标题不再落库 "(untitled meeting)"
    assert output.extraction.pass1.title != "(untitled meeting)"
    assert output.extraction.pass1.title  # 非空 (首条 utterance 截断)

    # Pass2 全 chunk 失败 → decisions/commitments 空 (pass2_chunk_failed 静默跳过)
    assert output.extraction.pass2.decisions == []
    assert output.extraction.pass2.commitments == []

    # Pass4 走 placeholder (含 "失败" 关键字)
    assert "失败" in output.extraction.pass4.meeting_summary

    # 调用轨迹: Pass1 首次调用一定发起 (即使抛 IndexError, FakeLLM.calls 已 append)
    call_pass_names = [c.pass_name for c in fake.calls]
    assert call_pass_names[0] == "pass1"


def test_resolve_meeting_title_fallback(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass4_fixture: Pass4Result,
) -> None:
    """会议名称兜底: Pass1 占位时用 Pass4 tldr[0] / 首条 utterance 替代 "(untitled meeting)"。

    直接单测 _resolve_meeting_title (纯函数), 覆盖:
    1. Pass1 成功 → 保留 Pass1 标题;
    2. Pass1 占位 + Pass4 成功 → 用 Pass4 首条 TL;DR;
    3. Pass1 占位 + Pass4 失败 → 首条 utterance 截断 (非空, 非占位串)。
    """
    from mb_core.ingest.upload import UploadAdapter
    from mb_core.pipeline import _resolve_meeting_title

    raw = UploadAdapter(raw_text=tiny_srt_multi).fetch()
    pass1_ok = pass1_fixture_factory(raw.meeting_id, 4)  # title="测试会议"

    # 1. Pass1 成功 → 保留 Pass1 标题
    assert (
        _resolve_meeting_title(pass1_ok, pass4_fixture, raw, pass4_succeeded=True)
        == "测试会议"
    )

    # 2. Pass1 占位 + Pass4 成功 → 用 Pass4 首条 TL;DR
    pass1_placeholder = pass1_ok.model_copy(update={"title": "(untitled meeting)"})
    assert (
        _resolve_meeting_title(
            pass1_placeholder, pass4_fixture, raw, pass4_succeeded=True
        )
        == pass4_fixture.tldr[0]
    )

    # 3. Pass1 占位 + Pass4 失败 → 首条 utterance 截断 (非空, 非占位串)
    fallback = _resolve_meeting_title(
        pass1_placeholder, pass4_fixture, raw, pass4_succeeded=False
    )
    assert fallback and fallback != "(untitled meeting)"


# ─── Pass4 兜底: LLM 异常 → placeholder Pass4Result ────────────


async def test_pipeline_pass4_fallback_on_llm_error(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    make_fake_llm,
) -> None:
    """Pass4 LLM 调用失败 → run_pipeline log.warning 后返回 placeholder Pass4Result。

    脚本给 Pass1/Pass2 合法数据, Pass4 位置故意留空 → FakeLLM.structured() 队列耗尽
    raise IndexError → _run_pass4_safe 捕获返回 placeholder (meeting_summary >= 300 char
    schema-valid)。断言 Pipeline 不 crash + placeholder tldr[0] 含 "失败" 关键字。
    """
    mid = _predict_meeting_id(tiny_srt_multi)
    n_utt = 4
    utterance_ids = [make_utterance_id(mid, i) for i in range(1, n_utt + 1)]

    pass1_result = pass1_fixture_factory(mid, n_utt)
    pass2_result = pass2_fixture_factory(mid, utterance_ids)
    # 故意不给 Pass4 响应, 第 3 次 structured() 会 IndexError
    fake = make_fake_llm(structured_responses=[pass1_result, pass2_result])

    output = await run_pipeline(raw_text=tiny_srt_multi, llm=fake)

    # Pipeline 未 crash, 拿到 PipelineOutput
    assert isinstance(output, PipelineOutput)

    # Pass4 走 placeholder (schema-valid, meeting_summary >= 300 char)
    pass4 = output.extraction.pass4
    assert isinstance(pass4, Pass4Result)
    assert len(pass4.meeting_summary) >= 300
    # placeholder 里明写"失败"关键字 (与 pipeline.py._PASS4_PLACEHOLDER_SUMMARY 对齐)
    assert "失败" in pass4.meeting_summary
    assert len(pass4.tldr) == 3
    assert any("失败" in item or "fallback" in item.lower() for item in pass4.tldr)

    # 已消费的 structured 调用: Pass1 + Pass2 + Pass4 (Pass4 抛出但仍记录 call)
    call_pass_names = [c.pass_name for c in fake.calls]
    assert call_pass_names == ["pass1", "pass2", "pass4"]

    # Pass1/Pass2 结果仍然正常 (未被 Pass4 失败牵连)
    assert output.extraction.pass1.confidence == 0.85
    assert len(output.extraction.pass2.decisions) == 1
    assert len(output.extraction.pass2.commitments) == 1


# ─── meeting_id 稳定性 (幂等) ──────────────────────────────────


async def test_pipeline_meeting_id_stable_across_runs(
    tiny_srt_multi: str,
    pass1_fixture_factory,
    pass2_fixture_factory,
    pass4_fixture: Pass4Result,
    make_fake_llm,
) -> None:
    """同一 raw_text 两次 run_pipeline → meeting_id 完全一致 (blake3 canonical 保证幂等)。

    Storage 层 (Task 21+) 依赖此不变量避免重复入库。
    """
    mid = _predict_meeting_id(tiny_srt_multi)
    n_utt = 4
    utterance_ids = [make_utterance_id(mid, i) for i in range(1, n_utt + 1)]

    # 两个独立 FakeLLM 实例, 避免状态共享
    fake1 = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(mid, n_utt),
            pass2_fixture_factory(mid, utterance_ids),
            pass4_fixture,
        ]
    )
    fake2 = make_fake_llm(
        structured_responses=[
            pass1_fixture_factory(mid, n_utt),
            pass2_fixture_factory(mid, utterance_ids),
            pass4_fixture,
        ]
    )

    out1 = await run_pipeline(raw_text=tiny_srt_multi, llm=fake1)
    out2 = await run_pipeline(raw_text=tiny_srt_multi, llm=fake2)

    assert out1.extraction.meeting_id == out2.extraction.meeting_id
    # utterance_id 序列也稳定 (blake3(mid) + zero-pad seq)
    uids1 = [u.utterance_id for u in out1.raw.utterances]
    uids2 = [u.utterance_id for u in out2.raw.utterances]
    assert uids1 == uids2
