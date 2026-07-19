r"""
MeetingBridge W1 极简体验 UI (apps/web/streamlit_app.py)
==========================================================

W1 冒烟版 Streamlit UI, 让用户能:

1. 粘贴 SRT/VTT/TXT/JSON 文本 或 上传文件
2. 一键跑 `run_pipeline` (真实 DeepSeek LLM)
3. 4 tab 查看结果: 摘要 & 三句话总结 / 决议 / 承诺 / Chunks 明细

## 启动

```powershell
cd E:\25-26summer\会议分析Agent\meetingbridge
uv run streamlit run apps/web/streamlit_app.py
```

浏览器自动开 http://localhost:8501。

## W1 边界

- **只走真实 DeepSeek** (`.env.local` 里 `MB_DEEPSEEK_API_KEY` 必填);
  没配 key 会在跑 Pipeline 时报 401
- **不落 DB** (Storage W2 才做), 每次跑完只在 session_state 里; 刷新即失
- **无检索/QA/承诺追踪** (W3-W5 feature), 只做单文件 pipeline
- **前端极简**: 无鉴权/多用户/进度条动画; asyncio.run 阻塞主线程 (5-15s 视文本长度)
"""

from __future__ import annotations

import asyncio
import time
import traceback

import streamlit as st

from mb_core.ingest.base import IngestionRejectedError
from mb_core.pipeline import PipelineOutput, run_pipeline
from mb_llm.client import LLMClient
from mb_shared.config import get_settings


# ─── 页面配置 ──────────────────────────────────────────────────
st.set_page_config(
    page_title="MeetingBridge 体验版 (W1)",
    page_icon="🌉",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ─── 侧边栏: 配置信息 & 输入 ────────────────────────────────────
with st.sidebar:
    st.title("🌉 MeetingBridge")
    st.caption("W1 冒烟版 · Pipeline 空壳")

    # 展示当前 Settings (脱敏)
    try:
        settings = get_settings()
        key_masked = (
            f"{settings.deepseek_api_key[:6]}...{settings.deepseek_api_key[-4:]}"
            if len(settings.deepseek_api_key) > 12
            else "(未配置)"
        )
        st.markdown(
            f"""
            **配置状态**
            - LLM: `{settings.deepseek_model}` @ deepseek
            - Key: `{key_masked}`
            - Data root: `{settings.data_root}`
            - Env: `{settings.env}`
            """
        )
    except Exception as exc:  # noqa: BLE001
        st.error(f"Settings 加载失败: {exc}")
        st.stop()

    st.markdown("---")
    st.markdown(
        """
        **玩法**

        1. 右侧粘贴 SRT/TXT/JSON 或上传文件
        2. 点 **跑 Pipeline**
        3. 下方 4 tab 查看结果

        **W1 边界**: 只跑单文件, 结果只在浏览器 session 内, 刷新即失。
        """
    )


# ─── 主区: 输入 ────────────────────────────────────────────────
st.title("会议转写 → 结构化分析")
st.caption("粘贴文本或上传文件 → 走 Pipeline (Ingest → Chunker → Pass1/2/4) → 结果")

left, right = st.columns([1, 1])
with left:
    st.subheader("① 粘贴文本")
    pasted_text = st.text_area(
        "SRT / VTT / TXT / JSON 均支持 (格式自动嗅探)",
        height=280,
        placeholder=(
            "1\n00:00:00,000 --> 00:00:03,000\nAlice: 大家好, 今天讨论 API 升级。\n\n"
            "2\n00:00:03,500 --> 00:00:07,000\nBob: 我建议从 v1 迁到 v2。\n\n"
            "3\n00:00:07,500 --> 00:00:10,000\nAlice: 好, 张三下周三前提交测试报告。\n"
        ),
        label_visibility="collapsed",
    )

with right:
    st.subheader("② 或上传文件")
    uploaded = st.file_uploader(
        "拖入 .srt / .vtt / .txt / .json",
        type=["srt", "vtt", "txt", "json"],
        accept_multiple_files=False,
        label_visibility="collapsed",
    )
    uploaded_text: str = ""
    if uploaded is not None:
        raw_bytes = uploaded.read()
        # UTF-8 主流, GBK 兜底 (Windows 记事本默认)
        for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
            try:
                uploaded_text = raw_bytes.decode(enc)
                st.success(f"已读入 `{uploaded.name}` ({len(raw_bytes)} bytes, encoding={enc})")
                break
            except UnicodeDecodeError:
                continue
        else:
            st.error("文件编码识别失败 (尝试了 utf-8-sig/utf-8/gbk/latin-1)")

# 优先用上传的, fallback 到粘贴的
final_text = uploaded_text.strip() or pasted_text.strip()

st.markdown("---")

# ─── 跑 Pipeline 按钮 ───────────────────────────────────────────
col_btn, col_info = st.columns([1, 3])
with col_btn:
    run_button = st.button(
        "🚀 跑 Pipeline",
        disabled=(not final_text),
        type="primary",
        use_container_width=True,
    )
with col_info:
    if final_text:
        st.caption(f"待处理: {len(final_text)} 字符; 预计 5-15s (DeepSeek 3 次调用)")
    else:
        st.caption("请先粘贴文本或上传文件")


# ─── 执行 Pipeline ─────────────────────────────────────────────

def _run_pipeline_sync(text: str) -> PipelineOutput:
    """在 Streamlit 主线程里跑 asyncio pipeline (阻塞式, W1 简化)。"""
    settings_local = get_settings()
    llm = LLMClient(settings_local)
    return asyncio.run(run_pipeline(raw_text=text, llm=llm))


if run_button and final_text:
    with st.spinner("Pipeline 运行中... (Ingest → Chunker → Pass1 → Pass2 × N → Pass4)"):
        start_ns = time.perf_counter_ns()
        try:
            output = _run_pipeline_sync(final_text)
        except IngestionRejectedError as exc:
            st.error(f"❌ Ingest 拒收: {exc}")
            st.stop()
        except ValueError as exc:
            st.error(f"❌ Pipeline 参数错误: {exc}")
            st.stop()
        except Exception as exc:  # noqa: BLE001
            st.error(f"❌ Pipeline 异常: {type(exc).__name__}: {exc}")
            with st.expander("完整堆栈"):
                st.code(traceback.format_exc(), language="python")
            st.stop()
        elapsed_s = (time.perf_counter_ns() - start_ns) / 1e9

    # 结果存进 session_state 供后续渲染
    st.session_state["output"] = output
    st.session_state["elapsed_s"] = elapsed_s


# ─── 结果渲染 ──────────────────────────────────────────────────

output: PipelineOutput | None = st.session_state.get("output")
elapsed_s: float | None = st.session_state.get("elapsed_s")

if output is not None:
    st.success(f"✅ Pipeline 完成 · {elapsed_s:.2f}s")

    # 顶部 metrics
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("meeting_id", output.extraction.meeting_id[:8] + "...")
    m2.metric("utterances", len(output.raw.utterances))
    m3.metric("L1 chunks", len(output.l1_chunks))
    m4.metric("L2 chunks", len(output.l2_chunks))
    m5.metric("Latency", f"{output.extraction.pipeline_meta.total_latency_s:.2f}s")

    # 降级信息 (若有)
    if output.raw.degradations:
        with st.expander(f"⚠️ Ingest 降级警告 ({len(output.raw.degradations)} 条)"):
            for d in output.raw.degradations:
                st.warning(f"[{d.severity}] {d.category}: {d.detail}")

    # 4 tab 展示
    tab_summary, tab_decisions, tab_commitments, tab_chunks = st.tabs(
        ["📝 摘要 & 三句话总结", "✅ 决议", "🎯 承诺", "🧩 Chunks"]
    )

    with tab_summary:
        st.subheader("会议摘要")
        st.write(output.extraction.pass4.meeting_summary)
        st.subheader("三句话总结 (最重要的 3 条)")
        for i, item in enumerate(output.extraction.pass4.tldr, 1):
            st.markdown(f"{i}. {item}")

        st.markdown("---")
        st.subheader("Pass1 分段 (议程 / 参会人)")
        p1 = output.extraction.pass1
        col_a, col_b = st.columns(2)
        with col_a:
            st.markdown(f"**标题**: {p1.title}")
            st.markdown(f"**语言**: {p1.language}")
            st.markdown(f"**置信度**: {p1.confidence:.2f}")
        with col_b:
            if p1.participants:
                st.markdown("**参会人**:")
                for p in p1.participants:
                    role_str = f" ({p.role})" if p.role else ""
                    st.markdown(f"- {p.name}{role_str}")
            else:
                st.caption("(无参会人识别 —— 独白场景或 Pass1 兜底)")
        if p1.agenda:
            st.markdown("**议程**:")
            for a in p1.agenda:
                st.markdown(f"- **{a.topic}** ← chunks: {', '.join(a.chunk_ids)}")

    with tab_decisions:
        decisions = output.extraction.pass2.decisions
        if not decisions:
            st.info("Pass2 未识别到决议 (可能: 转写太短 / 无决策语义 / Pass2 chunk 失败)")
        for i, d in enumerate(decisions, 1):
            with st.container(border=True):
                st.markdown(f"### 决议 {i}: {d.statement}")
                cols = st.columns(3)
                cols[0].markdown(f"**类型**: `{d.decision_type}`")
                cols[1].markdown(f"**决策方**: {', '.join(d.made_by)}")
                cols[2].markdown(f"**置信**: {d.confidence:.2f}")
                st.markdown(f"**关联 utterance**: `{', '.join(d.utterance_ids)}`")
                if d.quote:
                    st.markdown(f"> _{d.quote}_")

    with tab_commitments:
        commitments = output.extraction.pass2.commitments
        if not commitments:
            st.info("Pass2 未识别到承诺 (可能: 无 owner+action+deadline 三要素齐全的句子)")
        for i, c in enumerate(commitments, 1):
            with st.container(border=True):
                st.markdown(f"### 承诺 {i}: {c.owner} → {c.action}")
                cols = st.columns(3)
                cols[0].markdown(f"**Owner**: {c.owner}")
                cols[1].markdown(f"**Deadline**: {c.deadline or '(未指定)'}")
                cols[2].markdown(f"**置信**: {c.confidence:.2f}")
                st.markdown(f"**关联 utterance**: `{', '.join(c.utterance_ids)}`")
                if c.quote:
                    st.markdown(f"> _{c.quote}_")

    with tab_chunks:
        st.subheader(f"L2 语义段 ({len(output.l2_chunks)} 个)")
        for c in output.l2_chunks:
            with st.expander(
                f"{c.chunk_id} · {len(c.text)} char · "
                f"{c.token_count} tok · source={c.chunk_source} · "
                f"speakers={', '.join(c.speakers)}"
            ):
                if c.topic:
                    st.markdown(f"**topic**: {c.topic}")
                st.markdown(f"**utterance_ids**: `{', '.join(c.utterance_ids)}`")
                st.markdown(f"**时间**: {c.start_ms}ms → {c.end_ms}ms")
                st.text(c.text)

        with st.expander(f"L1 逐条 utterance ({len(output.l1_chunks)} 个) — 点开查看"):
            for c in output.l1_chunks:
                st.markdown(
                    f"- `{c.chunk_id}` [{', '.join(c.speakers)}] "
                    f"({c.start_ms}-{c.end_ms}ms): {c.text}"
                )

    # 底部导出
    st.markdown("---")
    with st.expander("📦 原始 JSON (供开发/评测消费)"):
        st.json(output.extraction.model_dump(mode="json"))

else:
    st.info("👆 粘贴文本或上传文件, 然后点 **跑 Pipeline** 开始体验")
