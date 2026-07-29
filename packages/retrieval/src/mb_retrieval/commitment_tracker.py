"""Commitment tracker — cross-meeting state machine (ADR-009 / Architecture §5.5)."""

from __future__ import annotations

import logging
import textwrap
from datetime import UTC, datetime
from typing import Any

import sqlite3

from mb_core.schemas import (
    Chunk,
    StateTransition,
    StateTransitionTrigger,
)
from mb_storage.mappers import CommitmentWithState
from mb_shared.ids import make_transition_id
from mb_storage.chroma_repo import ChromaRepo
from mb_storage.sqlite_repo import (
    append_state_transition,
    list_open_commitments,
)

_log = logging.getLogger(__name__)


_TRACKER_PROMPT_TEMPLATE = textwrap.dedent(
    """\
你是会议分析助手。现在有一份**新导入的会议转写片段**和若干**尚未完成的承诺/待办事项**。
请逐条判断这些承诺是否在新会议中被提及，若有状态变化则输出 JSON。

**必须以 JSON 输出**，严格匹配 schema。
返回一个 objects 数组，每个元素是:
- commitment_id: 已有承诺 ID
- new_state: PENDING（无变化）、DONE（已明确完成）、MODIFIED（内容或 deadline 变更）
  或 UNKNOWN（超过 deadline 但无更新）
- evidence_chunk_id: 支撑此判断的**新会议 chunk_id**（必须来自下方"新会议片段"列表，
  不能自创）
- reasoning: 不超过 100 字，说明为什么做此判断
- confidence: 0-1 浮点数

**重要规则**:
- 只有当新会议中**明确提及**该承诺的完成/变更/状态时，才输出 DONE/MODIFIED
- "提到了相关话题但没有明确说完成"不能算 DONE
- "预计明天完成""还在做"不能算 DONE
- 如果没有被新会议提及，不要输出该承诺 (过滤出无变化的项)
- 只使用"新会议片段"中的 chunk_id；引用必须是真实存在的
- 不要编造 meeting_id、chunk_id 或承诺信息

## 尚未完成的承诺

{open_commitments_block}

## 新会议片段

{chunks_block}

请输出 JSON (只输出有状态变更的条目):
"""
)


def _build_tracker_prompt(
    open_commitments: list[CommitmentWithState],
    chunks: list[Chunk],
) -> str:
    """Build the tracker prompt listing open commitments and new meeting chunks."""

    def _fmt_c(entry: CommitmentWithState) -> str:
        c = entry.commitment
        lines = [
            f"- commitment_id: {c.id}",
            f"  owner: {c.owner}",
            f"  action: {c.action}",
            f"  deadline: {c.deadline.isoformat() if c.deadline else '未指定'}",
            f"  current_state: {entry.current_state}",
        ]
        if c.deadline_expression:
            lines.append(f"  deadline_expression: {c.deadline_expression}")
        return "\n".join(lines)

    commits_block = "\n".join(_fmt_c(oc) for oc in open_commitments)

    chunk_lines: list[str] = []
    for chunk in chunks:
        chunk_lines.append(
            f"- chunk_id: {chunk.chunk_id}\n"
            f"  speakers: {', '.join(chunk.speakers)}\n"
            f"  text: {chunk.text}"
        )
    chunks_block = "\n".join(chunk_lines)

    return _TRACKER_PROMPT_TEMPLATE.format(
        open_commitments_block=commits_block,
        chunks_block=chunks_block,
    )


async def run_commitment_tracker(
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    chunks: list[Chunk],
    meeting_id: str,
    llm: Any,
    *,
    project_id: str | None = None,
    model: str | None = None,
) -> list[StateTransition]:
    """Run the LLM-driven tracker: pair open commitments against new meeting chunks.

    Returns the list of newly created StateTransitions.
    """
    open_commits = list_open_commitments(conn, project_id=project_id)
    if not open_commits:
        _log.info("commitment_tracker.no_open_commitments meeting_id=%s", meeting_id)
        return []

    prompt = _build_tracker_prompt(open_commits, chunks)

    # Use a simple Pydantic model for the structured output
    from pydantic import BaseModel, Field

    class _Delta(BaseModel):
        commitment_id: str = Field(..., min_length=1)
        new_state: str = Field(..., min_length=1)
        evidence_chunk_id: str = Field(..., min_length=1)
        reasoning: str = Field(..., max_length=1000)
        confidence: float = Field(..., ge=0.0, le=1.0)

    class _TrackerOutput(BaseModel):
        objects: list[_Delta] = Field(..., min_length=0)

    try:
        result: _TrackerOutput = await llm.structured(
            prompt,
            _TrackerOutput,
            pass_name="commitment_tracker",
            model=model,
            meeting_id=meeting_id,
            max_tokens=4000,
        )
    except Exception as exc:
        _log.warning(
            "commitment_tracker.llm_failed meeting_id=%s error=%s",
            meeting_id,
            type(exc).__name__,
        )
        return []

    valid_chunk_ids = {c.chunk_id for c in chunks}
    commit_map = {oc.commitment.id: oc for oc in open_commits}

    transitions: list[StateTransition] = []
    for delta in result.objects:
        existing = commit_map.get(delta.commitment_id)
        if existing is None:
            _log.warning(
                "commitment_tracker.unknown_commitment_id meeting_id=%s id=%r",
                meeting_id,
                delta.commitment_id,
            )
            continue
        if delta.evidence_chunk_id not in valid_chunk_ids:
            _log.warning(
                "commitment_tracker.hallucinated_chunk_id meeting_id=%s id=%r",
                meeting_id,
                delta.evidence_chunk_id,
            )
            continue
        if delta.new_state not in ("PENDING", "DONE", "MODIFIED", "UNKNOWN"):
            continue
        if delta.new_state == existing.current_state:
            continue  # no change

        trigger: StateTransitionTrigger = (
            "LLM" if delta.new_state in ("DONE", "MODIFIED") else "RULE"
        )
        now = datetime.now(UTC)
        transition_id = make_transition_id(delta.commitment_id, 1)
        st = StateTransition(
            commitment_id=delta.commitment_id,
            from_state=existing.current_state,
            to_state=delta.new_state,  # type: ignore[arg-type]  # runtime-validated above (line 172)
            transition_time=now,
            trigger=trigger,
            confidence=delta.confidence,
            evidence_meeting_id=meeting_id,
            evidence_chunk_id=delta.evidence_chunk_id,
            reasoning=delta.reasoning,
        )
        try:
            append_state_transition(
                conn,
                st,
                transition_id=transition_id,
                new_state=delta.new_state,
            )
        except Exception as exc:
            _log.warning(
                "commitment_tracker.append_failed commitment_id=%s error=%s",
                delta.commitment_id,
                type(exc).__name__,
            )
            continue
        transitions.append(st)

    _log.info(
        "commitment_tracker.done meeting_id=%s open=%d transitions=%d",
        meeting_id,
        len(open_commits),
        len(transitions),
    )
    return transitions


def run_due_date_scan(conn: sqlite3.Connection) -> list[StateTransition]:
    """RULE trigger: scan PENDING commitments past their deadline → UNKNOWN."""
    now = datetime.now(UTC)
    open_commits = list_open_commitments(conn)
    transitions: list[StateTransition] = []
    for entry in open_commits:
        c = entry.commitment
        if c.deadline is None:
            continue
        if c.deadline >= now:
            continue
        transition_id = make_transition_id(c.id, 1)
        st = StateTransition(
            commitment_id=c.id,
            from_state="PENDING",
            to_state="UNKNOWN",
            transition_time=now,
            trigger="RULE",
            confidence=0.8,
            evidence_meeting_id=None,
            evidence_chunk_id=None,
            reasoning=f"截止日期 {c.deadline.isoformat()} 已过，未发现完成证据",
        )
        try:
            append_state_transition(
                conn,
                st,
                transition_id=transition_id,
                new_state="UNKNOWN",
            )
        except (Exception, sqlite3.OperationalError) as exc:
            _log.warning(
                "due_date_scan.append_failed commitment_id=%s error=%s",
                c.id,
                type(exc).__name__,
            )
            continue
        except BaseException as exc:
            _log.warning(
                "due_date_scan.append_failed commitment_id=%s error=%s",
                c.id,
                type(exc).__name__,
            )
            continue
        transitions.append(st)

    _log.info(
        "due_date_scan.done scanned=%d transitions=%d",
        len(open_commits),
        len(transitions),
    )
    return transitions
