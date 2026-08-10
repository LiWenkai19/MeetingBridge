"""MeetingBridge Projects page - project list + per-project view + import-from-other-project."""

from __future__ import annotations

from pathlib import Path

import streamlit as st


_DETAIL_PAGE = Path(__file__).resolve().parent / "3_meeting_detail.py"


def _escape(s: str) -> str:
    """转义 SVG/HTML 特殊字符 (防注入 + tooltip 正确显示)."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _render_timeline_svg(events: list) -> None:
    """渲染横向进度轴 SVG: 每标记 = 一场会议, 按 meeting_date 比例分布在箭头上。

    hover 弹卡显示: 会议标题/日期/决策/承诺。零日期项目等距分布。
    """
    if not events:
        return
    evs = sorted(events, key=lambda e: e.event_time)
    times = [e.event_time for e in evs]
    start_t, end_t = times[0], times[-1]
    span = (end_t - start_t).total_seconds()

    x_min, x_max = 40, 760
    axis_y = 60
    n = len(evs)
    fills = ["#4a90d9", "#5cb85c", "#f0ad4e", "#d9534f", "#8e44ad", "#e67e22", "#2ecc71", "#3498db"]
    marks: list[str] = []
    for i, e in enumerate(evs):
        if span == 0:
            x = x_min + (i / (n - 1) * (x_max - x_min)) if n > 1 else (x_min + x_max) / 2
        else:
            ratio = (e.event_time - start_t).total_seconds() / span
            x = x_min + ratio * (x_max - x_min)
        date_str = e.meeting_date.strftime("%m-%d") if e.meeting_date else "日期未知"
        title = e.title or "未命名"
        tooltip_parts = [f"{title} ({date_str})"]
        if e.meeting_summary:
            s = e.meeting_summary[:120]
            tooltip_parts.append(f"摘要: {s}")
        if e.decisions:
            tooltip_parts.append(f"决策 ({len(e.decisions)}): " + "; ".join(e.decisions[:3]))
        if e.pending_commitments:
            tooltip_parts.append("待办: " + "; ".join(e.pending_commitments[:3]))
        if e.done_commitments:
            tooltip_parts.append("已完成: " + "; ".join(e.done_commitments[:3]))
        tooltip = _escape("\n".join(tooltip_parts))
        color = fills[i % len(fills)]
        marks.append(
            f'<circle cx="{x:.0f}" cy="{axis_y:.0f}" r="10" fill="{color}" stroke="#fff" stroke-width="2">'
            f'<title>{tooltip}</title></circle>'
        )
        marks.append(f'<text x="{x:.0f}" y="90" font-size="9" fill="#888" text-anchor="middle">{_escape(date_str)}</text>')

    start_label = start_t.strftime("%m-%d %H:%M") if start_t else "?"
    end_label = end_t.strftime("%m-%d %H:%M") if end_t else "?"
    marks_str = "\n".join(marks)
    svg = f"""
    <div style="overflow-x:auto;">
    <svg viewBox="0 0 800 110" preserveAspectRatio="xMidYMid meet" style="width:100%;height:110px;font-family:sans-serif;">
      <defs>
        <linearGradient id="tlgrad" x1="0%" y1="0%" x2="100%" y2="0%">
          <stop offset="0%" style="stop-color:#e0e0e0"/>
          <stop offset="100%" style="stop-color:#4a90d9"/>
        </linearGradient>
        <marker id="tlarrow" markerWidth="10" markerHeight="10" refX="7" refY="5" orient="auto">
          <polygon points="0 0, 10 5, 0 10" fill="#4a90d9"/>
        </marker>
      </defs>
      <line x1="{x_min}" y1="{axis_y}" x2="{x_max}" y2="{axis_y}" stroke="url(#tlgrad)" stroke-width="3" marker-end="url(#tlarrow)"/>
      <text x="{x_min}" y="105" font-size="9" fill="#888">{_escape(start_label)}</text>
      <text x="{x_max}" y="105" font-size="9" fill="#888" text-anchor="end">{_escape(end_label)}</text>
      {marks_str}
    </svg>
    </div>
    """
    st.markdown(svg, unsafe_allow_html=True)