"""
mb_core.ingest.upload — UploadAdapter (txt/srt/vtt/json 归一化)
==============================================================

架构 §4.1 line 205-208: 把粘贴/上传的转写文本归一化为 `RawTranscript`。
W1 落地格式: srt / vtt / txt / json (docx 阶段二再加, 见 ADR-000)。

## 组成 (逐 Task 增建)

- Task 10a: `detect_format(text)` 格式嗅探
- Task 10b: `parse_srt(text, meeting_id)` SRT 解析 (关键节点)
- Task 10c: `parse_txt(text, meeting_id)` TXT 解析
- Task 10d: `parse_json(text, meeting_id)` JSON 解析
- Task 10e: `UploadAdapter.fetch()` 顶层组装 RawTranscript
- Task 12: 语言检测 + 非文本字符护栏 (集成到 fetch())

## 契约

- 所有 `parse_*` 函数是**纯函数**, 输入 `text: str` + `meeting_id: str`,
  输出 `list[Utterance]` (Utterance 已 schema 校验)。
- 解析失败降级 `speaker.display_name="unknown"` + `confidence=0.0`, 不抛异常。
- 极端失败 (全部行都无法匹配 / 空 utterances) 由 `UploadAdapter.fetch()`
  统一抛 `IngestionRejectedError` (ADR-002)。
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from datetime import UTC, datetime, timezone
from typing import Literal

from mb_core.ingest.base import IngestionRejectedError
from mb_core.schemas import (
    Degradation,
    Lang,
    MeetingMeta,
    Provenance,
    RawTranscript,
    SourceInfo,
    SpeakerInfo,
    Utterance,
)
from mb_shared.ids import make_meeting_id, make_utterance_id


_log = logging.getLogger(__name__)


# 格式嗅探: 检查文本首几个非空字符 + 首几行的结构特征
_JSON_LEAD_CHARS: frozenset[str] = frozenset({"{", "["})

# SRT 时间行标识 (VTT 用同样的箭头但小数点分隔毫秒)
_SRT_TIME_LINE_MARKER = "-->"

# SRT 时间行完整正则 (HH:MM:SS,mmm --> HH:MM:SS,mmm):
# **W1 限制**: 不支持 Aegisub 等工具的屏幕定位参数尾缀 (X1:100 X2:200 Y1:50 Y2:150);
# 若命中定位参数尾缀, 时间行不匹配, 该块静默跳过 (会 log.warning)。
# 阶段二可放宽正则或改 re.match 非 fullmatch。
_SRT_TIME_LINE_RE = re.compile(
    r"^\s*(\d{1,2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*"
    r"(\d{1,2}):(\d{2}):(\d{2}),(\d{3})\s*$"
)

# 架构 §4.1 line 221 的启发式说话人前缀正则:
# `^[\[（(]?(\d{1,2}:\d{2}(?::\d{2})?)[\]）)]?\s*([^:：]{1,20})[:：]`
# 匹配可选时间戳前缀 + 说话人名 + 冒号 (半角或全角)。
# W1 SRT 场景时间戳已在独立行, 说话人前缀通常是 `Alice:` 或 `张三：`;
# 本正则收窄空格 (排除双词 speaker 如 "John Doe"), fail-soft 到 "unknown"。
#
# **NOTE**: 此正则**仅供 parse_srt** 使用! Task 10c parse_txt 必须使用架构 §4.1 line 221
# 完整正则 (含可选时间戳前缀捕获组 + 允许空格), 不要在 parse_txt 里复用 _SPEAKER_PREFIX_RE。
_SPEAKER_PREFIX_RE = re.compile(r"^\s*([^\s:：\[\]（）()]{1,20})\s*[:：]\s*(.*)$")

# 架构 §4.1 line 221 **完整版**说话人前缀正则 (供 parse_txt 使用):
# `^[\[（(]?(\d{1,2}:\d{2}(?::\d{2})?)[\]）)]?\s*([^:：]{1,20})[:：]`
# 支持可选时间戳前缀 (方括号/圆括号/全角括号) + 说话人名 (允许空格) + 冒号。
# 与 _SPEAKER_PREFIX_RE (SRT 版) 不同, 此正则:
# - 保留时间戳捕获组 (group 1: HH:MM 或 HH:MM:SS)
# - 允许 speaker 名含空格 (John Doe / 张三 副总)
_TXT_LINE_RE = re.compile(
    r"^[\[（(]?(\d{1,2}:\d{2}(?::\d{2})?)?[\]）)]?\s*([^:：\n]{1,20})[:：]\s*(.*)$"
)


def _parse_txt_timestamp(ts: str | None) -> int | None:
    """把 `HH:MM` 或 `HH:MM:SS` 时间字符串转 ms; None → None (无时间戳)。

    - `"01:23"` → 83000 (1 分 23 秒)
    - `"01:23:45"` → 5025000 (1 小时 23 分 45 秒)
    - None / 空 → None
    - 格式错 (如 "1:2:3:4") → None (静默降级)
    """
    if not ts:
        return None
    parts = ts.split(":")
    try:
        if len(parts) == 2:
            m, s = int(parts[0]), int(parts[1])
            return m * 60_000 + s * 1000
        elif len(parts) == 3:
            h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
            return h * 3_600_000 + m * 60_000 + s * 1000
    except ValueError:
        pass
    return None


def parse_txt(text: str, meeting_id: str) -> list[Utterance]:
    """TXT 转写解析: 每行 → 一个 Utterance (每行独立 speaker 前缀)。

    **典型格式** (支持多种):
    ```
    [00:12] Alice: 早上好
    (01:23) Bob: 我们开始吧
    01:23:45 张三: 关于这个问题...
    Alice: 好的            <-- 无时间戳也可
    继续内容               <-- 无 speaker 前缀 → 合并到上一行 (延续)
    ```

    **正则** (架构 §4.1 line 221 完整版, `_TXT_LINE_RE`):
    - `[\\[（(]?` 可选左括号
    - `(\\d{1,2}:\\d{2}(?::\\d{2})?)?` 可选时间戳 (捕获 group 1)
    - `[\\]）)]?` 可选右括号
    - `([^:：\\n]{1,20})` speaker 名 (允许空格, 长度 <=20)
    - `[:：]` 冒号 (半角/全角)
    - `(.*)` 剩余内容 (捕获 group 3)

    **延续行处理**: 若某行不匹配 speaker 前缀正则, 视为上一行 utterance 的延续,
    追加到上一 utterance.text (用 `\\n` 分隔)。首行若无 speaker 前缀, 整行作为
    speaker=unknown 的一条 utterance。

    **降级策略**: 同 parse_srt, 静默降级 + `_log.warning`; 空 text → 返空列表;
    utterance 全空 → 由 fetch() 抛 IngestionRejectedError。

    **W1 已知 observability debt**: 同 parse_srt, 跳过行只走 log.warning。

    **参数**:
    - `text`: TXT 全文 (自动剥离 BOM)
    - `meeting_id`: 16 hex; fail-fast 校验

    **返回**: `list[Utterance]`, 空列表表示解析失败。
    """
    # meeting_id fail-fast
    make_utterance_id(meeting_id, 0)
    # BOM 剥离
    text = text.lstrip("﻿")

    utterances: list[Utterance] = []
    seq_counter = 1
    # 延续行缓冲: 当前正在积累的 utterance 字段
    pending_speaker: str | None = None
    pending_start_ms: int | None = None
    pending_text_lines: list[str] = []

    def _flush_pending() -> None:
        """把 pending buffer 里的 utterance 落进 utterances。"""
        nonlocal seq_counter
        if pending_speaker is None:
            return  # 初始态未积累 pending, 静默返回
        if not pending_text_lines:
            # speaker 已识别但内容空 (如 `Alice:\nBob: hi`); 与 parse_srt 空 content 打 warn 一致
            _log.warning(
                "TXT utterance %d skipped: speaker %r but empty content",
                seq_counter, pending_speaker,
            )
            return
        combined = "\n".join(pending_text_lines).strip()
        if not combined:
            _log.warning(
                "TXT utterance %d skipped: speaker %r content is all whitespace",
                seq_counter, pending_speaker,
            )
            return
        try:
            utt = Utterance(
                utterance_id=make_utterance_id(meeting_id, seq_counter),
                speaker=SpeakerInfo(
                    display_name=pending_speaker,
                    confidence=1.0 if pending_speaker != "unknown" else 0.0,
                ),
                start_ms=pending_start_ms,
                text=combined,
            )
        except ValueError as exc:
            _log.warning(
                "TXT utterance %d skipped: schema validation failed: %s",
                seq_counter, exc,
            )
            return
        utterances.append(utt)
        seq_counter += 1

    for line_idx, raw_line in enumerate(text.splitlines()):
        line = raw_line.strip()
        if not line:
            continue  # 空行不打断 pending (保持容错); 若需要严格分段可改

        match = _TXT_LINE_RE.match(line)
        if match is None:
            # 无 speaker 前缀: 视为延续行
            if pending_speaker is not None:
                pending_text_lines.append(line)
            else:
                # 首行就无 speaker 前缀: 开启 unknown utterance
                pending_speaker = "unknown"
                pending_start_ms = None
                pending_text_lines = [line]
            continue

        # 匹配到 speaker 前缀: 先 flush 上一条, 再开新条
        _flush_pending()
        pending_speaker = match.group(2).strip()
        pending_start_ms = _parse_txt_timestamp(match.group(1))
        first_line_text = match.group(3).strip()
        pending_text_lines = [first_line_text] if first_line_text else []
        # speaker: 若为空 (罕见, regex `{1,20}` 已过滤), fallback unknown
        if not pending_speaker:
            _log.warning("TXT line %d: empty speaker after regex, fallback unknown", line_idx)
            pending_speaker = "unknown"

    # 循环结束, flush 最后一条
    _flush_pending()

    return utterances


def detect_format(text: str) -> Literal["srt", "vtt", "txt", "json"]:
    """启发式识别转写文本格式。

    - **JSON**: 首个非空字符是 `{` 或 `[`, 且 `json.loads` 能通过
    - **VTT**: 首个非空行以 `WEBVTT` 开头 (WebVTT 规范硬要求)
    - **SRT**: 首个非空段包含 SRT 时间行 `HH:MM:SS,mmm --> HH:MM:SS,mmm`
      (与 VTT 时间行 `.` 分隔符区分); W1 走**宽松嗅探** `--> + ,` 同行,
      不做严格时间格式二次校验 (罕见误判可接受)
    - **TXT**: fallback (都不像上述格式)

    **纯函数**, 无 IO。W1 不识别 docx / xml / html (ADR-000 阶段二再加)。

    **边界**:
    - 空 text: 返 "txt" (交由后续 parser 处理空输入)
    - 只有 whitespace: 返 "txt"
    - 首字符 `{` 但 json.loads 失败 (JSON 语法错): 返 "txt" (不是 "json")

    **返回**: 4 值之一, 见签名 Literal。
    """
    if not text or not text.strip():
        return "txt"

    stripped = text.lstrip()

    # JSON: 首字符 + parse 验证
    if stripped[:1] in _JSON_LEAD_CHARS:
        try:
            json.loads(stripped)
            return "json"
        except json.JSONDecodeError:
            # 首字符像 JSON 但 parse 失败, 降级 txt (可能是错乱的 JSON 或包含 JSON 片段的 txt)
            pass

    # VTT: 首行 WEBVTT 标识
    # (前置条件: stripped 非空; splitlines()[0] 至少一个元素)
    first_line = stripped.splitlines()[0]
    if first_line.startswith("WEBVTT"):
        return "vtt"

    # SRT: 首几行含 SRT 时间行 (逗号分隔毫秒)
    # SRT: 00:00:12,345 --> 00:00:15,678
    # VTT: 00:00:12.345 --> 00:00:15.678 (点分隔, VTT 分支已优先拦截)
    # 检查前 20 行 (SRT 首段通常 1-3 行, 时间行常在第 2 行)
    lines_to_check = stripped.splitlines()[:20]
    for line in lines_to_check:
        if _SRT_TIME_LINE_MARKER in line and "," in line:
            return "srt"

    return "txt"


def _parse_srt_timestamp(match: re.Match[str]) -> tuple[int, int]:
    """从 SRT 时间行 regex match 提取 (start_ms, end_ms)。"""
    h1, m1, s1, ms1 = (int(match.group(i)) for i in range(1, 5))
    h2, m2, s2, ms2 = (int(match.group(i)) for i in range(5, 9))
    start_ms = h1 * 3_600_000 + m1 * 60_000 + s1 * 1000 + ms1
    end_ms = h2 * 3_600_000 + m2 * 60_000 + s2 * 1000 + ms2
    return start_ms, end_ms


def _extract_speaker_prefix(content: str) -> tuple[str, str]:
    """从 content 首行提取说话人 + 剩余文本。

    - 若首行匹配 `<name>: <text>` (半角/全角冒号, name <= 20 字符, 无 whitespace/括号),
      返 (name, 剩余文本含后续行)
    - 否则返 ("unknown", 原 content)

    **注意**: 剩余文本会包含首行冒号后的内容 + 后续行, 保持多行 utterance 的完整性。
    """
    first_newline = content.find("\n")
    if first_newline == -1:
        first_line = content
        rest = ""
    else:
        first_line = content[:first_newline]
        rest = content[first_newline + 1 :]

    match = _SPEAKER_PREFIX_RE.match(first_line)
    if match is None:
        return "unknown", content

    speaker = match.group(1).strip()
    first_line_text = match.group(2).strip()
    combined = first_line_text if not rest else f"{first_line_text}\n{rest}"
    if not combined.strip():
        # 冒号后无内容 (如 `Alice:` 单独一行), 保守 fallback
        return "unknown", content
    return speaker, combined.strip()


def parse_srt(text: str, meeting_id: str) -> list[Utterance]:
    """SRT 转写解析: 每个 SRT 块 → 一个 Utterance。

    **SRT 结构** (标准 SubRip 格式):
    ```
    <index>
    HH:MM:SS,mmm --> HH:MM:SS,mmm
    <content line 1>
    [<content line 2>]

    <next block>
    ```

    **说话人提取** (启发式):
    - 若 content 首行匹配 `<speaker>: <text>` (半角/全角冒号) 且 speaker 名 <= 20 字符,
      提取 speaker; 否则整个 content 为 text, speaker = "unknown" (confidence=0.0)。
    - 支持中英文名字, 拒收含空格/括号/冒号的 speaker (与架构 §4.1 line 221 收窄)。

    **降级策略** (架构 §4.1 line 221):
    - 时间行解析失败 (或反序 end < start): 跳过该块 (log.warning), 不构造 Utterance
    - content 为空: 跳过该块 (log.warning)
    - speaker 提取失败: fallback "unknown", confidence=0.0
    - schema 校验失败 (text 超长等): 跳过该块 (log.warning)
    - 一律不抛异常; degradations 由上层 fetch() 通过 log capture 或反推统计

    **W1 已知 observability debt**: 被跳过的块只走 log.warning (stderr + structlog
    JSONL), parse_srt 返回值不含 degradation count。Task 10e fetch() 若需要
    parse_regex_failed count 需 side-channel 补齐 (logging capture 或 W2 升签名为
    `tuple[list[Utterance], list[Degradation]]`)。

    **seq 分配**: 按 SRT 块顺序 1-based (第 1 个 utterance seq=1),
    与 SRT index 独立 (SRT index 可能跳号, seq 保证连续)。

    **参数**:
    - `text`: SRT 全文 (自动剥离 UTF-8 BOM)
    - `meeting_id`: 16 hex, 用于构造 utterance_id;
      **fail-fast** 校验: 非法 meeting_id 会立即抛 ValueError 而非静默降级

    **返回**: `list[Utterance]`, 每个 utterance 已通过 schema 校验;
    空列表表示解析失败或全部块被跳过 (调用方决定是否抛 IngestionRejectedError)。
    """
    # meeting_id fail-fast 预校验 (与 make_utterance_id 内部一致, 但提前抛让错误清晰)
    make_utterance_id(meeting_id, 0)  # 抛 ValueError 时携带 meeting_id 上下文

    # UTF-8 BOM 剥离 (记事本保存的 SRT 常见)
    text = text.lstrip("﻿")

    utterances: list[Utterance] = []
    seq_counter = 1

    # SRT 块以空行分隔; 用 re.split 兼容 \n/\r\n 跨平台
    blocks = re.split(r"\r?\n\r?\n", text.strip())

    for block_idx, block in enumerate(blocks):
        if not block.strip():
            continue
        lines = block.splitlines()
        # 第 0 行常是 index (纯数字), 第 1 行常是时间行;
        # 但有些工具生成的 SRT 省略 index, 第 0 行就是时间行, 故在前 3 行内找
        time_line_idx = -1
        for i, ln in enumerate(lines[:3]):
            if _SRT_TIME_LINE_RE.match(ln):
                time_line_idx = i
                break
        if time_line_idx < 0:
            _log.warning(
                "SRT block %d skipped: no time line in first 3 lines (block preview=%r)",
                block_idx, block[:80],
            )
            continue

        time_match = _SRT_TIME_LINE_RE.match(lines[time_line_idx])
        assert time_match is not None  # 上面 for 已确认匹配
        start_ms, end_ms = _parse_srt_timestamp(time_match)

        # 反序时间行 (end < start) 静默降级 (SRT 生产端 bug, 跳过避免下游负 duration)
        if end_ms < start_ms:
            _log.warning(
                "SRT block %d skipped: end_ms (%d) < start_ms (%d)",
                block_idx, end_ms, start_ms,
            )
            continue

        # 时间行之后的所有行拼成 content (中间用 \n 保留, 与原 SRT 视觉一致)
        content_lines = lines[time_line_idx + 1 :]
        content = "\n".join(content_lines).strip()
        if not content:
            _log.warning("SRT block %d skipped: empty content", block_idx)
            continue

        # 说话人提取 (从 content 首行)
        speaker_display, cleaned_text = _extract_speaker_prefix(content)

        # 构造 Utterance (schema 会校验 utterance_id pattern / speaker / text)
        try:
            utt = Utterance(
                utterance_id=make_utterance_id(meeting_id, seq_counter),
                speaker=SpeakerInfo(
                    display_name=speaker_display,
                    confidence=1.0 if speaker_display != "unknown" else 0.0,
                ),
                start_ms=start_ms,
                end_ms=end_ms,
                text=cleaned_text,
            )
        except ValueError as exc:
            # schema 校验失败 (text 空 / 超长 / 非法 speaker); 跳过该块
            # 注: meeting_id 格式错的 ValueError 已在函数顶部 fail-fast 拦截,
            # 此处 catch 仅 schema 校验类失败。
            _log.warning(
                "SRT block %d skipped: schema validation failed: %s",
                block_idx, exc,
            )
            continue

        utterances.append(utt)
        seq_counter += 1

    return utterances


def _parse_json_started_at(text: str) -> datetime | None:
    """从 JSON 顶层 key 提取 tz-aware ISO-8601 `started_at`.

    只接受带显式 UTC offset 或 Z 的值；naive 或非法格式静默忽略 (warning).
    """
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    value = payload.get("started_at")
    if not isinstance(value, str) or not value.strip():
        return None
    stripped = value.strip()
    try:
        dt = datetime.fromisoformat(stripped)
    except ValueError:
        _log.warning("JSON started_at 无法解析为 ISO-8601: %r", stripped)
        return None
    if dt.tzinfo is None:
        _log.warning("JSON started_at 缺少时区偏移: %r，忽略", stripped)
        return None
    return dt.astimezone(UTC)


def _parse_tencent_transcript(payload: dict, meeting_id: str) -> list[Utterance]:
    """腾讯会议 AI 导出的结构化转写 → utterances (只取 `transcript`, 忽略其余)。

    契约 (腾讯会议"转写记录"导出 JSON):
    ```json
    {
      "meetingInfo": {...},
      "transcript": [
        {"timestamp": "19:55:05", "speaker": "林晓涵", "content": "..."},
        {"type": "note", "content": "以下为完整Pitch转写"}
      ],
      "minutes": {...}, "resolutions": [...], "todos": [...]
    }
    ```

    字段映射:
    - `content` → text (required; 缺失/空跳过)
    - `speaker` → display_name (缺省 "unknown")
    - `timestamp` ("HH:MM:SS") → start_ms, 相对第一条带时间戳的 utterance 归零;
      `end_ms` 恒 None (无该字段)
    - `type=="note"` 的说明性条目跳过 (无说话人, 非真实发言)
    - minutes/resolutions/todos 在此忽略, 由 pipeline 重新用 LLM 分析

    降级与 parse_json 一致: 不抛异常, 解析失败/全空返 []。
    """
    raw_items = payload.get("transcript")
    if not isinstance(raw_items, list):
        _log.warning(
            "Tencent transcript: 'transcript' is not a list (got %s)",
            type(raw_items).__name__,
        )
        return []

    # 先收集 (speaker, text, abs_ms) 三元组, 过滤 note / 空 content
    triples: list[tuple[str, str, int | None]] = []
    for item_idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            _log.warning(
                "Tencent transcript[%d] skipped: expected dict, got %s",
                item_idx, type(item).__name__,
            )
            continue
        if item.get("type") == "note":
            continue
        text_val = item.get("content")
        if not isinstance(text_val, str) or not text_val.strip():
            _log.warning(
                "Tencent transcript[%d] skipped: missing/empty 'content'", item_idx
            )
            continue
        speaker_val = item.get("speaker")
        if not isinstance(speaker_val, str) or not speaker_val.strip():
            speaker_val = "unknown"
        else:
            speaker_val = speaker_val.strip()
        ts = item.get("timestamp")
        abs_ms = _parse_txt_timestamp(ts) if isinstance(ts, str) else None
        triples.append((speaker_val, text_val.strip(), abs_ms))

    if not triples:
        return []

    # 以第一条带时间戳的值为基准归零 (start_ms 语义 = 相对会议开始, schema 要求 >= 0)
    base_ms = next((ms for _, _, ms in triples if ms is not None), None)

    utterances: list[Utterance] = []
    seq_counter = 1
    for speaker, text, abs_ms in triples:
        start_ms = None
        if abs_ms is not None and base_ms is not None:
            delta = abs_ms - base_ms
            start_ms = delta if delta >= 0 else None  # 乱序时间戳降级为无时间戳
        try:
            utt = Utterance(
                utterance_id=make_utterance_id(meeting_id, seq_counter),
                speaker=SpeakerInfo(
                    display_name=speaker,
                    confidence=1.0 if speaker != "unknown" else 0.0,
                ),
                start_ms=start_ms,
                end_ms=None,
                text=text,
            )
        except ValueError as exc:
            _log.warning(
                "Tencent transcript utterance[%d] skipped: schema validation failed: %s",
                seq_counter, exc,
            )
            continue
        utterances.append(utt)
        seq_counter += 1

    return utterances


def parse_json(text: str, meeting_id: str) -> list[Utterance]:
    """JSON 转写解析: 契约见下, 出错静默降级返空列表。

    **契约** (支持三种顶层结构):
    ```json
    // 形式 A: 顶层对象含 utterances 数组
    {
      "utterances": [
        {"speaker": "Alice", "start_ms": 0, "end_ms": 3000, "text": "hi"},
        {"speaker": "Bob", "start_ms": 3500, "text": "no end_ms 也可"}
      ]
    }
    // 形式 B: 顶层直接是 utterances 数组
    [
      {"speaker": "Alice", "text": "hi"}
    ]
    // 形式 C: 腾讯会议导出 (顶层 transcript 数组, 见 _parse_tencent_transcript)
    {
      "transcript": [
        {"timestamp": "19:55:05", "speaker": "Alice", "content": "hi"}
      ],
      "minutes": {...}
    }
    ```

    **每条 utterance 字段**:
    - `text` (**required**, str): 内容;缺失或空 → 该条跳过 (log.warning)
    - `speaker` (str, default "unknown"): 说话人名; 空 str 视为 unknown
    - `start_ms` / `end_ms` (int, optional): 毫秒偏移

    **降级策略** (与 parse_srt/parse_txt 一致):
    - JSON 解析失败: 返空列表 (log.warning; caller 通常 detect_format 已排除此路径)
    - utterances 不是列表: 返空列表 (log.warning)
    - 单条 utterance 缺 text / schema fail: 跳过该条 (log.warning)
    - `end_ms < start_ms` 反序时间: 跳过该条 (log.warning, 与 parse_srt 对称)
    - **不抛异常**; fetch() 层根据空列表决定是否抛 IngestionRejectedError

    **W1 已知限制**:
    - 顶层 dict 除 `utterances` 外字段 (title/started_at/lang 等) 被静默丢弃;
      MeetingMeta 由 fetch() (Task 10e) 层单独解析 (W2 可扩 `parse_json_meta`)
    - 空 `utterances` 列表静默返 [] 无 warn (由 fetch() 抛 IngestionRejectedError 自明)
    - JSON 数字必须是 int (非 float/str/bool), 否则时间戳字段置 None
      (bool 陷阱: isinstance(True, int)==True, 显式排除)

    **参数**:
    - `text`: JSON 全文 (自动剥离 BOM)
    - `meeting_id`: 16 hex; fail-fast 校验

    **返回**: `list[Utterance]`, 空列表表示解析失败或全空。
    """
    make_utterance_id(meeting_id, 0)  # fail-fast
    text = text.lstrip("﻿")

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        _log.warning("JSON parse failed: %s", exc)
        return []

    # 顶层结构归一化: 形式 A (utterances) / 腾讯会议 (transcript) / 形式 B (顶层数组)
    if isinstance(payload, dict):
        # 腾讯会议 AI 导出的结构化转写: 顶层带 transcript 数组 (minutes/todos 忽略)
        if "transcript" in payload and "utterances" not in payload:
            return _parse_tencent_transcript(payload, meeting_id)
        raw_utterances = payload.get("utterances")
        if not isinstance(raw_utterances, list):
            _log.warning(
                "JSON top-level dict lacks 'utterances' list (got %s)",
                type(raw_utterances).__name__,
            )
            return []
    elif isinstance(payload, list):
        raw_utterances = payload
    else:
        _log.warning(
            "JSON top-level must be dict or list (got %s)", type(payload).__name__
        )
        return []

    utterances: list[Utterance] = []
    seq_counter = 1

    for item_idx, item in enumerate(raw_utterances):
        if not isinstance(item, dict):
            _log.warning(
                "JSON utterance[%d] skipped: expected dict, got %s",
                item_idx, type(item).__name__,
            )
            continue

        text_val = item.get("text")
        if not isinstance(text_val, str) or not text_val.strip():
            _log.warning(
                "JSON utterance[%d] skipped: missing/empty 'text'", item_idx
            )
            continue

        speaker_val = item.get("speaker") or "unknown"
        if not isinstance(speaker_val, str):
            speaker_val = "unknown"
        speaker_val = speaker_val.strip() or "unknown"

        start_ms = item.get("start_ms")
        end_ms = item.get("end_ms")
        # int 校验: 排除 bool (isinstance(True, int) == True 陷阱) 和 str/float
        if start_ms is not None and (not isinstance(start_ms, int) or isinstance(start_ms, bool)):
            start_ms = None
        if end_ms is not None and (not isinstance(end_ms, int) or isinstance(end_ms, bool)):
            end_ms = None
        # 反序时间行跳过 (与 parse_srt 对称, 见 line ~380)
        if start_ms is not None and end_ms is not None and end_ms < start_ms:
            _log.warning(
                "JSON utterance[%d] skipped: end_ms (%d) < start_ms (%d)",
                item_idx, end_ms, start_ms,
            )
            continue

        try:
            utt = Utterance(
                utterance_id=make_utterance_id(meeting_id, seq_counter),
                speaker=SpeakerInfo(
                    display_name=speaker_val,
                    confidence=1.0 if speaker_val != "unknown" else 0.0,
                ),
                start_ms=start_ms,
                end_ms=end_ms,
                text=text_val.strip(),
            )
        except ValueError as exc:
            _log.warning(
                "JSON utterance[%d] skipped: schema validation failed: %s",
                item_idx, exc,
            )
            continue

        utterances.append(utt)
        seq_counter += 1

    return utterances


__all__ = [
    "UploadAdapter",
    "detect_format",
    "parse_json",
    "parse_srt",
    "parse_txt",
]


# UploadAdapter 版本, 写入 SourceInfo.adapter_version (阶段二解析规则改动时递增)
_ADAPTER_VERSION = "0.1.0"

# W1 默认语言 (若 Task 12 语言检测未落地, 或检测置信度低)
_DEFAULT_LANGUAGE: Lang = "zh"

# 架构 §4.1 line 226 硬约束: 非文本字符占比 > 30% 拒收
_NON_TEXT_CHAR_RATIO_THRESHOLD = 0.30

# 语言检测启发式阈值 (架构 §4.1 line 224, W1 用启发式代替 fasttext lid.176)
_LANG_ZH_CJK_RATIO = 0.50       # CJK 占比 >= 50% → "zh"
_LANG_EN_LATIN_RATIO = 0.70     # 拉丁字符占比 >= 70% → "en"
# 两者都不满足 → "mixed"


def _count_char_categories(text: str) -> tuple[int, int, int, int]:
    """扫一遍字符, 返回 (cjk_count, latin_count, non_text_count, total_countable)。

    - **cjk**: CJK 主+ExtA + 标点/假名 + Hangul + 全角 (与 _estimate_tokens 一致)
    - **latin**: ASCII letters + Latin-1 supplement letters (À-ÿ)
    - **non_text**: 控制字符 (非打印) + 私有区 (E000-F8FF) 等
    - **total_countable**: cjk + latin + digits + 常见标点 + whitespace (可计入语言判断的字符)

    emoji/符号 (0x1F000-0x1FAFF 等) 既不算 non_text 也不计 countable — 是合法文本
    内容, 不应触发非文本护栏, 也不参与语言判定。

    whitespace 和数字不算 non_text 但也不参与 zh/en 判断。
    """
    cjk = 0
    latin = 0
    non_text = 0
    countable = 0
    for ch in text:
        code = ord(ch)
        if ch.isspace() or ch.isdigit():
            countable += 1
            continue
        # CJK 范围 (与 embedding._estimate_tokens 一致)
        if (
            0x3000 <= code <= 0x9FFF
            or 0xAC00 <= code <= 0xD7AF
            or 0xFF00 <= code <= 0xFFEF
        ):
            cjk += 1
            countable += 1
            continue
        # 拉丁字母 (ASCII a-z / A-Z + 拉丁扩展)
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or 0x00C0 <= code <= 0x024F:
            latin += 1
            countable += 1
            continue
        # 常见标点 (英文/中文) — countable 但不参与语言判定
        if ch in ",.?!;:'\"()[]{}-_/\\|@#$%^&*+=<>~`" or 0x2000 <= code <= 0x206F:
            countable += 1
            continue
        # 表情/符号 (emoji, dingbats, 变体选择符等) — 非语言字符, 但也不是乱码,
        # 直接忽略 (既不进 non_text 也不进 countable), 避免 emoji 密集转写被误拒
        if (
            0x2600 <= code <= 0x27BF  # 杂项符号 + Dingbats
            or 0x2B00 <= code <= 0x2BFF  # 杂项符号与箭头
            or 0x1F000 <= code <= 0x1FAFF  # Emoticons / 补充符号与图形
            or 0xFE00 <= code <= 0xFE0F  # 变体选择符 (emoji 修饰)
        ):
            continue
        # 控制字符 (非打印, 除 whitespace) → non_text
        # 也把私有区 / 特殊符号 (surrogates 等) 计入 non_text
        if code < 0x20 or 0xD800 <= code <= 0xDFFF or 0xE000 <= code <= 0xF8FF:
            non_text += 1
            continue
        # 其他不认识的字符 (罕见 unicode 块) → non_text 保守计
        non_text += 1
    return cjk, latin, non_text, countable


def _detect_language(text: str) -> Lang:
    """启发式语言检测 (W1 不装 fasttext, 架构 §4.1 line 224 阶段二补真实模型)。

    - CJK 占 countable 字符 >= 50% → "zh"
    - 拉丁字母 >= 70% 且 CJK < 10% → "en"
    - 其他 → "mixed"

    **W1 限制**:
    - 不区分日语/韩语/繁体中文 (都归 "zh")
    - 短文本 (<20 字) 检测不准, 返 _DEFAULT_LANGUAGE
    - 阶段二可换 fasttext lid.176 或调 SiliconFlow language detection API
    """
    if len(text) < 20:
        return _DEFAULT_LANGUAGE
    cjk, latin, _, countable = _count_char_categories(text)
    if countable == 0:
        return _DEFAULT_LANGUAGE

    cjk_ratio = cjk / countable
    latin_ratio = latin / countable

    if cjk_ratio >= _LANG_ZH_CJK_RATIO:
        return "zh"
    if latin_ratio >= _LANG_EN_LATIN_RATIO and cjk_ratio < 0.10:
        return "en"
    return "mixed"


def _check_non_text_ratio(text: str) -> None:
    """架构 §4.1 line 226: 非文本字符 (控制字符/私有区/未识别 unicode) 占比 > 30% 拒收。

    在 fetch() 顶部调用, raise IngestionRejectedError 中断解析流程。
    """
    if not text:
        return
    _, _, non_text, _ = _count_char_categories(text)
    ratio = non_text / len(text)
    if ratio > _NON_TEXT_CHAR_RATIO_THRESHOLD:
        raise IngestionRejectedError(
            f"non-text char ratio {ratio:.1%} exceeds threshold "
            f"{_NON_TEXT_CHAR_RATIO_THRESHOLD:.0%} "
            f"(likely binary file, encoding error, or malicious input); "
            f"non_text={non_text}, total_len={len(text)}"
        )


class UploadAdapter:
    """架构 §4.1 line 207: 上传/粘贴 srt/vtt/txt/json 转写的归一化 adapter。

    **实现 IngestionAdapter Protocol** (Task 9): `source_platform="upload"` +
    `fetch() -> RawTranscript`。同时兼容 `PasteAdapter` 语义 (架构 §4.1 line 208
    "PasteAdapter 合并进 Upload, 仅 mime 判断分支") —— 走同一入口, 只是 raw text
    来源不同 (文件 vs 粘贴板)。

    **使用**:
    ```python
    adapter = UploadAdapter(raw_text=srt_content)
    transcript = adapter.fetch()  # 抛 IngestionRejectedError 若无法解析
    ```

    **契约**:
    - `meeting_id = blake3(raw_text)[:16]` (幂等: 同 raw_text → 同 id)
    - `SourceInfo.platform = "upload"`, `.adapter_version = "0.1.0"`
    - `SourceInfo.fetched_at`: adapter 开始处理时刻 (UTC, tz-aware)
    - `Provenance` 三字段由 utterances 反推 (见 `_compute_provenance`)
    - `degradations` 内嵌 (架构 §4.1 line 221 结构化上报):
      - `speaker_unknown_fallback`: count = unknown speaker 数
      - `timestamp_missing`: count = 缺 start_ms 的 utterance 数
    - `metrics["elapsed_ms"]`: adapter 总耗时

    **W1 已知限制**:
    - VTT 格式识别但**不解析** (fallback 到 parse_txt 尝试, 失败则 IngestionRejectedError);
      fetch() 会追加 `Degradation(parse_regex_failed, warn)` 提示质量降级
    - MeetingMeta.title / started_at 恒为 None (JSON 顶层元字段 W1 不提取, W2 补)
    - MeetingMeta.language 走**启发式检测** (`_detect_language`), 不区分日/韩/繁体;
      短文本 (<20 字) fallback 到默认 "zh"; 阶段二可换 fasttext lid.176
    - 非文本字符 > 30% 护栏已加 (`_check_non_text_ratio` in fetch() 顶部), 触发 IngestionRejectedError
    """

    source_platform: str = "upload"

    def __init__(self, raw_text: str) -> None:
        """构造 UploadAdapter。

        - `raw_text`: 原始上传/粘贴文本 (UTF-8; BOM 由 parse_* 内部剥离)。
        """
        self._raw_text = raw_text

    def fetch(self) -> RawTranscript:
        """归一化 raw_text -> RawTranscript。

        流程:
        1. 校验非空; 空文本立即抛 IngestionRejectedError
        2. `meeting_id = blake3(raw_text)[:16]` (幂等 key)
        3. `detect_format(raw_text)` 分派到 parse_* 函数
        4. 若 utterances 为空 → IngestionRejectedError (adapter 无法解析契约)
        5. 组装 SourceInfo / MeetingMeta / Provenance / degradations / metrics
        6. 返回 RawTranscript (schema 层 model_validator 会兜住 utterance_id 前缀 +
           空 utterances→provenance=0 等约束)

        错误契约:
        - 空 raw_text → IngestionRejectedError("empty raw_text")
        - 无法识别格式 (vtt W1 未落地) → IngestionRejectedError
        - utterances 全空 → IngestionRejectedError("all utterances failed to parse")
        - schema 校验失败 (罕见, 应由 parse_* 已过滤) → 让 Pydantic ValidationError 抛
        """
        started_at_perf = time.perf_counter_ns()
        fetched_at = datetime.now(timezone.utc)

        if not self._raw_text or not self._raw_text.strip():
            raise IngestionRejectedError("empty raw_text")

        # BOM 幂等: 剥离 UTF-8 BOM 后再算 meeting_id, 保证记事本/VSCode 存的相同内容
        # (仅 BOM 差异) 得到同一 meeting_id, 避免 Storage 层 UPSERT key 重复入库。
        # parse_* 内部仍 lstrip BOM 作为纵深防御 (幂等无害)。
        canonical = self._raw_text.lstrip("﻿")

        # 架构 §4.1 line 226: 非文本字符 > 30% 拒收 (fail-fast 早于 meeting_id 计算)
        _check_non_text_ratio(canonical)

        meeting_id = make_meeting_id(canonical)
        fmt = detect_format(canonical)

        utterances = _dispatch_parser(fmt, canonical, meeting_id)

        if not utterances:
            raise IngestionRejectedError(
                f"UploadAdapter (fmt={fmt}) parsed 0 utterances from "
                f"{len(canonical)} char raw_text; check log for skipped blocks"
            )

        elapsed_ms = (time.perf_counter_ns() - started_at_perf) // 1_000_000

        # 组装 SourceInfo
        source = SourceInfo(
            platform=self.source_platform,
            adapter_version=_ADAPTER_VERSION,
            fetched_at=fetched_at,
        )

        # 架构 §4.1 line 224: 语言检测 → meta.language (W1 启发式, 阶段二 fasttext)
        detected_lang = _detect_language(canonical)
        # JSON 顶层 `started_at` (仅 aware, 非 JSON 格式返回 None)
        json_started_at = _parse_json_started_at(canonical) if fmt == "json" else None
        meta = MeetingMeta(
            language=detected_lang,
            started_at=json_started_at,
        )

        # 组装 Provenance (根据 utterances 反推质量画像)
        provenance = _compute_provenance(utterances, source_format=fmt)

        # 组装 degradations (从 utterances 反推 unknown speaker / 缺 timestamp)
        degradations = _compute_degradations(utterances)

        # VTT fallback 到 parse_txt 的 observability: 追加 parse_regex_failed 提示
        # (架构 §4.1 line 221 的启发式失败信号; VTT 未原生解析导致大量 speaker/时间戳
        # 提取失败). UI Debug 面板可据此告知用户"VTT 建议改用 SRT 或阶段二 parse_vtt"。
        if fmt == "vtt":
            degradations.append(
                Degradation(
                    category="parse_regex_failed",
                    count=1,
                    severity="warn",
                    sample="VTT fallback to parse_txt; W1 无 parse_vtt, 质量降级",
                )
            )

        return RawTranscript(
            meeting_id=meeting_id,
            source=source,
            meta=meta,
            utterances=utterances,
            provenance=provenance,
            degradations=degradations,
            metrics={"elapsed_ms": int(elapsed_ms)},
        )


def _dispatch_parser(
    fmt: Literal["srt", "vtt", "txt", "json"],
    raw_text: str,
    meeting_id: str,
) -> list[Utterance]:
    """按 detect_format 结果分派到对应 parser。

    W1 VTT 未落地独立 parser, fallback 到 parse_txt (VTT 与 TXT 结构接近, 说话人前缀
    行内, 时间戳独立行会被 TXT 视为延续行忽略); 阶段二加 parse_vtt 单独处理。
    """
    if fmt == "srt":
        return parse_srt(raw_text, meeting_id)
    if fmt == "json":
        return parse_json(raw_text, meeting_id)
    if fmt == "vtt":
        # W1 fallback: VTT 与 TXT 结构相近, parse_txt 尝试
        _log.warning("VTT format detected but W1 has no parse_vtt; falling back to parse_txt")
        return parse_txt(raw_text, meeting_id)
    # txt (含 fmt 默认)
    return parse_txt(raw_text, meeting_id)


def _compute_provenance(
    utterances: list[Utterance],
    *,
    source_format: Literal["srt", "vtt", "txt", "json"],
) -> Provenance:
    """从 utterances 反推 Provenance 三个 0-1 float 质量画像。

    - `timestamps`: 有 start_ms 的比例 (由 utterances.start_ms 覆盖率反推, 无格式假设);
      SRT/VTT 从块结构恒有时间戳; TXT/JSON 视 payload 而定。
    - `speakers`: 非 unknown speaker 的比例。
    - `text_confidence`: 粘贴/上传场景恒 1.0 (无 ASR 置信度可用)。

    **空 utterances 边界**: 由 RawTranscript.model_validator 保证不进入此函数
    (fetch() 早已抛 IngestionRejectedError)。若真进入 (罕见), 三字段全 0.0。
    """
    if not utterances:
        return Provenance(timestamps=0.0, speakers=0.0, text_confidence=0.0)

    n = len(utterances)
    with_ts = sum(1 for u in utterances if u.start_ms is not None)
    non_unknown = sum(1 for u in utterances if u.speaker.display_name != "unknown")

    return Provenance(
        timestamps=round(with_ts / n, 3),
        speakers=round(non_unknown / n, 3),
        text_confidence=1.0,  # W1 粘贴/上传假定文本完整可信
    )


def _compute_degradations(utterances: list[Utterance]) -> list[Degradation]:
    """从 utterances 反推结构化 degradations (架构 §4.1 line 221)。

    W1 只统计 utterance 级降级 (parse_* 层跳过的块无信号, 见 observability debt);
    阶段二 W2 可补 parse_regex_failed / non_text_char_high 等 category。

    统计规则:
    - `speaker_unknown_fallback` (count = unknown speaker 数, severity=warn):
      只在有 >=1 条 unknown 时生成一条 Degradation
    - `timestamp_missing` (count = 缺 start_ms 数, severity=info):
      只在有 >=1 条缺时间戳时生成一条 Degradation
      (SRT/JSON 恒有时间戳; TXT 常见)
    """
    result: list[Degradation] = []

    # Counter 便于扩展 (若加更多 category 统计)
    counters: Counter[str] = Counter()
    for u in utterances:
        if u.speaker.display_name == "unknown":
            counters["speaker_unknown_fallback"] += 1
        if u.start_ms is None:
            counters["timestamp_missing"] += 1

    if counters["speaker_unknown_fallback"] > 0:
        result.append(
            Degradation(
                category="speaker_unknown_fallback",
                count=counters["speaker_unknown_fallback"],
                severity="warn",
            )
        )
    if counters["timestamp_missing"] > 0:
        result.append(
            Degradation(
                category="timestamp_missing",
                count=counters["timestamp_missing"],
                severity="info",
            )
        )
    return result
