"""MeetingBridge Ingest page — paste/upload → Pipeline → persist → done."""

from __future__ import annotations

import queue
import threading
from datetime import date as _date

import streamlit as st

from apps.web.services import (
    IngestProgress,
    ResourceContext,
    create_project,
    list_projects,
    run_ingest_pipeline,
)

_PRIVACY_CONSENT_VERSION = "deepseek-siliconflow-local-v1"
_MAX_UPLOAD_BYTES = 1_000_000
_MAX_TEXT_CHARS = 40_000


def _require_privacy(ctx: ResourceContext) -> bool:
    if st.session_state.get("privacy_consent_version") == _PRIVACY_CONSENT_VERSION:
        return True
    with st.popover("隐私同意", use_container_width=True):
        st.markdown(
            "您的转写文本会被发送到 **DeepSeek** (LLM 分析) 和 **SiliconFlow** (文本向量化) "
            f"的云端 API 进行处理，并写入本地 `{ctx.settings.data_root}`。"
        )
        if st.button("同意并继续"):
            st.session_state["privacy_consent_version"] = _PRIVACY_CONSENT_VERSION
            st.rerun()
    return False


def main() -> None:
    st.title("导入会议")
    st.caption("粘贴转写文本或上传文件 → Pipeline → 持久化到本地 SQLite 和 Chroma 索引")

    ctx: ResourceContext = st.session_state["resource_ctx"]
    settings = ctx.settings

    consented = _require_privacy(ctx)
    if not consented:
        return

    left, right = st.columns([1, 1])
    with left:
        st.subheader("粘贴文本")
        pasted = st.text_area(
            "SRT / VTT / TXT / JSON 均支持",
            height=240,
            placeholder="1\n00:00:00,000 --> 00:00:03,000\nAlice: 大家好, 今天讨论 API 升级。\n\n"
            "2\n00:00:03,500 --> 00:00:07,000\nBob: 我建议从 v1 迁到 v2。",
            label_visibility="collapsed",
        )
    with right:
        st.subheader("或上传文件")
        uploaded = st.file_uploader(
            "拖入 .srt / .vtt / .txt / .json",
            type=["srt", "vtt", "txt", "json"],
            label_visibility="collapsed",
        )
        uploaded_text = ""
        if uploaded is not None:
            if uploaded.size > _MAX_UPLOAD_BYTES:
                st.error(f"文件最大 {_MAX_UPLOAD_BYTES // 1000} KB")
            else:
                raw = uploaded.read()
                if b"\x00" in raw:
                    st.error("文件包含二进制内容，不是受支持的文本文件。")
                else:
                    for enc in ("utf-8-sig", "utf-8", "gbk"):
                        try:
                            uploaded_text = raw.decode(enc)
                            st.success(f"已读入 `{uploaded.name}` ({len(raw)} 字节, {enc})")
                            break
                        except UnicodeDecodeError:
                            continue
                    else:
                        st.error("文件编码识别失败（支持 UTF-8/GBK）。")
    final_text = uploaded_text.strip() or pasted.strip()
    if len(final_text) > _MAX_TEXT_CHARS:
        st.error(f"转写文本最长 {_MAX_TEXT_CHARS} 字，当前 {len(final_text)} 字。")
        final_text = ""

    # ── 项目选择: 选已有 / 新建 / 不归属 ──────────────────────────
    # selectbox 列出已建项目, 避免用户靠记忆敲字符串拼错导致静默建新项目。
    existing_projects = list_projects(ctx.conn, lock=ctx.lock)
    project_ids = [p.id for p in existing_projects]
    options = ["（不归属项目）", *project_ids, "➕ 新建项目…"]
    choice = st.selectbox("项目", options, index=0, key="ingest_project_choice")
    if choice == "➕ 新建项目…":
        new_id = st.text_input("新项目名称", placeholder="如 proj-q3", key="ingest_new_project_id")
        normalized_project_id = new_id.strip() if new_id and new_id.strip() else None
    elif choice == "（不归属项目）":
        normalized_project_id = None
    else:
        normalized_project_id = choice

    # ── 会议发生日期 (必填, 只能选当天及之前; 未来日期不可选) ───
    _today = _date.today()
    meeting_date = st.date_input(
        "会议发生日期 *",
        max_value=_today,
        key="ingest_meeting_date",
        help="只能选择当天或之前的日期",
    )

    disabled = not final_text
    if st.button("导入并持久化", disabled=disabled, type="primary"):
        # 新建项目时显式落库, 让项目立即出现在项目列表, 不依赖 pipeline 内部的
        # _ensure_project。此前选择「新建项目」但未真正写库, 会议 project_id 为空 -> 显示「无」。
        if choice == "➕ 新建项目…":
            if not normalized_project_id:
                st.error("请先输入新项目名称")
                st.stop()
            create_project(ctx.conn, project_id=normalized_project_id, lock=ctx.lock)
        events: queue.Queue[IngestProgress] = queue.Queue()
        result_container: list[tuple[object | None, object | None]] = []
        thread = threading.Thread(
            target=run_ingest_pipeline,
            args=(final_text,),
            kwargs={
                "conn": ctx.conn,
                "chroma": ctx.chroma,
                "emb": ctx.emb,
                "settings": settings,
                "lock": ctx.lock,
                "events": events,
                "project_id": normalized_project_id,
                "meeting_date_override": meeting_date if meeting_date else None,
                "result_container": result_container,
            },
            daemon=True,
        )
        with st.status("处理中…", expanded=True) as status:
            thread.start()
            while thread.is_alive():
                try:
                    ev = events.get(timeout=0.2)
                    if ev.phase == "error":
                        status.update(label=f"失败：{ev.message}", state="error")
                        st.error(ev.message)
                        if "需要先执行恢复" in ev.message:
                            st.warning(
                                "该会议此前因异常未完成持久化。"
                                "可前往**会议列表**页面对该会议执行重置后重新导入。"
                            )
                        break
                    if ev.phase == "done":
                        status.update(label=f"完成：{ev.message}", state="complete")
                        st.success(f"处理完成（{ev.elapsed_s:.1f} 秒）")
                        break
                    status.write(f"**{ev.phase}** ({ev.elapsed_s:.1f}s): {ev.message}")
                except queue.Empty:
                    pass
            thread.join()

        if result_container:
            persist_result, _ = result_container[0]
            if persist_result is not None:
                mid = persist_result.meeting_id  # type: ignore[attr-defined]  # PersistMeetingResult; type not imported to keep page boundary clean
                st.markdown(f"会议 ID: `{mid}`")
                st.markdown(
                    f"可在 **会议详情** 页面输入 `{mid}` 查看分析结果。"
                )


if __name__ == "__main__":
    main()