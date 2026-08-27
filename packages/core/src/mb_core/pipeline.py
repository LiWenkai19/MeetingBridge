"""
mb_core.pipeline — MeetingBridge 顶层 Pipeline 编排
=====================================================

架构 §3.1 line 122-158 数据流:
```
raw_text → UploadAdapter.fetch() → RawTranscript
        → Chunker (L1 + L2 / fallback)
        → Pass1 (LLM 分段) → Pass1Result
        → Chunk 组装 (Pass1ChunkDraft → Chunk 完整)
        → Pass2 (LLM 决策+承诺, 每 L2 chunk 一次) → Pass2Result
        → Pass4 (LLM 全局摘要, 单次) → Pass4Result
        → PipelineOutput (MeetingExtraction + raw + chunks)
```

## W1 落地范围 (Task 18)

**关键节点**: 首次串起完整数据流。W1 不写 DB (Storage → W2 落地);
只返回 PipelineOutput 供 UI/评测/Storage 消费。

**关键决策** (双 agent review 收敛):
- 独白检测: `len(set(u.speaker.display_name for u in raw.utterances)) == 1`
  → 用 `fallback_hard_split` 代 to_l2_chunks
- Pass1 confidence < 0.6: 走启发式兜底 `to_l2_chunks` 覆盖 Pass1 分段 (架构 §4.3 line 281-283)
- Pass1 失败 (LLM 异常) / Pass1 组装后 l2_chunks 全空: 走启发式兜底, 不 crash
- Pass4 失败: 返回 placeholder Pass4Result (meeting_summary >= 300 char 满足 schema)
- pipeline_meta.total_cost_usd / total_latency_s: W1 硬编码 0.0 (LLM 记账走 structlog trace,
  Pipeline 层不聚合 —— 阶段二从 structlog capture 或加 cost accumulator)

## 返回契约: PipelineOutput

`run_pipeline` 返回 `PipelineOutput`, 而非仅 `MeetingExtraction`。原因:
- **Storage 层 (Task 21+)** 需要落 utterances (SQLite `utterances` 表) 和 chunks (Chroma) —
  必须从 Pipeline 拿到 raw + l1_chunks + l2_chunks, 不能仅靠 MeetingExtraction 的 LLM 输出
- MeetingExtraction 保留纯 LLM 分析结果语义 (架构 §5.3 line 569-575), 不塞原始数据
- PipelineOutput 是**Pipeline 层的输出包装**, 便于 W2 Storage / W3 Streamlit / W4 评测统一消费

## 使用

```python
from mb_core.pipeline import run_pipeline
from mb_shared.config import get_settings
from mb_llm.client import LLMClient

llm = LLMClient(get_settings())
output = await run_pipeline(raw_text=srt_content, llm=llm)
# output: PipelineOutput
# output.extraction: MeetingExtraction (纯 LLM 输出)
# output.raw: RawTranscript (adapter 归一化)
# output.l1_chunks / output.l2_chunks: list[Chunk] (chunker 输出, Storage 消费)
```

**测试用 FakeLLM**:
```python
from mb_llm.testing import FakeLLM
fake = FakeLLM(structured_responses=[pass1_fixture, pass2_c1, pass2_c2, pass4_fixture])
output = await run_pipeline(raw_text=..., llm=fake)
```
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

from mb_core import __version__ as _MB_CORE_VERSION
from mb_core.chunker import fallback_hard_split, split_long_transcript, to_l1_chunks, to_l2_chunks
from mb_core.ingest.base import IngestionAdapter, IngestionRejectedError  # noqa: F401
from mb_core.ingest.upload import UploadAdapter
from mb_core.passes.pass1_segment import run_pass1
from mb_core.passes.pass2_extract import run_pass2
from mb_core.passes.pass4_summary import run_pass4
from mb_core.schemas import (
    Chunk,
    CommitmentDraft,
    Decision,
    MeetingExtraction,
    MeetingTemporalContext,
    Pass1Result,
    Pass2Result,
    Pass4Result,
    PipelineMeta,
    RawTranscript,
)
from mb_shared.embedding import estimate_tokens
from mb_shared.ids import make_chunk_id_l2, make_commitment_id, make_decision_id


_log = logging.getLogger(__name__)


# Pass1 confidence 阈值: 低于此值走启发式兜底 (架构 §4.3 line 281-283)
_PASS1_CONFIDENCE_THRESHOLD = 0.6

# raw 长度上限 (与 pass1/pass4 一致, 阶段二加分段并行)
_PIPELINE_RAW_CHAR_LIMIT = 40_000

# Pass1 失败时的占位标题 (raw.meta.title 为 None 时回填); 会议列表曾因此显示
# "untitled meeting"。落库前由 _resolve_meeting_title 用 Pass4 tldr 兜底替换。
_UNTITLED_TITLE = "(untitled meeting)"

# 会议名称兜底时, 从首条 utterance 截断的最大字符数 (保证"简要")。
_TITLE_UTTERANCE_FALLBACK_LIMIT = 50

_EXPLICIT_DATE_PATTERNS = (
    re.compile(r"(?P<year>\d{4})-(?P<month>\d{1,2})-(?P<day>\d{1,2})"),
    re.compile(r"(?P<year>\d{4})/(?P<month>\d{1,2})/(?P<day>\d{1,2})"),
    re.compile(r"(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})[日号]"),
)


def _parse_explicit_calendar_date(expression: str) -> date | None:
    """解析 ADR-009 白名单内的完整年月日；不推断年份或相对日期。

    使用 search 而非 fullmatch：LLM 返回的 expression 可能附带括号内星期等噪声
    （如 "2026年7月6日（周一）"），search 能容错提取，与 pass2_extract 的
    _absolute_date_in_expression 行为一致。
    """
    for pattern in _EXPLICIT_DATE_PATTERNS:
        match = pattern.search(expression.strip())
        if match is None:
            continue
        try:
            return date(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        except ValueError:
            return None
    return None


def _resolve_temporal_context(
    raw: RawTranscript,
    pass1: Pass1Result,
    *,
    timezone_name: str,
    meeting_date_override: date | None = None,
) -> MeetingTemporalContext:
    """单点解析 canonical meeting date; 导入/持久化时间不参与。

    meeting_date_override (用户导入时手填) 优先级最高 (source='user_input').
    """
    timezone = ZoneInfo(timezone_name)
    if meeting_date_override is not None:
        return MeetingTemporalContext(
            meeting_date=meeting_date_override,
            source="user_input",
            timezone_name=timezone_name,
            source_expression=None,
        )
    if raw.meta.started_at is not None:
        return MeetingTemporalContext(
            meeting_date=raw.meta.started_at.astimezone(timezone).date(),
            source="source_started_at",
            timezone_name=timezone_name,
            source_expression=None,
        )
    if pass1.meeting_date is not None and pass1.meeting_date_expression is not None:
        expression = pass1.meeting_date_expression
        occurs = any(expression in utterance.text for utterance in raw.utterances)
        parsed = _parse_explicit_calendar_date(expression)
        if occurs and parsed == pass1.meeting_date:
            return MeetingTemporalContext(
                meeting_date=parsed,
                source="transcript_inferred",
                timezone_name=timezone_name,
                source_expression=expression,
            )
        _log.warning(
            "pipeline.meeting_date_rejected meeting_id=%s reason=%s",
            raw.meeting_id,
            "not_in_transcript" if not occurs else "parse_mismatch",
        )
    return MeetingTemporalContext(
        meeting_date=None,
        source="unknown",
        timezone_name=timezone_name,
        source_expression=None,
    )


@dataclass(frozen=True)
class PipelineOutput:
    """`run_pipeline` 的完整返回值 (W1 关键 contract, Task 18 review 收敛)。

    - `extraction`: MeetingExtraction (纯 LLM 分析结果, 架构 §5.3 line 569-575)
    - `raw`: RawTranscript (adapter 归一化后的完整转写, Storage 落 utterances 表用)
    - `l1_chunks`: 每 utterance 一个 L1 chunk (chunker Task 13 输出)
    - `l2_chunks`: L2 语义段 chunks (Pass1 组装 / to_l2_chunks / fallback_hard_split 之一)
    """

    extraction: MeetingExtraction
    raw: RawTranscript
    temporal_context: MeetingTemporalContext
    l1_chunks: list[Chunk]
    l2_chunks: list[Chunk]


# Pass4 兜底 placeholder meeting_summary (**必须 >= 300 char 满足 Pass4Result.meeting_summary
# min_length=300 schema 约束**, 否则兜底本身抛 ValidationError, Pipeline crash)。
# 双 agent review critical fix: 60 char placeholder 曾违反 schema, 加长到 400+ char。
_PASS4_PLACEHOLDER_SUMMARY = (
    "会议摘要生成失败 (Pass4 LLM 调用异常, 详见 structlog JSONL 日志)。\n"
    "\n"
    "此为 W1 占位 (placeholder) 摘要, 保证 Pipeline 返回结构合法 (Pass4Result.meeting_summary "
    "schema 硬约束 300-2500 字), 不代表实际会议内容。若您看到此摘要, 说明:\n"
    "\n"
    "- Pass4 LLM 调用抛出异常 (常见: API key 无效 / 网络错误 / rate limit / provider 500);\n"
    "- Pipeline 层为避免整体崩溃, 返回本占位 Pass4Result 继续下游流程;\n"
    "- 请检查 LLM 调用与 API key 配置; 或查看 structlog JSONL "
    "({data_root}/logs/{env}/{date}.jsonl) 定位失败根因;\n"
    "- 修复后重新运行 Pipeline 即可获得真实摘要 (Pipeline 幂等, blake3(canonical) meeting_id "
    "保证同一转写不重复入库)。\n"
)


async def run_pipeline(
    raw_text: str,
    llm: Any,
    *,
    adapter: IngestionAdapter | None = None,
    model: str | None = None,
    meeting_timezone: str = "Asia/Shanghai",
    progress_callback: Any | None = None,
    meeting_date_override: date | None = None,
) -> PipelineOutput:
    """架构 §3.1 数据流的顶层 Pipeline。

    **W1 步骤**:
    1. `adapter.fetch()` (default UploadAdapter) → RawTranscript
    2. `to_l1_chunks(raw.utterances, mid)` → L1 chunks (精准溯源)
    3. **L2 分段决策**:
       - 独白 (unique speaker == 1) → `fallback_hard_split` (架构 §4.2 line 251)
       - 正常 → Pass1 LLM (架构 §4.3 line 262); Pass1 失败/低置信/组装后空 → `to_l2_chunks` 兜底
    4. Pass1ChunkDraft → 完整 Chunk 组装 (从 raw.utterances 反查 text/speakers/时间戳)
    5. `run_pass2(chunk, raw, llm)` 遍历 L2 chunks → 合并 decisions + commitments (Draft)
    6. `run_pass4(raw, llm)` 单次全局摘要; 失败返 placeholder (满足 schema >= 300 char)
    7. 组装 PipelineOutput (extraction + raw + l1/l2 chunks) 返回

    **W1 不写 DB**: Storage 层 Task 21+ 落地; run_pipeline 只返内存对象。

    **参数**:
    - `raw_text`: 上传/粘贴的转写文本 (srt/txt/json 自动嗅探)
    - `llm`: LLMClient 或 FakeLLM (duck typing structured 签名)
    - `adapter`: 自定义 IngestionAdapter (default None → UploadAdapter);
      测试/评测可传 MockAdapter (需自行读文件传 raw_text 匹配 mock 内容, 或用
      adapter.fetch() 直连绕过 run_pipeline)
    - `model`: 覆盖 LLM model_id (None 时用 settings.deepseek_model)

    **错误**:
    - `IngestionRejectedError`: adapter 无法解析 raw_text (透传)
    - `ValueError`: raw > 40k char (W1 上限, 阶段二分段并行)
    - Pass1/2/4 单点 LLM 失败: log.warning 后走启发式兜底 / placeholder, Pipeline 不 crash
    - **Pipeline 不 crash 契约**: 除 Ingest 拒收外, 尽量返回可用的 PipelineOutput; >40k 走分段 map-reduce
    """

    # ─── Step 1: Ingest ─────────────────────────────────────────
    if adapter is None:
        adapter = UploadAdapter(raw_text=raw_text)
    raw: RawTranscript = adapter.fetch()  # 可能抛 IngestionRejectedError

    total_char = sum(len(u.text) for u in raw.utterances)
    if total_char > _PIPELINE_RAW_CHAR_LIMIT:
        # 阶段 C-1: >40k 长会议走分段 map-reduce (不再 fail-fast)
        return await _run_long_meeting_map_reduce(
            raw,
            llm,
            model=model,
            meeting_timezone=meeting_timezone,
            meeting_date_override=meeting_date_override,
            progress_callback=progress_callback,
        )
    return await _run_pipeline_core(
        raw,
        llm,
        model=model,
        meeting_timezone=meeting_timezone,
        meeting_date_override=meeting_date_override,
        progress_callback=progress_callback,
    )


async def _run_pipeline_core(
    raw: RawTranscript,
    llm: Any,
    *,
    model: str | None = None,
    meeting_timezone: str = "Asia/Shanghai",
    progress_callback: Any | None = None,
    meeting_date_override: date | None = None,
) -> PipelineOutput:
    """run_pipeline 核心: 接受已 ingest 的 RawTranscript, 跑 L1+Pass1+Pass2+Pass4+组装。

    与 run_pipeline 的区别: 不做 ingest (raw 已就绪), 供单会议与 map-reduce 分段复用。
    """
    pipeline_start_ns = time.perf_counter_ns()
    total_char = sum(len(u.text) for u in raw.utterances)

    _log.info(
        "pipeline.start meeting_id=%s total_char=%d n_utterances=%d",
        raw.meeting_id, total_char, len(raw.utterances),
    )
    if progress_callback is not None:
        progress_callback("ingest", "解析完成, 开始分段…")

    # ─── Step 2: L1 Chunker ─────────────────────────────────────
    l1_chunks = to_l1_chunks(raw.utterances, raw.meeting_id)
    _log.info(
        "pipeline.l1_chunks meeting_id=%s count=%d",
        raw.meeting_id, len(l1_chunks),
    )

    # ─── Step 3: Pass1 元数据 + L2 分段决策 ───────────────────────
    unique_speakers = {u.speaker.display_name for u in raw.utterances}
    l2_chunks: list[Chunk] = []
    estimated_l2_count = max(3, len(raw.utterances) // 5)
    chunk_id_pool = [
        make_chunk_id_l2(raw.meeting_id, i)
        for i in range(1, estimated_l2_count + 1)
    ]
    pass1_succeeded = False
    if progress_callback is not None:
        progress_callback("pass1", "正在执行 Pass1 分段与元数据抽取…")
    try:
        pass1_result = await run_pass1(
            raw,
            llm,
            chunk_id_pool=chunk_id_pool,
            model=model,
            timezone_name=meeting_timezone,
        )
        pass1_succeeded = True
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "pipeline.pass1_failed meeting_id=%s %s: %s; falling back",
            raw.meeting_id,
            type(exc).__name__,
            exc,
        )
        pass1_result = _build_placeholder_pass1(raw)

    if len(unique_speakers) == 1:
        # ADR-009: 独白也运行 Pass1 取标题/日期，但 L2 永远使用 hard split。
        sole_speaker = next(iter(unique_speakers))
        _log.info(
            "pipeline.monologue meeting_id=%s sole_speaker=%r "
            "(source_lacks_speaker=%s), using fallback_hard_split",
            raw.meeting_id, sole_speaker, sole_speaker == "unknown",
        )
        l2_chunks = fallback_hard_split(raw.utterances, raw.meeting_id)
    elif not pass1_succeeded or pass1_result.confidence < _PASS1_CONFIDENCE_THRESHOLD:
        if pass1_succeeded:
            _log.warning(
                "pipeline.pass1_low_confidence meeting_id=%s conf=%.3f < %.2f, "
                "falling back to to_l2_chunks heuristic",
                raw.meeting_id,
                pass1_result.confidence,
                _PASS1_CONFIDENCE_THRESHOLD,
            )
        l2_chunks = to_l2_chunks(raw.utterances, raw.meeting_id)
    else:
        l2_chunks = _assemble_l2_chunks_from_pass1(pass1_result, raw)
        if not l2_chunks and pass1_result.chunks:
            _log.warning(
                "pipeline.pass1_drafts_all_skipped meeting_id=%s drafts=%d all invalid, "
                "falling back to to_l2_chunks",
                raw.meeting_id,
                len(pass1_result.chunks),
            )
            l2_chunks = to_l2_chunks(raw.utterances, raw.meeting_id)

    temporal_context = _resolve_temporal_context(
        raw,
        pass1_result,
        timezone_name=meeting_timezone,
        meeting_date_override=meeting_date_override,
    )

    _log.info(
        "pipeline.l2_chunks meeting_id=%s count=%d", raw.meeting_id, len(l2_chunks),
    )

    # ─── Step 4: Pass2 chunk-level 遍历 ─────────────────────────
    if progress_callback is not None:
        progress_callback("pass2", f"正在抽取决策和承诺 ({len(l2_chunks)} 段)…")
    pass2_result = await _run_pass2_across_chunks(
        l2_chunks,
        raw,
        temporal_context,
        llm,
        model=model,
    )

    # ─── Step 5: Pass4 全局摘要 ─────────────────────────────────
    if progress_callback is not None:
        progress_callback("pass4", "正在生成全局摘要…")
    pass4_result, pass4_succeeded = await _run_pass4_safe(raw, llm, model=model)

    # ─── 会议名称兜底: Pass1 失败时用 Pass4 tldr 回填标题 (见 _resolve_meeting_title) ──
    resolved_title = _resolve_meeting_title(
        pass1_result,
        pass4_result,
        raw,
        pass4_succeeded=pass4_succeeded,
    )
    if resolved_title != pass1_result.title:
        pass1_result = pass1_result.model_copy(update={"title": resolved_title})

    # ─── Step 6: Pass1 已在分段前组装（失败时使用占位结果） ────────

    # ─── Step 7: 组装 MeetingExtraction + PipelineOutput ─────────
    latency_s = (time.perf_counter_ns() - pipeline_start_ns) / 1e9
    model_used = model or "deepseek-chat"  # W1 硬编码, W2 从 settings/llm 拿 (见 docstring)
    pipeline_meta = PipelineMeta(
        total_cost_usd=0.0,  # W1 硬编码, W2 从 structlog trace 聚合
        total_latency_s=latency_s,
        model_used=model_used,
        pipeline_version=_MB_CORE_VERSION,
    )

    extraction = MeetingExtraction(
        meeting_id=raw.meeting_id,
        pass1=pass1_result,
        pass2=pass2_result,
        pass4=pass4_result,
        pipeline_meta=pipeline_meta,
    )

    _log.info(
        "pipeline.done meeting_id=%s latency_s=%.3f l1=%d l2=%d "
        "decisions=%d commitments=%d monologue=%s",
        raw.meeting_id, latency_s, len(l1_chunks), len(l2_chunks),
        len(pass2_result.decisions), len(pass2_result.commitments),
        len(unique_speakers) == 1,
    )

    return PipelineOutput(
        extraction=extraction,
        raw=raw,
        temporal_context=temporal_context,
        l1_chunks=l1_chunks,
        l2_chunks=l2_chunks,
    )


async def _run_long_meeting_map_reduce(
    raw: RawTranscript,
    llm: Any,
    *,
    model: str | None,
    meeting_timezone: str,
    meeting_date_override: date | None,
    progress_callback: Any | None,
) -> PipelineOutput:
    """阶段 C-1: >40k 长会议分段并行 (map), 合并产出 (reduce)。

    meeting_id 幂等不破: raw 是全文 ingest 的产物 (meeting_id=blake3(全文)), 分段只是把
    utterances 切片构造子 RawTranscript, utterance_id 保持全局 seq, 不重新 hash。
    """
    segments = split_long_transcript(raw.utterances)
    _log.info(
        "pipeline.map_reduce meeting_id=%s segments=%d total_char=%d",
        raw.meeting_id,
        len(segments),
        sum(len(u.text) for u in raw.utterances),
    )
    if progress_callback is not None:
        progress_callback("segment", f"长会议分段为 {len(segments)} 段, 逐段处理…")

    seg_outputs: list[PipelineOutput] = []
    for idx, seg in enumerate(segments):
        if progress_callback is not None:
            progress_callback("segment", f"正在处理第 {idx + 1}/{len(segments)} 段…")
        seg_raw = raw.model_copy(update={"utterances": seg})
        seg_out = await _run_pipeline_core(
            seg_raw,
            llm,
            model=model,
            meeting_timezone=meeting_timezone,
            meeting_date_override=meeting_date_override,
            progress_callback=progress_callback,
        )
        seg_outputs.append(seg_out)

    return _reduce_segments(raw, seg_outputs)


def _reduce_segments(
    raw: RawTranscript,
    seg_outputs: list[PipelineOutput],
) -> PipelineOutput:
    """合并各段产出: L1/L2 chunks + decisions/commitments (重新编号 + overlap 去重) + 全局 summary。

    - L1 chunk_id = utterance_id (全局), 直接合并去重。
    - L2 chunk_id / decision_id / commitment_id 段内 seq 局部, 全局重编 (确定性: 段序 + 段内序)。
    - decisions/commitments 用 utterance_ids 去重 (overlap 的 utterance 在相邻段重复出现)。
    - Pass1 取第一段的 title/meeting_date (会议元数据全局), chunks 已合并进 l2_chunks。
    - Pass4 全局 summary 用第一个非 placeholder 段摘要 (真 map-reduce 的 reduce 留后续优化)。
    """
    mid = raw.meeting_id

    # 1. L1 chunks: chunk_id = utterance_id (全局唯一), 直接合并去重
    l1_chunks: list[Chunk] = []
    seen_l1: set[str] = set()
    for out in seg_outputs:
        for c in out.l1_chunks:
            if c.chunk_id not in seen_l1:
                seen_l1.add(c.chunk_id)
                l1_chunks.append(c)

    # 2. L2 chunks: 全局重编 chunk_id
    l2_chunks: list[Chunk] = []
    l2_seq = 1
    for out in seg_outputs:
        for chunk in out.l2_chunks:
            l2_chunks.append(
                chunk.model_copy(update={"chunk_id": make_chunk_id_l2(mid, l2_seq)})
            )
            l2_seq += 1

    # 3. decisions/commitments: utterance_ids 去重 + 全局重编 id
    decisions: list[Decision] = []
    seen_dec: set[tuple[str, ...]] = set()
    dec_seq = 1
    commitments: list[CommitmentDraft] = []
    seen_com: set[tuple[str, ...]] = set()
    com_seq = 1
    for out in seg_outputs:
        for d in out.extraction.pass2.decisions:
            key = tuple(sorted(d.utterance_ids))
            if key in seen_dec:
                continue
            seen_dec.add(key)
            decisions.append(d.model_copy(update={"id": make_decision_id(mid, dec_seq)}))
            dec_seq += 1
        for com in out.extraction.pass2.commitments:
            key = tuple(sorted(com.utterance_ids))
            if key in seen_com:
                continue
            seen_com.add(key)
            commitments.append(com.model_copy(update={"id": make_commitment_id(mid, com_seq)}))
            com_seq += 1

    # 4. Pass1: 取第一段 title/meeting_date; chunks 已合并进 l2_chunks, 清空避免重复
    first = seg_outputs[0]
    pass1 = first.extraction.pass1.model_copy(update={"chunks": []})

    # 5. Pass4: 第一个非 placeholder 段摘要 (简化; 真正的 reduce 摘要留后续)
    summary = first.extraction.pass4.meeting_summary
    tldr = first.extraction.pass4.tldr
    for out in seg_outputs:
        if "占位" not in out.extraction.pass4.meeting_summary:
            summary = out.extraction.pass4.meeting_summary
            tldr = out.extraction.pass4.tldr
            break
    pass4 = Pass4Result(meeting_summary=summary, tldr=tldr)

    # 6. 组装
    latency_s = sum(o.extraction.pipeline_meta.total_latency_s for o in seg_outputs)
    pipeline_meta = PipelineMeta(
        total_cost_usd=0.0,
        total_latency_s=latency_s,
        model_used=first.extraction.pipeline_meta.model_used,
        pipeline_version=_MB_CORE_VERSION,
    )
    extraction = MeetingExtraction(
        meeting_id=mid,
        pass1=pass1,
        pass2=Pass2Result(decisions=decisions, commitments=commitments),
        pass4=pass4,
        pipeline_meta=pipeline_meta,
    )
    return PipelineOutput(
        extraction=extraction,
        raw=raw,
        temporal_context=first.temporal_context,
        l1_chunks=l1_chunks,
        l2_chunks=l2_chunks,
    )


def _assemble_l2_chunks_from_pass1(
    pass1: Pass1Result,
    raw: RawTranscript,
) -> list[Chunk]:
    """从 Pass1ChunkDraft 组装完整 Chunk (Task 1c ADR-003 决策 3)。

    - 从 raw.utterances 反查 utterance 明细
    - 拼 text = "\\n".join(u.text) 与 chunker 一致
    - speakers 去重保序
    - start_ms / end_ms 首尾 utterance
    - token_count = estimate_tokens(text)
    - chunk_source = "pass1" (LLM 分段结果)
    - **跳过 draft**: 若 utterance_ids 里的 uid 在 raw 找不到, 或组装后 utterance 数 < 2, 或
      text 超 5000 char, 跳过 (log.warning)。Pipeline 不 crash, L1 兜底覆盖。
      若所有 draft 都跳过, 由 run_pipeline 顶层检测 l2_chunks 空 → 走 to_l2_chunks 兜底。
    """
    utt_by_id = {u.utterance_id: u for u in raw.utterances}
    chunks: list[Chunk] = []
    for draft in pass1.chunks:
        utts_opt = [utt_by_id.get(uid) for uid in draft.utterance_ids]
        missing_ids = [
            uid for uid, utterance in zip(draft.utterance_ids, utts_opt, strict=True)
            if utterance is None
        ]
        if missing_ids:
            _log.warning(
                "pipeline.pass1_draft_skipped chunk_id=%s reason=%d missing utterance_ids",
                draft.chunk_id,
                len(missing_ids),
            )
            continue
        # 上面已排除 None；局部 cast 避免把错误 draft 的不存在 ID 静默保留进 Chunk。
        utts = [u for u in utts_opt if u is not None]
        if len(utts) < 2:
            _log.warning(
                "pipeline.pass1_draft_skipped chunk_id=%s reason=<2 valid utterances",
                draft.chunk_id,
            )
            continue
        text = "\n".join(u.text for u in utts)
        if len(text) > 5000:
            _log.warning(
                "pipeline.pass1_draft_skipped chunk_id=%s reason=text %d > 5000 char",
                draft.chunk_id, len(text),
            )
            continue
        try:
            chunk = Chunk(
                chunk_id=draft.chunk_id,
                meeting_id=raw.meeting_id,
                level="L2",
                utterance_ids=draft.utterance_ids,
                text=text,
                text_span=None,
                token_count=estimate_tokens(text),
                speakers=list(dict.fromkeys(u.speaker.display_name for u in utts)),
                start_ms=utts[0].start_ms,
                end_ms=utts[-1].end_ms,
                topic=draft.topic,
                chunk_source="pass1",
            )
        except ValueError as exc:
            _log.warning(
                "pipeline.pass1_draft_skipped chunk_id=%s reason=schema %s",
                draft.chunk_id, exc,
            )
            continue
        chunks.append(chunk)
    return chunks


async def _run_pass2_across_chunks(
    l2_chunks: list[Chunk],
    raw: RawTranscript,
    temporal_context: MeetingTemporalContext,
    llm: Any,
    *,
    model: str | None,
) -> Pass2Result:
    """遍历 L2 chunks 逐个调 Pass2, 合并 decisions + commitments。

    W1 串行 (架构 §4.3 line 267 明说 "每章节串行, prompt caching 复用);
    阶段二可 `asyncio.gather(*[run_pass2(c, raw, llm) for c in l2_chunks], return_exceptions=True)`
    4x-10x 提速, 需权衡 rate limit + prompt cache 命中率。

    单 chunk Pass2 失败 (LLM 异常) → log.warning 跳过该 chunk, 不 crash 整个 pipeline。

    **CommitmentDraft → Commitment 组装**: 由 Storage 层 (Task 21+) 消费时做
    (`Commitment(**draft.model_dump())`), Pipeline 层保留 draft 语义。
    """
    all_decisions = []
    all_drafts = []
    seen_decision_ids: set[str] = set()
    seen_commitment_ids: set[str] = set()
    for chunk in l2_chunks:
        try:
            p2 = await run_pass2(
                chunk,
                raw,
                temporal_context,
                llm,
                model=model,
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "pipeline.pass2_chunk_failed chunk_id=%s %s: %s",
                chunk.chunk_id, type(exc).__name__, exc,
            )
            continue
        for d in p2.decisions:
            if d.id in seen_decision_ids:
                _log.warning(
                    "pipeline.pass2.dup_decision_id id=%s chunk_id=%s — skipping",
                    d.id, chunk.chunk_id,
                )
                continue
            seen_decision_ids.add(d.id)
            all_decisions.append(d)
        for c in p2.commitments:
            if c.id in seen_commitment_ids:
                _log.warning(
                    "pipeline.pass2.dup_commitment_id id=%s chunk_id=%s — skipping",
                    c.id, chunk.chunk_id,
                )
                continue
            seen_commitment_ids.add(c.id)
            all_drafts.append(c)

    return Pass2Result(decisions=all_decisions, commitments=all_drafts)


async def _run_pass4_safe(
    raw: RawTranscript,
    llm: Any,
    *,
    model: str | None,
) -> tuple[Pass4Result, bool]:
    """Pass4 调用, 失败时返回占位 Pass4Result + succeeded=False。

    Pass4 是全局摘要, 单点失败不应 crash 整个 pipeline; log.warning 后走占位。
    返回 `(result, succeeded)` 便于上层区分真实摘要与占位 (如会议名称兜底)。

    **critical fix (Task 18 double-agent review)**: placeholder meeting_summary 必须 >= 300 char
    (Pass4Result.meeting_summary schema `min_length=300`), 否则兜底自己抛 ValidationError,
    Pipeline crash。见 `_PASS4_PLACEHOLDER_SUMMARY` 常量 (~400+ char)。
    """
    try:
        return await run_pass4(raw, llm, model=model), True
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "pipeline.pass4_failed meeting_id=%s %s: %s; using placeholder",
            raw.meeting_id, type(exc).__name__, exc,
        )
        return (
            Pass4Result(
                meeting_summary=_PASS4_PLACEHOLDER_SUMMARY,
                tldr=[
                    "Pass4 LLM 调用失败, 已 fallback 占位 Pass4Result (schema-valid).",
                    "详见 structlog JSONL 定位失败根因 (API key / 网络 / rate limit / provider 500).",
                    "修复后重新运行 Pipeline 即可获得真实摘要 (幂等, meeting_id 不变).",
                ],
            ),
            False,
        )


def _truncate_title(text: str, limit: int = _TITLE_UTTERANCE_FALLBACK_LIMIT) -> str:
    """把 utterance 文本截断成简短会议名称 (超限加省略号)。"""
    text = text.strip()
    if not text:
        return "未命名会议"
    return text if len(text) <= limit else text[:limit] + "…"


def _resolve_meeting_title(
    pass1: Pass1Result,
    pass4: Pass4Result,
    raw: RawTranscript,
    *,
    pass4_succeeded: bool,
) -> str:
    """会议名称兜底解析 (保证永不落库 "(untitled meeting)")。

    优先级:
    1. Pass1 归纳的标题 (含 placeholder 里回填的 raw.meta.title) —— 非空且非占位串即用;
    2. Pass4 首条 TL;DR (20-80 字简要要点) —— Pass1 失败但 Pass4 成功时;
    3. 首条 utterance 截断 —— 两者都失败时;
    4. "未命名会议" —— 空转写兜底。

    只在 run_pipeline 组装 MeetingExtraction 前调用一次, 用于回填 pass1_result.title;
    temporal_context 已在此之前用 pass1.meeting_date 解析完成, 不受影响
    (占位 pass1 的 meeting_date 恒为 None)。
    """
    title = (pass1.title or "").strip()
    if title and title != _UNTITLED_TITLE:
        return title
    if pass4_succeeded and pass4.tldr:
        first = pass4.tldr[0].strip()
        if first:
            return first
    if raw.utterances:
        return _truncate_title(raw.utterances[0].text)
    return "未命名会议"


def _build_placeholder_pass1(raw: RawTranscript) -> Pass1Result:
    """构造占位 Pass1Result (独白场景或 Pass1 失败时);
    schema-valid 但 chunks/participants/agenda 都空。
    """
    return Pass1Result(
        meeting_id=raw.meeting_id,
        title=raw.meta.title or _UNTITLED_TITLE,
        meeting_date=None,
        meeting_date_expression=None,
        participants=[],
        agenda=[],
        chunks=[],
        language=raw.meta.language,
        confidence=0.0,  # 占位标记
    )


__all__ = ["PipelineOutput", "run_pipeline"]
