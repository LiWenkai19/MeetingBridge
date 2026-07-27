"""Data models shared between the service layer and Streamlit pages."""

from __future__ import annotations

from dataclasses import dataclass

from mb_core.schemas import Decision, Utterance
from mb_storage.mappers import CommitmentWithState
from mb_storage.sqlite_repo import MeetingRecord

# 看板按状态分组的承诺集合
CommitmentsByState = dict[str, list[CommitmentWithState]]


@dataclass(frozen=True)
class IngestProgress:
    """Progress event pushed from the background ingest thread to the Streamlit page."""

    phase: str  # "pipeline" | "embedding" | "persist" | "done" | "error"
    message: str
    elapsed_s: float
    error: str | None = None


@dataclass(frozen=True)
class MeetingDetail:
    """Aggregated meeting detail view for the meeting detail page."""

    record: MeetingRecord
    utterances: list[Utterance]
    decisions: list[Decision]
    commitments: list[CommitmentWithState]
    meeting_summary: str | None
    tldr: tuple[str, ...]