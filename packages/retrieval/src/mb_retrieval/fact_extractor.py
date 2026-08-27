"""Fact extractor — 时序事实抽取 + 规则对账 (ADR-013, Step 3).

`run_contradiction_detector` 的兄弟模块: 从「新会议的决策/承诺」里抽「可量化/可变更的
事实」落 `facts` 表, 并用**纯规则** (无 LLM) 做两件事:

1. `_reconcile_facts` — 关旧事实 (valid_to) + 落 `stance_drift` (立场漂移);
2. `_detect_fact_contradictions` — 全表扫同 (entity, attribute) 不同 value 且
   半开区间 `[valid_from, valid_to)` 重叠的 fact 对 → `factual_contradiction`。

与 detector 同属跨会议有状态操作, 放 mb_retrieval 而非 mb_core.passes。
"""

from __future__ import annotations

import logging
import sqlite3
import textwrap
from datetime import date
from typing import Any, Literal, cast

from pydantic import BaseModel, Field

from mb_core.schemas import (
    Commitment,
    Contradiction,
    Decision,
    Fact,
    FactDraft,
)
from mb_shared.ids import make_contradiction_id, make_fact_id
from mb_storage.sqlite_repo import (
    close_fact,
    get_commitments_by_meeting,
    get_decisions_by_meeting,
    get_meeting,
    insert_contradiction,
    insert_fact,
    list_facts,
)

_log = logging.getLogger(__name__)


_FACT_PROMPT_TEMPLATE = textwrap.dedent(
    """\
你是会议分析助手。现在有一场**新导入会议**的决策和承诺列表。
请从中抽取「可量化/可变更的时序事实」，输出 JSON。

**必须以 JSON 输出**，严格匹配 schema。
返回一个 objects 数组，每个元素是:
- entity: 领域/主题（如「市场」「预算」「技术」「发布」）
- attribute: 维度（如「目标人群」「金额」「选型」「日期」；原子事实无子维度填 "整体"）
- value: 取值（如「Z世代」「100万元」「A 方案」「2026-07-01」）
- quote: 支撑该事实的原文引用（必须来自下方决策/承诺的 statement/quote，不能编造）
- confidence: 0-1 浮点数

**三条铁律**:
1. **triple 约定**: entity=领域/主题、attribute=维度、value=取值。
   正例: 「市场 / 目标人群 / Z世代」。
2. **规范化要求**: 跨会议描述**同一事实**必须用**完全相同的 entity + attribute 字符串**
   （去首尾空白、统一同义词、统一大小写）。这是规则匹配的键，各说各话会导致对账失效。
3. **只抽「可量化/可变更」的事实**: 数值、目标人群、预算、日期、选型、状态这类能比较/
   会变化的值；一次性闲聊、无法比较的定性描述不要抽。

## 新会议决策

{decisions_block}

## 新会议承诺

{commitments_block}

请输出 JSON:
"""
)


def _fmt_decision(d: Decision) -> str:
    return (
        f"- statement: {d.statement}\n"
        f"  quote: {d.quote}"
    )


def _fmt_commitment(c: Commitment) -> str:
    lines = [
        f"- action: {c.action}",
        f"  quote: {c.quote}",
    ]
    if c.deadline:
        lines.append(f"  deadline: {c.deadline.isoformat()}")
    return "\n".join(lines)


def _build_fact_prompt(
    decisions: list[Decision],
    commitments: list[Commitment],
) -> str:
    """列决策 (statement + quote) + 承诺 (action + quote) 拼成 prompt 文本块。"""

    def _block(fmt: Any, items: list[Any]) -> str:
        if not items:
            return "（无）"
        return "\n".join(fmt(i) for i in items)

    return _FACT_PROMPT_TEMPLATE.format(
        decisions_block=_block(_fmt_decision, decisions),
        commitments_block=_block(_fmt_commitment, commitments),
    )


def _norm_key(entity: str, attribute: str) -> tuple[str, str]:
    """事实身份键 (ADR-013 D5): 去首尾空白 + casefold。"""
    return (entity.strip().casefold(), attribute.strip().casefold())


def _interval_overlap(
    lo_a: date, hi_a: date | None, lo_b: date, hi_b: date | None
) -> bool:
    """半开区间 [lo, hi) 是否重叠; hi=None 视为 +inf (至今仍生效)。"""
    return (hi_b is None or lo_a < hi_b) and (hi_a is None or lo_b < hi_a)


def _order_fact_pair(a: Fact, b: Fact) -> tuple[Fact, Fact]:
    """按 valid_from 升序返回 (old, new); 同日期按 id 排序保证确定性。"""
    return (a, b) if (a.valid_from, a.id) <= (b.valid_from, b.id) else (b, a)


def _build_fact_contradiction(
    type_: Literal["stance_drift", "factual_contradiction"],
    old_fact: Fact,
    new_fact: Fact,
    detected_meeting_id: str,
) -> Contradiction:
    """组装一条 fact 类矛盾 (entity_kind='fact', 规则检测确定性 confidence=1.0)。"""
    severity: Literal["minor", "major"] = (
        "minor" if type_ == "stance_drift" else "major"
    )
    reasoning = (
        "规则检测: 同 entity+attribute、不同 value、区间不重叠 (干净演进)"
        if type_ == "stance_drift"
        else "规则检测: 同 entity+attribute、不同 value、区间重叠 (真冲突)"
    )
    return Contradiction(
        id=make_contradiction_id(
            type_, old_fact.id, new_fact.id, detected_meeting_id
        ),
        type=type_,
        severity=severity,
        status="open",
        description=(
            f"{old_fact.entity}.{old_fact.attribute} "
            f"由「{old_fact.value}」变为「{new_fact.value}」"
        ),
        entity_kind_a="fact",
        entity_id_a=old_fact.id,
        entity_kind_b="fact",
        entity_id_b=new_fact.id,
        detected_meeting_id=detected_meeting_id,
        evidence_chunk_id=None,
        reasoning=reasoning,
        confidence=1.0,
    )


def _reconcile_facts(
    conn: sqlite3.Connection,
    *,
    meeting_id: str,
    meeting_date: date | None,
    project_id: str | None = None,
) -> list[Contradiction]:
    """纯规则: 关旧事实 + 落 stance_drift。meeting_date=None 时跳过 (ADR-013 D3)。

    对每个新 fact (source_meeting_id=meeting_id, valid_to IS NULL):
      - 找同 (entity, attribute)、valid_to IS NULL、source_meeting_id != meeting_id、
        valid_from < meeting_date 的旧 open fact
      - 旧.value != 新.value -> close_fact(旧, valid_to=meeting_date) + 落 stance_drift
      - 旧.value == 新.value -> close_fact(旧, valid_to=meeting_date), 不落矛盾 (重申)
    """
    if project_id is None:
        _log.info("fact_extractor.reconcile_skip_no_project meeting_id=%s", meeting_id)
        return []

    if meeting_date is None:
        _log.info("fact_extractor.reconcile_skip_no_date meeting_id=%s", meeting_id)
        return []

    active = list_facts(conn, project_id=project_id, active_only=True)
    new_facts = [f for f in active if f.source_meeting_id == meeting_id]
    if not new_facts:
        return []

    old_facts = [
        f
        for f in active
        if f.source_meeting_id != meeting_id
        and f.valid_from is not None
        and f.valid_from < meeting_date
    ]
    old_by_key: dict[tuple[str, str], list[Fact]] = {}
    for f in old_facts:
        old_by_key.setdefault(_norm_key(f.entity, f.attribute), []).append(f)

    contradictions: list[Contradiction] = []
    closed_old_ids: set[str] = set()  # 同一 old fact 只 close + 只落一条 drift (LLM 可能产多个近似 value)
    for new_fact in new_facts:
        key = _norm_key(new_fact.entity, new_fact.attribute)
        for old_fact in old_by_key.get(key, []):
            if old_fact.id in closed_old_ids:
                continue  # 已处理过 (多近似 value 只取第一条 drift)
            try:
                close_fact(conn, old_fact.id, valid_to=meeting_date)
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "fact_extractor.close_failed old_id=%s error=%s",
                    old_fact.id,
                    type(exc).__name__,
                )
                continue
            closed_old_ids.add(old_fact.id)
            # 重申 (同值, strip 后比较): 只关旧事实, 不落矛盾
            if old_fact.value.strip() == new_fact.value.strip():
                continue
            contradiction = _build_fact_contradiction(
                "stance_drift", old_fact, new_fact, meeting_id
            )
            try:
                is_new = insert_contradiction(conn, contradiction, project_id=project_id)
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "fact_extractor.drift_insert_failed old_id=%s new_id=%s error=%s",
                    old_fact.id,
                    new_fact.id,
                    type(exc).__name__,
                )
                continue
            if is_new:
                contradictions.append(contradiction)

    _log.info(
        "fact_extractor.reconcile_done meeting_id=%s new=%d old=%d drift=%d",
        meeting_id,
        len(new_facts),
        len(old_facts),
        len(contradictions),
    )
    return contradictions


def _detect_fact_contradictions(
    conn: sqlite3.Connection,
    *,
    project_id: str | None = None,
) -> list[Contradiction]:
    """纯规则: 全表扫同 (entity, attribute)、不同 value、半开区间 [valid_from, valid_to)
    重叠的 fact 对 → factual_contradiction。valid_from=None 的 fact 跳过 (D3)。

    detected_meeting_id = 较新事实 (valid_from 更晚) 的 source_meeting_id, 保证
    make_contradiction_id 跨重跑确定性稳定 (同 id 幂等去重)。
    """
    if project_id is None:
        _log.info("fact_extractor.detect_skip_no_project")
        return []

    facts = [f for f in list_facts(conn, project_id=project_id) if f.valid_from is not None]
    by_key: dict[tuple[str, str], list[Fact]] = {}
    for f in facts:
        by_key.setdefault(_norm_key(f.entity, f.attribute), []).append(f)

    contradictions: list[Contradiction] = []
    for key_facts in by_key.values():
        if len(key_facts) < 2:
            continue
        for i in range(len(key_facts)):
            for j in range(i + 1, len(key_facts)):
                a, b = key_facts[i], key_facts[j]
                if a.value.strip() == b.value.strip():
                    continue  # 同值非矛盾
                # valid_from 已在第 266 行过滤非 None, 这里 cast 掉 mypy 无法跨索引收窄的类型
                if not _interval_overlap(
                    cast(date, a.valid_from),
                    a.valid_to,
                    cast(date, b.valid_from),
                    b.valid_to,
                ):
                    continue  # 不重叠 -> 干净演进, 不是矛盾
                old_fact, new_fact = _order_fact_pair(a, b)
                contradiction = _build_fact_contradiction(
                    "factual_contradiction",
                    old_fact,
                    new_fact,
                    new_fact.source_meeting_id,
                )
                try:
                    is_new = insert_contradiction(conn, contradiction, project_id=project_id)
                except Exception as exc:  # noqa: BLE001
                    _log.warning(
                        "fact_extractor.contradiction_insert_failed a=%s b=%s error=%s",
                        old_fact.id,
                        new_fact.id,
                        type(exc).__name__,
                    )
                    continue
                if is_new:
                    contradictions.append(contradiction)

    _log.info(
        "fact_extractor.detect_done facts=%d contradictions=%d",
        len(facts),
        len(contradictions),
    )
    return contradictions


async def run_fact_extractor(
    conn: sqlite3.Connection,
    meeting_id: str,
    llm: Any,
    *,
    project_id: str | None = None,
    model: str | None = None,
) -> list[Fact]:
    """从新会议的决策/承诺里抽「可量化/可变更的事实」落 facts 表, 并做规则对账。

    返回新插入的 Fact 列表。全程失败 log.warning + 不阻断 caller (对齐 detector 契约)。
    幂等: fact.id 由 make_fact_id 确定性生成, insert_fact 走 INSERT OR IGNORE, 同内容
    重跑得到同 id、不重复落库; 对账/检测产出的矛盾 id 同样确定性, 重复落库被去重。
    """
    # 1. 读新会议实体 (决策 + 承诺); facts 锚 meeting + quote, 无需 chunks (ADR-013 D2)
    decisions = get_decisions_by_meeting(conn, meeting_id)
    commitments = [e.commitment for e in get_commitments_by_meeting(conn, meeting_id)]

    # 2. 两者都空 -> 早退 [] (无事实可抽, 镜像 tracker 的 no_open_commitments 早退)
    if not decisions and not commitments:
        _log.info("fact_extractor.no_source meeting_id=%s", meeting_id)
        return []

    # 3. meeting_date (valid_from 锚点, ADR-013 D3); 未知 -> None -> 不参与区间检测
    meeting = get_meeting(conn, meeting_id)
    meeting_date = meeting.meeting_date if meeting else None

    prompt = _build_fact_prompt(decisions, commitments)

    class _FactOutput(BaseModel):
        objects: list[FactDraft] = Field(default_factory=list)

    try:
        result: _FactOutput = await llm.structured(
            prompt,
            _FactOutput,
            pass_name="fact_extractor",
            model=model,
            meeting_id=meeting_id,
            max_tokens=4000,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "fact_extractor.llm_failed meeting_id=%s error=%s",
            meeting_id,
            type(exc).__name__,
        )
        return []

    # 4. 组装 Fact + 幂等落库 (source_meeting_id 已知非 LLM 产出, 无幻觉护栏)
    inserted: list[Fact] = []
    for draft in result.objects:
        fact = Fact(
            id=make_fact_id(draft.entity, draft.attribute, draft.value, meeting_id),
            entity=draft.entity,
            attribute=draft.attribute,
            value=draft.value,
            valid_from=meeting_date,
            valid_to=None,
            source_meeting_id=meeting_id,
            quote=draft.quote,
            confidence=draft.confidence,
        )
        try:
            is_new = insert_fact(conn, fact)
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "fact_extractor.insert_fact_failed meeting_id=%s error=%s",
                meeting_id,
                type(exc).__name__,
            )
            continue
        if is_new:
            inserted.append(fact)

    # 5. 规则对账 + 区间检测 (纯规则, 无 LLM); 矛盾是「项目内」语义, 无 project_id 早退
    if project_id is not None:
        try:
            _reconcile_facts(
                conn,
                meeting_id=meeting_id,
                meeting_date=meeting_date,
                project_id=project_id,
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "fact_extractor.reconcile_failed meeting_id=%s error=%s",
                meeting_id,
                type(exc).__name__,
            )
        try:
            _detect_fact_contradictions(conn, project_id=project_id)
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "fact_extractor.detect_failed meeting_id=%s error=%s",
                meeting_id,
                type(exc).__name__,
            )

    _log.info(
        "fact_extractor.done meeting_id=%s decisions=%d commitments=%d facts=%d",
        meeting_id,
        len(decisions),
        len(commitments),
        len(inserted),
    )
    return inserted


__all__ = ["run_fact_extractor"]
