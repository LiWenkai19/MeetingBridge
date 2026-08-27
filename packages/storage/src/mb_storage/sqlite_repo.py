"""
mb_storage.sqlite_repo — SQLite 具体读写函数 (Task 23-24, W2 Storage)
===================================================================

架构 §6 line 660 明确 "具体函数, 不做抽象 Repository". 本文件集中 SQLite CRUD:
Task 23 消费 `PipelineOutput` 单事务写完 6 张主表 + FTS5 同步; Task 24 补只读查询
(meeting 列表/详情、按会议 hydrate、FTS5 搜索、决策祖先递归 CTE).

## Task 23 落地范围

**含**:
- `insert_meeting(conn, output, *, project_id=None)` — 顶层 saga 式入口, 单事务包
  6 张表 INSERT + FTS5 sync
- 模块私有 helpers (`_ensure_project` / `_insert_meeting_row` / `_insert_participants` /
  `_insert_utterances_batch` / `_insert_decisions` / `_insert_commitments`)
- `seq_from_utterance_id(uid)` — Task 22 backlog helper (从 `#00042` 后缀 parse int)
- 幂等: `INSERT OR IGNORE` on meetings.id + participants (display_name, meeting_id)
  唯一约束由业务侧保证 (participant.id 由本文件生成: `{meeting_id}#p#{seq}`)

**不含** (下一 Task 或更后):
- 查询 (SELECT / list_meetings / get_commitment_by_id / get_transitions_by_commitment)
- UPDATE / DELETE (state_transitions 追加 + commitments.current_state 更新)
- Chroma 联动 (架构 §4.4 line 331-337 saga 的 Chroma 段) — ADR-004 spike 通过后独立 Task
- state_transitions 写入 (无 pipeline 直接产物, W6 CommitmentTracker 时才用)
- FTS5 AFTER INSERT/UPDATE/DELETE triggers — 本 Task 用**手动 INSERT INTO
  utterances_fts** 显式同步, 避免过早把 sync 语义绑进 DDL. 未来若 Repository 层
  写入路径增多且分散, 迁到 triggers 更省心 (那时 schema.py DDL 补 triggers).

## Task 24 落地范围 (只读查询)

**含**:
- `MeetingRecord` / `UtteranceSearchHit` 冻结只读返回类型
- `get_meeting` / `list_meetings`
- `get_utterances_by_meeting` / `get_decisions_by_meeting` /
  `get_commitments_by_meeting`
- `search_utterances` — FTS5 BM25, 可按 meeting_id 过滤
- `get_decision_ancestors` — recursive CTE, 对应架构 §4.5.4 决策路径

查询函数**不** commit/rollback, 不改变 connection 生命周期; sqlite3/Pydantic 异常
原样冒出. `limit/offset` 统一前置校验, 避免负值被 SQLite 解释成特殊语义.

**仍不含**:
- UPDATE / DELETE (state_transitions 追加 + commitments.current_state 更新)
- Chroma 联动 (架构 §4.4 line 331-337 saga 的 Chroma 段)
- state_transitions 查询/写入 (W6 CommitmentTracker 时落地)

## 幂等契约 (架构 §5.1 line 25 "同一转写两次跑 meeting_id 一致")

- `meetings.id` = `blake3(canonical_text)[:16]`, 同转写重复入库不重复.
- `insert_meeting` 用 **SELECT-first check**: 若 `meetings.id` 已存在, 直接 return
  (early exit), 不 INSERT 任何行. 这与"部分插入后异常导致孤儿数据"分离 —— 后者由
  单事务 rollback 兜住.
- **不用** `INSERT OR IGNORE` on meetings: 幂等命中时应完全跳过下游子表插入, 而
  不是 "meetings 跳过但 utterances 试图插入然后 FK 冲突". SELECT-first 显式易读.

## 事务契约 (与 schema.py `initialize_schema` 对齐)

Python stdlib sqlite3 `isolation_level=""` (默认) 只在 DML (INSERT/UPDATE/DELETE)
前隐式 BEGIN. 本文件用显式 `BEGIN → 全部 INSERT → COMMIT / except → ROLLBACK`
让 saga 语义一目了然, 避免依赖驱动的隐式行为在未来 Python 版本变化时踩坑.

## FTS5 同步 (external-content 表)

`utterances_fts` 是 external-content 表 (schema.py 声明), 不复制文本, 只索引.
本文件手动:
```sql
INSERT INTO utterances_fts (rowid, text) VALUES ((SELECT rowid FROM utterances WHERE id=?), ?)
```
每条 utterance 一次. 用 `executemany` 批量.

**不用触发器的理由**: 触发器一旦进 DDL, 修改 tokenizer / 增列时需要 DROP+CREATE
+ 重建索引. 手动 sync 让 Repository 层完全控制 FTS5 生命周期; W3+ 若 Repository
层写入路径太分散再迁触发器 (那时 schema.py DDL 补 3 个 AFTER INSERT/UPDATE/DELETE).

## Participant 反查策略

`Commitment.owner` 是 str (display_name), DDL `commitments.owner_participant_id`
是 FK. 本文件 `_insert_participants` 从所有 utterances 的 speaker.display_name 集合
预建 participant 行, 返回 `{display_name -> participant_id}` map. 后续
`_insert_commitments` 从这个 map 反查 (若 owner 名字未出现在 utterance speaker 中,
额外建一个 participant 行).

**W2 边界**: 名字匹配是精确字符串比对; W6 起 CommitmentTracker 做别名/异名消解.

## Concurrency 契约

schema.py `open_database(..., check_same_thread=False)` 允许跨线程使用 conn, 但
**同一 connection 上的所有读写必须共用同一把 `threading.RLock` 串行化**:
SQLite WAL 只隔离不同 connection, 不隔离同一 connection 内尚未提交的事务.
若写线程已 INSERT meetings 但尚未 INSERT utterances, 另一读线程在同一 conn 调
`get_meeting` 会看到会议、`get_utterances_by_meeting` 却返回空列表 (半成品).

推荐二选一:
1. Streamlit `st.cache_resource` 缓存 `(conn, RLock)`, 所有本文件函数都在同一 lock 内调用;
2. 每个线程/session 单独 `open_database(data_root)`, 仅共享数据库路径 (WAL 隔离).

本文件不内建 Lock, 避免模块全局锁与 connection 生命周期耦合.

## 引用

- 架构 §4.4 (line 292-341) — DDL + Saga 描述
- 架构 §5.1 (line 500-508) — RawTranscript / meeting_id 幂等
- ADR-003 (schema/SQL 字段名解耦) — mapper 层已处理
- ADR-006 (Task 21 补齐 7 列 + CHECK + FK SET NULL)
- mb_storage.schema (open_database / initialize_schema)
- mb_storage.mappers (Utterance/Decision/Commitment forward)
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
import json
from typing import Final, Literal, TypeAlias, cast

from mb_core.pipeline import PipelineOutput
from mb_core.schemas import (
    Commitment,
    CommitmentDraft,
    CommitmentState,
    Contradiction,
    ContradictionStatus,
    Decision,
    Fact,
    StateTransition,
    Utterance,
)
from mb_shared.ids import make_meeting_id, make_transition_id

from mb_storage.mappers import (
    CommitmentWithState,
    StateTransitionWithId,
    commitment_to_row,
    contradiction_to_row,
    decision_to_row,
    dt_to_sql,
    fact_to_row,
    row_to_commitment,
    row_to_contradiction,
    row_to_decision,
    row_to_fact,
    row_to_state_transition,
    row_to_utterance,
    sql_to_dt,
    state_transition_to_row,
    utterance_to_row,
)

_log = logging.getLogger(__name__)


# ─── 模块加载时契约校验: CommitmentDraft ⊂ Commitment ─────────
#
# `_insert_commitments` 用 `Commitment(**draft.model_dump())` 组装. 前提:
#   (1) CommitmentDraft 的所有字段都是 Commitment 的字段 (draft 是 subset)
#   (2) Commitment 独有的字段 (只有 initial_state) 都有 default
# 未来若 Commitment 加 required 无 default 字段, `Commitment(**dump)` 会 raise
# ValidationError 且 traceback 指向 Pydantic 内部, debug 迂回. 本 assert 让契约
# 违反在 module load 时 fail-fast (import mb_storage.sqlite_repo 就 crash), 而非
# 在 insert_meeting 调用时 crash.
def _assert_commitment_draft_contract() -> None:
    draft_fields = set(CommitmentDraft.model_fields)
    commitment_fields = set(Commitment.model_fields)
    if not draft_fields <= commitment_fields:
        raise AssertionError(
            "CommitmentDraft 字段不是 Commitment 的子集: "
            f"draft only = {draft_fields - commitment_fields}"
        )
    commitment_only = commitment_fields - draft_fields
    for f in commitment_only:
        info = Commitment.model_fields[f]
        if info.is_required():
            raise AssertionError(
                f"Commitment.{f} 是 required 但 CommitmentDraft 缺, "
                "`Commitment(**draft.model_dump())` 组装将 crash. "
                f"修复: 给 Commitment.{f} 加 default 或加进 CommitmentDraft."
            )


_assert_commitment_draft_contract()

__all__ = [
    "MEETING_INGEST_STATUSES",
    "DecisionAncestor",
    "MeetingAlreadyExistsError",
    "MeetingIngestStatus",
    "MeetingRecord",
    "UtteranceSearchHit",
    "close_fact",
    "compare_and_set_meeting_status",
    "create_project",
    "get_commitments_by_meeting",
    "get_decision_ancestors",
    "get_decisions_by_meeting",
    "get_meeting",
    "get_utterances_by_meeting",
    "insert_contradiction",
    "insert_fact",
    "insert_meeting",
    "list_contradictions",
    "list_decisions_by_project",
    "list_facts",
    "list_meetings",
    "search_utterances",
    "seq_from_utterance_id",
    "set_contradiction_status",
    "set_decision_parent",
]


MeetingIngestStatus: TypeAlias = Literal["ingested", "ready", "failed"]
MEETING_INGEST_STATUSES: Final[tuple[MeetingIngestStatus, ...]] = (
    "ingested",
    "ready",
    "failed",
)
_MEETING_INGEST_STATUS_SET: Final[frozenset[str]] = frozenset(MEETING_INGEST_STATUSES)
_ALLOWED_STATUS_TRANSITIONS: Final[
    frozenset[tuple[MeetingIngestStatus, MeetingIngestStatus]]
] = frozenset(
    {
        ("ingested", "ready"),
        ("ingested", "failed"),
    }
)


class MeetingAlreadyExistsError(Exception):
    """幂等命中: `insert_meeting` 遇到已入库的 meeting_id.

    不是错误, 是信号. 调用方 (Streamlit UI / evals runner) 应捕获后:
    - UI: 提示"此转写已导入 (meeting_id=xxx), 跳过重复处理"
    - evals: 跳过或走 UPSERT 路径 (下一 Task 落地)

    未来若真正需要覆盖已有会议, 引入 `overwrite=True` 参数 + 显式 DELETE CASCADE.
    """

    def __init__(self, meeting_id: str) -> None:
        super().__init__(f"meeting_id={meeting_id!r} 已入库, 幂等跳过")
        self.meeting_id = meeting_id


# ─── 小工具 ─────────────────────────────────────────────────────


def seq_from_utterance_id(uid: str) -> int:
    """从 utterance_id (格式 `{meeting_id:16hex}#{seq:5-10digits}`) 抽 seq int.

    Task 22 review backlog 迁过来 (需 sqlite_repo 上下文才有价值). 若未来 utterance_id
    格式变化 (如从 `#00042` 改成别的), **改这一处即可** —— caller 一律走本 helper.

    **上界不 check**: `UTTERANCE_ID_PATTERN = r"^[a-f0-9]{16}#\\d{5,10}$"` 已限制
    seq 是 5-10 位十进制 (max 9_999_999_999), 远小于 SQLite INTEGER 上界 (~9.2e18),
    utterances.seq 不会溢出. 若手写测试数据绕过 pattern (11+ 位) 传给本 helper,
    `int(tail)` 成功但插入 utterances.seq 溢出行为**未定义**.

    Raises
    ------
    ValueError
        uid 不符 `{prefix}#{digits}` 格式或 seq 非整数.
    """
    _, _, tail = uid.rpartition("#")
    if not tail or not tail.isdigit():
        raise ValueError(f"utterance_id 格式非法: {uid!r} (期望 `{{prefix}}#{{seq}}`)")
    return int(tail)


def _make_participant_id(meeting_id: str, seq: int) -> str:
    """participant id 格式: `{meeting_id}#p#{seq:05d}`.

    非公开 API: mb_shared.ids 无对应工厂 (W1 未预见 participants 表落地),
    本文件内联生成. W2 后期若 Repository 层多处需要, 迁到 mb_shared.ids.
    """
    return f"{meeting_id}#p#{seq:05d}"


# ─── module-private helpers ─────────────────────────────────────


def _meeting_exists(conn: sqlite3.Connection, meeting_id: str) -> bool:
    """SELECT-first 幂等检查."""
    row = conn.execute("SELECT 1 FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
    return row is not None


def _ensure_project(conn: sqlite3.Connection, project_id: str | None) -> None:
    """若 project_id 非 None 且未入库, 建一个默认 name 的 project 行.

    project_id=None 时跳过 (meetings.project_id 可空).
    幂等: `INSERT OR IGNORE` (id PRIMARY KEY 兜住重复).
    """
    if project_id is None:
        return
    conn.execute(
        "INSERT OR IGNORE INTO projects (id, name) VALUES (?, ?)",
        (project_id, project_id),  # W2 默认 name = id, W6 UI 允许改名
    )


def _insert_meeting_row(
    conn: sqlite3.Connection,
    output: PipelineOutput,
    project_id: str | None,
) -> None:
    raw = output.raw
    ext = output.extraction
    tctx = output.temporal_context
    started_at_sql = (
        dt_to_sql(raw.meta.started_at) if raw.meta.started_at is not None else None
    )
    meeting_date_sql = (
        tctx.meeting_date.isoformat() if tctx.meeting_date is not None else None
    )
    conn.execute(
        "INSERT INTO meetings "
        "(id, project_id, title, started_at, source, raw_path, status, "
        " meeting_date, meeting_date_source, meeting_timezone, meeting_date_expression,"
        " meeting_summary, tldr_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            raw.meeting_id,
            project_id,
            ext.pass1.title,
            started_at_sql,
            raw.source.platform,
            raw.source.raw_payload_ref,
            "ingested",
            meeting_date_sql,
            tctx.source,
            tctx.timezone_name,
            tctx.source_expression,
            ext.pass4.meeting_summary,
            json.dumps(ext.pass4.tldr, ensure_ascii=False, separators=(",", ":")),
        ),
    )


def _insert_participants(
    conn: sqlite3.Connection,
    meeting_id: str,
    speaker_names: set[str],
) -> dict[str, str]:
    """为每个不同 display_name 建一行 participant, 返回 {display_name → participant_id}.

    - unknown speaker (name == "unknown") 不建行 (对应 DDL utterances.speaker_id
      nullable + SET NULL 契约, mapper 层已支持 speaker_id=None).
    - 若同一 meeting 内 display_name 重复 (常见: SRT 里同一说话人多次发言), 只建
      一行, map 里指向同一 participant_id.

    **不可重入**: caller 保证单 meeting 单次调用. 若同一 meeting 内二次调, 会因
    `participants.id` PK 冲突 raise. 若未来需要 backfill 补 speaker, 改用
    `INSERT OR IGNORE` + SELECT 反查 (那时改名为 `_upsert_participants`).

    **排序策略**: sorted() 走 Unicode codepoint 序, 仅保证同一 meeting 重复入库时
    id 分配一致 (幂等辅助). **不适合作 UI 展示顺序** —— UI 应
    `ORDER BY display_name COLLATE NOCASE` 或按首次发言时间 (utterances.seq MIN) 排序.
    """
    result: dict[str, str] = {}
    seq = 1
    for name in sorted(speaker_names):  # sorted 保证 participant_id 分配可复现
        if name == "unknown":
            continue
        pid = _make_participant_id(meeting_id, seq)
        conn.execute(
            "INSERT INTO participants (id, meeting_id, display_name, unified_person_id) "
            "VALUES (?, ?, ?, ?)",
            (pid, meeting_id, name, None),
        )
        result[name] = pid
        seq += 1
    return result


def _insert_utterances_batch(
    conn: sqlite3.Connection,
    output: PipelineOutput,
    participants_map: dict[str, str],
) -> None:
    """批量 INSERT utterances + 同步 FTS5.

    - `speaker_id`: 从 participants_map 反查 speaker.display_name; unknown → None
    - `seq`: 从 utterance_id 后缀 parse (通过 `seq_from_utterance_id`)
    - FTS5 sync: 每条 utterance INSERT 后, 用 rowid 从 utterances 表反查后 INSERT
      到 utterances_fts. 用 `executemany` 一次性 batch.
    """
    raw = output.raw
    rows = []
    for u in raw.utterances:
        speaker_id = participants_map.get(u.speaker.display_name)  # 未命中即 None (unknown)
        row = utterance_to_row(
            u,
            meeting_id=raw.meeting_id,
            speaker_id=speaker_id,
            seq=seq_from_utterance_id(u.utterance_id),
        )
        rows.append(row)

    conn.executemany(
        "INSERT INTO utterances (id, meeting_id, speaker_id, start_ts, end_ts, text, seq) "
        "VALUES (:id, :meeting_id, :speaker_id, :start_ts, :end_ts, :text, :seq)",
        rows,
    )

    # FTS5 sync: 每条 utterance 一条 fts 行. 用 utterance.id 反查 rowid.
    # 单次 SELECT + INSERT 是 O(N * log N); 批量方案 (下方注释) 更快但依赖 SQLite 3.34+ 语法.
    conn.execute(
        "INSERT INTO utterances_fts (rowid, text) "
        "SELECT rowid, text FROM utterances WHERE meeting_id = ?",
        (raw.meeting_id,),
    )


def _insert_decisions(
    conn: sqlite3.Connection,
    output: PipelineOutput,
) -> None:
    """批量 INSERT decisions (走 mapper). W1 Pass2 输出 Decision 列表直接落库."""
    meeting_id = output.raw.meeting_id
    decisions = output.extraction.pass2.decisions
    if not decisions:
        return
    rows = [decision_to_row(d, meeting_id=meeting_id) for d in decisions]
    conn.executemany(
        "INSERT INTO decisions "
        "(id, meeting_id, content, decision_type, confidence, made_by, "
        " supporting_utterance_ids, quote, parent_decision_id) "
        "VALUES (:id, :meeting_id, :content, :decision_type, :confidence, "
        " :made_by, :supporting_utterance_ids, :quote, :parent_decision_id)",
        rows,
    )


def _resolve_or_create_owner(
    conn: sqlite3.Connection,
    meeting_id: str,
    owner_name: str,
    participants_map: dict[str, str],
) -> str | None:
    """从 participants_map 找 owner, 未命中且非 "unknown" 则新建一行 participant.

    这解决架构漂移: `Commitment.owner` 是 LLM 归纳出的名字, 可能与 utterance 里的
    speaker.display_name 一致 (map 命中), 也可能是 LLM 归并出的规范化名字 (如
    "张三" 而 speaker 里是 "张三 (研发)"). 后者情况下 map 未命中, 本函数补一行
    participant, 保证 commitments.owner_participant_id FK 有效.

    **单条 INSERT 而非 executemany**: 与 `_insert_participants` 的批量风格不一致
    是有意的 —— owner 补建是逐 commitment 的 lazy resolve, 与 W6 CommitmentTracker
    的 `unified_person_id` 补齐逻辑并列 (跨会议实体消解也会 lazy 补). W2 每场会议
    通常 1-5 个新 owner, 单条 INSERT 无性能压力.

    Returns
    -------
    participant_id, 或 None (若 owner_name == "unknown").
    """
    if owner_name == "unknown":
        return None
    if owner_name in participants_map:
        return participants_map[owner_name]
    # LLM-generated owner name not seen among speakers; create new participant.
    seq = len(participants_map) + 1
    pid = _make_participant_id(meeting_id, seq)
    conn.execute(
        "INSERT INTO participants (id, meeting_id, display_name, unified_person_id) "
        "VALUES (?, ?, ?, ?)",
        (pid, meeting_id, owner_name, None),
    )
    participants_map[owner_name] = pid
    return pid


def _insert_commitments(
    conn: sqlite3.Connection,
    output: PipelineOutput,
    participants_map: dict[str, str],
) -> None:
    """批量 INSERT commitments (走 mapper).

    - `Pass2Result.commitments` 是 `list[CommitmentDraft]` (Pipeline 层保留 draft 语义),
      落库前需组装 Commitment (`Commitment(**draft.model_dump())`, `initial_state='PENDING'`
      自动填入 default).
    - `current_state` 首次入库固定 'PENDING' (架构 §5.5 line 693 唯一合法初始值).
    - `owner_participant_id` 通过 `_resolve_or_create_owner` 反查/新建.
    """
    meeting_id = output.raw.meeting_id
    drafts: list[CommitmentDraft] = output.extraction.pass2.commitments
    if not drafts:
        return

    rows = []
    for draft in drafts:
        c = Commitment(**draft.model_dump())  # initial_state="PENDING" via default
        owner_pid = _resolve_or_create_owner(conn, meeting_id, c.owner, participants_map)
        # mapper owner 保护: pid=None 且 owner!='unknown' 会 raise. 我们已在
        # `_resolve_or_create_owner` 里为非-unknown owner 保证建了 participant,
        # 所以 pid 只在 owner=='unknown' 时为 None, mapper 允许.
        row = commitment_to_row(
            c,
            meeting_id=meeting_id,
            owner_participant_id=owner_pid,
            current_state="PENDING",
        )
        rows.append(row)

    conn.executemany(
        "INSERT INTO commitments "
        "(id, meeting_id, owner_participant_id, content, due_date, current_state, "
        " confidence, quote, supporting_utterance_ids, source_utterance_id, deadline_expression) "
        "VALUES (:id, :meeting_id, :owner_participant_id, :content, :due_date, :current_state, "
        " :confidence, :quote, :supporting_utterance_ids, :source_utterance_id, :deadline_expression)",
        rows,
    )


# ─── 顶层入口 ───────────────────────────────────────────────────


# insert_meeting 的 6 阶段名称, 与函数体的 6 步保持一致.
# W4 progress_callback anchor: 若加 progress_callback(stage_name, done/total), 遍历本
# 常量驱动 (改 insert_meeting 体为 for-loop over dispatch table). 目前是文档锚点,
# unused-var 静态检查会命中, 但 __all__ 未导出, 不对外暴露.
_INSERT_STAGE_ORDER: Final[tuple[str, ...]] = (
    "project",
    "meeting",
    "participants",
    "utterances",
    "decisions",
    "commitments",
)


def insert_meeting(
    conn: sqlite3.Connection,
    output: PipelineOutput,
    *,
    project_id: str | None = None,
) -> None:
    """单事务写入完整 PipelineOutput 到 SQLite 主库.

    幂等: 若 `meeting_id` 已入库, raise `MeetingAlreadyExistsError` (调用方决定 skip
    还是走 UPSERT 路径 —— 下一 Task 提供).

    数据流 (6 阶段):
        1. `_ensure_project(conn, project_id)` — project_id=None 时跳过
        2. `_insert_meeting_row` — meetings 表一行
        3. `_insert_participants` — 从所有 speaker.display_name 集合建 participants
        4. `_insert_utterances_batch` — utterances + FTS5 sync
        5. `_insert_decisions` — 走 mapper.decision_to_row
        6. `_insert_commitments` — CommitmentDraft → Commitment 组装 + mapper.commitment_to_row

    Parameters
    ----------
    conn
        已经 `apply_pragmas` + `initialize_schema` 的 sqlite3.Connection
        (由 `mb_storage.schema.open_database` 保证).
    output
        `mb_core.pipeline.run_pipeline` 的返回值.
    project_id
        可选, 属主项目 id. None 表示会议不归属项目 (架构允许, W6 项目消解补 backfill).
        **空字符串 "" 被拒**: 避免 Streamlit `st.text_input` 默认值透传建立
        `projects(id="", name="")` 幽灵记录. 若无项目请传 None.

    Raises
    ------
    MeetingAlreadyExistsError
        `meeting_id` 已入库 (幂等信号, 非错误). **多进程 race**: 两个进程同时对
        同一 meeting_id 走本函数, SELECT-first check 会都返回 False, 第二个 writer
        在 INSERT meetings 时遇 PK 冲突; 本函数把这种 IntegrityError catch 后**改抛
        MeetingAlreadyExistsError**, 语义与单进程幂等一致.
    ValueError
        `project_id` 是空字符串.
    sqlite3.IntegrityError
        CHECK 约束或 FK 违反 (例如 mapper 生成非法 current_state, 或 utterance
        speaker_id 引用不存在的 participant). 事务已 rollback.
    sqlite3.Error
        其他 SQLite 层错误. 事务已 rollback.

    Notes
    -----
    - **Thread-safety**: 本函数不加锁. `schema.open_database(check_same_thread=False)`
      允许跨线程访问 conn, Streamlit 若用 `st.cache_resource` 缓存共享 conn +
      多 tab 并发上传, **必须** 外部用 `threading.Lock` 串行化 (或 Repository 层内建),
      否则两个 BEGIN/COMMIT 交错会破坏事务原子性 (SQLITE_BUSY 或部分数据丢失).
    - 顶层 `try/except: rollback; raise` 保证任一子步骤失败都无孤儿数据.
    - **Chroma saga boundary**: 本函数只做 SQLite 段并以 `ingested` 提交。Task 27
      的 `mb_storage.saga.persist_meeting` 在事务外调用 stable `mb_chunks` record-level
      upsert，再用 CAS 把状态推进到 `ready` 或 `failed`；本函数不接受 Chroma handle。
    - **契约假设**: `Commitment(**draft.model_dump())` 依赖 `CommitmentDraft.model_fields
      ⊂ Commitment.model_fields` 且新增字段皆有 default. 见文件顶
      `_assert_commitment_draft_contract` 模块加载时校验.
    """
    if project_id is not None and not project_id.strip():
        raise ValueError("project_id 不能为空字符串, 若无项目请传 None")

    meeting_id = output.raw.meeting_id

    if _meeting_exists(conn, meeting_id):
        raise MeetingAlreadyExistsError(meeting_id)

    speaker_names = {u.speaker.display_name for u in output.raw.utterances}
    _log.info(
        "sqlite_repo.insert_meeting.start meeting_id=%s utterances=%d speakers=%d "
        "decisions=%d commitments=%d",
        meeting_id,
        len(output.raw.utterances),
        len(speaker_names),
        len(output.extraction.pass2.decisions),
        len(output.extraction.pass2.commitments),
    )

    try:
        conn.execute("BEGIN")
        _ensure_project(conn, project_id)
        _insert_meeting_row(conn, output, project_id)
        participants_map = _insert_participants(conn, meeting_id, speaker_names)
        _insert_utterances_batch(conn, output, participants_map)
        _insert_decisions(conn, output)
        _insert_commitments(conn, output, participants_map)
        conn.commit()
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        # 多进程 race: 第二个 writer 的 meetings.id INSERT 会触发 UNIQUE 冲突.
        # 若 rollback 后 meeting 确实存在, 改抛 MeetingAlreadyExistsError 保持契约.
        # 用 error type name 记 log (不 exc_info 避免 traceback 里 SQL 参数 PII 泄露).
        if _meeting_exists(conn, meeting_id):
            _log.info(
                "sqlite_repo.insert_meeting.race_hit meeting_id=%s error=%s",
                meeting_id, type(exc).__name__,
            )
            raise MeetingAlreadyExistsError(meeting_id) from exc
        _log.error(
            "sqlite_repo.insert_meeting.rollback meeting_id=%s error=%s",
            meeting_id, type(exc).__name__,
        )
        raise
    except BaseException as exc:
        conn.rollback()
        _log.error(
            "sqlite_repo.insert_meeting.rollback meeting_id=%s error=%s",
            meeting_id, type(exc).__name__,
        )
        raise

    _log.info("sqlite_repo.insert_meeting.done meeting_id=%s", meeting_id)


def _delete_meeting_rows(conn: sqlite3.Connection, meeting_id: str) -> None:
    """事务式级联删除 meeting_id 的所有 SQLite 行 (不校验 status)。

    删除顺序 (FK 依赖逆序):
        1. state_transitions  (引用 commitments + meetings)
        2. commitments        (引用 meetings + participants + utterances)
        3. decisions          (引用 meetings + decisions 自引用)
        4. utterances_fts     (external-content 索引，先删再删主表)
        5. utterances         (引用 meetings + participants)
        6. participants       (引用 meetings)
        7. meetings
    """
    try:
        conn.execute("BEGIN")
        conn.execute(
            "DELETE FROM state_transitions WHERE commitment_id IN "
            "(SELECT id FROM commitments WHERE meeting_id = ?)",
            (meeting_id,),
        )
        conn.execute(
            "DELETE FROM state_transitions WHERE evidence_meeting_id = ?",
            (meeting_id,),
        )
        conn.execute(
            "DELETE FROM commitments WHERE meeting_id = ?", (meeting_id,)
        )
        conn.execute(
            "DELETE FROM decisions WHERE meeting_id = ?", (meeting_id,)
        )
        conn.execute(
            "DELETE FROM utterances_fts WHERE rowid IN "
            "(SELECT rowid FROM utterances WHERE meeting_id = ?)",
            (meeting_id,),
        )
        conn.execute(
            "DELETE FROM utterances WHERE meeting_id = ?", (meeting_id,)
        )
        conn.execute(
            "DELETE FROM participants WHERE meeting_id = ?", (meeting_id,)
        )
        conn.execute(
            "DELETE FROM meetings WHERE id = ?", (meeting_id,)
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        _log.error(
            "sqlite_repo._delete_meeting_rows.rollback meeting_id=%s error=%s",
            meeting_id, type(exc).__name__,
        )
        raise


def delete_meeting(conn: sqlite3.Connection, meeting_id: str) -> None:
    """事务式级联删除一场会议的所有 SQLite 数据 (恢复路径专用)。

    仅允许删除 `ingested` 或 `failed` 状态的会议；`ready` 会议拒绝删除 (raise ValueError)。
    不存在该 meeting_id 时静默 no-op (幂等)。

    显式删除 `ready` 会议请走 `delete_meeting_any` (用户主动「删除会议」, 由 service 层
    先清 Chroma 再调本函数)。
    """
    record = get_meeting(conn, meeting_id)
    if record is None:
        return  # 幂等
    if record.status == "ready":
        raise ValueError(
            f"delete_meeting 拒绝删除 status=ready 的会议, meeting_id={meeting_id!r}"
        )
    if record.status not in ("ingested", "failed"):
        raise ValueError(
            f"delete_meeting 仅接受 ingested/failed, "
            f"收到 status={record.status!r}, meeting_id={meeting_id!r}"
        )
    _delete_meeting_rows(conn, meeting_id)
    _log.info(
        "sqlite_repo.delete_meeting.done meeting_id=%s status=%s",
        meeting_id, record.status,
    )


def delete_meeting_any(conn: sqlite3.Connection, meeting_id: str) -> None:
    """显式破坏性原语: 删除任意 status (含 `ready`) 的会议的所有 SQLite 行。

    与 `delete_meeting` (恢复路径, 拒绝 ready) 区分: 本函数是用户主动「删除会议」的
    存储入口, 不设 status 门槛。调用方 (service 层) 负责先删 Chroma chunks 再调本函数。
    不存在该 meeting_id 时静默 no-op (幂等)。
    """
    record = get_meeting(conn, meeting_id)
    if record is None:
        return  # 幂等
    _delete_meeting_rows(conn, meeting_id)
    _log.info(
        "sqlite_repo.delete_meeting_any.done meeting_id=%s status=%s",
        meeting_id, record.status,
    )


# ─── Task 40: 单条事项删除 (人工审核误抽) ──────────────────────


def delete_commitment(conn: sqlite3.Connection, commitment_id: str) -> bool:
    """单事务删除一条 commitment + 连带删它的 state_transitions 历史。

    供会议详情页人工审核: LLM 误抽的 commitment 直接删。
    - 连带删 state_transitions (用户已确认连带删历史, 见 plan Task 40)
    - 不存在该 commitment -> no-op 返回 False (幂等友好)
    - 不删 Chroma has_commitment flag (检索优化项非正确性项, 见 §7.5 近似)

    返回: 是否实际删到 (True=删了, False=不存在)。
    """
    try:
        conn.execute("BEGIN")
        conn.execute(
            "DELETE FROM state_transitions WHERE commitment_id = ?",
            (commitment_id,),
        )
        cur2 = conn.execute(
            "DELETE FROM commitments WHERE id = ?", (commitment_id,)
        )
        conn.commit()
        deleted = cur2.rowcount > 0
    except Exception as exc:
        conn.rollback()
        _log.error(
            "sqlite_repo.delete_commitment.rollback commitment_id=%s error=%s",
            commitment_id, type(exc).__name__,
        )
        raise
    _log.info(
        "sqlite_repo.delete_commitment.done commitment_id=%s deleted=%s",
        commitment_id, deleted,
    )
    return deleted


def delete_decision(conn: sqlite3.Connection, decision_id: str) -> bool:
    """单事务删除一条 decision。

    decisions 表无子表引用 (state_transitions 不指向 decision; parent_decision_id
    是 SET NULL, 删 parent 时不阻塞 child)。直接 DELETE。
    - 不存在 -> no-op 返回 False (幂等友好)
    - 连带: child decision 的 parent_decision_id 会因 ON DELETE SET NULL 变 NULL

    返回: 是否实际删到。
    """
    try:
        conn.execute("BEGIN")
        cur = conn.execute("DELETE FROM decisions WHERE id = ?", (decision_id,))
        conn.commit()
        deleted = cur.rowcount > 0
    except Exception as exc:
        conn.rollback()
        _log.error(
            "sqlite_repo.delete_decision.rollback decision_id=%s error=%s",
            decision_id, type(exc).__name__,
        )
        raise
    _log.info(
        "sqlite_repo.delete_decision.done decision_id=%s deleted=%s",
        decision_id, deleted,
    )
    return deleted


# ─── Task 44: 手动完成 + 编辑承诺 (Kanban 卡片按钮) ──────────────


def _resolve_or_create_participant(
    conn: sqlite3.Connection,
    meeting_id: str,
    display_name: str,
) -> str | None:
    """按 display_name 反查 participant, 未命中则补建一行 (幂等可重入)。

    与 `_insert_participants` (批量、不可重入) 不同: SELECT-first 反查, 命中复用;
    未命中按 `COUNT+1` 分配 seq 新建 (与 `_resolve_or_create_owner` 的 len+1 一致,
    participants 的 seq 在 `_insert_participants` 里连续分配 1..N, 故 COUNT+1 唯一).
    display_name 为空/纯空白/"unknown" 返回 None (对应 owner_participant_id 可空)。
    """
    name = (display_name or "").strip()
    if not name or name == "unknown":
        return None
    row = conn.execute(
        "SELECT id FROM participants WHERE meeting_id = ? AND display_name = ?",
        (meeting_id, name),
    ).fetchone()
    if row is not None:
        return row["id"]
    cnt = conn.execute(
        "SELECT COUNT(*) AS n FROM participants WHERE meeting_id = ?",
        (meeting_id,),
    ).fetchone()
    seq = int(cnt["n"]) + 1
    pid = _make_participant_id(meeting_id, seq)
    conn.execute(
        "INSERT INTO participants (id, meeting_id, display_name, unified_person_id) "
        "VALUES (?, ?, ?, ?)",
        (pid, meeting_id, name, None),
    )
    return pid


def _next_transition_seq(conn: sqlite3.Connection, commitment_id: str) -> int:
    """该 commitment 下一条 state_transition 的 seq = 现有条数 + 1。

    与 commitment_tracker / due_date_scan 里硬编码 seq=1 不同, 这里按实际条数
    递增, 保证同一 commitment 多次状态变更不撞 PRIMARY KEY (id 前缀相同)。
    """
    cnt = conn.execute(
        "SELECT COUNT(*) AS n FROM state_transitions WHERE commitment_id = ?",
        (commitment_id,),
    ).fetchone()
    return int(cnt["n"]) + 1


def complete_commitment(conn: sqlite3.Connection, commitment_id: str) -> bool:
    """把一条承诺手动标记为 DONE (MANUAL trigger)。

    - 读取当前 current_state; 不存在或已是 DONE -> 返回 False (幂等 no-op)。
    - 追加一条 `StateTransition(current → DONE, trigger=MANUAL, confidence=1.0)`
      并更新 commitments.current_state (走 `append_state_transition` 单事务)。

    返回: 是否实际发生状态变更。
    """
    row = conn.execute(
        "SELECT current_state FROM commitments WHERE id = ?", (commitment_id,)
    ).fetchone()
    if row is None:
        return False
    current = row["current_state"]
    if current == "DONE":
        return False
    now = datetime.now(UTC)
    transition = StateTransition(
        commitment_id=commitment_id,
        from_state=cast(CommitmentState, current),
        to_state="DONE",
        transition_time=now,
        trigger="MANUAL",
        confidence=1.0,
        evidence_meeting_id=None,
        evidence_chunk_id=None,
        reasoning="用户在 Kanban 手动标记完成",
    )
    append_state_transition(
        conn,
        transition,
        transition_id=make_transition_id(commitment_id, _next_transition_seq(conn, commitment_id)),
        new_state="DONE",
    )
    return True


def update_commitment(
    conn: sqlite3.Connection,
    commitment_id: str,
    *,
    content: str,
    owner: str,
    deadline: datetime | None,
) -> bool:
    """手动编辑一条承诺的 content / owner / deadline。

    - `content` 必填非空 (DDL NOT NULL, 空串无意义) -> 空则 raise ValueError。
    - `owner`: 经 `_resolve_or_create_participant` 反查/补建 participant; 空/unknown
      -> owner_participant_id=None (round-trip 读回 owner="unknown")。
    - `deadline`: tz-aware datetime 或 None (None = 清除截止日期)。
    - 单事务包裹 SELECT + (可能) INSERT participant + UPDATE。

    返回: 是否实际更新到 (commitment 不存在返回 False)。
    """
    content_stripped = content.strip()
    if not content_stripped:
        raise ValueError("待办内容不能为空")
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT meeting_id FROM commitments WHERE id = ?", (commitment_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return False
        meeting_id = row["meeting_id"]
        owner_pid = _resolve_or_create_participant(conn, meeting_id, owner)
        due_sql = dt_to_sql(deadline) if deadline is not None else None
        cur = conn.execute(
            "UPDATE commitments SET content = ?, owner_participant_id = ?, due_date = ? "
            "WHERE id = ?",
            (content_stripped, owner_pid, due_sql, commitment_id),
        )
        conn.commit()
        return cur.rowcount == 1
    except Exception:
        conn.rollback()
        raise


# ─── Task 24


@dataclass(frozen=True, slots=True)
class MeetingRecord:
    """meetings 表的轻量只读投影。

    不复刻一个新的 Pydantic domain model: `MeetingExtraction` 是 LLM 分析结果,
    `RawTranscript` 是摄入结果, 二者都不等价于数据库 meetings 行. 本类型只承载
    Meeting 列表/详情页需要的持久化元数据.
    """

    id: str
    project_id: str | None
    title: str | None
    started_at: datetime | None
    source: str | None
    raw_path: str | None
    status: MeetingIngestStatus
    created_at: datetime
    meeting_date: date | None
    meeting_date_source: str
    meeting_timezone: str | None
    meeting_date_expression: str | None
    meeting_summary: str | None
    tldr: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UtteranceSearchHit:
    """FTS5 命中的一条 utterance + 排序/展示元数据.

    `bm25_score` 使用 SQLite FTS5 `bm25()` 原始值: **越小越相关** (常见值为负数),
    不归一化到 0-1. W3 HybridRetriever 做 RRF 前负责按升序 rank.
    """

    utterance: Utterance
    meeting_id: str
    meeting_title: str | None
    seq: int
    bm25_score: float


@dataclass(frozen=True, slots=True)
class DecisionAncestor:
    """决策祖先 + 与起点的距离; depth=1 是直接 parent, 2 是 grandparent."""

    decision: Decision
    depth: int


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    """projects 表的只读投影, 含 ready 会议计数 (业务可见)。

    `meeting_count` 只统计 status='ready' 的会议 (ingested/failed 是 recovery
    中间态, 不在项目概览膨胀计数)。LEFT JOIN 保证空项目 (0 会议) 也返回。
    `name` 目前等于 `id` (Task 23 `_ensure_project` 默认 name=id); 改名是后续活。
    """

    id: str
    name: str
    meeting_count: int
    created_at: datetime


# ─── Task 24: 查询 helpers ──────────────────────────────────────


_MAX_QUERY_LIMIT: Final[int] = 500
_MAX_FTS_QUERY_CHARS: Final[int] = 1_000
_MAX_DECISION_ANCESTOR_DEPTH: Final[int] = 100
_SQLITE_INT64_MAX: Final[int] = (1 << 63) - 1


def _validate_int(name: str, value: object, *, minimum: int, maximum: int) -> int:
    """严格校验整数参数; bool 是 int 子类, 必须显式拒绝."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} 必须是 int (不接受 bool), 收到 {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须在 {minimum}..{maximum}, 收到 {value}")
    return value


def _validate_page(*, limit: int, offset: int = 0) -> None:
    """统一分页参数契约; SQLite `LIMIT -1` 有特殊含义, 必须前置拒绝."""
    _validate_int("limit", limit, minimum=1, maximum=_MAX_QUERY_LIMIT)
    _validate_int("offset", offset, minimum=0, maximum=_SQLITE_INT64_MAX)


def _execute_rows(
    conn: sqlite3.Connection,
    sql: str,
    params: tuple[object, ...] = (),
) -> list[sqlite3.Row]:
    """执行只读查询并强制局部 cursor 返回 sqlite3.Row.

    不修改 `conn.row_factory`: 普通 `sqlite3.connect()` 默认返回 tuple, 而本模块
    mapper 依赖命名列. cursor-local row_factory 让所有公开查询兼容两种 connection
    来源, 也不影响调用方后续 cursor.
    """
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    try:
        return cursor.execute(sql, params).fetchall()
    finally:
        cursor.close()


def _execute_row(
    conn: sqlite3.Connection,
    sql: str,
    params: tuple[object, ...] = (),
) -> sqlite3.Row | None:
    """`_execute_rows` 的单行版本; 不存在返回 None."""
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    try:
        return cursor.execute(sql, params).fetchone()
    finally:
        cursor.close()


def _validate_ingest_status(name: str, value: object) -> MeetingIngestStatus:
    """把外部/数据库状态收紧到 Task 27 的 durable 状态集合。"""
    if not isinstance(value, str) or value not in _MEETING_INGEST_STATUS_SET:
        raise ValueError(
            f"{name} 只允许 {MEETING_INGEST_STATUSES!r}, 收到 {value!r}"
        )
    return cast(MeetingIngestStatus, value)


def _validate_status_filter(
    statuses: Sequence[MeetingIngestStatus],
) -> tuple[MeetingIngestStatus, ...]:
    if isinstance(statuses, (str, bytes)):
        raise TypeError("statuses 必须是状态 Sequence, 不能是单个 str/bytes")
    normalized = tuple(
        _validate_ingest_status(f"statuses[{index}]", status)
        for index, status in enumerate(statuses)
    )
    if not normalized:
        raise ValueError("statuses 不能为空")
    if len(set(normalized)) != len(normalized):
        raise ValueError("statuses 不能包含重复值")
    return normalized


def _row_to_meeting(row: sqlite3.Row) -> MeetingRecord:
    """meetings sqlite3.Row → MeetingRecord; SQL 时间列统一经 mapper 解析。"""
    started_at_raw = row["started_at"]
    meeting_date_raw = row["meeting_date"] if "meeting_date" in row.keys() else None
    return MeetingRecord(
        id=row["id"],
        project_id=row["project_id"],
        title=row["title"],
        started_at=sql_to_dt(started_at_raw) if started_at_raw else None,
        source=row["source"],
        raw_path=row["raw_path"],
        status=_validate_ingest_status("meetings.status", row["status"]),
        created_at=sql_to_dt(row["created_at"]),
        meeting_date=(
            date.fromisoformat(meeting_date_raw) if meeting_date_raw else None
        ),
        meeting_date_source=row["meeting_date_source"] or "unknown",
        meeting_timezone=row["meeting_timezone"] or None,
        meeting_date_expression=row["meeting_date_expression"] or None,
        meeting_summary=row["meeting_summary"] or None,
        tldr=tuple(
            json.loads(row["tldr_json"])
        ) if row["tldr_json"] else (),
    )


def compare_and_set_meeting_status(
    conn: sqlite3.Connection,
    meeting_id: str,
    *,
    expected: MeetingIngestStatus,
    desired: MeetingIngestStatus,
) -> bool:
    """原子推进一场会议的 durable ingest 状态。

    仅允许 `ingested -> ready|failed`。函数自管一个短 SQLite 事务，不得在 caller
    已开启的事务中调用；missing meeting 或 stale expected 返回 False。
    """
    expected_status = _validate_ingest_status("expected", expected)
    desired_status = _validate_ingest_status("desired", desired)
    if (expected_status, desired_status) not in _ALLOWED_STATUS_TRANSITIONS:
        raise ValueError(
            f"非法 meeting status transition: {expected_status!r} -> {desired_status!r}"
        )
    if conn.in_transaction:
        raise sqlite3.ProgrammingError(
            "compare_and_set_meeting_status 不能在已有 SQLite transaction 中调用"
        )

    try:
        conn.execute("BEGIN")
        cursor = conn.execute(
            "UPDATE meetings SET status = ? WHERE id = ? AND status = ?",
            (desired_status, meeting_id, expected_status),
        )
        changed = cursor.rowcount
        if changed not in (0, 1):
            raise sqlite3.DatabaseError(
                f"meeting status CAS 预期更新 0/1 行, 实际 {changed} 行"
            )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        _log.error(
            "sqlite_repo.compare_and_set_status.rollback meeting_id=%s expected=%s "
            "desired=%s error=%s",
            meeting_id,
            expected_status,
            desired_status,
            type(exc).__name__,
        )
        raise

    _log.info(
        "sqlite_repo.compare_and_set_status.done meeting_id=%s expected=%s desired=%s "
        "changed=%s",
        meeting_id,
        expected_status,
        desired_status,
        bool(changed),
    )
    return bool(changed)


# ─── Task 24: Meeting 查询 ──────────────────────────────────────


def get_meeting(conn: sqlite3.Connection, meeting_id: str) -> MeetingRecord | None:
    """按 PK 读取一场会议; 不存在返回 None.

    只读: 不 commit/rollback, 不改变 connection 生命周期.
    """
    row = _execute_row(
        conn,
        "SELECT id, project_id, title, started_at, source, raw_path, status, created_at, "
        " meeting_date, meeting_date_source, meeting_timezone, meeting_date_expression, "
        " meeting_summary, tldr_json "
        "FROM meetings WHERE id = ?",
        (meeting_id,),
    )
    return _row_to_meeting(row) if row is not None else None


def list_meetings(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
    statuses: Sequence[MeetingIngestStatus] = ("ready",),
    limit: int = 50,
    offset: int = 0,
) -> list[MeetingRecord]:
    """按时间倒序列出会议，默认只返回业务可见的 `ready` 状态。

    `project_id=None` 表示**不过滤** (不是只查 project_id IS NULL)。无项目会议的
    专项筛选若 UI 需要，后续加 `unassigned_only=True` 显式参数，不复用 None 双重语义。
    ingest/reconcile 页面可显式传 `statuses=("ingested", "failed")` 查看非 ready 行。

    排序: 已知 meeting_date 优先，同组内再用 created_at DESC + id DESC 稳定分页。
    created_at 不作为业务日期展示。
    """
    _validate_page(limit=limit, offset=offset)
    normalized_statuses = _validate_status_filter(statuses)
    columns = (
        "id, project_id, title, started_at, source, raw_path, status, created_at, "
        "meeting_date, meeting_date_source, meeting_timezone, meeting_date_expression, "
        "meeting_summary, tldr_json"
    )
    status_placeholders = ", ".join("?" for _ in normalized_statuses)
    predicates = [f"status IN ({status_placeholders})"]
    params: list[object] = [*normalized_statuses]
    if project_id is not None:
        predicates.append("project_id = ?")
        params.append(project_id)
    params.extend((limit, offset))
    rows = _execute_rows(
        conn,
        f"SELECT {columns} FROM meetings WHERE {' AND '.join(predicates)} "  # noqa: S608
        "ORDER BY meeting_date IS NULL ASC, meeting_date DESC, "
        "created_at DESC, id DESC "
        "LIMIT ? OFFSET ?",
        tuple(params),
    )
    return [_row_to_meeting(row) for row in rows]


# ─── Task 24: 按会议 hydrate ────────────────────────────────────


def _validate_include_non_ready(include_non_ready: object) -> bool:
    if not isinstance(include_non_ready, bool):
        raise TypeError(
            "include_non_ready 必须是 bool, "
            f"收到 {type(include_non_ready).__name__}"
        )
    return include_non_ready


def get_utterances_by_meeting(
    conn: sqlite3.Connection,
    meeting_id: str,
    *,
    include_non_ready: bool = False,
) -> list[Utterance]:
    """读取会议的全部 utterances；默认仅允许业务可见的 ready 会议。

    `include_non_ready=True` 只供 ingest/reconcile 诊断路径显式使用。
    `speaker_id=NULL` 或 participant 被删后 SET NULL 时，mapper 返回
    `SpeakerInfo(display_name="unknown", confidence=0.0)`；三种 NULL 语义见
    mappers.py 顶部契约。
    """
    include_all = _validate_include_non_ready(include_non_ready)
    status_clause = "" if include_all else " AND m.status = 'ready'"
    rows = _execute_rows(
        conn,
        "SELECT u.*, p.display_name AS speaker_display_name "
        "FROM utterances AS u "
        "JOIN meetings AS m ON m.id = u.meeting_id "
        "LEFT JOIN participants AS p ON p.id = u.speaker_id "
        f"WHERE u.meeting_id = ?{status_clause} "  # noqa: S608 -- static clause
        "ORDER BY u.seq ASC, u.id ASC",
        (meeting_id,),
    )
    return [
        row_to_utterance(row, speaker_display_name=row["speaker_display_name"])
        for row in rows
    ]


def get_decisions_by_meeting(
    conn: sqlite3.Connection,
    meeting_id: str,
    *,
    include_non_ready: bool = False,
) -> list[Decision]:
    """读取会议决策；默认仅允许业务可见的 ready 会议。"""
    include_all = _validate_include_non_ready(include_non_ready)
    status_clause = "" if include_all else " AND m.status = 'ready'"
    rows = _execute_rows(
        conn,
        "SELECT d.* FROM decisions AS d "
        "JOIN meetings AS m ON m.id = d.meeting_id "
        f"WHERE d.meeting_id = ?{status_clause} "  # noqa: S608 -- static clause
        "ORDER BY d.created_at ASC, d.id ASC",
        (meeting_id,),
    )
    return [row_to_decision(row) for row in rows]


def get_commitments_by_meeting(
    conn: sqlite3.Connection,
    meeting_id: str,
    *,
    include_non_ready: bool = False,
) -> list[CommitmentWithState]:
    """读取会议承诺 + 当前状态；默认仅允许业务可见的 ready 会议。

    返回 `CommitmentWithState` 而非只返 Commitment: Pydantic Commitment.initial_state
    固定为 PENDING, SQL `current_state` 才是追踪后的当前状态。
    """
    include_all = _validate_include_non_ready(include_non_ready)
    status_clause = "" if include_all else " AND m.status = 'ready'"
    rows = _execute_rows(
        conn,
        "SELECT c.*, p.display_name AS owner_display_name "
        "FROM commitments AS c "
        "JOIN meetings AS m ON m.id = c.meeting_id "
        "LEFT JOIN participants AS p ON p.id = c.owner_participant_id "
        f"WHERE c.meeting_id = ?{status_clause} "  # noqa: S608 -- static clause
        "ORDER BY c.created_at ASC, c.id ASC",
        (meeting_id,),
    )
    return [row_to_commitment(row) for row in rows]


# ─── Task 24: FTS5 查询 ─────────────────────────────────────────


def search_utterances(
    conn: sqlite3.Connection,
    query: str,
    *,
    meeting_id: str | None = None,
    limit: int = 20,
) -> list[UtteranceSearchHit]:
    """用 SQLite FTS5 搜索 utterance 文本, 按 BM25 相关度升序.

    Parameters
    ----------
    query
        **FTS5 MATCH 查询语法**, 非自动转义的普通文本. 允许 `API AND migration`、
        `"exact phrase"`、`prefix*`. 空/纯空白 query 前置 ValueError; 非法 MATCH
        语法由 SQLite 抛 `sqlite3.OperationalError`, caller (UI) 负责转友好提示.
        参数使用 `?` bind, 不存在 SQL injection.
    meeting_id
        None 表示跨会议搜索; 非 None 时仅限指定会议.
    limit
        1..500, 默认 20.

    Returns
    -------
    `UtteranceSearchHit` 列表; bm25_score **越小越相关**. 同分时 meeting_id/seq
    稳定排序. FTS5 `unicode61` 对 CJK 连续文本分词有限, 见 schema.py 已知边界.
    """
    _validate_page(limit=limit)
    if not query.strip():
        raise ValueError("FTS5 query 不能为空或纯空白")
    if len(query) > _MAX_FTS_QUERY_CHARS:
        raise ValueError(
            f"FTS5 query 最长 {_MAX_FTS_QUERY_CHARS} 字符, 收到 {len(query)}. "
            "过长/复杂 MATCH 表达式会长期占用共享 SQLite connection"
        )

    where_meeting = "" if meeting_id is None else " AND u.meeting_id = ?"
    sql = (
        "SELECT u.*, p.display_name AS speaker_display_name, "
        "m.title AS meeting_title, bm25(utterances_fts) AS bm25_score "
        "FROM utterances_fts "
        "JOIN utterances AS u ON u.rowid = utterances_fts.rowid "
        "JOIN meetings AS m ON m.id = u.meeting_id "
        "LEFT JOIN participants AS p ON p.id = u.speaker_id "
        "WHERE utterances_fts MATCH ? AND m.status = 'ready'"
        f"{where_meeting} "
        "ORDER BY bm25_score ASC, u.meeting_id ASC, u.seq ASC, u.id ASC LIMIT ?"
    )
    params: tuple[object, ...]
    if meeting_id is None:
        params = (query, limit)
    else:
        params = (query, meeting_id, limit)
    rows = _execute_rows(conn, sql, params)

    return [
        UtteranceSearchHit(
            utterance=row_to_utterance(
                row,
                speaker_display_name=row["speaker_display_name"],
            ),
            meeting_id=row["meeting_id"],
            meeting_title=row["meeting_title"],
            seq=row["seq"],
            bm25_score=float(row["bm25_score"]),
        )
        for row in rows
    ]


# ─── Task 35: 承诺追踪器仓库函数 ────────────────────────────────


def list_open_commitments(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
) -> list[CommitmentWithState]:
    """跨会议列出未完结的承诺 (现只扫描 PENDING 状态)。

    返回 `list[CommitmentWithState]`，每个元素带 owner_display_name 经 JOIN 解析。
    """
    params: list[object] = []
    predicates: list[str] = [
        "c.current_state = 'PENDING'",
        "m.status = 'ready'",
    ]
    if project_id is not None:
        predicates.append("m.project_id = ?")
        params.append(project_id)
    sql = (
        "SELECT c.*, p.display_name AS owner_display_name "
        "FROM commitments AS c "
        "JOIN meetings AS m ON m.id = c.meeting_id "
        "LEFT JOIN participants AS p ON p.id = c.owner_participant_id "
        "WHERE " + " AND ".join(predicates) + " "
        "ORDER BY c.due_date ASC, c.created_at ASC"
    )
    rows = _execute_rows(conn, sql, tuple(params))
    return [row_to_commitment(row) for row in rows]


def list_commitments(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
) -> list[CommitmentWithState]:
    """跨会议列出**全部**承诺 (不限状态), 供 Kanban 按 current_state 分组。

    与 `list_open_commitments` 的唯一区别: 不加 `current_state='PENDING'` 过滤,
    DONE/MODIFIED/UNKNOWN 也返回 (Kanban 四栏都可见)。`m.status='ready'` 仍保留。
    """
    params: list[object] = []
    predicates: list[str] = ["m.status = 'ready'"]
    if project_id is not None:
        predicates.append("m.project_id = ?")
        params.append(project_id)
    sql = (
        "SELECT c.*, p.display_name AS owner_display_name "
        "FROM commitments AS c "
        "JOIN meetings AS m ON m.id = c.meeting_id "
        "LEFT JOIN participants AS p ON p.id = c.owner_participant_id "
        "WHERE " + " AND ".join(predicates) + " "
        "ORDER BY c.due_date ASC, c.created_at ASC"
    )
    rows = _execute_rows(conn, sql, tuple(params))
    return [row_to_commitment(row) for row in rows]


# ─── Step 2 (ADR-012): 矛盾检测仓库函数 ─────────────────────────


def insert_contradiction(
    conn: sqlite3.Connection,
    contradiction: Contradiction,
    *,
    project_id: str | None = None,
) -> bool:
    """幂等插入一条矛盾。返回 True=新插入，False=id 已存在（幂等去重）。

    - 幂等: contradiction.id 由 blake3 确定性生成 (make_contradiction_id), 同内容重跑
      得到同 id; `ON CONFLICT(id) DO NOTHING` 只针对 id 主键去重。
      **不用 INSERT OR IGNORE**: 那会连 FK/CHECK/NOT NULL 违反也静默吞掉, 掩盖
      detected_meeting_id/project_id 指向不存在行的数据 bug。
    - 显式事务 + commit (独立写入口, 不 commit 会遗留未提交事务阻塞下一个
      insert_meeting 的 BEGIN, 见 upsert_project_summary 的同样注释)。
    """
    row = contradiction_to_row(contradiction, project_id=project_id)
    try:
        conn.execute("BEGIN")
        cur = conn.execute(
            "INSERT INTO contradictions "
            "(id, project_id, type, severity, status, description, "
            " entity_kind_a, entity_id_a, entity_kind_b, entity_id_b, "
            " detected_meeting_id, evidence_chunk_id, reasoning, confidence) "
            "VALUES (:id, :project_id, :type, :severity, :status, :description, "
            " :entity_kind_a, :entity_id_a, :entity_kind_b, :entity_id_b, "
            " :detected_meeting_id, :evidence_chunk_id, :reasoning, :confidence) "
            "ON CONFLICT(id) DO NOTHING",
            row,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cur.rowcount == 1


def list_contradictions(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
    status: ContradictionStatus | None = None,
) -> list[Contradiction]:
    """列矛盾。project_id=None 不过滤；status=None 不过滤。按 severity + created_at 排序。

    只 JOIN meetings 过滤 status='ready' (与 get_decisions_by_meeting 一致) —— 非 ready
    会议引入的矛盾不展示 (业务不可见)。severity 排序 critical > major > minor。
    """
    params: list[object] = []
    predicates: list[str] = ["m.status = 'ready'"]
    if project_id is not None:
        predicates.append("c.project_id = ?")
        params.append(project_id)
    if status is not None:
        predicates.append("c.status = ?")
        params.append(status)
    sql = (
        "SELECT c.* FROM contradictions AS c "
        "JOIN meetings AS m ON m.id = c.detected_meeting_id "
        "WHERE " + " AND ".join(predicates) + " "
        "ORDER BY "
        "CASE c.severity WHEN 'critical' THEN 0 WHEN 'major' THEN 1 ELSE 2 END ASC, "
        "c.created_at ASC, c.id ASC"
    )
    rows = _execute_rows(conn, sql, tuple(params))
    return [row_to_contradiction(row) for row in rows]


def set_contradiction_status(
    conn: sqlite3.Connection,
    contradiction_id: str,
    status: ContradictionStatus,
) -> bool:
    """人工把矛盾标记为 resolved/dismissed (MANUAL 语义, 对齐 complete_commitment)。

    返回 True=更新了, False=矛盾不存在。显式事务 + commit (独立写入口)。
    """
    try:
        conn.execute("BEGIN")
        cur = conn.execute(
            "UPDATE contradictions SET status = ? WHERE id = ?",
            (status, contradiction_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cur.rowcount == 1


def list_decisions_by_project(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
) -> list[Decision]:
    """跨会议列决策 (镜像 list_commitments 的 JOIN 写法, 只 ready 会议)。

    若无 project_id, 列出全部 ready 决策。检测器用它把「新会议决策」和「项目内已有
    决策」配对, 目前仓库只有 get_decisions_by_meeting (单会议), 无跨会议决策列表。
    """
    params: list[object] = []
    predicates: list[str] = ["m.status = 'ready'"]
    if project_id is not None:
        predicates.append("m.project_id = ?")
        params.append(project_id)
    sql = (
        "SELECT d.* FROM decisions AS d "
        "JOIN meetings AS m ON m.id = d.meeting_id "
        "WHERE " + " AND ".join(predicates) + " "
        "ORDER BY d.created_at ASC, d.id ASC"
    )
    rows = _execute_rows(conn, sql, tuple(params))
    return [row_to_decision(row) for row in rows]


# ─── Step 2 (ADR-013): 时序事实仓库函数 ─────────────────────────


def insert_fact(conn: sqlite3.Connection, fact: Fact) -> bool:
    """幂等插入一条事实。返回 True=新插入, False=id 已存在 (幂等去重)。

    - 幂等: fact.id 由 blake3 确定性生成 (make_fact_id), 同会议重跑同内容得到同 id,
      `ON CONFLICT(id) DO NOTHING` 只针对 id 主键去重。
      **不用 INSERT OR IGNORE**: 那会连 FK/CHECK/NOT NULL 违反也静默吞掉, 掩盖
      source_meeting_id 指向不存在行的数据 bug (对齐 insert_contradiction 的同一修复)。

    显式事务 + commit (独立写入口, 不 commit 会遗留未提交事务阻塞下一个 BEGIN,
    见 insert_contradiction 的同样注释)。
    """
    row = fact_to_row(fact)
    try:
        conn.execute("BEGIN")
        cur = conn.execute(
            "INSERT INTO facts "
            "(id, entity, attribute, value, valid_from, valid_to, "
            " source_meeting_id, quote, confidence) "
            "VALUES (:id, :entity, :attribute, :value, :valid_from, :valid_to, "
            " :source_meeting_id, :quote, :confidence) "
            "ON CONFLICT(id) DO NOTHING",
            row,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cur.rowcount == 1


def list_facts(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
    active_only: bool = False,
) -> list[Fact]:
    """列事实。project_id=None 不过滤; active_only=True 只列 valid_to IS NULL (仍在生效)。

    项目过滤靠 JOIN meetings (facts 表无 project_id 列, ADR-013 D7), 只 ready 会议
    (与 list_decisions_by_project 一致)。
    """
    params: list[object] = []
    predicates: list[str] = ["m.status = 'ready'"]
    if project_id is not None:
        predicates.append("m.project_id = ?")
        params.append(project_id)
    if active_only:
        predicates.append("f.valid_to IS NULL")
    sql = (
        "SELECT f.* FROM facts AS f "
        "JOIN meetings AS m ON m.id = f.source_meeting_id "
        "WHERE " + " AND ".join(predicates) + " "
        "ORDER BY f.created_at ASC, f.id ASC"
    )
    rows = _execute_rows(conn, sql, tuple(params))
    return [row_to_fact(row) for row in rows]


def close_fact(conn: sqlite3.Connection, fact_id: str, *, valid_to: date) -> bool:
    """把事实 valid_to 置为后续会议日期 (作废而非删除, 保留审计)。

    返回 True=更新成功, False=不存在。显式事务 + commit (独立写入口)。
    """
    try:
        conn.execute("BEGIN")
        cur = conn.execute(
            "UPDATE facts SET valid_to = ? WHERE id = ?",
            (valid_to.isoformat(), fact_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cur.rowcount == 1


def set_decision_parent(
    conn: sqlite3.Connection,
    decision_id: str,
    parent_decision_id: str,
) -> bool:
    """把 decision_id 的 parent_decision_id 设为 parent (决策路径链接, LLM 侧副作用)。

    矛盾检测器是唯一「知道两条决策有关系」的组件 (decision_reversal: 新决策推翻旧
    决策), 由它调用本函数把新决策的 parent 指向被推翻的旧决策, 决策路径才有数据。

    返回 True=更新了, False=decision_id 不存在。显式事务 + commit (独立写入口)。
    DDL CHECK 防 self-loop (parent == id 会 raise IntegrityError 并 rollback)。
    """
    try:
        conn.execute("BEGIN")
        cur = conn.execute(
            "UPDATE decisions SET parent_decision_id = ? WHERE id = ?",
            (parent_decision_id, decision_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cur.rowcount == 1


def append_state_transition(
    conn: sqlite3.Connection,
    transition: StateTransition,
    *,
    transition_id: str,
    new_state: str,
) -> None:
    """原子追加一条 StateTransition 并更新 commitments.current_state。

    单事务内完成两个写入；该事务不应被嵌套在 caller 的已有事务中。
    """
    row = state_transition_to_row(transition, id=transition_id)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO state_transitions "
            "(id, commitment_id, from_state, to_state, transition_time, "
            " trigger, confidence, evidence_meeting_id, evidence_chunk_id, reasoning) "
            "VALUES (:id, :commitment_id, :from_state, :to_state, :transition_time, "
            " :trigger, :confidence, :evidence_meeting_id, :evidence_chunk_id, :reasoning)",
            row,
        )
        cursor = conn.execute(
            "UPDATE commitments SET current_state = ?, last_checked_at = ? "
            "WHERE id = ?",
            (
                new_state,
                dt_to_sql(transition.transition_time),
                transition.commitment_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                f"append_state_transition 未命中 commitment_id "
                f"{transition.commitment_id!r} (可能不存在或已删除)"
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def get_transitions_for_commitment(
    conn: sqlite3.Connection,
    commitment_id: str,
) -> list[StateTransitionWithId]:
    """读取一条承诺的所有状态变更记录，按 transition_time 升序。"""
    rows = _execute_rows(
        conn,
        "SELECT * FROM state_transitions WHERE commitment_id = ? "
        "ORDER BY transition_time ASC",
        (commitment_id,),
    )
    return [row_to_state_transition(row) for row in rows]


# ─── Task 24: 决策祖先递归 CTE


def get_decision_ancestors(
    conn: sqlite3.Connection,
    decision_id: str,
    *,
    max_depth: int = _MAX_DECISION_ANCESTOR_DEPTH,
    include_non_ready: bool = False,
) -> list[DecisionAncestor]:
    """按最近父决策 → 最远祖先顺序返回决策链 (架构 §4.5.4).

    - 起点本身**不**包含在返回值; direct parent depth=1.
    - decision_id 不存在或无 parent → `[]`.
    - DDL CHECK 只防 self-loop, 无法防 A→B→A 长环. recursive CTE 用 `path`
      (`|id|`) 防环, 同时 `max_depth` 硬限 1..1000 避免损坏库消耗无限 CPU.
    - Pydantic hydrate 仍会验证每个 DecisionId pattern; DB 手写脏数据 fail-fast.
    - 默认仅允许业务可见的 ready 会议。
    """
    _validate_int("max_depth", max_depth, minimum=1, maximum=1000)
    include_all = _validate_include_non_ready(include_non_ready)
    status_clause = "" if include_all else " AND m.status = 'ready'"

    rows = _execute_rows(
        conn,
        f"""
        WITH RECURSIVE ancestors(id, depth, path) AS (
            SELECT d.id, 0, '|' || d.id || '|'
            FROM decisions AS d
            JOIN meetings AS m ON m.id = d.meeting_id
            WHERE d.id = ?{status_clause}

            UNION ALL

            SELECT parent.id, child.depth + 1, child.path || parent.id || '|'
            FROM ancestors AS child
            JOIN decisions AS current ON current.id = child.id
            JOIN decisions AS parent ON parent.id = current.parent_decision_id
            WHERE child.depth < ?
              AND instr(child.path, '|' || parent.id || '|') = 0
        )
        SELECT d.*, a.depth AS ancestor_depth
        FROM ancestors AS a
        JOIN decisions AS d ON d.id = a.id
        WHERE a.depth > 0
        ORDER BY a.depth ASC
        """,  # noqa: S608 -- status_clause 只能是编译期常量
        (decision_id, max_depth),
    )
    return [
        DecisionAncestor(decision=row_to_decision(row), depth=row["ancestor_depth"])
        for row in rows
    ]


# ─── Task 38: 项目可见性 ──────────────────────────────────────


def create_project(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str | None = None,
) -> bool:
    """显式创建项目行 (幂等)。返回 True 表示新建, False 表示已存在。

    UI 新建项目入口。区别于 `_ensure_project` (会议插入时的隐式兜底, project_id=None
    直接跳过): 这里要求 project_id 非空, name 缺省等于 id。
    `INSERT OR IGNORE` 靠 id PRIMARY KEY 兜住重复, 与 `_ensure_project` 同语义。

    显式事务并 commit: 本函数是独立写入口, 若不 commit, 会在共享连接上遗留
    未提交事务; 下一次 insert_meeting 的 `BEGIN` 将抛
    "cannot start a transaction within a transaction" (表现为「阶段 sqlite」报错).
    """
    pid = project_id.strip()
    if not pid:
        raise ValueError("project_id 不能为空")
    display = (name or "").strip() or pid
    conn.execute("BEGIN")
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO projects (id, name) VALUES (?, ?)",
            (pid, display),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return cur.rowcount == 1


def list_projects(conn: sqlite3.Connection) -> list[ProjectRecord]:
    """列所有项目 + 各项目 ready 会议数, 按创建时间倒序 (最新在前).

    LEFT JOIN meetings 只统计 status='ready' (业务可见); ingested/failed 不计数.
    空项目 (0 ready 会议) 也返回. 不分页 (项目数预期小).

    并发契约同其他查询: 同一 connection 读写须共用同一把 `threading.RLock`.
    """
    rows = _execute_rows(
        conn,
        """
        SELECT p.id, p.name, p.created_at,
               COUNT(m.id) AS meeting_count
        FROM projects AS p
        LEFT JOIN meetings AS m
               ON m.project_id = p.id AND m.status = 'ready'
        GROUP BY p.id, p.name, p.created_at
        ORDER BY p.created_at DESC, p.id DESC
        """,
    )
    return [
        ProjectRecord(
            id=row["id"],
            name=row["name"],
            meeting_count=row["meeting_count"],
            created_at=sql_to_dt(row["created_at"]),
        )
        for row in rows
    ]


# ─── Task 39: 会议复制到其他项目 (不动 schema 主键) ──────────────


class MeetingCopyError(RuntimeError):
    """会议复制失败 (源不存在 / 源未就绪 / 目标已有同 ID)。"""


def copy_meeting_to_project(
    conn: sqlite3.Connection,
    source_meeting_id: str,
    target_project_id: str | None,
) -> str:
    """把源会议完整复制到目标项目, 生成新 meeting_id, 不跑 pipeline / 不调 LLM。

    复制语义 (ADR-010 Superseded -> 复制方案):
    - 新 meeting_id = blake3(目标 project + 源 utterances 文本拼接)[:16]
      (canonical 用 utterances.text 拼接, 与真实重导的 canonical 可能不同, 但副本独立
      且同源同 target 二次复制幂等 -- 见 ADR-010 note)
    - 所有子表 ID 前缀从旧 meeting_id 换成新 meeting_id (utterance_id / chunk_id /
      decision_id / commitment_id / participant_id + 内部引用 supporting_utterance_ids /
      parent_decision_id / source_utterance_id / evidence_chunk_id)
    - 内容 (text / 摘要 / 决策 / 承诺) 完全不变
    - 新行 status='ready' (直接就绪, 不经 ingested/saga)
    - 源与副本独立: 删源不影响副本 (不同 meeting_id)

    幂等: 同源同 target 二次复制 -> 新 meeting_id 相同 -> meetings.id PK 冲突 ->
    返回 already exists 的新 meeting_id (不重复插入子表)。

    事务: 单事务, 任一子步骤失败 rollback + raise MeetingCopyError。
    Chroma 向量复制由 chroma_repo.copy_chunks_by_meeting 负责 (caller 调, 本函数只管 SQLite)。

    并发契约: 同一 connection 读写须共用同一把 threading.RLock (与其他写函数一致)。
    """
    src = get_meeting(conn, source_meeting_id)
    if src is None:
        raise MeetingCopyError(f"源会议不存在: {source_meeting_id!r}")
    if src.status != "ready":
        raise MeetingCopyError(
            f"源会议未就绪 (status={src.status!r}), 仅 ready 会议可复制"
        )

    # 新 meeting_id: 用目标 project + 源 utterances 文本拼接算 (副本独立 + 幂等)
    src_utterances = get_utterances_by_meeting(conn, source_meeting_id)
    canonical = "".join(u.text for u in src_utterances)
    new_mid = make_meeting_id(canonical + "\x00" + (target_project_id or ""))

    # 幂等: 目标已有同 ID 会议 -> 直接返回 (不重复插入)
    if get_meeting(conn, new_mid) is not None:
        _log.info(
            "sqlite_repo.copy_meeting.skip target_meeting_id=%s 已存在 (幂等)",
            new_mid,
        )
        return new_mid

    old_mid = source_meeting_id
    _log.info(
        "sqlite_repo.copy_meeting.start src=%s -> new=%s project=%r",
        old_mid, new_mid, target_project_id,
    )

    try:
        conn.execute("BEGIN")
        # 先确保目标 project 行存在 (meetings.project_id FK 指向 projects.id)
        _ensure_project(conn, target_project_id)
        # meetings (内容不变, 换 id + project_id; status 直接 ready)
        conn.execute(
            "INSERT INTO meetings "
            "(id, project_id, title, started_at, source, raw_path, status, "
            " meeting_date, meeting_date_source, meeting_timezone, meeting_date_expression,"
            " meeting_summary, tldr_json, created_at) "
            "SELECT ?, ?, title, started_at, source, raw_path, 'ready', "
            "       meeting_date, meeting_date_source, meeting_timezone, "
            "       meeting_date_expression, meeting_summary, tldr_json, "
            "       strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
            "FROM meetings WHERE id = ?",
            (new_mid, target_project_id, old_mid),
        )

        # participants: 换 id 前缀 + meeting_id
        conn.execute(
            "INSERT INTO participants (id, meeting_id, display_name, unified_person_id) "
            "SELECT REPLACE(id, ?, ?), ?, display_name, unified_person_id "
            "FROM participants WHERE meeting_id = ?",
            (old_mid, new_mid, new_mid, old_mid),
        )

        # utterances: 换 id + meeting_id 前缀; speaker_id 指向新 participant (也已换前缀)
        conn.execute(
            "INSERT INTO utterances "
            "(id, meeting_id, speaker_id, start_ts, end_ts, text, seq) "
            "SELECT REPLACE(id, ?, ?), ?, REPLACE(speaker_id, ?, ?), "
            "       start_ts, end_ts, text, seq "
            "FROM utterances WHERE meeting_id = ?",
            (old_mid, new_mid, new_mid, old_mid, new_mid, old_mid),
        )
        # FTS5 sync (与 _insert_utterances_batch 一致)
        conn.execute(
            "INSERT INTO utterances_fts (rowid, text) "
            "SELECT rowid, text FROM utterances WHERE meeting_id = ?",
            (new_mid,),
        )

        # decisions: 换 id + meeting_id + parent_decision_id + supporting_utterance_ids (JSON)
        conn.execute(
            "INSERT INTO decisions "
            "(id, meeting_id, content, decision_type, confidence, made_by, "
            " supporting_utterance_ids, quote, parent_decision_id, created_at) "
            "SELECT REPLACE(id, ?, ?), ?, content, decision_type, confidence, made_by, "
            "       REPLACE(supporting_utterance_ids, ?, ?), quote, "
            "       REPLACE(parent_decision_id, ?, ?), "
            "       strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
            "FROM decisions WHERE meeting_id = ?",
            (old_mid, new_mid, new_mid, old_mid, new_mid, old_mid, new_mid, old_mid),
        )

        # commitments: 换 id + meeting_id + owner_participant_id + source_utterance_id +
        # supporting_utterance_ids (JSON). current_state 保留 (副本继承状态).
        conn.execute(
            "INSERT INTO commitments "
            "(id, meeting_id, owner_participant_id, content, due_date, current_state, "
            " confidence, quote, supporting_utterance_ids, source_utterance_id, "
            " deadline_expression, last_checked_at, created_at) "
            "SELECT REPLACE(id, ?, ?), ?, REPLACE(owner_participant_id, ?, ?), "
            "       content, due_date, current_state, confidence, quote, "
            "       REPLACE(supporting_utterance_ids, ?, ?), "
            "       REPLACE(source_utterance_id, ?, ?), deadline_expression, "
            "       last_checked_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
            "FROM commitments WHERE meeting_id = ?",
            (old_mid, new_mid, new_mid, old_mid, new_mid, old_mid, new_mid, old_mid, new_mid, old_mid),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        _log.error(
            "sqlite_repo.copy_meeting.failed src=%s new=%s error=%s",
            old_mid, new_mid, type(exc).__name__,
        )
        raise MeetingCopyError(
            f"复制失败 src={old_mid!r} -> new={new_mid!r}: {type(exc).__name__}"
        ) from exc

    _log.info(
        "sqlite_repo.copy_meeting.done src=%s -> new=%s project=%r",
        old_mid, new_mid, target_project_id,
    )
    return new_mid


# ─── Task 42: 项目级总结 + 进度时间线 (ADR-011) ──────────────────


@dataclass(frozen=True, slots=True)
class ProjectSummaryRecord:
    """projects 表的项目总结投影 (Task 42)。"""

    project_id: str
    summary: str | None
    tldr: list[str]
    updated_at: datetime | None


def get_project_summary(
    conn: sqlite3.Connection,
    project_id: str,
) -> ProjectSummaryRecord | None:
    """读项目总结 (summary + tldr + updated_at)。项目不存在返回 None。"""
    row = _execute_row(
        conn,
        "SELECT id, summary, summary_tldr_json, summary_updated_at "
        "FROM projects WHERE id = ?",
        (project_id,),
    )
    if row is None:
        return None
    tldr_json = row["summary_tldr_json"] or "[]"
    try:
        tldr: list[str] = list(json.loads(tldr_json))
    except (json.JSONDecodeError, TypeError):
        tldr = []
    return ProjectSummaryRecord(
        project_id=row["id"],
        summary=row["summary"],
        tldr=tldr,
        updated_at=sql_to_dt(row["summary_updated_at"]) if row["summary_updated_at"] else None,
    )


def upsert_project_summary(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    summary: str,
    tldr: list[str],
    updated_at: datetime,
) -> None:
    """写/更新项目总结。单条 UPDATE, 显式提交。

    独立写入口 (ingest service 在 lock 内但未包事务): 若不 commit, 会在共享连接上
    遗留未提交事务, 导致下一次 ingest 的 insert_meeting `BEGIN` 报错。
    """
    conn.execute("BEGIN")
    try:
        conn.execute(
            "UPDATE projects SET summary = ?, summary_tldr_json = ?, summary_updated_at = ? "
            "WHERE id = ?",
            (
                summary,
                json.dumps(tldr, ensure_ascii=False, separators=(",", ":")),
                dt_to_sql(updated_at),
                project_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    """项目时间线一条事件 (Task 42/43 进度视图)。

    Task 43: 改会议级粒度 -- 每标记 = 一场会议 + 它的决策/承诺摘要。
    meeting_date 用于按日期比例分布在箭头上。
    """

    event_time: datetime  # meeting_date (或 created_at fallback), 供比例定位
    meeting_id: str
    title: str | None
    meeting_date: date | None
    meeting_summary: str | None
    decisions: list[str]  # 决策内容摘要列表 (每条一句话)
    pending_commitments: list[str]  # PENDING 承诺列表
    done_commitments: list[str]  # DONE 承诺列表


def list_project_timeline(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    limit: int = 20,
) -> list[TimelineEvent]:
    """按项目 ready 会议列表, 每会议聚合它的 decisions + commitments。

    排序: meeting_date DESC (有日期的在前), NULL 日期排最后。
    供 SVG 进度轴按 meeting_date 比例分布。
    """
    meetings = list_meetings(conn, project_id=project_id, statuses=("ready",), limit=limit)
    events: list[TimelineEvent] = []
    for m in meetings:
        decs = get_decisions_by_meeting(conn, m.id)
        comms = get_commitments_by_meeting(conn, m.id)
        # 决策摘要 (每条一行)
        decision_lines = [d.statement for d in decs]
        pending = [
            f"{c.commitment.owner}: {c.commitment.action}"
            for c in comms if c.current_state == "PENDING"
        ]
        done = [
            f"{c.commitment.owner}: {c.commitment.action}"
            for c in comms if c.current_state == "DONE"
        ]
        # event_time 优先用 meeting_date (project 级时间线), NULL 用 created_at fallback
        event_time = (
            datetime.combine(m.meeting_date, datetime.min.time()).replace(tzinfo=UTC)
            if m.meeting_date
            else m.created_at
        )
        events.append(TimelineEvent(
            event_time=event_time,
            meeting_id=m.id,
            title=m.title,
            meeting_date=m.meeting_date,
            meeting_summary=m.meeting_summary,
            decisions=decision_lines,
            pending_commitments=pending,
            done_commitments=done,
        ))
    # 排序: meeting_date DESC (有日期优先), NULL 排后
    events.sort(key=lambda e: (e.meeting_date is None, e.event_time), reverse=True)
    return events[:limit]
