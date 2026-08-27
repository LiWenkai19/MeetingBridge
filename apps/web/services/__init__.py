"""Public service facade consumed by Streamlit pages."""

from apps.web.services.ingest import run_ingest_pipeline
from apps.web.services.lifecycle import ResourceContext, close_resources, init_resources
from apps.web.services.meetings import (
    complete_commitment,
    copy_meeting,
    create_project,
    delete_commitment,
    delete_decision,
    get_meeting_detail,
    get_project_summary,
    list_all_commitments,
    list_contradictions,
    list_decision_paths,
    list_facts,
    list_project_timeline,
    list_projects,
    list_ready_meetings,
    list_stuck_meetings,
    set_contradiction_status,
    update_commitment,
)
from apps.web.services.models import CommitmentsByState, IngestProgress, MeetingDetail
from apps.web.services.qa import ask_question
from apps.web.services.qa_examples import QuestionExample, build_question_examples, pick_question_round
from apps.web.services.recovery import delete_meeting, reset_meeting
from mb_core.schemas import SourceRef

__all__ = [
    "CommitmentsByState",
    "IngestProgress",
    "MeetingDetail",
    "QuestionExample",
    "ResourceContext",
    "SourceRef",
    "ask_question",
    "build_question_examples",
    "close_resources",
    "complete_commitment",
    "copy_meeting",
    "create_project",
    "delete_commitment",
    "delete_decision",
    "delete_meeting",
    "get_meeting_detail",
    "get_project_summary",
    "init_resources",
    "list_all_commitments",
    "list_contradictions",
    "list_decision_paths",
    "list_facts",
    "list_project_timeline",
    "list_projects",
    "list_ready_meetings",
    "list_stuck_meetings",
    "pick_question_round",
    "reset_meeting",
    "run_ingest_pipeline",
    "set_contradiction_status",
    "update_commitment",
]