"""mb_core.passes.project_summary - 项目级总结 (Task 42, ADR-011).

基于项目下所有 ready 会议的 Pass4 摘要 + decisions + commitments 二次聚合成项目概况。
不重读转写原文 (省 token)。导入新会议后自动更新 (ingest service 对称 tracker 调用)。

## 定位

产品定位: 项目进行中, 任意时间任意人加入, 通过项目概况快速了解项目 + 当前进度。
避开与腾讯会议单会议总结竞争, 聚焦项目维度纵向知识沉淀。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from mb_core.schemas import ProjectSummary
from mb_storage.sqlite_repo import (
    get_commitments_by_meeting,
    get_decisions_by_meeting,
    list_meetings,
)

_PROJECT_SUMMARY_PROMPT_TEMPLATE = """\
你是项目分析助手。请基于以下项目下所有会议的摘要与提取结果, 生成一份项目概况, 供新加入的成员快速了解项目。输出严格符合 schema 的 JSON。

- **project_summary**: 项目概况。**硬性要求: 字数必须在 300 到 2500 字之间
  (schema 强制, 低于 300 字会被拒绝并重试)。** 目标 500-800 字。应包含:
  项目背景与目标、参与方、已推进的关键事项脉络、当前所处阶段、主要风险与遗留。
  让一个完全不了解项目的人读完能知道"这个项目在做什么、走到哪了"。宁可详细也不要低于 300 字。
- **project_tldr**: 3-5 条要点 (每条 20-80 字), 新人快速上手最关键的信息。
- **key_decisions**: 跨会议的关键决策摘要列表 (每条一句话, 说明决策内容; 可空)。
- **open_commitments**: 当前未完成 (PENDING) 的承诺摘要列表 (每条一句话, 让新人知道"还差什么"; 可空)。

**必须以 JSON 输出**, 严格匹配 schema。

## 项目信息

- project_id: {project_id}
- 会议数: {meeting_count}

## 各会议摘要与提取结果

{meetings_block}

请输出 JSON (project_summary 务必达到 300 字以上):
"""


def _build_meetings_block(conn: sqlite3.Connection, meetings: list[Any]) -> str:
    """把项目下每场会议的摘要 + 决策 + 承诺拼成 prompt 文本块。"""
    lines: list[str] = []
    for m in meetings:
        lines.append(f"### 会议: {m.title or '未命名'} (id={m.id[:8]}…, 日期={m.meeting_date or '未知'})")
        if m.meeting_summary:
            lines.append(f"摘要: {m.meeting_summary}")
        else:
            lines.append("摘要: (无)")
        decs = get_decisions_by_meeting(conn, m.id)
        if decs:
            lines.append("决策:")
            for d in decs:
                lines.append(f"  - {d.statement} [{d.decision_type}]")
        comms = get_commitments_by_meeting(conn, m.id)
        if comms:
            lines.append("承诺:")
            for c in comms:
                cm = c.commitment
                lines.append(f"  - {cm.owner} -> {cm.action} (截止={cm.deadline or '未指定'}, 状态={c.current_state})")
        lines.append("")
    return "\n".join(lines)


async def run_project_summary(
    conn: sqlite3.Connection,
    project_id: str,
    llm: Any,
    *,
    model: str | None = None,
) -> ProjectSummary:
    """聚合项目下所有 ready 会议摘要 -> ProjectSummary。

    读 list_meetings(project_id, ready) + 每场会议的 decisions/commitments, 构 prompt,
    LLM structured 输出。失败由 caller (ingest service) 兜底, 本函数透传异常。

    **空项目** (无 ready 会议): raise ValueError (caller 跳过更新)。
    """
    meetings = list_meetings(conn, project_id=project_id, statuses=("ready",), limit=500)
    if not meetings:
        raise ValueError(f"项目 {project_id!r} 无 ready 会议, 跳过项目总结")

    meetings_block = _build_meetings_block(conn, meetings)
    prompt = _PROJECT_SUMMARY_PROMPT_TEMPLATE.format(
        project_id=project_id,
        meeting_count=len(meetings),
        meetings_block=meetings_block,
    )
    result: ProjectSummary = await llm.structured(
        prompt,
        ProjectSummary,
        pass_name="project_summary",
        model=model,
        meeting_id=project_id,
    )
    return result


__all__ = ["run_project_summary"]
