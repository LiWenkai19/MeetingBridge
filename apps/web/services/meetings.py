"""Read-only meeting query facade for Streamlit pages."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from typing import TYPE_CHECKING

from mb_core.schemas import Contradiction, ContradictionStatus, Decision, Fact

from mb_storage.sqlite_repo import (
    MeetingRecord,
    ProjectRecord,
    ProjectSummaryRecord,
    TimelineEvent,
    complete_commitment as _complete_commitment,
    copy_meeting_to_project as _copy_meeting_to_project,
    create_project as _create_project,
    delete_commitment as _delete_commitment,
    delete_decision as _delete_decision,
    get_commitments_by_meeting,
    get_decision_ancestors as _get_decision_ancestors,
    get_decisions_by_meeting,
    get_meeting,
    get_project_summary as _get_project_summary,
    get_utterances_by_meeting,
    list_commitments as _list_commitments,
    list_contradictions as _list_contradictions,
    list_decisions_by_project as _list_decisions_by_project,
    list_facts as _list_facts,
    list_meetings as _list_meetings,
    list_project_timeline as _list_project_timeline,
    list_projects as _list_projects,
    set_contradiction_status as _set_contradiction_status,
    update_commitment as _update_commitment,
)

from apps.web.services.models import CommitmentsByState, MeetingDetail

if TYPE_CHECKING:
    from mb_storage.chroma_repo import ChromaRepo


def list_ready_meetings(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
    project_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[MeetingRecord]:
    """Return ready meetings for the list page."""
    normalized_project_id = project_id.strip() if project_id is not None else None
    if normalized_project_id == "":
        normalized_project_id = None
    with lock:
        return _list_meetings(
            conn,
            project_id=normalized_project_id,
            statuses=("ready",),
            limit=limit,
            offset=offset,
        )


def list_stuck_meetings(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
) -> list[MeetingRecord]:
    """Return meetings that are stuck in `ingested` or `failed` status and need recovery."""
    with lock:
        return _list_meetings(
            conn,
            statuses=("ingested", "failed"),
            limit=200,
            offset=0,
        )


def get_meeting_detail(
    conn: sqlite3.Connection,
    meeting_id: str,
    *,
    lock: threading.RLock,
) -> MeetingDetail | None:
    """Aggregate one ready meeting's persisted display data under the shared DB lock."""
    with lock:
        record = get_meeting(conn, meeting_id)
        if record is None or record.status != "ready":
            return None
        return MeetingDetail(
            record=record,
            utterances=get_utterances_by_meeting(conn, meeting_id),
            decisions=get_decisions_by_meeting(conn, meeting_id),
            commitments=get_commitments_by_meeting(conn, meeting_id),
            meeting_summary=record.meeting_summary,
            tldr=record.tldr,
        )


def list_all_commitments(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
    project_id: str | None = None,
) -> CommitmentsByState:
    """Return all tracked commitments grouped by current state."""
    with lock:
        raw = _list_commitments(conn, project_id=project_id)
    result: CommitmentsByState = {
        "PENDING": [],
        "DONE": [],
        "MODIFIED": [],
        "UNKNOWN": [],
    }
    for entry in raw:
        state = entry.current_state
        if state not in result:
            state = "PENDING"
        result[state].append(entry)
    return result


def list_projects(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
) -> list[ProjectRecord]:
    """列所有项目 + 各项目 ready 会议数 (创建时间倒序), 供项目概览区展示."""
    with lock:
        return _list_projects(conn)


def create_project(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    name: str | None = None,
    lock: threading.RLock,
) -> bool:
    """新建项目 (幂等)。返回 True 表示新建, False 表示已存在 (不覆盖已有 name)。"""
    with lock:
        return _create_project(conn, project_id, name=name)


def copy_meeting(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    *,
    source_meeting_id: str,
    target_project_id: str | None,
    lock: threading.RLock,
) -> str:
    """把源会议复制到目标项目 (不跑 pipeline / 不调 LLM / 不重算向量)。

    SQLite + Chroma 同 lock 内复制。返回新 meeting_id。
    详见 sqlite_repo.copy_meeting_to_project + chroma_repo.copy_chunks_by_meeting。
    """
    with lock:
        new_mid = _copy_meeting_to_project(conn, source_meeting_id, target_project_id)
        from mb_storage.chroma_repo import copy_chunks_by_meeting

        copy_chunks_by_meeting(chroma, source_meeting_id, new_mid, target_project_id)
        return new_mid


def delete_commitment(
    conn: sqlite3.Connection,
    *,
    commitment_id: str,
    lock: threading.RLock,
) -> bool:
    """删一条 commitment + 连带删 state_transitions 历史 (人工审核误抽)."""
    with lock:
        return _delete_commitment(conn, commitment_id)


def delete_decision(
    conn: sqlite3.Connection,
    *,
    decision_id: str,
    lock: threading.RLock,
) -> bool:
    """删一条 decision (人工审核误抽)."""
    with lock:
        return _delete_decision(conn, decision_id)


def complete_commitment(
    conn: sqlite3.Connection,
    *,
    commitment_id: str,
    lock: threading.RLock,
) -> bool:
    """把一条承诺手动标记为 DONE (MANUAL trigger)。幂等: 已 DONE/不存在返回 False。"""
    with lock:
        return _complete_commitment(conn, commitment_id)


def update_commitment(
    conn: sqlite3.Connection,
    *,
    commitment_id: str,
    content: str,
    owner: str,
    deadline: datetime | None,
    lock: threading.RLock,
) -> bool:
    """手动编辑承诺的 content / owner / deadline。content 空抛 ValueError。"""
    with lock:
        return _update_commitment(
            conn,
            commitment_id,
            content=content,
            owner=owner,
            deadline=deadline,
        )


def get_project_summary(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    lock: threading.RLock,
) -> ProjectSummaryRecord | None:
    """读项目概况 (summary + tldr + updated_at)。项目不存在返回 None。"""
    with lock:
        return _get_project_summary(conn, project_id)


def list_project_timeline(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    lock: threading.RLock,
    limit: int = 20,
) -> list[TimelineEvent]:
    """聚合项目关键事件 (会议/决策/状态变化), 按 time DESC, 供时间线视图。"""
    with lock:
        return _list_project_timeline(conn, project_id, limit=limit)


def list_contradictions(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
    project_id: str | None = None,
    status: ContradictionStatus | None = None,
) -> list[Contradiction]:
    """列跨会议矛盾 (project_id=None / status=None 均不过滤), 供第 7 页矛盾列表。"""
    with lock:
        return _list_contradictions(conn, project_id=project_id, status=status)


def list_decision_paths(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
    project_id: str | None = None,
) -> list[list[Decision]]:
    """列出所有决策反转链 (父在前 → 子在后), 供第 7 页决策路径渲染。

    只列「有 parent_decision_id 且不是别人父」的叶子决策 (避免一条链的多段子链重复
    出现), 每条链用 `get_decision_ancestors` 递归取完整祖先 (最近父在前), 反转成
    最老祖先在前, 末位拼上叶子自身。无 parent 的孤立决策不列。
    """
    with lock:
        decisions = _list_decisions_by_project(conn, project_id=project_id)
        parent_ids = {
            d.parent_decision_id
            for d in decisions
            if d.parent_decision_id is not None
        }
        paths: list[list[Decision]] = []
        for d in decisions:
            if d.parent_decision_id is None:
                continue  # 孤立决策 (无 parent) 不列
            if d.id in parent_ids:
                continue  # 是别人的父 -> 让叶子代表整条链, 避免重复子链
            ancestors = _get_decision_ancestors(conn, d.id)  # 最近父在前
            chain = [a.decision for a in reversed(ancestors)]
            chain.append(d)
            paths.append(chain)
        return paths


def set_contradiction_status(
    conn: sqlite3.Connection,
    *,
    contradiction_id: str,
    status: ContradictionStatus,
    lock: threading.RLock,
) -> bool:
    """人工把矛盾标记为 resolved/dismissed (MANUAL 语义, 对齐 complete_commitment)。"""
    with lock:
        return _set_contradiction_status(conn, contradiction_id, status)


def list_facts(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
    project_id: str | None = None,
    active_only: bool = False,
) -> list[Fact]:
    """列时序事实 (project_id=None 不过滤, active_only=True 只列 valid_to IS NULL)。

    供第 8 页事实时间线。项目过滤靠 JOIN meetings (facts 表无 project_id 列, ADR-013 D7)。
    """
    with lock:
        return _list_facts(conn, project_id=project_id, active_only=active_only)