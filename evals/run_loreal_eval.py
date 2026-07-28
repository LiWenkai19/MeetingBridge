"""End-to-end eval: run all 12 L'Oréal meeting transcripts through the pipeline.

Reads the transcript file from docs/, splits it into 12 individual meetings,
runs each through run_pipeline + persist_meeting, then prints a summary.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import textwrap
from pathlib import Path

from mb_core.pipeline import run_pipeline
from mb_llm.client import LLMClient
from mb_shared.config import get_settings
from mb_shared.embedding import SiliconFlowEmbedding
from mb_storage.chroma_repo import ChromaRepo, close_chroma_repo, open_chroma_repo
from mb_storage.saga import persist_meeting
from mb_storage.schema import close_database, open_database
from mb_storage.sqlite_repo import compare_and_set_meeting_status

# ── helpers ────────────────────────────────────────────────

_MEETING_SPLIT_RE = re.compile(r"^## 📋 第(\d+)次会议", re.MULTILINE)


def split_meetings(text: str) -> list[tuple[int, str]]:
    """Split the transcript doc into individual meeting blocks."""
    parts: list[tuple[int, str]] = []
    matches = list(_MEETING_SPLIT_RE.finditer(text))
    for i, m in enumerate(matches):
        num = int(m.group(1))
        start = m.start()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        parts.append((num, text[start:end]))
    return parts


async def run_all(
    meetings: list[tuple[int, str]],
    llm: LLMClient,
    conn: sqlite3.Connection,
    chroma: ChromaRepo,
    emb: SiliconFlowEmbedding,
    settings: object,
) -> None:
    ok = 0
    skipped = 0
    failed = 0
    for num, block in meetings:
        print(f"\n── Meeting #{num} ({len(block)} chars) ──", flush=True)
        try:
            output = await run_pipeline(raw_text=block, llm=llm)
            # rate-limit guard: 给 DeepSeek 留 3 秒余量
            await asyncio.sleep(3.0)
        except Exception as exc:
            print(f"  ❌ pipeline failed: {type(exc).__name__}: {exc}", flush=True)
            failed += 1
            continue

        print(
            f"  title: {output.extraction.pass1.title}",
            flush=True,
        )
        print(
            f"  meeting_date: {output.temporal_context.meeting_date} "
            f"({output.temporal_context.source})",
            flush=True,
        )
        print(
            f"  participants: {[p.name for p in output.extraction.pass1.participants]}",
            flush=True,
        )
        print(
            f"  decisions: {len(output.extraction.pass2.decisions)}  "
            f"commitments: {len(output.extraction.pass2.commitments)}",
            flush=True,
        )
        print(
            f"  summary: {output.extraction.pass4.meeting_summary[:120]}…",
            flush=True,
        )
        print(f"  TL;DR: {output.extraction.pass4.tldr}", flush=True)

        # Persist
        try:
            # Build embeddings dict (real SiliconFlow calls)
            all_chunks = [*output.l1_chunks, *output.l2_chunks]
            if all_chunks:
                texts = [c.text for c in all_chunks]
                vectors = emb.embed_batch_cached(texts)
                embedding_map = dict(zip(
                    (c.chunk_id for c in all_chunks), vectors, strict=True,
                ))
            else:
                embedding_map = {}

            result = persist_meeting(
                conn,
                chroma,
                output,
                embeddings=embedding_map,
                embedder_version=settings.siliconflow_embed_model,
            )
            print(f"  💾 persisted: {result.disposition} status={result.status}", flush=True)
            ok += 1
        except Exception as exc:
            print(f"  ❌ persist failed: {type(exc).__name__}: {exc}", flush=True)
            failed += 1

    print(f"\n{'='*50}")
    print(f"Done: ok={ok} skipped={skipped} failed={failed}")
    print(f"{'='*50}")


def main() -> None:
    settings = get_settings()

    # Ensure API keys are set
    if not settings.deepseek_api_key:
        print("ERROR: MB_DEEPSEEK_API_KEY not set in .env.local", file=sys.stderr)
        sys.exit(1)
    if not settings.siliconflow_api_key:
        print("ERROR: MB_SILICONFLOW_API_KEY not set in .env.local", file=sys.stderr)
        sys.exit(1)

    # Read the transcript file
    transcript_path = (
        Path(__file__).resolve().parents[1]
        / "docs"
        / "欧莱雅商赛_腾讯会议转写记录.md"
    )
    if not transcript_path.exists():
        print(f"ERROR: transcript not found at {transcript_path}", file=sys.stderr)
        sys.exit(1)
    text = transcript_path.read_text(encoding="utf-8")

    meetings = split_meetings(text)
    print(f"Found {len(meetings)} meetings to process", flush=True)
    if not meetings:
        print("ERROR: no meetings found (check split regex)", file=sys.stderr)
        sys.exit(1)

    # Open stores
    conn = open_database(settings.data_root)
    chroma = open_chroma_repo(settings.data_root)
    emb = SiliconFlowEmbedding(settings)

    try:
        llm = LLMClient(settings)
        asyncio.run(run_all(meetings, llm, conn, chroma, emb, settings))
    finally:
        asyncio.run(llm.aclose())
        emb.close()
        close_chroma_repo(chroma)
        close_database(conn)


if __name__ == "__main__":
    main()
