"""MeetingBridge multi-page Streamlit app entry point."""

from __future__ import annotations

import logging
from pathlib import Path

import streamlit as st

from apps.web.services import ResourceContext, init_resources
from mb_shared.config import get_settings

_log = logging.getLogger(__name__)


@st.cache_resource
def _get_resources() -> ResourceContext:
    """Open database, Chroma, and embedding client once per app lifetime."""
    return init_resources(get_settings())


def _main() -> None:
    st.set_page_config(
        page_title="MeetingBridge · 会议分析",
        page_icon="🌉",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    try:
        resources = _get_resources()
    except Exception as exc:
        _log.error("web.startup_failed error=%s", type(exc).__name__)
        st.error(
            "应用资源初始化失败，请检查 MB_DATA_ROOT、数据库权限和本地 Chroma 文件。"
        )
        st.stop()
    settings = resources.settings
    key_masked = (
        f"{settings.deepseek_api_key[:6]}...{settings.deepseek_api_key[-4:]}"
        if len(settings.deepseek_api_key) > 12
        else "(未配置)"
    )
    with st.sidebar:
        st.title("🌉 MeetingBridge")
        st.caption("会议增强层 · Demo")
        st.markdown(
            f"""
            **配置状态**
            - LLM: `{settings.deepseek_model}` @ DeepSeek
            - Key: `{key_masked}`
            - 数据目录: `{settings.data_root}`
            - 环境: `{settings.env}`
            """
        )
        st.markdown("---")
        if resources.startup_reconcile_errors:
            st.warning(
                f"存储恢复出现 {resources.startup_reconcile_errors} 个错误；"
                "部分中断的会议可能需要人工处理。"
            )

    st.session_state["resource_ctx"] = resources

    pages_dir = Path(__file__).resolve().parent / "pages"
    nav_pages = [
        st.Page(str(pages_dir / "1_ingest.py"), title="导入会议", icon="📥"),
        st.Page(str(pages_dir / "2_meeting_list.py"), title="会议列表", icon="📋"),
        st.Page(str(pages_dir / "6_projects.py"), title="项目", icon="📁"),
        st.Page(str(pages_dir / "3_meeting_detail.py"), title="会议详情", icon="📄", visibility="hidden"),
        st.Page(str(pages_dir / "4_qa.py"), title="问答", icon="💬"),
        st.Page(str(pages_dir / "5_kanban.py"), title="承诺看板", icon="📌"),
        st.Page(str(pages_dir / "7_contradictions.py"), title="矛盾与决策路径", icon="🔀"),
        st.Page(str(pages_dir / "8_facts.py"), title="事实时间线", icon="🧭"),
    ]
    selected = st.navigation(nav_pages, position="sidebar")
    selected.run()


if __name__ == "__main__":
    _main()