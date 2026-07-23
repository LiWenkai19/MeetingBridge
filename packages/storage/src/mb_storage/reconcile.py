"""
mb_storage.reconcile — Startup crash recovery and consistency cleanup (Task 28)
==============================================================================

Task 27 intentionally leaves durable `ingested`/`failed` states when a process dies. This
module is the exclusive-startup reconciler for those states:

- `ingested` + no Chroma records: leave the clean retryable SQLite fact untouched;
- `ingested` + any Chroma records: delete all records for that meeting and keep `ingested`;
- `failed` + any Chroma records: delete all records and keep `failed`;
- `ready`: never scanned or modified.

Without a durable expected chunk manifest, zero/partial/complete Chroma writes cannot be
proven apart. Reconcile therefore cleans conservatively and never promotes `ingested` to
`ready`. Callers must run it under exclusive startup/reconciliation ownership, or hold the
same external lock used by `persist_meeting`; this module does not provide a process lease.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass

from mb_storage.chroma_repo import (
    ChromaRepo,
    ChunkFilter,
    delete_chunks_by_meeting,
    get_chunk_ids,
)
from mb_storage.sqlite_repo import MeetingRecord, get_meeting, list_meetings

_log = logging.getLogger(__name__)

# Callers must serialize reconcile with persist_meeting. This lock is the simplest
# enforcement for a single-process deployment; multi-process deployments must use an
# external lock manager or run reconcile exclusively at startup before any ingest.
RECONCILE_LOCK: threading.RLock = threading.RLock()

__all__ = ["ReconcileResult", "reconcile_all", "reconcile_meeting"]


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """One reconciliation pass summary."""

    scanned: int = 0
    chroma_cleaned: int = 0
    errors: int = 0
    dry_run: bool = False

    def __add__(self, other: ReconcileResult) -> ReconcileResult:
        if self.dry_run != other.dry_run:
            raise ValueError("不能合并 dry_run 不同的 ReconcileResult")
        return ReconcileResult(
            scanned=self.scanned + other.scanned,
            chroma_cleaned=self.chroma_cleaned + other.chroma_cleaned,
            errors=self.errors + other.errors,
            dry_run=self.dry_run,
        )


def _validate_dry_run(dry_run: object) -> bool:
    if not isinstance(dry_run, bool):
        raise TypeError(f"dry_run 必须是 bool, 收到 {type(dry_run).__name__}")
    return dry_run


def _has_chroma_records(chroma: ChromaRepo, meeting_id: str) -> bool:
    """Read at most one ID; reconciliation only needs presence, not a full paginated scan."""
    return bool(
        get_chunk_ids(
            chroma,
            where=ChunkFilter(meeting_id=meeting_id),
            limit=1,
        )
    )


def _reconcile_record(
    chroma: ChromaRepo,
    record: MeetingRecord,
    *,
    dry_run: bool,
) -> ReconcileResult:
    """Apply the conservative cleanup policy to one durable non-ready row."""
    if record.status == "ready":
        return ReconcileResult(dry_run=dry_run)

    has_records = _has_chroma_records(chroma, record.id)
    if not has_records:
        _log.info(
            "storage_reconcile.skip_clean meeting_id=%s status=%s dry_run=%s reason=no_chroma_records",
            record.id,
            record.status,
            dry_run,
        )
        return ReconcileResult(scanned=1, dry_run=dry_run)

    if dry_run:
        _log.info(
            "storage_reconcile.would_clean_chroma meeting_id=%s status=%s dry_run=%s",
            record.id, record.status, dry_run,
        )
        return ReconcileResult(scanned=1, dry_run=dry_run)

    delete_chunks_by_meeting(chroma, record.id)
    _log.warning(
        "storage_reconcile.cleaned_chroma meeting_id=%s status=%s",
        record.id,
        record.status,
    )
    return ReconcileResult(scanned=1, chroma_cleaned=1)


def reconcile_meeting(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    meeting_id: str,
    *,
    dry_run: bool = False,
) -> ReconcileResult:
    """Reconcile one meeting if it is `ingested` or `failed`.

    Missing and `ready` meetings are no-ops. SQLite/read/Chroma errors are represented by
    `errors=1`; the exception type is logged without exception text or transcript data.
    """
    checked_dry_run = _validate_dry_run(dry_run)
    try:
        record = get_meeting(conn, meeting_id)
        if record is None or record.status == "ready":
            return ReconcileResult(dry_run=checked_dry_run)
        return _reconcile_record(chroma, record, dry_run=checked_dry_run)
    except Exception as exc:
        _log.error(
            "storage_reconcile.error meeting_id=%s error=%s dry_run=%s",
            meeting_id,
            type(exc).__name__,
            checked_dry_run,
        )
        return ReconcileResult(errors=1, dry_run=checked_dry_run)


def reconcile_all(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    *,
    dry_run: bool = False,
) -> ReconcileResult:
    """Scan and reconcile every durable `ingested`/`failed` meeting.

    Pagination is repeated until a short page. On scan error (e.g. transient SQLITE_BUSY),
    the current pass aborts and reports the error; remaining meetings are picked up on the
    next startup. Callers should re-run until `errors == 0`.

    **Must not run concurrently with `persist_meeting`.** Hold `RECONCILE_LOCK` or run
    exclusively at startup before any ingest; otherwise a concurrent `persist_meeting` can
    produce a `ready` SQLite row with zero Chroma records.
    """
    checked_dry_run = _validate_dry_run(dry_run)
    total = ReconcileResult(dry_run=checked_dry_run)
    offset = 0
    page_size = 100
    while True:
        try:
            records = list_meetings(
                conn,
                statuses=("ingested", "failed"),
                limit=page_size,
                offset=offset,
            )
        except Exception as exc:
            _log.error(
                "storage_reconcile.scan_error offset=%d error=%s dry_run=%s",
                offset,
                type(exc).__name__,
                checked_dry_run,
            )
            return total + ReconcileResult(errors=1, dry_run=checked_dry_run)

        for record in records:
            try:
                total += _reconcile_record(chroma, record, dry_run=checked_dry_run)
            except Exception as exc:
                _log.error(
                    "storage_reconcile.error meeting_id=%s status=%s error=%s dry_run=%s",
                    record.id,
                    record.status,
                    type(exc).__name__,
                    checked_dry_run,
                )
                total += ReconcileResult(errors=1, dry_run=checked_dry_run)

        if len(records) < page_size:
            break
        offset += len(records)

    _log.info(
        "storage_reconcile.done scanned=%d chroma_cleaned=%d errors=%d dry_run=%s",
        total.scanned,
        total.chroma_cleaned,
        total.errors,
        total.dry_run,
    )
    return total
