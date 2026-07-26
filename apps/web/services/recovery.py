"""Recovery application service for Streamlit pages."""

from __future__ import annotations

import logging
import threading

import sqlite3

from mb_storage.chroma_repo import ChromaRepo, delete_chunks_by_meeting
from mb_storage.sqlite_repo import delete_meeting, get_meeting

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
        delete_meeting(conn, meeting_id)
    _log.info("reset_meeting.done meeting_id=%s", meeting_id)
    return True
