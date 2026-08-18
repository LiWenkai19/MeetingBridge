"""QA 提问示例构建器 — 数据驱动的"典型提问范例" (点击即问)。

按当前项目范围生成问题示例, 供 QA 页展示给用户点击直接提问。纯查询, 不调 LLM。

范围语义:
- 全部项目 (project_id=None): 只返回**通用模板** — 宽泛、与会议类型无关, 适用于
  任何类型的会议。
- 具体项目: 额外从该项目真实数据生成**具体化**示例 (决策追溯 / 承诺完成 / 会议结论),
  让示例针对该项目; 通用模板仍兜底。

具体化示例分三类 (对应 QA 的核心卖点):
1. 决策追溯报告 — 从真实 decision 拼出"首提→对比→定案→依据→是否被推翻"
2. 承诺完成情况 — 从真实 commitment 拼出"某人在某日是否完成"
3. 会议结论回顾 — 从真实 meeting 拼出"某场会核心结论是什么"

通用模板 (12 条) 恒兜底, 保证任何范围下池子永不为空 (恰好支撑 4 轮)。

`QuestionExample.label` 是按钮上的短标签, `question` 是点击后真正提问的完整文本 —
两者分离让示例卡片在页面上更紧凑, 同时不丢失提问的完整语义。
"""

from __future__ import annotations

import math
import random
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mb_storage.sqlite_repo import (
    get_commitments_by_meeting,
    get_decisions_by_meeting,
    list_meetings,
)

# 固定 shuffle 种子: 保证同一池子打乱顺序稳定, 各轮分片互不重复
_SHUFFLE_SEED = 20240815


@dataclass(frozen=True)
class QuestionExample:
    """一条可点击的提问示例。

    `icon` 仅用于展示; `label` 是按钮上的短标签 (缺省则用 `question`);
    `question` 是点击后真正提问的完整文本; `is_concrete` 标记该示例是否
    来自真实数据 (决策/承诺/会议), 抽取时排在靠前轮次优先露脸。
    """

    icon: str
    question: str
    label: str | None = None
    is_concrete: bool = False


def _short(text: str, n: int = 40) -> str:
    """截断到 n 字, 超长加 …。"""
    text = text.strip()
    return text if len(text) <= n else text[:n] + "…"


def _fmt_md(d: date | datetime) -> str:
    """格式化成 `M月D日`, 避免 %m 的补零 (7月6日 而非 07月06日)。"""
    return f"{d.month}月{d.day}日"


def _fmt_deadline(deadline: datetime | None, timezone_name: str | None) -> str | None:
    """把 UTC 截止时间转到会议时区后格式化成 `M月D日`; 无截止时间返回 None。

    `commitment.deadline` 是 tz-aware UTC (schema 契约); 直接取 `.month/.day`
    会在跨午夜时错一天 (如 CST 早上 0~8 点)。这里先按会议时区 (缺省回退系统
    本地时区) 转本地再取日期。
    """
    if deadline is None:
        return None
    if deadline.tzinfo is not None:
        tz: ZoneInfo | None = None
        if timezone_name:
            try:
                tz = ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, ValueError):
                tz = None
        deadline = deadline.astimezone(tz)  # tz=None → 系统本地时区
    return f"{deadline.month}月{deadline.day}日"


def build_question_examples(
    conn: sqlite3.Connection,
    *,
    lock: threading.RLock,
    project_id: str | None = None,
) -> list[QuestionExample]:
    """构建当前项目范围的典型提问示例池。

    范围语义:
    - `project_id=None` (全部项目): 只返回**通用模板** — 宽泛、与会议类型无关,
      适用于任何类型的会议。
    - `project_id=<具体项目>`: 额外从该项目真实决策/承诺/会议生成**具体化**示例,
      让示例针对该项目; 通用模板仍兜底。

    池永不为空 (12 条通用模板兜底, 恰好支撑 4 轮)。展示层负责"每轮挑 3 条 + 换一批"。
    """
    examples: list[QuestionExample] = []

    # 只有指定具体项目时, 才生成"具体化"示例 (针对该项目真实数据);
    # "全部项目"范围下只保留通用模板, 保证宽泛、适用于任何类型的会议。
    if project_id is not None:
        with lock:
            meetings = list_meetings(
                conn, project_id=project_id, statuses=("ready",), limit=20
            )

            # 收集真实决策/承诺, 用于生成具体化示例
            decisions: list[tuple[str, str]] = []  # (meeting_title, decision_statement)
            commitments: list[tuple[str, str, str | None, str]] = []
            # (owner, action, deadline_text, current_state)

            for m in meetings:
                for d in get_decisions_by_meeting(conn, m.id):
                    decisions.append((m.title or "未命名会议", d.statement))
                for c in get_commitments_by_meeting(conn, m.id):
                    deadline_text = _fmt_deadline(c.commitment.deadline, m.meeting_timezone)
                    commitments.append(
                        (
                            c.commitment.owner,
                            c.commitment.action,
                            deadline_text,
                            c.current_state,
                        )
                    )

        # 1) 决策追溯示例 (来自真实决策)
        for _title, statement in decisions[:3]:
            examples.append(
                QuestionExample(
                    icon="🔍",
                    label=f"追溯「{_short(statement, 10)}」决策",
                    question=(
                        f"请追溯「{_short(statement)}」这项决策：它最早在哪场会议提出？"
                        "经历了哪些方案对比？最终在哪场会议定案、当时的依据是什么？"
                        "后续有没有被推翻或修改？"
                    ),
                    is_concrete=True,
                )
            )

        # 2) 承诺完成情况示例 (来自真实承诺, 优先 PENDING + 有截止日期)
        with_ddl = [c for c in commitments if c[2] is not None]
        with_ddl.sort(key=lambda c: c[3] != "PENDING")  # PENDING 在前
        for owner, action, deadline_text, _state in with_ddl[:3]:
            examples.append(
                QuestionExample(
                    icon="⏳",
                    label=f"「{owner}」的承诺完成了吗",
                    question=(
                        f"「{owner}」承诺「{_short(action)}」原定 {deadline_text} 完成，"
                        "这项承诺后来完成了吗？如果没有完成，卡在哪里？"
                    ),
                    is_concrete=True,
                )
            )

        # 3) 会议结论回顾示例 (来自真实会议)
        for m in meetings[:3]:
            title = m.title or "未命名会议"
            date_text = _fmt_md(m.meeting_date) if m.meeting_date else "某个日期"
            examples.append(
                QuestionExample(
                    icon="📋",
                    label=f"「{_short(title, 10)}」的结论",
                    question=f"「{title}」这场会议（{date_text}）的核心结论和决策是什么？",
                    is_concrete=True,
                )
            )

    # 4) 通用模板 (12 条, 兜底; 措辞宽泛, 适用于任何类型的会议)
    examples.extend(
        [
            QuestionExample(
                icon="🔍",
                label="决策追溯报告",
                question=(
                    "请一键生成决策追溯报告：找出所有关键决策，标明每项决策在哪场会议"
                    "首次提出、在哪场会议对比了选项、在哪场会议做出最终决策、当时的依据"
                    "是什么、后续是否被推翻或修改。"
                ),
            ),
            QuestionExample(
                icon="⏳",
                label="待办事项",
                question="目前还有哪些待办事项没完成？各自的负责人和截止时间是什么？",
            ),
            QuestionExample(
                icon="📊",
                label="整体进展",
                question="整体进展如何？当前处于什么阶段，还有哪些主要风险和遗留？",
            ),
            QuestionExample(
                icon="⚖️",
                label="关键决策",
                question="至今做出了哪些关键决策？分别在哪些会议、由谁决定？",
            ),
            QuestionExample(
                icon="📅",
                label="时间线梳理",
                question="按时间顺序梳理关键节点和决策脉络。",
            ),
            QuestionExample(
                icon="👤",
                label="负责人分工",
                question="各负责人分别负责哪些事项？进度如何？",
            ),
            QuestionExample(
                icon="🚧",
                label="风险与遗留",
                question="目前有哪些风险点和遗留问题？需要谁跟进？",
            ),
            QuestionExample(
                icon="🔄",
                label="被推翻的决策",
                question="有哪些决策后来被推翻或修改了？为什么？",
            ),
            QuestionExample(
                icon="✅",
                label="已完成事项",
                question="已经完成了哪些事项？分别在什么时候完成？",
            ),
            QuestionExample(
                icon="💬",
                label="会议争议点",
                question="历次会议中有哪些争议或分歧点？最后如何解决？",
            ),
            QuestionExample(
                icon="📝",
                label="下一步计划",
                question="下一步的计划和优先级是什么？",
            ),
            QuestionExample(
                icon="🎯",
                label="项目目标",
                question="这个项目的核心目标和里程碑是什么？当前距离目标还有多远？",
            ),
        ]
    )

    return examples


def _stratified_shuffle(
    pool: list[QuestionExample], seed: int
) -> list[QuestionExample]:
    """分层洗牌: 具体化示例与通用模板各自洗牌后按"具体化在前"拼接。

    保证无论池子多大, 具体化示例始终占据最前面的 `len(concrete)` 个槽位,
    从而在 `count` 固定的分片抽取中优先露脸, 不被通用模板挤掉。
    """
    concrete = [e for e in pool if e.is_concrete]
    generic = [e for e in pool if not e.is_concrete]
    rng = random.Random(seed)
    rng.shuffle(concrete)
    rng.shuffle(generic)
    return concrete + generic


def pick_question_round(
    pool: list[QuestionExample],
    *,
    round_idx: int,
    count: int = 3,
) -> list[QuestionExample]:
    """从示例池确定性地抽取一轮 `count` 条示例。

    具体化示例与通用模板**分层洗牌**后, 按 `round_idx` 切分为不重叠的连续分片,
    因此**同一周期内各轮互不重复** — 每换一批都是全新的一组。当 `round_idx`
    越过一轮周期 (池子已被轮完一遍) 时, 换用偏移种子重洗进入下一周期; 跨周期
    才可能出现重复 (池子不足时数学上不可避免)。池不足 `count` 条时返回全部
    (无重复)。
    """
    if not pool or count <= 0:
        return []
    if len(pool) <= count:
        return list(pool)
    rounds_per_cycle = math.ceil(len(pool) / count)
    cycle = round_idx // rounds_per_cycle
    order = _stratified_shuffle(pool, _SHUFFLE_SEED + cycle)
    start = (round_idx % rounds_per_cycle) * count
    return order[start : start + count]


__all__ = ["QuestionExample", "build_question_examples", "pick_question_round"]
