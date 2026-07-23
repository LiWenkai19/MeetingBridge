"""MeetingBridge Ingest page — paste/upload → Pipeline → persist → done."""

from __future__ import annotations

import queue
import threading

import streamlit as st

from apps.web.services import (
    IngestProgress,
    ResourceContext,
    run_ingest_pipeline,
)

_PRIVACY_CONSENT_VERSION = "deepseek-siliconflow-local-v1"
_MAX_UPLOAD_BYTES = 1_000_000
_MAX_TEXT_CHARS = 40_000


def _require_privacy(ctx: ResourceContext) -> bool:
    if st.session_state.get("privacy_consent_version") == _PRIVACY_CONSENT_VERSION:
        return True
    with st.popover("🔒 隐私同意", use_container_width=True):
        st.markdown(
            "您的转写文本会被发送到 **DeepSeek** (LLM 分析) 和 **SiliconFlow** (文本向量化) "
            f"的云端 API 进行处理，并写入配置的本地目录 `{ctx.settings.data_root}`。"
        )
        if st.button("我同意，继续"):
            st.session_state["privacy_consent_version"] = _PRIVACY_CONSENT_VERSION
            st.rerun()
    return False


def main() -> None:
    st.title("📥 导入会议")
    st.caption("粘贴转写文本或上传文件 → 走 Pipeline → 持久化到本地 SQLite 和 Chroma 索引")

    ctx: ResourceContext = st.session_state["resource_ctx"]
    settings = ctx.settings

    consented = _require_privacy(ctx)
    if not consented:
        return

    left, right = st.columns([1, 1])
    with left:
        st.subheader("① 粘贴文本")
        pasted = st.text_area(
            "SRT / VTT / TXT / JSON 均支持",
            height=240,
            placeholder="1\n00:00:00,000 --> 00:00:03,000\nAlice: 大家好, 今天讨论 API 升级。\n\n"
            "2\n00:00:03,500 --> 00:00:07,000\nBob: 我建议从 v1 迁到 v2。",
            label_visibility="collapsed",
        )
    with right:
        st.subheader("② 或上传文件")
        uploaded = st.file_uploader(
            "拖入 .srt / .vtt / .txt / .json",
            type=["srt", "vtt", "txt", "json"],
            label_visibility="collapsed",
        )
        uploaded_text = ""
        if uploaded is not None:
            if uploaded.size > _MAX_UPLOAD_BYTES:
                st.error(f"文件最大 {_MAX_UPLOAD_BYTES // 1000} KB。")
            else:
                raw = uploaded.read()
                if b"\x00" in raw:
                    st.error("文件包含二进制 NUL 字节，不是受支持的文本文件。")
                else:
                    for enc in ("utf-8-sig", "utf-8", "gbk"):
                        try:
                            uploaded_text = raw.decode(enc)
                            st.success(f"已读入 `{uploaded.name}` ({len(raw)} bytes, {enc})")
                            break
                        except UnicodeDecodeError:
                            continue
                    else:
                        st.error("文件编码识别失败（支持 UTF-8/GBK）。")
    final_text = uploaded_text.strip() or pasted.strip()
    if len(final_text) > _MAX_TEXT_CHARS:
        st.error(f"转写文本最长 {_MAX_TEXT_CHARS} 字符，当前 {len(final_text)}。")
        final_text = ""

    project_id = st.text_input("项目 ID（可选）", placeholder="留空表示不归属项目")
    normalized_project_id = project_id.strip() if project_id and project_id.strip() else None

    disabled = not final_text
    if st.button("🚀 导入并持久化", disabled=disabled, type="primary"):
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
                "result_container": result_container,
            },
            daemon=True,
        )
        with st.status("⏳ 处理中…", expanded=True) as status:
            thread.start()
            while thread.is_alive():
                try:
                    ev = events.get(timeout=0.2)
                    if ev.phase == "error":
                        status.update(label=f"❌ {ev.message}", state="error")
                        st.error(ev.message)
                        break
                    if ev.phase == "done":
                        status.update(label=f"✅ {ev.message}", state="complete")
                        st.success(f"完成（{ev.elapsed_s:.1f}s）")
                        break
                    status.write(f"**{ev.phase}** ({ev.elapsed_s:.1f}s): {ev.message}")
                except queue.Empty:
                    pass
            thread.join()

        if result_container:
            persist_result, _ = result_container[0]
            if persist_result is not None:
                mid = persist_result.meeting_id
                st.markdown(f"meeting_id: `{mid}`")
                st.markdown(
                    f"👉 前往 **会议详情** 页面，输入 `{mid}` 查看。"
                )


if __name__ == "__main__":
    main()