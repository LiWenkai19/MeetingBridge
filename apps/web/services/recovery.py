"""Recovery application service for Streamlit pages."""

from __future__ import annotations

import logging
import threading

import sqlite3

from mb_storage.chroma_repo import ChromaRepo, delete_chunks_by_meeting
from mb_storage.sqlite_repo import (
    delete_meeting as _delete_meeting_stuck,
    delete_meeting_any,
    get_meeting,
)

_log = logging.getLogger(__name__)


def reset_meeting(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    meeting_id: str,
    *,
    lock: threading.RLock,
) -> bool:
    """Delete a stuck meeting from both stores so it can be re-ingested.

    Only `ingested` or `failed` meetings can be reset. `ready` meetings are
    refused and return False.
    """
    with lock:
        record = get_meeting(conn, meeting_id)
        if record is None:
            _log.warning("reset_meeting: meeting_id=%s not found", meeting_id)
            return False
        if record.status == "ready":
            _log.warning(
                "reset_meeting: meeting_id=%s is ready, refusing reset",
                meeting_id,
            )
            return False

        _log.info(
            "reset_meeting.start meeting_id=%s status=%s",
            meeting_id,
            record.status,
        )
        delete_chunks_by_meeting(chroma, meeting_id)
        _delete_meeting_stuck(conn, meeting_id)
    _log.info("reset_meeting.done meeting_id=%s", meeting_id)
    return True


def delete_meeting(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    meeting_id: str,
    *,
    lock: threading.RLock,
) -> bool:
    """删除一场 `ready` 会议 (SQLite 级联 + Chroma chunks), 不可恢复。

    仅接受 `ready` 会议 (会议列表展示的会议); 非 ready (stuck) 走 `reset_meeting`。
    删除顺序: 先 Chroma chunks, 再 SQLite 级联 (SQLite 是 source of truth)。
    返回是否实际删除 (not found / 非 ready -> False)。
    """
    with lock:
        record = get_meeting(conn, meeting_id)
        if record is None:
            _log.warning("delete_meeting: meeting_id=%s not found", meeting_id)
            return False
        if record.status != "ready":
            _log.warning(
                "delete_meeting: meeting_id=%s status=%s not ready, refusing",
                meeting_id,
                record.status,
            )
            return False

        _log.info("delete_meeting.start meeting_id=%s", meeting_id)
        delete_chunks_by_meeting(chroma, meeting_id)
        delete_meeting_any(conn, meeting_id)
    _log.info("delete_meeting.done meeting_id=%s", meeting_id)
    return True
