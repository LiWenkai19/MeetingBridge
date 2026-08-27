"""
mb_core.chunker — 两级 chunker (L1 + L2 + 独白兜底)
==================================================

架构 §4.2 line 232-252 权威定义:

| 级别 | 是什么 | 用途 | 目标大小 |
|---|---|---|---|
| L1 utterance | 单个发言人的一次连续发言 | 精准溯源 | 变长 |
| L2 语义段 | 连续 utterance 合并 (同话题 3-8 条或时间间隔 <2 分钟) | 检索主力 | 300-600 汉字 |

- **overlap 策略**: L1 不 overlap; L2 用"拖尾一个 utterance"避免中文语义腰斩。
- **独白兜底**: 无 speaker 切换场景走 `fallback_hard_split` 按 800 token 硬切
  (架构 §4.1 line 225 + §4.2 line 251)。

## 组成 (逐 Task 增建)

- Task 13: `to_l1_chunks(utterances, meeting_id) -> list[Chunk]`
- Task 14: `to_l2_chunks(utterances, meeting_id, target_chars) -> list[Chunk]` (关键节点)
- Task 15: `fallback_hard_split(utterances, meeting_id, max_tokens) -> list[Chunk]`

## 契约

- 所有函数是**纯函数**, 输入 `list[Utterance]` + `meeting_id`, 输出 `list[Chunk]`
- 空 utterances → 空 chunks (不抛), 由调用方 (Pipeline) 决定处理
- Chunk 通过 schema 校验 (chunk_id / meeting_id / level / utterance_ids / text 长度等);
  校验失败让 Pydantic ValidationError 向外抛 (chunker bug 应 fail-fast, 与 parse_* 静默降级
  不同 —— parse_* 处理不可控的用户输入, chunker 处理已归一化的 utterances)
"""

from __future__ import annotations

import logging

from mb_core.schemas import Chunk, Utterance
from mb_shared.embedding import estimate_tokens
from mb_shared.ids import make_chunk_id_l2


_log = logging.getLogger(__name__)


# L2 chunker 参数默认值 (架构 §4.2 line 238):
# - 目标 300-600 汉字, W1 用字符数近似 (CJK 1 char ≈ 1 token; 英文场景偏低估但可接受)
# - 时间间隔阈值 2 分钟 (120_000 ms)
# - 单 L2 最多 8 条 utterance (架构声明 "3-8 条")
# - L2 text max 5000 char (Chunk._check_ids_and_level 硬约束)
_L2_TARGET_CHARS_MIN = 300
_L2_TARGET_CHARS_MAX = 600
_L2_TIME_GAP_MS = 120_000
_L2_MAX_UTTERANCES = 8
_L2_TEXT_HARD_MAX = 5000  # 与 Chunk model_validator L2 分支保持一致

# 长会议 map-reduce 分段参数 (阶段 C-1):
# - 每段目标 30k char (留 10k 缓冲给 pipeline 40k 上限 + overlap 冗余)
# - 段间拖尾 overlap 1 条 utterance (对齐 L2 chunker 的 overlap 策略)
_LONG_MEETING_SEGMENT_CHARS = 30_000
_LONG_MEETING_OVERLAP = 1


def to_l1_chunks(utterances: list[Utterance], meeting_id: str) -> list[Chunk]:
    """L1 chunker: 每条 Utterance → 一个 Chunk (架构 §4.2 line 236-237)。

    - `chunk_id = utterance_id` (L1 = utterance, ID 复用; Chunk model_validator 强制)
    - `level = "L1"`
    - `utterance_ids = [utterance_id]` (恰好 1 条)
    - `text = utterance.text` (清洗后文本, 已在 Utterance schema 校验 <=20_000 char)
    - `text_span = None` (L1 无 offset 追踪; 阶段二可加)
    - `token_count`: 用 `estimate_tokens` 从 mb_shared.embedding 复用启发式
      (与 embedding 侧一致, 无本地 tokenizer)
    - `speakers = [utterance.speaker.display_name]` (L1 单人, 1 元素)
    - `start_ms` / `end_ms`: 复用 utterance 的时间戳
    - `topic = None` (Pass1 未跑, 无话题标签)
    - `chunk_source = "l1_from_utterance"` (架构声明 3 种来源之一)

    **纯函数**, 空输入返空列表。schema 校验失败 (罕见, utterance_id 前缀 !=
    meeting_id) 让 Pydantic 抛。

    **fail-fast**: 若 utterances 非空且首条 utterance_id 前缀与 meeting_id 不匹配,
    立即抛 ValueError 帮助 caller 定位问题 (比 Pydantic 抛在 first Chunk 构造时
    更清晰)。Pipeline 内部调用 (UploadAdapter → Chunker) 保证一致, 此校验主要防御
    测试代码手写 utterances 时的 mid 打字错。

    **参数**:
    - `utterances`: 已归一化的发言列表 (通常来自 UploadAdapter.fetch())
    - `meeting_id`: 16 hex, 用于 Chunk.meeting_id 字段 + model_validator 前缀校验

    **返回**: `list[Chunk]` 与 utterances 一一对应, 长度相同。
    """
    if not utterances:
        return []

    # fail-fast: caller 若传错配的 mid, 立即抛清晰错误 (avoid Pydantic 消息缺 chunker 上下文)
    expected_prefix = meeting_id + "#"
    if not utterances[0].utterance_id.startswith(expected_prefix):
        raise ValueError(
            f"chunker meeting_id={meeting_id!r} 与 utterances[0].utterance_id="
            f"{utterances[0].utterance_id!r} 前缀不匹配; caller 传入了错配的 mid"
        )

    chunks: list[Chunk] = []
    for utt in utterances:
        chunk = Chunk(
            chunk_id=utt.utterance_id,  # L1: chunk_id == utterance_id
            meeting_id=meeting_id,
            level="L1",
            utterance_ids=[utt.utterance_id],
            text=utt.text,
            text_span=None,
            token_count=estimate_tokens(utt.text),
            speakers=[utt.speaker.display_name],
            start_ms=utt.start_ms,
            end_ms=utt.end_ms,
            topic=None,
            chunk_source="l1_from_utterance",
        )
        chunks.append(chunk)

    return chunks


def to_l2_chunks(
    utterances: list[Utterance],
    meeting_id: str,
    *,
    target_chars: tuple[int, int] = (_L2_TARGET_CHARS_MIN, _L2_TARGET_CHARS_MAX),
    time_gap_ms: int = _L2_TIME_GAP_MS,
    max_utterances: int = _L2_MAX_UTTERANCES,
) -> list[Chunk]:
    """L2 chunker: 连续 utterance 合并为 300-600 字语义段 (架构 §4.2 line 238-240)。

    **合并规则** (贪心切分, W1 无话题信息, 用时间+长度启发式):
    - 累积当前 chunk 到 `target_chars[1]` (默认 600 char) 时结束
    - 与下一条 utterance 时间间隔 > `time_gap_ms` (默认 120s) 时结束
    - 当前 chunk 已含 `max_utterances` (默认 8) 条 utterance 时结束
    - 未达 `target_chars[0]` (默认 300 char) 但满足其他结束条件时也可结束
      (小 chunk 也归入结果, 但优先合并以贴近下限)

    **Overlap 策略** (架构 §4.2 line 240 "拖尾一个 utterance"):
    - 新 chunk 从上一 chunk 的**最后一条** utterance 开始, 保持中文语义连贯
    - 例: chunk1=[u1,u2,u3], chunk2=[u3,u4,u5,u6] (u3 是 overlap)
    - **例外**: 若已消费到 utterances 末尾, 无 overlap; 若 max_utterances=1
      (罕见配置) 或不足 2 条, 不产生 L2 chunk

    **L2 强制约束** (Chunk._check_ids_and_level):
    - `utterance_ids` 至少 2 条 (若剩余 utterances 只 1 条无法拼 L2, 跳过, 由 L1 兜住)
    - `text` <= 5000 char (贪心尽量贴 target_chars[1]=600, 极少触发上限)
    - `chunk_id = make_chunk_id_l2(mid, seq)` = `<mid>#L2#<seq:05d>`

    **chunk_source**: 恒为 "heuristic" (W1 chunker 是启发式, 非 Pass1 LLM 分段;
    Pass1 落地后可产生 chunk_source="pass1" 的 L2 chunk, 与本函数并存)

    **独白场景不识别** (架构 §4.2 line 251 独白兜底走 Task 15 `fallback_hard_split`):
    - to_l2_chunks 只按时间/长度/max_utterances 贪心切分, **不检查 speaker 唯一性**
    - 独白输入 (unique speaker=1) 会正常产出多个 300-600 字 L2 chunk (speakers 只 1 元素)
    - **Pipeline 层 (Task 18) 决策**: 若 unique speaker=1, 用 fallback_hard_split 替代 to_l2_chunks;
      否则用 to_l2_chunks。此判定不在本函数, 不能从 to_l2_chunks 返回值反推独白场景。

    **chunk_source 语义**: W1 to_l2_chunks 产的 chunk 与 Task 15 fallback_hard_split
    产的 chunk 都用 `"heuristic"`, 无字段区分。W2 若需运维/回归对比可扩 Literal
    (schemas.py::Chunk.chunk_source) 加 `"heuristic_l2"` / `"heuristic_fallback"`。

    **纯函数**, 空/单条 utterances 返空列表 (需要 >= 2 条才能形成 L2)。

    **参数**:
    - `utterances`: 已归一化的发言列表, 顺序即会议时序
    - `meeting_id`: 16 hex
    - `target_chars`: (min, max) 目标字符范围; 默认 (300, 600); 要求 max > min > 0
    - `time_gap_ms`: 时间间隔阈值; 默认 120000 (2 分钟)
    - `max_utterances`: 单 L2 最多 utterance 数; 默认 8 (架构声明 3-8)

    **返回**: `list[Chunk]` level="L2", 空列表表示 utterances 不足 2 条。
    """
    if len(utterances) < 2:
        return []

    # fail-fast: caller mid 校验 (与 to_l1_chunks 一致)
    expected_prefix = meeting_id + "#"
    if not utterances[0].utterance_id.startswith(expected_prefix):
        raise ValueError(
            f"chunker meeting_id={meeting_id!r} 与 utterances[0].utterance_id="
            f"{utterances[0].utterance_id!r} 前缀不匹配"
        )

    target_min, target_max = target_chars
    if target_min <= 0 or target_max <= target_min:
        raise ValueError(
            f"target_chars 必须是 (min, max) 且 max > min > 0, 收到 {target_chars}"
        )

    chunks: list[Chunk] = []
    chunk_seq = 1
    i = 0  # 当前扫描位置
    n = len(utterances)

    while i < n:
        # 收集当前 chunk 的 utterance
        cur: list[Utterance] = [utterances[i]]
        cur_chars = _len_of_text(utterances[i].text)
        j = i + 1

        while j < n:
            u_prev = cur[-1]
            u_next = utterances[j]
            # 结束条件 1: 已达 max_utterances
            if len(cur) >= max_utterances:
                break
            # 结束条件 2: 时间间隔 > 阈值 (若有时间戳)
            if _time_gap_ms(u_prev, u_next) > time_gap_ms:
                break
            # 结束条件 3: 加进 next 后超 target_max (且当前已 >= target_min)
            next_chars = _len_of_text(u_next.text)
            if cur_chars >= target_min and cur_chars + next_chars > target_max:
                break
            # 结束条件 4: 加进 next 会超 hard max
            # 注意 combined_text 用 "\n".join() 拼接, N 条 utterance 加 (N-1) 个 '\n';
            # 用 `+ 1` 预留分隔符预算, 避免默认参数外 (如 target_chars=(4000,5000)) 时
            # 累加超 _L2_TEXT_HARD_MAX 触发 Chunk model_validator ValidationError。
            if cur_chars + next_chars + 1 > _L2_TEXT_HARD_MAX:
                break
            cur.append(u_next)
            cur_chars += next_chars + 1  # 加进的换行分隔符计入累计
            j += 1

        # 只在 cur >= 2 条时产生 L2 chunk (schema min_length=2 强制)
        if len(cur) >= 2:
            chunks.append(_build_l2_chunk(cur, meeting_id, chunk_seq))
            chunk_seq += 1
            # Overlap: 下轮从 cur 的最后一条开始 (拖尾 overlap)
            # 但若 cur 已用完到 j==n, 无 overlap
            if j >= n:
                break
            i = j - 1  # 拖尾 overlap 一条
        else:
            # cur 只 1 条, 无法拼 L2; 前进 1 步继续尝试
            i = j

    return chunks


def _len_of_text(text: str) -> int:
    """字符长度 (用于 L2 target_chars / hard_max 判断)。

    **char vs token 双度量分工**: 本函数返 char 数用于切分决策 (target_chars 与
    hard_max 都是 char 单位, 与架构 §4.2 line 238 "300-600 汉字" 一致);
    `Chunk.token_count` 字段单独用 `estimate_tokens` 计算 (embedding-oriented,
    与 mb_shared.embedding._estimate_tokens 一致)。两者度量不同不冲突。

    W1 用 `len(text)` 字符数近似 token 数; CJK 场景 1:1 准确, 英文场景略偏低
    (阶段二可换 estimate_tokens, 但 L2 目标是"语义段字数"而非"embedding token
    数", char 更直观)。
    """
    return len(text)


def _time_gap_ms(u_prev: Utterance, u_next: Utterance) -> int:
    """两条 utterance 的时间间隔 (ms); 缺时间戳时返 0 (视为无 gap, 不打断合并)。"""
    if u_prev.end_ms is None or u_next.start_ms is None:
        return 0
    return max(0, u_next.start_ms - u_prev.end_ms)


def _build_l2_chunk(
    utterances: list[Utterance],
    meeting_id: str,
    seq: int,
) -> Chunk:
    """构造单个 L2 Chunk, 从 utterances 反推字段。

    - `chunk_id = make_chunk_id_l2(mid, seq)`
    - `utterance_ids = [u.utterance_id for u in utterances]`
    - `text = "\\n".join(u.text)` 保留换行分隔
    - `speakers`: 去重保序 (dict.fromkeys 惯用式)
    - `start_ms` / `end_ms`: 首尾 utterance 的时间戳 (若有)
    - `token_count`: `estimate_tokens(text)` 与 embedding 侧一致
    - `chunk_source = "heuristic"` (架构声明 W1 chunker 属启发式)
    """
    combined_text = "\n".join(u.text for u in utterances)
    speakers = list(dict.fromkeys(u.speaker.display_name for u in utterances))
    return Chunk(
        chunk_id=make_chunk_id_l2(meeting_id, seq),
        meeting_id=meeting_id,
        level="L2",
        utterance_ids=[u.utterance_id for u in utterances],
        text=combined_text,
        text_span=None,
        token_count=estimate_tokens(combined_text),
        speakers=speakers,
        start_ms=utterances[0].start_ms,
        end_ms=utterances[-1].end_ms,
        topic=None,
        chunk_source="heuristic",
    )


# fallback_hard_split 默认参数 (架构 §4.2 line 225 + line 251):
# - 独白场景无 speaker 切换, 按 800 token 硬切边界
# - 与 to_l2_chunks 一致的 chunk_source="heuristic" (W2 可扩 heuristic_fallback)
_FALLBACK_TARGET_TOKENS = 800


def fallback_hard_split(
    utterances: list[Utterance],
    meeting_id: str,
    *,
    max_tokens: int = _FALLBACK_TARGET_TOKENS,
) -> list[Chunk]:
    """独白兜底切分: 按 token 数硬切 (架构 §4.2 line 225 + line 251)。

    **使用场景**: Pipeline (Task 18) 检测到独白 (unique speaker count == 1) 时调用,
    代替 `to_l2_chunks` 产 L2 chunk。to_l2_chunks 独白输入会正常产出多个 300-600 字
    L2 chunk (语义合理但会因 gap 阈值意外切分); fallback_hard_split 只按 token 数
    硬切, 边界更稳定, 便于独白长会议 (演讲/独角戏) 的均匀分块。

    **合并规则**:
    - 累积 utterance 到 `max_tokens` (默认 800 token) 时结束当前 chunk
    - 若单条 utterance 已超 max_tokens, 单独成一 chunk (不再切分单 utterance;
      但因 L2 utterance_ids min_length=2 强制, 单条会被 log.warning 跳过, L1 兜底)
    - **无 overlap** (与 to_l2_chunks 的拖尾 overlap 不同): 独白语义连续性高,
      overlap 收益低, 且 overlap 会让相邻 chunk 重复 token 拉高 embedding 成本

    **chunk 字段**:
    - `chunk_id = make_chunk_id_l2(mid, seq)` (与 to_l2_chunks 同 pattern)
    - `level = "L2"` (与 to_l2_chunks 一致, Chroma 单 collection 无需区分子级)
    - `chunk_source = "heuristic"` (**同 to_l2_chunks**: 架构 §4.2 line 225 独白兜底
      也算启发式; W2 可扩 Literal 加 `"heuristic_fallback"` 区分)
    - `utterance_ids` >= 2 条 (schema 强制; 若最后一 chunk 只 1 条 → log.warning 跳过)

    **纯函数**, 空/单条 utterances 返空列表。

    **参数**:
    - `utterances`: 独白输入 (Pipeline 已判 speaker 唯一); 本函数**不验证**独白性,
      非独白输入也会正常运行, 只是语义不合适 (应走 to_l2_chunks)
    - `meeting_id`: 16 hex
    - `max_tokens`: 单 chunk token 上限, 默认 800 (架构 §4.2 line 225)

    **返回**: `list[Chunk]` level="L2", 空列表表示 utterances 不足 2 条。
    """
    if len(utterances) < 2:
        return []

    # fail-fast: caller mid 校验 (与 to_l1_chunks/to_l2_chunks 一致)
    expected_prefix = meeting_id + "#"
    if not utterances[0].utterance_id.startswith(expected_prefix):
        raise ValueError(
            f"chunker meeting_id={meeting_id!r} 与 utterances[0].utterance_id="
            f"{utterances[0].utterance_id!r} 前缀不匹配"
        )

    if max_tokens <= 0:
        raise ValueError(f"max_tokens 必须 > 0, 收到 {max_tokens}")

    chunks: list[Chunk] = []
    chunk_seq = 1
    cur: list[Utterance] = []
    cur_tokens = 0

    for utt in utterances:
        utt_tokens = estimate_tokens(utt.text)
        # 若累计 + 新 utterance 超上限, 结束当前 chunk (若已有 >=2 条)
        if cur and cur_tokens + utt_tokens > max_tokens:
            if len(cur) >= 2:
                chunks.append(_build_l2_chunk(cur, meeting_id, chunk_seq))
                chunk_seq += 1
            else:
                # cur 只 1 条无法拼 L2 (schema min_length=2), 由 L1 兜底
                _log.warning(
                    "fallback_hard_split: skipping isolated 1-utterance segment "
                    "before chunk_seq=%d (L1 chunker 会独立覆盖此 utterance)",
                    chunk_seq,
                )
            cur = []
            cur_tokens = 0
        cur.append(utt)
        cur_tokens += utt_tokens

    # 收尾: 处理最后一个 chunk
    if len(cur) >= 2:
        chunks.append(_build_l2_chunk(cur, meeting_id, chunk_seq))
    elif len(cur) == 1:
        _log.warning(
            "fallback_hard_split: last segment has only 1 utterance, "
            "skipped (L1 chunker 会独立覆盖)"
        )

    return chunks


def split_long_transcript(
    utterances: list[Utterance],
    *,
    max_chars: int = _LONG_MEETING_SEGMENT_CHARS,
    overlap: int = _LONG_MEETING_OVERLAP,
) -> list[list[Utterance]]:
    """把超长转写按 utterance 边界切成多个段 (每段累计字符 < max_chars), 段间拖尾 overlap。

    阶段 C-1 map-reduce 的分段策略: >40k 的转写不能一次塞进 LLM, 切成多个段分别跑
    pipeline 再合并 (reduce)。段内 utterance 保持原顺序与原 utterance_id (全局 seq,
    **不重新编号**, 保证 meeting_id/utterance_id 幂等不变)。

    **切分规则** (贪心, 纯函数):
    - 累计字符达到 max_chars 时在当前 utterance 之后切段 (段边界必落在 utterance 之间)
    - 段间 overlap: 下一段从上一段最后 overlap 条 utterance 开始 (拖尾 overlap, 保持
      跨段上下文; 对齐 to_l2_chunks 的 overlap 策略)
    - 总字数 <= max_chars 时返回单段 (含全部 utterances)

    **边界**:
    - 空 utterances -> []
    - 单条 utterance 超 max_chars -> 该 utterance 独占一段 (不硬拆单条; 调用方 decide)
    - overlap 导致起点不前进时 (单条超限) -> 前进到下一条, 防死循环

    **纯函数**: 不产生 Chunk / 不分配 chunk_id, 只做 utterances 分组; 段的 chunk/decision
    全局编号问题由 map-reduce 层 (pipeline) 处理。
    """
    if not utterances:
        return []
    n = len(utterances)

    segments: list[list[Utterance]] = []
    i = 0
    while i < n:
        cur = [utterances[i]]
        cur_chars = _len_of_text(utterances[i].text)
        j = i + 1
        while j < n:
            next_chars = _len_of_text(utterances[j].text)
            # 加进 next 后超 max_chars -> 切段 (预留 1 个换行分隔符预算)
            if cur_chars + next_chars + 1 > max_chars:
                break
            cur.append(utterances[j])
            cur_chars += next_chars + 1
            j += 1

        segments.append(cur)
        if j >= n:
            break
        # overlap: 下段从本段最后 overlap 条开始; 若 overlap 让起点原地踏步 (本段只有
        # 1 条即单条超限), 前进到 j 避免死循环
        next_i = j - overlap
        if next_i <= i:
            next_i = j
        i = next_i

    return segments


__all__ = ["fallback_hard_split", "split_long_transcript", "to_l1_chunks", "to_l2_chunks"]
