"""
mb_storage.mappers — Pydantic schema ↔ SQLite row 双向映射 (纯函数)
==================================================================

Task 22 (W2 阶段第二步). 承担 ADR-003 决策 2 承诺的字段名 mapping + Task 21 DDL
补齐后的双向 hydrate.

## 职责边界

**含**:
- Forward: Pydantic `Utterance / Decision / Commitment / StateTransition` → row dict
  (供 sqlite_repo 的 `INSERT INTO ... VALUES (:col1, :col2, ...)` named-param 消费)
- Reverse: SQLite row (`sqlite3.Row` **或** `dict[str, Any]`, 通过 `_get` helper
  统一访问) → Pydantic 实例
- 字段名 renaming (ADR-003 决策 2): statement↔content, action↔content, deadline↔due_date,
  start_ms↔start_ts, end_ms↔end_ts
- JSON array TEXT ↔ list[str]: `made_by`, `supporting_utterance_ids`, `utterance_ids`
- FK 桥接: speaker_id / owner_participant_id / source_utterance_id 由 caller 传入

**不含** (架构外责任):
- FK 反查 (participant.display_name → id): 属 Repository 层业务逻辑
- 事务 / connection 生命周期; FTS5 sync
- Utterance seq 分配: sqlite_repo 层负责 (可能有 max(seq)+1 兜底)
- ChromaDB metadata dict 映射: W3 起单独 mapper 文件

**纯函数契约**: 所有函数无副作用、无 I/O、no sqlite3 import. 便于单测 + 未来切
Postgres 时 mapper 层零改动.

## Row 输入类型契约

reverse mapper 接受 `sqlite3.Row` 或 `dict[str, Any]`. 内部用 `_get(row, key)` 统一
访问, 因为 `sqlite3.Row` **不实现** `.get()` 方法 (只支持 `row[key]` + `key in
row.keys()` 判存在). caller 无需 `dict(row)` 转换.

## 已知 lossy 字段 (docstring 显式声明)

DDL 无对应列, forward 时丢弃, reverse 时用启发式默认值:

- `Utterance.speaker.confidence` / `normalized_id` — DDL 侧 participants 表只存
  `display_name / unified_person_id`; reverse hydrate `confidence=1.0` (有 speaker)
  或 `0.0` (无 speaker)
- `Utterance.text_original` / `lang` / `tags` — DDL 侧无对应列
- `Commitment.owner (str)` — DDL 侧只存 `owner_participant_id` FK. forward 时若
  owner_participant_id=None **且** c.owner 非 "unknown" 会 raise (强制 caller 先
  建 participant 行), 避免静默 round-trip 破坏
- SQL 侧 DDL-only metadata (`created_at` / `last_checked_at` / `transition_time` 默认):
  不进 Pydantic 对象

## StateTransition.id 契约漂移 (已知问题)

`mb_core.schemas.StateTransition` **无 id 字段**, 但 DDL `state_transitions.id` 是
PRIMARY KEY. 决策: forward mapper 让 caller 提供 id (格式 `{commitment_id}#tr#{seq}`,
mapper 加简单 assert); reverse mapper 用 NamedTuple 双值返 `(StateTransition, id)`
让 caller 保留 DB id 用于后续 UPDATE/DELETE.

已记录到 TECHNICAL.md §7.2 架构漂移. 未来若需要 Pydantic 侧承载 id, 加
`mb_core.schemas.StateTransitionId` TypeAlias 后本 mapper additive 更新.

## datetime 精度契约 (对齐 schema.py 文件顶 "created_at 时间格式契约")

- **涉及的 Pydantic 字段**: `Commitment.deadline` (Optional AwareDatetime) 和
  `StateTransition.transition_time` (required AwareDatetime).
  `Utterance` / `Decision` 无 datetime 字段 (created_at 只在 DDL 侧, SQL DEFAULT
  产生, mapper 不处理).
- SQL 侧: 毫秒精度 ISO-8601 UTC 带 Z (`2026-07-20T10:30:00.123Z`)
- Pydantic 侧: `AwareDatetime` 微秒精度带偏移
- Forward: `_dt_to_sql` 截断到毫秒, 与 SQLite `strftime('%f')` 语义一致
- Reverse: `_sql_to_dt` 用 `fromisoformat` (Py 3.11+ 原生支持 Z); 若无 tz 补 UTC
  并 log.warning (可能是用户手动 UPDATE 塞了本地时间但漏写偏移)

## JSON TEXT 列的未来重构点

`supporting_utterance_ids` / `made_by` / `utterance_ids` 现存 JSON array TEXT.
W3+ 若需 SQL 层反查 (如"包含某 utterance_id 的所有决策"), `LIKE '%uid%'` 有假阳性
(uid 含 `#` 和数字, `#100042` 会命中 `#10004`). 届时引入
`decisions_utterances` / `commitments_utterances` 独立 join 表, 本 JSON TEXT 列改
为冗余展示用. ADR-006 已预告.

## 引用

- 架构 §4.4 (line 297-307) — DDL 权威
- ADR-003 (schema/SQL 字段名解耦) — 字段名 mapping 责任在本文件
- ADR-006 (Task 21 补齐 7 列 + CHECK + FK SET NULL)
- schema.py 顶部 "契约" 节 — PRAGMA / created_at / CHECK 值集
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any, Final, NamedTuple, TypedDict, get_args

from mb_core.schemas import (
    Commitment,
    CommitmentState,
    Contradiction,
    Decision,
    Fact,
    SpeakerInfo,
    StateTransition,
    Utterance,
)

_log = logging.getLogger(__name__)

__all__ = [
    "CommitmentRow",
    "CommitmentWithState",
    "ContradictionRow",
    "DecisionRow",
    "FactRow",
    "StateTransitionRow",
    "StateTransitionWithId",
    "UtteranceRow",
    "commitment_to_row",
    "contradiction_to_row",
    "decision_to_row",
    "dt_to_sql",
    "fact_to_row",
    "row_to_commitment",
    "row_to_contradiction",
    "row_to_decision",
    "row_to_fact",
    "row_to_state_transition",
    "row_to_utterance",
    "sql_to_dt",
    "state_transition_to_row",
    "utterance_to_row",
]


# ─── CHECK 值集常量 (与 mb_core.schemas Literal 一一对齐, 与 schema.py 呼应) ─────
#
# **改一处改两处**: 修改 mb_core.schemas 里对应的 Literal 时, 同步更新本文件
# **和** schema.py 的相应私有常量 (schema.py 也维护自己的 `_COMMITMENT_STATES` 等).
# 不 from schema.py import 避免 storage 内部耦合; 不 from mb_core import 避免
# storage→core 依赖反转 (ADR-003 分层意图, 见 schema.py 文件顶注释).

_COMMITMENT_STATES: Final[frozenset[str]] = frozenset(get_args(CommitmentState))


# ─── Row 访问 helper (sqlite3.Row 或 dict 通用) ─────────────────


def _get(row: Mapping[str, Any] | sqlite3.Row, key: str, default: Any = None) -> Any:
    """从 row 里取 key. 兼容 `sqlite3.Row` (无 .get) 和 `dict[str, Any]` (有 .get).

    `sqlite3.Row` 的存在检查: `key in row.keys()`. `sqlite3.Row[missing_key]`
    抛 IndexError, 因此需先 keys() 检查.
    """
    if isinstance(row, sqlite3.Row):
        return row[key] if key in row.keys() else default
    return row.get(key, default)


# ─── datetime 精度对齐 helpers ─────────────────────────────────


_SQL_DATETIME_FMT: Final[str] = "%Y-%m-%dT%H:%M:%S"


def dt_to_sql(dt: datetime) -> str:
    """Pydantic AwareDatetime → SQL 毫秒精度 ISO 字符串 (带 Z).

    输入必须是 tz-aware (Pydantic AwareDatetime 强制). 输出统一 UTC + 毫秒 + Z 后缀,
    与 schema.py DDL DEFAULT 的 `strftime('%Y-%m-%dT%H:%M:%fZ', 'now')` 格式一致.
    毫秒是截断 (`us // 1000`) 与 SQLite `%f` 一致, 非四舍五入.

    Public API: sqlite_repo 层直接 import 复用 (避免每个 caller 重造毫秒对齐).
    """
    if dt.tzinfo is None:
        raise ValueError(f"dt_to_sql 需要 tz-aware datetime, 收到 naive: {dt!r}")
    dt_utc = dt.astimezone(UTC)
    ms = dt_utc.microsecond // 1000
    return f"{dt_utc.strftime(_SQL_DATETIME_FMT)}.{ms:03d}Z"


# 向后兼容 alias (内部代码可能引用 `_dt_to_sql`; 单元测试也用): 保留一段时间.
_dt_to_sql = dt_to_sql


def sql_to_dt(s: str) -> datetime:
    """SQL ISO 字符串 → Python datetime (tz-aware UTC).

    支持三种格式:
    - `'2026-07-20T10:30:00.123Z'` (Z 后缀, mapper forward 产生)
    - `'2026-07-20T10:30:00.123456+00:00'` (Pydantic isoformat 带偏移)
    - `'2026-07-20T10:30:00'` (无时区; **视为 UTC 并 log.warning**)

    Python 3.11+ `fromisoformat` 原生支持 Z 后缀.

    **警告**: naive 字符串会 log.warning 但不 raise —— 用户可能手动
    `UPDATE ... SET due_date='2026-08-01T18:00:00'` (本意本地时间 CST+08 但漏写偏移),
    mapper 视为 UTC 会静默产生 8h 偏移. 日志便于运维在 log tail 中发现.

    Public API: 见 dt_to_sql 说明.
    """
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        _log.warning(
            "sql_to_dt 收到 naive datetime %r, 补 UTC. "
            "若用户手动 UPDATE 塞本地时间但漏写偏移, 会产生时区漂移",
            s,
        )
        dt = dt.replace(tzinfo=UTC)
    return dt


# 向后兼容 alias.
_sql_to_dt = sql_to_dt


# ─── JSON array TEXT ↔ list helpers ─────────────────────────────


def _list_to_json(items: list[str]) -> str:
    """list[str] → JSON array TEXT (紧凑, 无 ASCII 逃逸, 便于人肉查库)."""
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def _json_to_list(s: str) -> list[str]:
    """JSON array TEXT → list[str]. 空字符串 / 'null' 返 []. 非 list 或 elem 非 str raise.

    **注**: `json.JSONDecodeError` 是 `ValueError` 子类, 上层 `except ValueError` 会捕获.
    """
    if not s or s == "null":
        return []
    parsed = json.loads(s)
    if not isinstance(parsed, list):
        raise ValueError(f"expected JSON array, got {type(parsed).__name__}: {s[:80]}")
    if not all(isinstance(x, str) for x in parsed):
        raise ValueError(f"JSON array must contain only str, got: {s[:80]}")
    return parsed


# ─── Utterance ↔ utterances 行 ─────────────────────────────────


class UtteranceRow(TypedDict):
    """utterances 表 INSERT/SELECT 的 row shape (与 schema.py DDL 对齐)."""

    id: str
    meeting_id: str
    speaker_id: str | None
    start_ts: int | None
    end_ts: int | None
    text: str
    seq: int


def utterance_to_row(
    u: Utterance,
    *,
    meeting_id: str,
    speaker_id: str | None,
    seq: int,
) -> UtteranceRow:
    """Utterance (Pydantic) → utterances 行 dict.

    caller 责任:
    - `meeting_id`: 从 RawTranscript.meeting_id 传入.
    - `speaker_id`: participants 表反查得; None 表示 unknown / 未建 participant.
    - `seq`: utterance 在会议内的序号. mapper 不 parse utterance_id, 由 caller
      决定 (通常 sqlite_repo 从 `int(uid.rsplit('#', 1)[-1])` 或 `MAX(seq)+1`).

    Lossy: speaker.confidence / normalized_id / text_original / lang / tags 在 SQL
    侧无列, 丢弃.
    """
    return {
        "id": u.utterance_id,
        "meeting_id": meeting_id,
        "speaker_id": speaker_id,
        "start_ts": u.start_ms,
        "end_ts": u.end_ms,
        "text": u.text,
        "seq": seq,
    }


def row_to_utterance(
    row: Mapping[str, Any] | sqlite3.Row,
    *,
    speaker_display_name: str | None,
) -> Utterance:
    """utterances 行 → Utterance.

    caller 责任:
    - `speaker_display_name`: 通过 JOIN 或额外 query 从 participants 表拿; None
      表示 unknown speaker.

    **注意**: `speaker_id=NULL` 在 DDL 侧有三种可能语义, mapper **无法区分**, 一律
    映射到 `SpeakerInfo(display_name="unknown", confidence=0.0)`:
    (a) 原文本就无 speaker (系统消息 / anonymous);
    (b) participant 行被删触发 ON DELETE SET NULL;
    (c) adapter 正则解析失败 fallback (架构 §5.1 line 92-93 语义).

    下游若需精细区分, 应在 Repository 层根据业务上下文判定, 不依赖 confidence 值.

    Lossy 反向: normalized_id=None / text_original=None / lang=None / tags=[].
    """
    if speaker_display_name is None:
        speaker = SpeakerInfo(display_name="unknown", confidence=0.0)
    else:
        speaker = SpeakerInfo(display_name=speaker_display_name, confidence=1.0)

    return Utterance(
        utterance_id=_get(row, "id"),
        speaker=speaker,
        start_ms=_get(row, "start_ts"),
        end_ms=_get(row, "end_ts"),
        text=_get(row, "text"),
        text_original=None,
        lang=None,
        tags=[],
    )


# ─── Decision ↔ decisions 行 ────────────────────────────────────


class DecisionRow(TypedDict):
    """decisions 表 shape (schema.py DDL + ADR-006 补齐 made_by/quote)."""

    id: str
    meeting_id: str
    content: str
    decision_type: str
    confidence: float
    made_by: str
    supporting_utterance_ids: str
    quote: str
    parent_decision_id: str | None


def decision_to_row(d: Decision, *, meeting_id: str) -> DecisionRow:
    """Decision → decisions 行. 字段 renaming (ADR-003 决策 2): statement→content."""
    return {
        "id": d.id,
        "meeting_id": meeting_id,
        "content": d.statement,
        "decision_type": d.decision_type,
        "confidence": d.confidence,
        "made_by": _list_to_json(d.made_by),
        "supporting_utterance_ids": _list_to_json(d.utterance_ids),
        "quote": d.quote,
        "parent_decision_id": d.parent_decision_id,
    }


def row_to_decision(row: Mapping[str, Any] | sqlite3.Row) -> Decision:
    """decisions 行 → Decision. content→statement, supporting_utterance_ids→utterance_ids.

    parent_decision_id: 空字符串归一化为 None (防御 DB 里可能存在的旧格式或手写数据;
    Pydantic 侧 DecisionId | None 用 pattern 校验元素, '' 不符 pattern 直接 raise).
    """
    return Decision(
        id=_get(row, "id"),
        statement=_get(row, "content"),
        decision_type=_get(row, "decision_type"),
        made_by=_json_to_list(_get(row, "made_by")),
        utterance_ids=_json_to_list(_get(row, "supporting_utterance_ids")),
        quote=_get(row, "quote"),
        parent_decision_id=_get(row, "parent_decision_id") or None,
        confidence=_get(row, "confidence"),
    )


# ─── Commitment ↔ commitments 行 ────────────────────────────────


class CommitmentRow(TypedDict):
    """commitments 表 shape (schema.py DDL + ADR-006)."""

    id: str
    meeting_id: str
    owner_participant_id: str | None
    content: str
    due_date: str | None
    current_state: str
    confidence: float
    quote: str
    supporting_utterance_ids: str
    source_utterance_id: str | None
    deadline_expression: str | None


class CommitmentWithState(NamedTuple):
    """`row_to_commitment` 的双值返回, 让 caller 显式访问属性.

    `commitment.action` / `current_state` 比 tuple unpack 更 IDE 友好.
    向后兼容 tuple 解构 (`c, s = row_to_commitment(...)` 依然能用).
    """

    commitment: Commitment
    current_state: CommitmentState


def commitment_to_row(
    c: Commitment,
    *,
    meeting_id: str,
    owner_participant_id: str | None,
    current_state: CommitmentState = "PENDING",
) -> CommitmentRow:
    """Commitment → commitments 行. 字段 renaming: action→content, deadline→due_date.

    caller 责任:
    - `meeting_id`: 从 pipeline output 传入.
    - `owner_participant_id`: participants 表反查. **约束**: 若为 None 且 c.owner
      不是 "unknown", raise ValueError —— 强制 caller 先在 participants 表建
      (display_name=c.owner) 行再传 id, 避免 c.owner 字符串静默丢失 (Pydantic
      Commitment.owner 是 required, round-trip 会破坏).
    - `current_state`: 默认 'PENDING' 对齐 Commitment.initial_state.
      **Commitment.initial_state 只承载"创建时状态"**, 不承载 DB 当前值; UPDATE
      承诺状态时 caller 显式传新值. Runtime 校验值集 (类型系统不 gate Literal).

    source_utterance_id: 从 utterance_ids[0] 取第一条作为主要溯源锚 (UI [n] 引用用).
    supporting_utterance_ids: JSON 化全部 utterance_ids.
    """
    if current_state not in _COMMITMENT_STATES:
        raise ValueError(
            f"非法 current_state={current_state!r}, 期望 {sorted(_COMMITMENT_STATES)}"
        )
    if owner_participant_id is None and c.owner and c.owner != "unknown":
        raise ValueError(
            f"commitment_to_row: owner_participant_id=None 但 c.owner={c.owner!r} 非 unknown; "
            "caller 须先在 participants 表建行, round-trip 才不丢 owner. "
            "若确实允许 owner 丢失, 显式传 c.owner='unknown'."
        )
    return {
        "id": c.id,
        "meeting_id": meeting_id,
        "owner_participant_id": owner_participant_id,
        "content": c.action,
        "due_date": _dt_to_sql(c.deadline) if c.deadline is not None else None,
        "current_state": current_state,
        "confidence": c.confidence,
        "quote": c.quote,
        "supporting_utterance_ids": _list_to_json(c.utterance_ids),
        "source_utterance_id": c.utterance_ids[0] if c.utterance_ids else None,
        "deadline_expression": c.deadline_expression,
    }


def row_to_commitment(
    row: Mapping[str, Any] | sqlite3.Row,
) -> CommitmentWithState:
    """commitments 行 → (Commitment, current_state) via NamedTuple.

    **caller 责任**: 若 owner_participant_id 非空, 须先 JOIN participants 表补
    `owner_display_name` 字段. 若 owner_display_name 为 None **且**
    owner_participant_id 也为 None, mapper fallback owner="unknown"; 若
    owner_participant_id 非空但 owner_display_name 为 None (JOIN 失败或
    participant 已被删), raise ValueError —— 避免静默污染真实数据.

    current_state 独立返回: 见 `CommitmentWithState` docstring.
    """
    owner_pid = _get(row, "owner_participant_id")
    owner_name = _get(row, "owner_display_name")
    if owner_pid is not None and owner_name is None:
        raise ValueError(
            f"row_to_commitment: owner_participant_id={owner_pid!r} 非空但 "
            "owner_display_name 未提供 (JOIN 未 include 或 participant 已被删). "
            "caller 应 LEFT JOIN participants ON commitments.owner_participant_id=p.id "
            "并 SELECT p.display_name AS owner_display_name."
        )
    owner = owner_name if owner_name else "unknown"

    due_str = _get(row, "due_date")
    deadline = _sql_to_dt(due_str) if due_str else None

    commitment = Commitment(
        id=_get(row, "id"),
        owner=owner,
        action=_get(row, "content"),
        deadline=deadline,
        deadline_expression=_get(row, "deadline_expression"),
        utterance_ids=_json_to_list(_get(row, "supporting_utterance_ids")),
        quote=_get(row, "quote"),
        confidence=_get(row, "confidence"),
        # initial_state 走 default "PENDING" (Pydantic 侧唯一合法值)
    )
    return CommitmentWithState(commitment=commitment, current_state=_get(row, "current_state"))


# ─── StateTransition ↔ state_transitions 行 ─────────────────────


class StateTransitionRow(TypedDict):
    """state_transitions 表 shape (schema.py DDL + ADR-006 confidence)."""

    id: str
    commitment_id: str
    from_state: str
    to_state: str
    transition_time: str
    trigger: str
    confidence: float
    evidence_meeting_id: str | None
    evidence_chunk_id: str | None
    reasoning: str | None


class StateTransitionWithId(NamedTuple):
    """`row_to_state_transition` 的双值返回, 让 caller 保留 DB id 用于 UPDATE/DELETE.

    见文件顶部 "StateTransition.id 契约漂移" 节: Pydantic StateTransition 无 id 字段,
    但 DDL 侧有 PRIMARY KEY id. 双值返回避免 caller 二次查询.
    """

    transition: StateTransition
    id: str


def state_transition_to_row(
    t: StateTransition,
    *,
    id: str,
) -> StateTransitionRow:
    """StateTransition → state_transitions 行.

    **caller 责任**: 提供 `id` (格式 `{commitment_id}#tr#{seq}`, mapper assert 简单
    格式而非 pattern —— pattern 校验是 mb_core.schemas 层责任, 未来引入
    `StateTransitionId` TypeAlias 时统一).

    LLM trigger 的 evidence 强制检查已在 StateTransition.model_validator (schema.py
    的 CHECK 约束由 SQL 侧兜底), mapper 不重复.
    """
    if "#tr#" not in id:
        raise ValueError(
            f"state_transition_to_row.id 格式非法: {id!r}, "
            f"期望 '{{commitment_id}}#tr#{{seq}}'"
        )
    return {
        "id": id,
        "commitment_id": t.commitment_id,
        "from_state": t.from_state,
        "to_state": t.to_state,
        "transition_time": _dt_to_sql(t.transition_time),
        "trigger": t.trigger,
        "confidence": t.confidence,
        "evidence_meeting_id": t.evidence_meeting_id,
        "evidence_chunk_id": t.evidence_chunk_id,
        "reasoning": t.reasoning,
    }


def row_to_state_transition(
    row: Mapping[str, Any] | sqlite3.Row,
) -> StateTransitionWithId:
    """state_transitions 行 → (StateTransition, id) via NamedTuple.

    reasoning 反向 hydrate: 若 DB 为 NULL (RULE/MANUAL 允许), fallback 空字符串.
    schema.py Pydantic `StateTransition.reasoning: str = Field(..., max_length=2000)`
    无 min_length, `""` 合法.
    """
    transition = StateTransition(
        commitment_id=_get(row, "commitment_id"),
        from_state=_get(row, "from_state"),
        to_state=_get(row, "to_state"),
        transition_time=_sql_to_dt(_get(row, "transition_time")),
        trigger=_get(row, "trigger"),
        evidence_meeting_id=_get(row, "evidence_meeting_id"),
        evidence_chunk_id=_get(row, "evidence_chunk_id"),
        reasoning=_get(row, "reasoning") or "",
        confidence=_get(row, "confidence"),
    )
    return StateTransitionWithId(transition=transition, id=_get(row, "id"))


# ─── Contradiction ↔ contradictions 行 ──────────────────────────
#
# 矛盾是「引用型」实体: 字段与 Pydantic 一一同名, 无 Commitment 那种
# owner → owner_participant_id FK 反查。mapper 很薄, 只做 reasoning NULL → "" 反向
# 补齐 (对齐 StateTransition), 以及 project_id 由 caller 传入 (DDL 有列但
# Contradiction Pydantic 侧不承载 project_id —— 与 Commitment 不承载 meeting_id 同理)。


class ContradictionRow(TypedDict):
    """contradictions 表 INSERT 的 row shape (与 schema.py DDL 对齐)。"""

    id: str
    project_id: str | None
    type: str
    severity: str
    status: str
    description: str
    entity_kind_a: str
    entity_id_a: str | None
    entity_kind_b: str
    entity_id_b: str | None
    detected_meeting_id: str
    evidence_chunk_id: str | None
    reasoning: str | None
    confidence: float


def contradiction_to_row(c: Contradiction, *, project_id: str | None) -> ContradictionRow:
    """Contradiction → contradictions 行。无字段改名（DDL 与 schema 同名词）。

    - `project_id`: 由 caller (检测器) 传入, 表示「矛盾在哪个项目语境下被检出」;
      Pydantic Contradiction 不承载它 (对齐 Commitment 不承载 meeting_id)。
    - `created_at` 不进 row: DDL DEFAULT 产生 (对齐 decisions/commitments 的 created_at)。
    """
    return {
        "id": c.id,
        "project_id": project_id,
        "type": c.type,
        "severity": c.severity,
        "status": c.status,
        "description": c.description,
        "entity_kind_a": c.entity_kind_a,
        "entity_id_a": c.entity_id_a,
        "entity_kind_b": c.entity_kind_b,
        "entity_id_b": c.entity_id_b,
        "detected_meeting_id": c.detected_meeting_id,
        "evidence_chunk_id": c.evidence_chunk_id,
        "reasoning": c.reasoning,
        "confidence": c.confidence,
    }


def row_to_contradiction(row: Mapping[str, Any] | sqlite3.Row) -> Contradiction:
    """contradictions 行 → Contradiction。reasoning NULL → ""（对齐 StateTransition 反hydrate）。

    created_at 是 DDL-only 元数据, 不进 Pydantic 对象。
    """
    return Contradiction(
        id=_get(row, "id"),
        type=_get(row, "type"),
        severity=_get(row, "severity"),
        status=_get(row, "status"),
        description=_get(row, "description"),
        entity_kind_a=_get(row, "entity_kind_a"),
        entity_id_a=_get(row, "entity_id_a"),
        entity_kind_b=_get(row, "entity_kind_b"),
        entity_id_b=_get(row, "entity_id_b"),
        detected_meeting_id=_get(row, "detected_meeting_id"),
        evidence_chunk_id=_get(row, "evidence_chunk_id"),
        reasoning=_get(row, "reasoning") or "",
        confidence=_get(row, "confidence"),
    )


# ─── Fact ↔ facts 行 ───────────────────────────────────────────
#
# 时序事实层 (ADR-013, Step 2)。facts 表无枚举 CHECK (entity/attribute/value 自由文本)、
# 无 project_id 列, 故本 mapper 比 contradiction 更薄 —— 只做 date↔ISO TEXT 转换
# (valid_from/valid_to 复用 meetings.meeting_date 的同一约定: date.isoformat() /
# date.fromisoformat(), 见 sqlite_repo._insert_meeting_row)。id/source_meeting_id 由
# caller (extractor) 填, 无 FK 反查。


class FactRow(TypedDict):
    """facts 表 INSERT/SELECT 的 row shape (与 schema.py DDL 对齐)。"""

    id: str
    entity: str
    attribute: str
    value: str
    valid_from: str | None   # ISO date TEXT; None 保持 None
    valid_to: str | None
    source_meeting_id: str
    quote: str
    confidence: float


def fact_to_row(f: Fact) -> FactRow:
    """Fact → facts 行。valid_from/valid_to date → ISO TEXT (复用 meetings.meeting_date 约定)。

    created_at 不进 row: DDL DEFAULT 产生 (对齐 decisions/commitments 的 created_at)。
    """
    return {
        "id": f.id,
        "entity": f.entity,
        "attribute": f.attribute,
        "value": f.value,
        "valid_from": f.valid_from.isoformat() if f.valid_from is not None else None,
        "valid_to": f.valid_to.isoformat() if f.valid_to is not None else None,
        "source_meeting_id": f.source_meeting_id,
        "quote": f.quote,
        "confidence": f.confidence,
    }


def row_to_fact(row: Mapping[str, Any] | sqlite3.Row) -> Fact:
    """facts 行 → Fact。valid_from/valid_to ISO TEXT → date (NULL → None)。"""
    valid_from = _get(row, "valid_from")
    valid_to = _get(row, "valid_to")
    return Fact(
        id=_get(row, "id"),
        entity=_get(row, "entity"),
        attribute=_get(row, "attribute"),
        value=_get(row, "value"),
        valid_from=date.fromisoformat(valid_from) if valid_from else None,
        valid_to=date.fromisoformat(valid_to) if valid_to else None,
        source_meeting_id=_get(row, "source_meeting_id"),
        quote=_get(row, "quote"),
        confidence=_get(row, "confidence"),
    )
