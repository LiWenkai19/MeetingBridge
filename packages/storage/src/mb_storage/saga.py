"""
mb_storage.saga — SQLite + stable Chroma durable write orchestration (Task 27)
============================================================================

SQLite is the business source of truth; Chroma `mb_chunks` is a rebuildable index. This
module deliberately does not pretend the two stores share an atomic transaction:

1. side-effect-free Chroma preflight;
2. commit all relational rows to SQLite as `ingested`;
3. record-level upsert to stable `mb_chunks`;
4. CAS SQLite `ingested -> ready`;
5. on an ordinary failure, CAS to `failed` before exact-ID compensation.

`BaseException` is never caught. A process interruption therefore leaves a durable
`ingested` row plus zero/partial/complete Chroma records for Task 28 reconcile.
Callers must serialize access to a shared SQLite connection with the same external
`threading.RLock` used by the repository functions.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from mb_core.pipeline import PipelineOutput

from mb_storage.chroma_repo import (
    ChromaRepo,
    delete_chunks_by_ids,
    prepare_chunk_upsert,
    upsert_prepared_chunks,
)
from mb_storage.sqlite_repo import (
    MeetingAlreadyExistsError,
    MeetingIngestStatus,
    MeetingRecord,
    compare_and_set_meeting_status,
    get_meeting,
    insert_meeting,
)

_log = logging.getLogger(__name__)

PersistenceDisposition = Literal["created", "already_ready"]
PersistencePhase = Literal["classify", "sqlite", "upsert", "finalize", "compensate"]

__all__ = [
    "MeetingRecoveryRequiredError",
    "PersistMeetingResult",
    "PersistenceConflictError",
    "PersistenceFailedError",
    "persist_meeting",
]


@dataclass(frozen=True, slots=True)
class PersistMeetingResult:
    """一次 durable persist 的成功结果。"""

    meeting_id: str
    disposition: PersistenceDisposition
    status: Literal["ready"]
    upserted_chunks: int


class PersistenceConflictError(RuntimeError):
    """已有 meeting 与本次请求冲突，两个 store 均未被本次调用修改。"""

    def __init__(self, meeting_id: str, reason: str) -> None:
        super().__init__(f"meeting_id={meeting_id!r} persistence conflict: {reason}")
        self.meeting_id = meeting_id
        self.reason = reason


class MeetingRecoveryRequiredError(RuntimeError):
    """会议处于非终态/失败态，必须先由 Task 28 reconcile。"""

    def __init__(self, meeting_id: str, status: MeetingIngestStatus) -> None:
        super().__init__(
            f"meeting_id={meeting_id!r} status={status!r} requires reconcile before retry"
        )
        self.meeting_id = meeting_id
        self.status = status


class PersistenceFailedError(RuntimeError):
    """跨库存储失败的安全摘要；不保留原始异常或正文/vector。"""

    def __init__(
        self,
        meeting_id: str,
        *,
        phase: PersistencePhase,
        durable_status: MeetingIngestStatus | None,
        original_error_type: str,
        compensation_succeeded: bool | None,
        compensation_error_type: str | None = None,
    ) -> None:
        message = (
            f"meeting_id={meeting_id!r} persistence failed phase={phase!r} "
            f"durable_status={durable_status!r} error={original_error_type!r} "
            f"compensation_succeeded={compensation_succeeded!r}"
        )
        if compensation_error_type is not None:
            message += f" compensation_error={compensation_error_type!r}"
        super().__init__(message)
        self.meeting_id = meeting_id
        self.phase = phase
        self.durable_status = durable_status
        self.original_error_type = original_error_type
        self.compensation_succeeded = compensation_succeeded
        self.compensation_error_type = compensation_error_type


def _read_meeting_for_resolution(
    conn: sqlite3.Connection,
    meeting_id: str,
) -> MeetingRecord | None:
    """Failure-resolution read; caller converts read errors to indeterminate state."""
    return get_meeting(conn, meeting_id)


def _classify_existing(
    record: MeetingRecord,
    *,
    project_id: str | None,
) -> PersistMeetingResult:
    if record.project_id != project_id:
        raise PersistenceConflictError(
            record.id,
            f"project mismatch stored={record.project_id!r} requested={project_id!r}",
        )
    if record.status == "ready":
        _log.info("storage_saga.already_ready meeting_id=%s", record.id)
        return PersistMeetingResult(
            meeting_id=record.id,
            disposition="already_ready",
            status="ready",
            upserted_chunks=0,
        )
    raise MeetingRecoveryRequiredError(record.id, record.status)


def _read_durable_status(
    conn: sqlite3.Connection,
    meeting_id: str,
) -> MeetingIngestStatus | None:
    """Best-effort status read used only after a write-path failure.

    Unknown/missing/unreadable is represented as None so compensation remains fail-closed.
    """
    try:
        record = _read_meeting_for_resolution(conn, meeting_id)
    except Exception as exc:
        _log.error(
            "storage_saga.status_read_failed meeting_id=%s error=%s",
            meeting_id,
            type(exc).__name__,
        )
        return None
    return record.status if record is not None else None


def _compensate_authorized_failure(
    chroma: ChromaRepo,
    *,
    meeting_id: str,
    chunk_ids: tuple[str, ...],
    failed_phase: PersistencePhase,
    original_error_type: str,
) -> PersistenceFailedError:
    """Delete only operation-scoped IDs after durable `failed` authorization."""
    try:
        if chunk_ids:
            delete_chunks_by_ids(chroma, chunk_ids)
    except Exception as exc:
        compensation_error_type = type(exc).__name__
        _log.error(
            "storage_saga.compensation_failed meeting_id=%s chunks=%d error=%s",
            meeting_id,
            len(chunk_ids),
            compensation_error_type,
        )
        return PersistenceFailedError(
            meeting_id,
            phase="compensate",
            durable_status="failed",
            original_error_type=original_error_type,
            compensation_succeeded=False,
            compensation_error_type=compensation_error_type,
        )

    _log.warning(
        "storage_saga.compensated meeting_id=%s chunks=%d failed_phase=%s",
        meeting_id,
        len(chunk_ids),
        failed_phase,
    )
    return PersistenceFailedError(
        meeting_id,
        phase=failed_phase,
        durable_status="failed",
        original_error_type=original_error_type,
        compensation_succeeded=True,
    )


def _authorize_failure_and_resolve(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    *,
    meeting_id: str,
    chunk_ids: tuple[str, ...],
    failed_phase: PersistencePhase,
    original_error_type: str,
    upserted_chunks: int,
    disposition: Literal["created"],
) -> PersistMeetingResult:
    """CAS to failed, then either compensate, accept ready, or fail closed."""
    try:
        compare_and_set_meeting_status(
            conn,
            meeting_id,
            expected="ingested",
            desired="failed",
        )
    except Exception as exc:
        _log.error(
            "storage_saga.failure_status_write_failed meeting_id=%s phase=%s error=%s",
            meeting_id,
            failed_phase,
            type(exc).__name__,
        )

    durable_status = _read_durable_status(conn, meeting_id)
    if durable_status == "ready":
        _log.info(
            "storage_saga.failure_resolved_ready meeting_id=%s failed_phase=%s",
            meeting_id,
            failed_phase,
        )
        return PersistMeetingResult(
            meeting_id=meeting_id,
            disposition=disposition,
            status="ready",
            upserted_chunks=upserted_chunks,
        )
    if durable_status == "failed":
        raise _compensate_authorized_failure(
            chroma,
            meeting_id=meeting_id,
            chunk_ids=chunk_ids,
            failed_phase=failed_phase,
            original_error_type=original_error_type,
        ) from None

    _log.error(
        "storage_saga.failure_indeterminate meeting_id=%s phase=%s status=%s error=%s",
        meeting_id,
        failed_phase,
        durable_status,
        original_error_type,
    )
    raise PersistenceFailedError(
        meeting_id,
        phase=failed_phase,
        durable_status=durable_status,
        original_error_type=original_error_type,
        compensation_succeeded=None,
    )


def persist_meeting(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    output: PipelineOutput,
    *,
    embeddings: Mapping[str, Iterable[float]],
    embedder_version: str,
    project_id: str | None = None,
) -> PersistMeetingResult:
    """Durably persist one new PipelineOutput across SQLite and stable `mb_chunks`.

    Existing `ready` is an idempotent success. Existing `ingested`/`failed` is never
    overwritten or deleted here because Task 27 has no lease proving the row is abandoned;
    Task 28 reconcile must resolve it first.
    """
    meeting_id = output.raw.meeting_id
    try:
        existing = get_meeting(conn, meeting_id)
    except ValueError as exc:
        raise PersistenceConflictError(meeting_id, "stored meeting status is invalid") from exc
    except Exception as exc:
        raise PersistenceFailedError(
            meeting_id,
            phase="classify",
            durable_status=None,
            original_error_type=type(exc).__name__,
            compensation_succeeded=None,
        ) from exc
    if existing is not None:
        return _classify_existing(existing, project_id=project_id)

    # Freeze the exact write request before SQLite gains a durable row. The same immutable
    # payload is later written to Chroma, so caller-owned iterables/lists are never re-read.
    prepared = prepare_chunk_upsert(
        output,
        embeddings=embeddings,
        embedder_version=embedder_version,
        project_id=project_id,
    )
    chunk_ids = prepared.chunk_ids

    _log.info(
        "storage_saga.start meeting_id=%s chunks=%d",
        meeting_id,
        len(chunk_ids),
    )
    try:
        insert_meeting(conn, output, project_id=project_id)
    except MeetingAlreadyExistsError:
        # SELECT-first insert race: the winner owns the state. Never compensate its records.
        try:
            raced = get_meeting(conn, meeting_id)
        except Exception as exc:
            raise PersistenceFailedError(
                meeting_id,
                phase="sqlite",
                durable_status=None,
                original_error_type=type(exc).__name__,
                compensation_succeeded=None,
            ) from exc
        if raced is None:
            raise PersistenceConflictError(
                meeting_id,
                "insert reported an existing meeting but no durable row is readable",
            )
        return _classify_existing(raced, project_id=project_id)
    except Exception as exc:
        raise PersistenceFailedError(
            meeting_id,
            phase="sqlite",
            durable_status=None,
            original_error_type=type(exc).__name__,
            compensation_succeeded=None,
        ) from exc

    disposition: Literal["created"] = "created"
    try:
        upserted_chunks = upsert_prepared_chunks(chroma, prepared)
    except Exception as exc:
        return _authorize_failure_and_resolve(
            conn,
            chroma,
            meeting_id=meeting_id,
            chunk_ids=chunk_ids,
            failed_phase="upsert",
            original_error_type=type(exc).__name__,
            upserted_chunks=0,
            disposition=disposition,
        )

    try:
        finalized = compare_and_set_meeting_status(
            conn,
            meeting_id,
            expected="ingested",
            desired="ready",
        )
    except Exception as exc:
        # Commit may have succeeded before the driver raised. Re-read before any deletion.
        durable_status = _read_durable_status(conn, meeting_id)
        if durable_status == "ready":
            finalized = True
        else:
            return _authorize_failure_and_resolve(
                conn,
                chroma,
                meeting_id=meeting_id,
                chunk_ids=chunk_ids,
                failed_phase="finalize",
                original_error_type=type(exc).__name__,
                upserted_chunks=upserted_chunks,
                disposition=disposition,
            )

    if not finalized:
        durable_status = _read_durable_status(conn, meeting_id)
        if durable_status == "ready":
            finalized = True
        else:
            return _authorize_failure_and_resolve(
                conn,
                chroma,
                meeting_id=meeting_id,
                chunk_ids=chunk_ids,
                failed_phase="finalize",
                original_error_type="StatusCompareAndSetConflict",
                upserted_chunks=upserted_chunks,
                disposition=disposition,
            )

    _log.info(
        "storage_saga.done meeting_id=%s chunks=%d status=ready",
        meeting_id,
        upserted_chunks,
    )
    return PersistMeetingResult(
        meeting_id=meeting_id,
        disposition=disposition,
        status="ready",
        upserted_chunks=upserted_chunks,
    )
