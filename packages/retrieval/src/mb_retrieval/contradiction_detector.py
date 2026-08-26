"""Contradiction detector — cross-meeting contradiction pairing (ADR-012).

`run_commitment_tracker` 的兄弟模块: 把「新会议决策/承诺」与「项目内已有决策/承诺」
配对, LLM 判定矛盾 (decision_reversal / commitment_conflict), 幂等落 `contradictions` 表。

与 tracker 同属跨会议有状态 LLM 操作, 放 mb_retrieval 而非 mb_core.passes
(passes 是「单会议 pipeline」的领域)。
"""

from __future__ import annotations

import logging
import sqlite3
import textwrap
from typing import Any

from pydantic import BaseModel, Field

from mb_core.schemas import (
    Chunk,
    Commitment,
    Contradiction,
    ContradictionDraft,
    Decision,
)
from mb_shared.ids import make_contradiction_id
from mb_storage.sqlite_repo import (
    get_commitments_by_meeting,
    get_decisions_by_meeting,
    insert_contradiction,
    list_commitments,
    list_decisions_by_project,
    set_decision_parent,
)

_log = logging.getLogger(__name__)


# MVP 只产出这两类 (ADR-012 §2): factual_contradiction / stance_drift 依赖阶段 B
# 的时序事实层, 本阶段不做。enum 4 值已一次写全 (schemas.py), 但检测器只接受前两个。
_MVP_CONTRADICTION_TYPES = ("decision_reversal", "commitment_conflict")


_DETECTOR_PROMPT_TEMPLATE = textwrap.dedent(
    """\
你是会议分析助手。现在有一份**新导入的会议转写片段**，以及一个项目内**已有**的决策和承诺列表。
请判断新会议中的决策/承诺是否与已有决策/承诺产生矛盾，若有则输出 JSON。

**必须以 JSON 输出**，严格匹配 schema。
返回一个 objects 数组，每个元素是:
- type: 矛盾类型，只允许 decision_reversal（新会议决策推翻了已有决策）或
  commitment_conflict（新会议承诺与已有承诺在内容或 deadline 上直接冲突）
- severity: critical（高）/ major（中）/ minor（低）
- description: 一句话描述矛盾（不超过 2000 字）
- entity_kind_a: 已有实体的类型（decision 或 commitment）
- entity_id_a: 已有实体的 ID（**必须**来自下方"已有决策/承诺"列表，不能自创）
- entity_kind_b: 新会议实体的类型（decision 或 commitment）
- entity_id_b: 新会议实体的 ID（**必须**来自下方"新会议决策/承诺"列表，不能自创）
- evidence_chunk_id: 支撑此判断的**新会议 chunk_id**（必须来自下方"新会议片段"列表，
  不能自创；若无法定位到单一 chunk 可留 null）
- reasoning: 不超过 200 字，说明为什么判定为矛盾
- confidence: 0-1 浮点数

**重要规则**:
- 只有新会议中的决策/承诺**明确**与已有决策/承诺矛盾时，才输出
- decision_reversal: 新决策明确推翻/否定了已有决策的方向
- commitment_conflict: 新承诺与已有承诺在内容或 deadline 上直接冲突
- 不要输出 factual_contradiction 或 stance_drift（本阶段不支持）
- 只引用下方列表中真实存在的 entity_id 和 chunk_id，不要编造
- 若无矛盾，输出空 objects 数组

## 已有决策

{existing_decisions_block}

## 已有承诺

{existing_commitments_block}

## 新会议决策

{new_decisions_block}

## 新会议承诺

{new_commitments_block}

## 新会议片段

{chunks_block}

请输出 JSON:
"""
)


def _fmt_decision(d: Decision) -> str:
    return (
        f"- decision_id: {d.id}\n"
        f"  statement: {d.statement}\n"
        f"  decision_type: {d.decision_type}\n"
        f"  made_by: {', '.join(d.made_by)}"
    )


def _fmt_commitment(c: Commitment) -> str:
    lines = [
        f"- commitment_id: {c.id}",
        f"  owner: {c.owner}",
        f"  action: {c.action}",
    ]
    if c.deadline:
        lines.append(f"  deadline: {c.deadline.isoformat()}")
    if c.deadline_expression:
        lines.append(f"  deadline_expression: {c.deadline_expression}")
    return "\n".join(lines)


def _build_detector_prompt(
    existing_decisions: list[Decision],
    existing_commitments: list[Commitment],
    new_decisions: list[Decision],
    new_commitments: list[Commitment],
    chunks: list[Chunk],
) -> str:
    """Build the detector prompt listing existing/new entities and new meeting chunks."""

    def _block(fmt: Any, items: list[Any]) -> str:
        if not items:
            return "（无）"
        return "\n".join(fmt(i) for i in items)

    chunk_lines: list[str] = []
    for chunk in chunks:
        chunk_lines.append(
            f"- chunk_id: {chunk.chunk_id}\n"
            f"  speakers: {', '.join(chunk.speakers)}\n"
            f"  text: {chunk.text}"
        )
    chunks_block = "\n".join(chunk_lines)

    return _DETECTOR_PROMPT_TEMPLATE.format(
        existing_decisions_block=_block(_fmt_decision, existing_decisions),
        existing_commitments_block=_block(_fmt_commitment, existing_commitments),
        new_decisions_block=_block(_fmt_decision, new_decisions),
        new_commitments_block=_block(_fmt_commitment, new_commitments),
        chunks_block=chunks_block,
    )


def _validate_entity(
    kind: str,
    entity_id: str | None,
    decision_ids: set[str],
    commitment_ids: set[str],
) -> bool:
    """按 entity_kind 校验 entity_id 存在于对应 id 集合 (幻觉护栏)。

    - kind='decision' → entity_id ∈ decision_ids
    - kind='commitment' → entity_id ∈ commitment_ids
    - kind='fact' → False (MVP 无事实表可校验)
    - entity_id=None → False (矛盾必须指向具体实体, 且 id 是幂等键)
    """
    if entity_id is None:
        return False
    if kind == "decision":
        return entity_id in decision_ids
    if kind == "commitment":
        return entity_id in commitment_ids
    return False


async def run_contradiction_detector(
    conn: sqlite3.Connection,
    chunks: list[Chunk],
    meeting_id: str,
    llm: Any,
    *,
    project_id: str | None = None,
    model: str | None = None,
) -> list[Contradiction]:
    """把「新会议决策/承诺」与「项目内已有决策/承诺」配对, LLM 判定矛盾。

    返回新建并已落库的 Contradiction 列表。失败不抛 (镜像 tracker 的增强语义):
    LLM 失败 / 单条幻觉 → log.warning + 继续, 绝不 crash ingest。

    幂等: contradiction.id 由 make_contradiction_id 确定性生成, insert_contradiction
    走 INSERT OR IGNORE, 同内容重跑得到同 id、不重复落库。
    """
    # 0. 矛盾检测是「项目内」语义 (ADR-012 §1: 与「项目内已有决策/承诺」配对)。
    #    无 project_id 时没有项目范围, 全局配对会把无关项目的实体误判为矛盾, 故早退。
    if project_id is None:
        _log.info("contradiction_detector.no_project meeting_id=%s", meeting_id)
        return []

    # 1. 读已有实体 (项目内, 跨会议) + 新会议实体
    # **排除新会议自己的实体** (id 前缀 = meeting_id): 否则新会议决策/承诺会与"自己"
    # 配对, 产生虚假 self-contradiction。已有 = 项目内早于新会议的其他会议实体。
    existing_decisions = [
        d
        for d in list_decisions_by_project(conn, project_id=project_id)
        if not d.id.startswith(f"{meeting_id}#")
    ]
    existing_commitments = [
        e.commitment
        for e in list_commitments(conn, project_id=project_id)
        if not e.commitment.id.startswith(f"{meeting_id}#")
    ]
    new_decisions = get_decisions_by_meeting(conn, meeting_id)
    new_commitments = [e.commitment for e in get_commitments_by_meeting(conn, meeting_id)]

    # 2. 早退: 同类实体 (已有 + 新) 至少有一对才可能配对; 否则无 LLM 调用
    has_decision_pair = bool(existing_decisions) and bool(new_decisions)
    has_commitment_pair = bool(existing_commitments) and bool(new_commitments)
    if not has_decision_pair and not has_commitment_pair:
        _log.info("contradiction_detector.no_pairing meeting_id=%s", meeting_id)
        return []

    prompt = _build_detector_prompt(
        existing_decisions,
        existing_commitments,
        new_decisions,
        new_commitments,
        chunks,
    )

    # 结构化输出 (复用 schemas.ContradictionDraft; 不含 id/status/detected_meeting_id)
    class _ContradictionOutput(BaseModel):
        objects: list[ContradictionDraft] = Field(default_factory=list)

    try:
        result = await llm.structured(
            prompt,
            _ContradictionOutput,
            pass_name="contradiction",
            model=model,
            meeting_id=meeting_id,
            max_tokens=4000,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "contradiction_detector.llm_failed meeting_id=%s error=%s",
            meeting_id,
            type(exc).__name__,
        )
        return []

    # 幻觉护栏集合 (镜像 tracker 的 valid_chunk_ids / commit_map)
    valid_chunk_ids = {c.chunk_id for c in chunks}
    existing_decision_ids = {d.id for d in existing_decisions}
    existing_commitment_ids = {c.id for c in existing_commitments}
    new_decision_ids = {d.id for d in new_decisions}
    new_commitment_ids = {c.id for c in new_commitments}

    contradictions: list[Contradiction] = []
    # 本次检测内已设置 parent 的 child (检测 LLM 一次返回多条反转指向同一 child 的覆盖)
    set_parent_calls: dict[str, str] = {}
    for draft in result.objects:
        # MVP 范围: 只接受 decision_reversal / commitment_conflict
        if draft.type not in _MVP_CONTRADICTION_TYPES:
            _log.warning(
                "contradiction_detector.out_of_mvp_scope meeting_id=%s type=%r",
                meeting_id,
                draft.type,
            )
            continue
        # type ↔ entity_kind 一致性 (decision_reversal 必须 decision×decision 等)
        expected_kind = "decision" if draft.type == "decision_reversal" else "commitment"
        if draft.entity_kind_a != expected_kind or draft.entity_kind_b != expected_kind:
            _log.warning(
                "contradiction_detector.kind_mismatch meeting_id=%s type=%r kind_a=%r kind_b=%r",
                meeting_id,
                draft.type,
                draft.entity_kind_a,
                draft.entity_kind_b,
            )
            continue
        # entity_id_a 存在性 (旧侧)
        if not _validate_entity(
            draft.entity_kind_a, draft.entity_id_a,
            existing_decision_ids, existing_commitment_ids,
        ):
            _log.warning(
                "contradiction_detector.hallucinated_entity_id_a meeting_id=%s id=%r",
                meeting_id,
                draft.entity_id_a,
            )
            continue
        # entity_id_b 存在性 (新侧)
        if not _validate_entity(
            draft.entity_kind_b, draft.entity_id_b,
            new_decision_ids, new_commitment_ids,
        ):
            _log.warning(
                "contradiction_detector.hallucinated_entity_id_b meeting_id=%s id=%r",
                meeting_id,
                draft.entity_id_b,
            )
            continue
        # evidence_chunk_id 真实性 (非 None 时必须在新会议 chunks 内; None 允许——
        # ContradictionDraft.evidence_chunk_id 是 Optional, 矛盾未必能定位到单一 chunk)
        if (
            draft.evidence_chunk_id is not None
            and draft.evidence_chunk_id not in valid_chunk_ids
        ):
            _log.warning(
                "contradiction_detector.hallucinated_chunk_id meeting_id=%s id=%r",
                meeting_id,
                draft.evidence_chunk_id,
            )
            continue

        # 组装完整 Contradiction (id 幂等 hash, status=open)
        contradiction = Contradiction(
            id=make_contradiction_id(
                draft.type, draft.entity_id_a, draft.entity_id_b, meeting_id
            ),
            type=draft.type,
            severity=draft.severity,
            status="open",
            description=draft.description,
            entity_kind_a=draft.entity_kind_a,
            entity_id_a=draft.entity_id_a,
            entity_kind_b=draft.entity_kind_b,
            entity_id_b=draft.entity_id_b,
            detected_meeting_id=meeting_id,
            evidence_chunk_id=draft.evidence_chunk_id,
            reasoning=draft.reasoning,
            confidence=draft.confidence,
        )
        try:
            inserted = insert_contradiction(conn, contradiction, project_id=project_id)
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "contradiction_detector.insert_failed meeting_id=%s error=%s",
                meeting_id,
                type(exc).__name__,
            )
            continue

        # 决策路径副作用 (ADR-012 §7): decision_reversal 时把新决策 parent 指向旧决策。
        # **不管 inserted 与否都执行** —— UPDATE 幂等, 自愈之前瞬时失败的父链 (若上次
        # 插入成功但 set_decision_parent 失败, 重跑时 insert 命中 PK 返回 False 仍补设)。
        if draft.type == "decision_reversal":
            child = draft.entity_id_b
            parent = draft.entity_id_a
            if child in set_parent_calls and set_parent_calls[child] != parent:
                _log.warning(
                    "contradiction_detector.parent_overwrite meeting_id=%s child=%r "
                    "old_parent=%r new_parent=%r",
                    meeting_id,
                    child,
                    set_parent_calls[child],
                    parent,
                )
            try:
                set_decision_parent(conn, decision_id=child, parent_decision_id=parent)
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "contradiction_detector.set_parent_failed meeting_id=%s "
                    "child=%r parent=%r error=%s",
                    meeting_id,
                    child,
                    parent,
                    type(exc).__name__,
                )
            else:
                set_parent_calls[child] = parent

        if not inserted:
            # 幂等去重: 该矛盾已存在 (重跑同内容), 不重复计入返回列表
            continue
        contradictions.append(contradiction)

    _log.info(
        "contradiction_detector.done meeting_id=%s existing_dec=%d existing_com=%d "
        "new_dec=%d new_com=%d contradictions=%d",
        meeting_id,
        len(existing_decisions),
        len(existing_commitments),
        len(new_decisions),
        len(new_commitments),
        len(contradictions),
    )
    return contradictions
