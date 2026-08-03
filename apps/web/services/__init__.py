"""Public service facade consumed by Streamlit pages."""

from apps.web.services.ingest import run_ingest_pipeline
from apps.web.services.lifecycle import ResourceContext, close_resources, init_resources
from apps.web.services.meetings import (
    copy_meeting,
    delete_commitment,
    delete_decision,
    get_meeting_detail,
    get_project_summary,
    list_all_commitments,
    list_project_timeline,
    list_projects,
    list_ready_meetings,
    list_stuck_meetings,
)
from apps.web.services.models import CommitmentsByState, IngestProgress, MeetingDetail
from apps.web.services.qa import ask_question
from apps.web.services.recovery import reset_meeting
from mb_core.schemas import SourceRef

__all__ = [
    "CommitmentsByState",
    "IngestProgress",
    "MeetingDetail",
    "ResourceContext",
    "SourceRef",
    "ask_question",
    "close_resources",
    "copy_meeting",
    "delete_commitment",
    "delete_decision",
    "get_meeting_detail",
    "get_project_summary",
    "init_resources",
    "list_all_commitments",
    "list_project_timeline",
    "list_projects",
    "list_ready_meetings",
    "list_stuck_meetings",
    "reset_meeting",
    "run_ingest_pipeline",
]