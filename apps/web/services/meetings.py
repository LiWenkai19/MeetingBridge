"""Read-only meeting query facade for Streamlit pages."""

from __future__ import annotations

import sqlite3
import threading

from mb_storage.sqlite_repo import (
    MeetingRecord,
    get_commitments_by_meeting,
    get_decisions_by_meeting,
    get_meeting,
    get_utterances_by_meeting,
    list_meetings as _list_meetings,
)

from apps.web.services.models import MeetingDetail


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
        )