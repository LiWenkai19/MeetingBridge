"""Public service facade consumed by Streamlit pages."""

from apps.web.services.ingest import run_ingest_pipeline
from apps.web.services.lifecycle import ResourceContext, close_resources, init_resources
from apps.web.services.meetings import get_meeting_detail, list_ready_meetings, list_stuck_meetings
from apps.web.services.models import IngestProgress, MeetingDetail
from apps.web.services.qa import ask_question
from apps.web.services.recovery import reset_meeting

__all__ = [
    "IngestProgress",
    "MeetingDetail",
    "ResourceContext",
    "ask_question",
    "close_resources",
    "get_meeting_detail",
    "init_resources",
    "list_ready_meetings",
    "list_stuck_meetings",
    "reset_meeting",
    "run_ingest_pipeline",
]