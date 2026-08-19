"""Read-only meeting query facade for Streamlit pages."""

from __future__ import annotations

import sqlite3
import threading
from typing import TYPE_CHECKING


from mb_storage.sqlite_repo import (
    MeetingRecord,
    ProjectRecord,
    ProjectSummaryRecord,
    TimelineEvent,
    copy_meeting_to_project as _copy_meeting_to_project,
    create_project as _create_project,
    delete_commitment as _delete_commitment,
    delete_decision as _delete_decision,
    get_commitments_by_meeting,
    get_decisions_by_meeting,
    get_meeting,
    get_project_summary as _get_project_summary,
    get_utterances_by_meeting,
    list_meetings as _list_meetings,
    list_open_commitments,
    list_project_timeline as _list_project_timeline,
    list_projects as _list_projects,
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
        raw = list_open_commitments(conn, project_id=project_id)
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
) -> None:
    """新建项目 (name 缺省 = id)。已存在则幂等 no-op, 不覆盖已有 name。"""
    with lock:
        _create_project(conn, project_id, name)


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