"""Resource lifecycle for the Streamlit app: open DB, Chroma, embedding client."""

from __future__ import annotations

import logging
import threading
from contextlib import ExitStack
from dataclasses import dataclass

import sqlite3

from mb_retrieval.commitment_tracker import run_due_date_scan
from mb_shared.config import Settings
from mb_shared.embedding import SiliconFlowEmbedding
from mb_storage.chroma_repo import ChromaRepo, close_chroma_repo, open_chroma_repo
from mb_storage.reconcile import reconcile_all
from mb_storage.schema import close_database, open_database

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResourceContext:
    """Application-scoped resources shared across pages via `st.cache_resource`.

    `lock` serializes every operation on the shared SQLite connection and every ingest
    using the shared Chroma/embedding clients. This is required by the storage contracts.
    """

    conn: sqlite3.Connection
    chroma: ChromaRepo
    emb: SiliconFlowEmbedding
    settings: Settings
    lock: threading.RLock
    startup_reconcile_errors: int = 0


def init_resources(settings: Settings) -> ResourceContext:
    """Open resources with rollback-safe initialization, then reconcile under one lock."""
    lock = threading.RLock()
    with ExitStack() as stack:
        conn = open_database(settings.data_root)
        stack.callback(close_database, conn)
        chroma = open_chroma_repo(settings.data_root)
        stack.callback(close_chroma_repo, chroma)
        emb = SiliconFlowEmbedding(settings)
        stack.callback(emb.close)

        reconcile_errors = 0
        try:
            with lock:
                reconcile_result = reconcile_all(conn, chroma, dry_run=False)
            reconcile_errors = reconcile_result.errors
            if reconcile_result.chroma_cleaned > 0 or reconcile_result.errors > 0:
                _log.info(
                    "startup reconcile scanned=%d cleaned=%d errors=%d",
                    reconcile_result.scanned,
                    reconcile_result.chroma_cleaned,
                    reconcile_result.errors,
                )
        except Exception as exc:
            reconcile_errors = 1
            _log.warning("startup reconcile failed error=%s", type(exc).__name__)

        # ─── Due-date scan (ADR-009, 时间驱动 RULE trigger) ──────────
        # 启动时扫一遍已过期的 PENDING 承诺 → UNKNOWN。demo 期无独立 cron 进程,
        # 启动扫一次是零成本最小闭环; 失败吞掉 (log.warning), 不能让 due-date
        # 扫描挡住应用启动。真正的定时调度 (每隔 N 小时) 留待产品化阶段。
        try:
            with lock:
                run_due_date_scan(conn)
        except Exception as exc:
            _log.warning("startup due_date_scan failed error=%s", type(exc).__name__)

        stack.pop_all()
        return ResourceContext(
            conn=conn,
            chroma=chroma,
            emb=emb,
            settings=settings,
            lock=lock,
            startup_reconcile_errors=reconcile_errors,
        )


def close_resources(ctx: ResourceContext) -> None:
    """Close resources in reverse order."""
    ctx.emb.close()
    close_chroma_repo(ctx.chroma)
    close_database(ctx.conn)