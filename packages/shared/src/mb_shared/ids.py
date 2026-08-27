"""
mb_shared.ids — ID 工厂函数
============================

生成 meeting_id / utterance_id / chunk_id / decision_id / commitment_id,
统一 blake3 短哈希 + zero-pad seq,输出保证匹配 mb_core.schemas 的 pattern:

- meeting_id       : 16 hex          (blake3(canonical)[:16])
- utterance_id     : <mid>#<seq:5>   例 "a1b2c3d4e5f6g7h8#00042"
- chunk_id_l1      : 直接等于 utterance_id (L1 chunk = utterance)
- chunk_id_l2      : <mid>#L2#<seq:5> 例 "a1b2c3d4e5f6g7h8#L2#00003"
- decision_id      : <mid>#dec#<seq:5> 例 "a1b2c3d4e5f6g7h8#dec#00001"
- commitment_id    : <mid>#com#<seq:5>

## 契约

- 输入相同 canonical_content → 输出相同 meeting_id (幂等)
- seq 部分 zero-pad 到 5 位十进制 (与 UTTERANCE_ID_PATTERN 的 \\d{5,10} 匹配下限对齐)
- seq >= 0 且 <= 99_999_999 (8 位) 时正常;超过报错 (提示阶段二扩位数)
- 所有函数都是**纯函数**,无 IO / 无状态

## 引用关系

工厂函数不 import `mb_core.schemas` (避免包间循环依赖);
输出格式由本模块 docstring 描述的正则手动维护,与 schemas.py 里的 pattern 保持一致。
未来若 pattern 改动,两侧需同步。
"""

from __future__ import annotations

import blake3


# seq 位数下限 5 位 (来自 schemas.py UTTERANCE_ID_PATTERN 的 \d{5,10});
# 超过 8 位 (99_999_999) 说明单场会议有 1 亿条 utterance/chunk,不现实,提前挡。
_SEQ_MIN_WIDTH = 5
_SEQ_MAX_VALUE = 99_999_999


def blake3_short(content: bytes | str, n: int = 16) -> str:
    """blake3 哈希取前 n 个 hex 字符 (小写)。

    - `content`: 输入 (str 会被 utf-8 编码;bytes 直接 hash)。
    - `n`: 输出 hex 长度,1-64 之间。默认 16 = 8 字节 = 64 bit 熵,
      对 W1 期单机 <100 场会议远远够 (碰撞概率 1e-19 级)。

    幂等: 相同 content + 相同 n → 相同输出。
    """
    if not 1 <= n <= 64:
        raise ValueError(f"blake3_short(n={n}): n 必须在 1-64 之间")
    if isinstance(content, str):
        content = content.encode("utf-8")
    return blake3.blake3(content).hexdigest(length=(n + 1) // 2)[:n]


def make_meeting_id(canonical_content: bytes | str) -> str:
    """生成 meeting_id (架构 §5.1 line 501 = `blake3(canonical_content)[:16]`)。

    canonical_content 应由 adapter 生成 —— 通常是清洗后的所有 utterance.text
    顺序拼接,保证同一份内容 = 同一 meeting_id (幂等)。

    输出匹配 `MEETING_ID_PATTERN = r"^[a-f0-9]{16}$"`。
    """
    return blake3_short(canonical_content, n=16)


def make_meeting_pk(project_id: str | None, meeting_id: str) -> str:
    """生成合成业务主键 meeting_pk (ADR-010)。

    meeting_pk = blake3(project_id + NUL + meeting_id)[:16]; NUL 字节防拼接碰撞。
    - 同一段转写不同项目 -> 不同 pk -> 各存一行 (支持"同会议多项目")
    - 同项目同转写 -> 同 pk -> 前置查重命中 (省 3 分钟 pipeline)
    - project_id=None 与 "" 归一 (都算"无项目", 空串占位)

    meeting_pk 作 meetings 逻辑主键 (子表外键 + Chroma metadata 锚点);
    meeting_id 降级为内容指纹 (chunk_id/utterance_id 前缀 + 检索锚点)。
    输出 16 hex, 复用 MEETING_ID_PATTERN 校验。
    """
    _validate_meeting_id(meeting_id)
    proj = (project_id or "").strip()
    return blake3_short(f"{proj}\x00{meeting_id}", n=16)


def _validate_meeting_id(meeting_id: str) -> None:
    """内部: 校验 meeting_id 长度和字符集,防止 ID 工厂被非法 meeting_id 污染。"""
    if len(meeting_id) != 16:
        raise ValueError(
            f"meeting_id={meeting_id!r} 长度必须为 16, 收到 {len(meeting_id)}"
        )
    if not all(c in "0123456789abcdef" for c in meeting_id):
        raise ValueError(
            f"meeting_id={meeting_id!r} 必须是小写 hex (0-9, a-f)"
        )


def _format_seq(seq: int) -> str:
    """把 seq 整数格式化为 zero-pad 5 位十进制字符串;超过 5 位自然延展 (最多 8 位)。"""
    if seq < 0 or seq > _SEQ_MAX_VALUE:
        raise ValueError(
            f"seq={seq} 超出合法范围 [0, {_SEQ_MAX_VALUE}]"
        )
    return f"{seq:0{_SEQ_MIN_WIDTH}d}"


def make_utterance_id(meeting_id: str, seq: int) -> str:
    """生成 utterance_id (架构 §5.1 line 491 格式)。

    - `meeting_id`: 16 位 hex,通常来自 `make_meeting_id`。
    - `seq`: >= 0 且 <= 99999999 的整数;通常是 utterance 在会议中的顺序 (从 0 或 1 起,由 adapter 决定)。

    输出匹配 `UTTERANCE_ID_PATTERN = r"^[a-f0-9]{16}#\\d{5,10}$"`。
    """
    _validate_meeting_id(meeting_id)
    return f"{meeting_id}#{_format_seq(seq)}"


def make_chunk_id_l2(meeting_id: str, seq: int) -> str:
    """生成 L2 chunk_id (架构 §5.2 line 517 + Task 1c 决策)。

    L1 chunk_id 直接等于 utterance_id (由 chunker 直接复用),本模块不提供
    `make_chunk_id_l1` 函数 —— 因 L1 = utterance,复用 make_utterance_id 即可。

    输出匹配 `CHUNK_ID_PATTERN` L2 分支 `<mid>#L2#<seq>`。
    """
    _validate_meeting_id(meeting_id)
    return f"{meeting_id}#L2#{_format_seq(seq)}"


def make_decision_id(meeting_id: str, seq: int) -> str:
    """生成 decision_id (Task 1c ADR-003 决策 5)。

    输出匹配 `DECISION_ID_PATTERN = r"^[a-f0-9]{16}#dec#\\d{5,10}$"`。
    """
    _validate_meeting_id(meeting_id)
    return f"{meeting_id}#dec#{_format_seq(seq)}"


def make_commitment_id(meeting_id: str, seq: int) -> str:
    """生成 commitment_id (Task 1c ADR-003 决策 5)。

    输出匹配 `COMMITMENT_ID_PATTERN = r"^[a-f0-9]{16}#com#\\d{5,10}$"`。
    """
    _validate_meeting_id(meeting_id)
    return f"{meeting_id}#com#{_format_seq(seq)}"


def make_transition_id(commitment_id: str, seq: int) -> str:
    """生成 state_transition id。

    格式: `<commitment_id>#tr#<seq>` (Task 35 CommitmentTracker)。
    """
    return f"{commitment_id}#tr#{_format_seq(seq)}"


def make_contradiction_id(
    type_: str,
    entity_id_a: str | None,
    entity_id_b: str | None,
    detected_meeting_id: str,
) -> str:
    """blake3(type + NUL + a + NUL + b + NUL + detected_meeting_id)[:16]。

    幂等：同一对实体在同一会议里被检测出的矛盾，重跑检测器得到相同 id，
    repo 层 ON CONFLICT(id) DO NOTHING 去重（对齐 meeting_id 的「同一内容=同一 id」哲学）。
    """
    _validate_meeting_id(detected_meeting_id)
    canonical = f"{type_}\x00{entity_id_a or ''}\x00{entity_id_b or ''}\x00{detected_meeting_id}"
    return blake3_short(canonical, n=16)


def make_fact_id(entity: str, attribute: str, value: str, source_meeting_id: str) -> str:
    """blake3(entity + NUL + attribute + NUL + value + NUL + source_meeting_id)[:16]。

    幂等：同一会议抽取出的同一事实 (同 entity+attribute+value) 重跑得到相同 id，
    repo 层 ON CONFLICT(id) DO NOTHING 去重（对齐 make_contradiction_id 的「内容哈希」哲学）。
    注意：value 是自由文本，跨轮措辞变化（「100万」vs「100万元」）会产生不同 id，
    这是 MVP 已知局限（归一化是后续工作），见 ADR-013 D6。
    """
    _validate_meeting_id(source_meeting_id)
    canonical = f"{entity}\x00{attribute}\x00{value}\x00{source_meeting_id}"
    return blake3_short(canonical, n=16)


__all__ = [
    "blake3_short",
    "make_chunk_id_l2",
    "make_commitment_id",
    "make_contradiction_id",
    "make_decision_id",
    "make_fact_id",
    "make_meeting_id",
    "make_meeting_pk",
    "make_transition_id",
    "make_utterance_id",
]
