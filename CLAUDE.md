# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Common commands

All commands run from the repo root (`MeetingBridge/`). The project uses `uv` for dependency management — if `uv` is not on PATH, install it first (`pip install uv`).

```powershell
# Install dependencies (uv workspace, 6 members + dev group)
uv sync --group dev

# Run all tests (117 tests, ~15s — uses FakeLLM throughout, no real API calls)
uv run pytest -q

# Smoke tests — offline, uses FakeLLM, ~0.2s
uv run pytest tests/integration/test_pipeline_smoke.py -v

# Run one test
uv run pytest tests/integration/test_pipeline_smoke.py::test_pipeline_multispeaker_happy_path -v

# Test suites by layer
uv run pytest tests/storage/ -v
uv run pytest tests/retrieval/ -v
uv run pytest tests/web/ -v

# Lint / typecheck
uv run ruff check .
uv run mypy packages/ apps/

# Streamlit UI (real DeepSeek call, needs MB_DEEPSEEK_API_KEY in .env.local, 5-15s per run)
uv run python -m streamlit run apps/web/streamlit_app.py
```

`pyproject.toml` configures `asyncio_mode = "auto"` and `testpaths = ["tests"]` — async tests need no `@pytest.mark.asyncio`; `evals/` is deliberately excluded from pytest collection.

## Environment setup

- **Python 3.11–3.13** (upper bound avoids chromadb/onnxruntime 3.14 wheel issues; see `pyproject.toml:7`).
- Copy `.env.example` → `.env.local` and fill `MB_DEEPSEEK_API_KEY`. Optionally fill `MB_SILICONFLOW_API_KEY` for embedding.
- All env vars use `MB_` prefix (contract frozen in Task 0).
- Data root defaults to `D:\meetingbridge-data\` — change via `MB_DATA_ROOT` if needed. Settings **refuses cloud-sync paths** (OneDrive/坚果云/iCloud/Dropbox/Google Drive/百度/微云) at startup.
- The Storage layer creates `{data_root}/meetingbridge.db` (SQLite + FTS5) and `{data_root}/chroma/` (ChromaDB PersistentClient). Both are local-only.

## Architecture — the mental model

MeetingBridge is a **meeting-enhancement layer** that consumes existing transcripts (SRT/VTT/TXT/JSON) rather than doing ASR. The 8-week deliverable is a Streamlit demo.

### uv workspace, 6 members (strict layering)

The package graph is one-directional; violating it means someone crossed a layer:

```
mb-shared          (config / ids / logging / embedding) — leaf, no deps on other members
mb-llm             (LLMClient + FakeLLM) — depends on mb-shared, mb-core (schemas only)
mb-core            (schemas / ingest / chunker / passes / pipeline) — depends on mb-shared; duck-types mb-llm (no declared dep)
mb-storage         (SQLite + FTS5 + Chroma) — depends on mb-core
mb-retrieval       (hybrid retrieval + commitment tracker) — depends on mb-storage
mb-web             (Streamlit UI) — depends on mb-core, mb-llm, mb-shared, mb-storage
apps/web           (streamlit_app.py + pages + services) — served from mb-web package root
```

**Naming contract** (Task 0, frozen): distribution name is `mb-<slug>` (kebab), Python import is `mb_<slug>` (snake), bridged by each package's `[tool.hatch.build.targets.wheel] packages = ["src/mb_<slug>"]`. Adding a member requires editing `pyproject.toml` `[tool.uv.workspace]` **members**, `[tool.uv.sources]`, and top-level `dependencies` — all three, or resolution silently breaks.

### The pipeline (`mb_core.pipeline.run_pipeline`)

Single entrypoint, 7-step data flow, fed by an `IngestionAdapter` (Upload/Mock/…):

1. `adapter.fetch()` → `RawTranscript` (BOM stripped; `meeting_id = blake3(canonical)[:16]` — **hashing is idempotent**, same transcript → same id)
2. `to_l1_chunks` — one Chunk per utterance (L1 = source anchor for citations)
3. L2 segmentation decision:
   - Monologue (unique speaker == 1) → `fallback_hard_split` (800-token hard-cut); **still runs Pass1 for temporal metadata** (ADR-009)
   - Multi-speaker → Pass1 LLM segmentation → assemble Chunks; on `confidence < 0.6` / exception / all-drafts-skipped → `to_l2_chunks` heuristic fallback
4. `_resolve_temporal_context` — extracts `MeetingTemporalContext` (meeting_date / source / IANA timezone). Priority: `source_started_at` > Pass1 inferred (must be deterministic Y-M-D + expression found in transcript) > `None` (never falls back to `created_at`)
5. `_assemble_l2_chunks_from_pass1` — reverse-lookup raw.utterances to fill Chunk fields
6. `_run_pass2_across_chunks` — serial per-chunk decision/commitment extraction; **prompt instructs LLM to only extract items primarily discussed in current chunk** (anti-duplication); single-chunk failure → skip + continue; utterance citation subset enforced by post-hoc validator
7. `_run_pass4_safe` — global summary; on failure returns a **~470-char placeholder** (schema needs `meeting_summary >= 300`, a shorter placeholder was a critical bug caught in review)
8. Assemble `MeetingExtraction` + `PipelineMeta` → `PipelineOutput` dataclass

**The pipeline never crashes** except on adapter rejection or raw text > 40k chars — every LLM failure has a fallback path.

### Two schemas that anchor everything

- `RawTranscript / Utterance / Chunk / MeetingExtraction / ProjectSummary` in `mb_core/schemas.py` — **permanent base #1**. All models inherit `MBBaseModel` (`extra="forbid" + str_strip_whitespace + validate_assignment`). Fields once accepted are frozen; adding fields is fine, renaming/removing is not.
- `IngestionAdapter` Protocol in `mb_core/ingest/base.py` — **permanent base #2**. `source_platform: str` + `fetch() -> RawTranscript`. `runtime_checkable`, so duck-typing works; on unparseable input raise `IngestionRejectedError` (pipeline catches → degradation).

### ID pattern (utterance_id is the source of truth for citations)

```
meeting_id      ^[a-f0-9]{16}$                        blake3(canonical_text)[:16]
utterance_id    ^[a-f0-9]{16}#\d{5,10}$              e.g. a1b2...h8#00042
chunk_id (L1)   same as utterance_id
chunk_id (L2)   ^[a-f0-9]{16}#L2#\d{5,10}$
decision_id     ^[a-f0-9]{16}#dec#\d{5,10}$
commitment_id   ^[a-f0-9]{16}#com#\d{5,10}$
transition_id   ^[a-f0-9]{16}#com#\d{5,10}#tr#\d{5,10}$
```

Use factories in `mb_shared.ids` — never format IDs by hand. Every Pass1ChunkDraft.utterance_ids **must** be a subset of raw.utterances.

### LLMClient — the single LLM entrypoint

`mb_llm.client.LLMClient` is the **only** module allowed to import `openai` / `anthropic`. Everything else calls `client.complete(...)` or `client.structured(prompt, PydanticModel, ...)`.

- W1 provider: DeepSeek via openai SDK + `base_url=https://api.deepseek.com`. Anthropic path is stubbed for stage 2.
- `structured()` uses `response_format={"type":"json_object"}` (ADR-005), **not** strict json_schema. Because of this, **every prompt sent to `structured()` MUST literally contain the word "JSON"** or DeepSeek returns 400.
- On `ValidationError` the client re-runs the prompt with the error injected (Pydantic reflow retry, up to 3 rounds).
- `FakeLLM` (`mb_llm.testing`) is a duck-typed test double — scripted `structured_responses` / `complete_responses` consumed in order, throws `IndexError` when queue exhausts. Tests use it exclusively; **never call real DeepSeek from tests**.

### Date parsing in pipeline (`_parse_explicit_calendar_date`)

Uses `pattern.search()` (not `fullmatch`) to handle LLM-returned date expressions with parenthetical noise like "2026年7月6日（周一）". Three regex patterns: ISO (`YYYY-MM-DD`), slash (`YYYY/MM/DD`), CJK (`YYYY年M月D日/号`). Only parses complete Y-M-D; never infers years or relative dates.

### Passes overview

- **Pass1** (`pass1_segment.py`): L2 segmentation + meeting date extraction. Single LLM call, outputs `Pass1Result` (chunk drafts + meeting_date + meeting_date_expression).
- **Pass2** (`pass2_extract.py`): Per-L2-chunk decision/commitment extraction. Prompt has **anti-duplication constraint** — LLM instructed to only extract items primarily discussed in current chunk (not meeting-global items referenced across chunks). Post-hoc validator enforces utterance citation subset.
- **Pass4** (`pass4_summary.py`): Global meeting summary. Prompt targets **300-500 chars** concise summary + exactly 3 TL;DR bullets. Schema enforces 300–2500 chars.
- **Project Summary** (`project_summary.py`): Cross-meeting aggregation (Task 42, ADR-011). Reads all ready meetings' Pass4 summaries + decisions + commitments, LLM aggregates into `ProjectSummary`. Runs automatically after ingest (created branch), failure doesn't block ingest. Based on existing summaries — never re-reads raw transcripts (saves tokens).

### Chunker specifics (`mb_core.chunker`)

- `to_l2_chunks` greedy split: cuts at `max_utterances >= 8`, `time_gap > 120s`, or `cur_chars` hitting `[300, 600]` target with a `5000` hard-max. Adds **trailing 1-utterance overlap** to preserve context across cuts.
- `to_l2_chunks` does not detect monologues — pipeline decides based on unique speaker count and routes to `fallback_hard_split`.
- All three chunker functions fail-fast if `utterances[0].utterance_id` doesn't start with `meeting_id + '#'` (prevents silent id-mismatch bugs).

### Storage layer (`mb_storage`) — 3 durable stores + saga

**SQLite** (source of truth): 9 main tables (`projects`, `meetings`, `participants`, `utterances`, `decisions`, `commitments`, `state_transitions` + FTS5 `utterances_fts`) via `mb_storage.schema`. Schema version tracked via `PRAGMA user_version` (v3, auto-migrated). `insert_meeting(conn, output)` writes a full `PipelineOutput` in one explicit transaction (6 phases). Read APIs: `get_meeting`, `list_meetings`, `get_utterances_by_meeting`, `get_decisions_by_meeting`, `get_commitments_by_meeting`, `search_utterances` (FTS5 BM25), `get_decision_ancestors` (recursive CTE with cycle guard). Write APIs: `delete_meeting` (cascade), `delete_decision`, `delete_commitment` (cascade state_transitions), `copy_meeting_to_project` (SQL REPLACE ID prefix swap), `append_state_transition`, `compare_and_set_meeting_status` (CAS), `list_projects`, `list_open_commitments`, `upsert_project_summary`, `list_project_timeline`.

**Chroma** (rebuildable index): stable `mb_chunks` collection with cosine distance. `ChromaRepo` wraps `chromadb>=1.0,<2.0` with typed `query_chunks`, `get_chunks`, `upsert_chunks` (record-level via pre-computed embedding map), `delete_chunks_by_meeting`, `delete_chunks_by_ids`, `copy_chunks_by_meeting`. Embedding is pre-computed by the caller — chroma_repo never calls the network.

**Saga** (`mb_storage.saga.persist_meeting`): durable 3-state machine (`ingested → ready | failed`). Frozen `PreparedChunkUpsert` prevents TOCTOU on mutable PipelineOutput. Chroma failure after SQLite commit → CAS to `failed` → exact-ID compensation (not meeting-wide delete). `ready` is the only business-visible state. Ingest service does **pre-ingest dedup**: computes meeting_id before pipeline, skips if already `ready` (saves ~3 min + API cost).

**Reconcile** (`mb_storage.reconcile`): startup crash recovery. Scans `ingested`/`failed` rows, cleans orphan Chroma records conservatively (never auto-promotes to `ready`).

### Retrieval layer (`mb_retrieval`)

`hybrid_retrieve`: dense (Chroma cosine top-50 L1) + sparse (jieba-tokenized FTS5 BM25 top-50 L1) → equal-weight RRF (k=60) → 30-day half-life time decay → top-8 `RetrievedChunk`. Both channels operate on L1 granularity. Sparse channel failure degrades silently to dense-only.

`run_commitment_tracker`: LLM pairs open commitments with new meeting chunks → StateTransition. Hallucination guards (commitment_id/chunk_id must exist in active sets). `run_due_date_scan`: RULE trigger — scans PENDING commitments with `deadline < now` → UNKNOWN. Tracker runs automatically after ingest (created branch, failure doesn't block). Due-date scan is time-driven, not yet scheduled (needs cron).

### Web layer (`apps/web`) — multi-page Streamlit

`streamlit_app.py` uses `st.navigation` with 6 pages under `apps/web/pages/`. Application boundary is `apps.web.services` — pages must not import mb_* directly (enforced by `test_page_imports.py` AST check).

- **`lifecycle.py`**: `init_resources()` opens SQLite + Chroma + SiliconFlowEmbedding under `ExitStack` rollback safety, runs startup reconcile, returns a `ResourceContext` (shared `threading.RLock`).
- **`ingest.py`**: `run_ingest_pipeline()` — creates fresh `LLMClient` + event loop per ingest, runs pipeline → embedding → saga in a background thread. Post-ingest: auto-runs CommitmentTracker + ProjectSummary (failure doesn't block). Pre-ingest: dedup check (skips if already ready).
- **`meetings.py`**: read-only query facade — `list_ready_meetings`, `list_stuck_meetings`, `get_meeting_detail`, `list_all_commitments`, `list_projects`, `get_project_summary`, `list_project_timeline`. Write facades: `copy_meeting`, `delete_decision`, `delete_commitment`.
- **`qa.py`**: cross-meeting QA — `ask_question()` runs hybrid_retrieve → LLM answer generation → CitationEnforcer (validates every source chunk_id exists in retrieval context, retries on hallucination up to 2 rounds, degrades gracefully).
- **`recovery.py`**: `reset_meeting()` — deletes a stuck meeting from both SQLite (cascade) and Chroma, gated against ready meetings.
- **Pages**: `1_ingest.py` (paste/upload + privacy consent + project selectbox + progress), `2_meeting_list.py` (project cards + ready list + stuck recovery), `3_meeting_detail.py` (transcript/decisions/commitments tabs + Pass4 summary + copy-to-project + delete buttons), `4_qa.py` (chat-style cross-meeting QA with citation popovers), `5_kanban.py` (4-column board PENDING/DONE/MODIFIED/UNKNOWN), `6_projects.py` (project list + detail with summary/timeline/dashboard + import from other project).

## Logging & PII discipline

`mb_shared.logging.setup_logging()` — structlog 24.4 + stdlib, JSONL to `{data_root}/logs/{env}/{date}.jsonl`. INFO level applies **hash-redaction** to a 12-field whitelist (`text/content/quote/statement/action/answer_md/snippet/meeting_summary/reasoning/prompt/response/…`). DEBUG keeps raw text for local debugging. When adding a Pass or LLM prompt with a new field carrying transcript content, add it to the redaction whitelist.

## Development workflow

This project uses adversarial review as a core practice (255+ findings caught in W1, including 13 critical):

1. Write code for one function / one file / one small unit.
2. Spawn 1–2 independent Explore/Plan agents to audit against the architecture doc and existing schemas.
3. If the first-round patch >5 lines or introduces a new concept, run a third convergence review.
4. Critical/major findings → fix immediately. Minor/nit → backlog.
5. **Update `docs/TECHNICAL.md`** after every task:
   - §3 module list — add/update the affected module
   - §6.2 completed-task table — append a row
   - §6.1 phase overview — tick ✅ when a phase closes
   - §6.3 "next step" — advance the pointer
   - §4/§7 — add ADR reference or new limitation if applicable
   - Update the "最后更新" timestamp and append a dated line to the update log

ADRs live in `docs/adr/` and are the record of decisions the code diverged toward (schema/SQL decoupling, chromadb 1.x upgrade, json_object over json_schema strict, temporal semantics, composite PK superseded, project summary, etc.). When a Pass or contract changes, write an ADR before editing schemas.

### ADR index

| ADR | Title | Status |
|-----|-------|--------|
| 000 | W1 Scope & known drift | Accepted |
| 001 | PlatformSummary tentative | Accepted |
| 002 | Degradation embedded in RawTranscript | Accepted |
| 003 | Schema/SQL field-name decoupling + Draft pattern | Accepted |
| 004 | chromadb 0.5→1.x upgrade | Accepted |
| 005 | structured() default json_object | Accepted |
| 006 | DDL补齐架构漂移 (7 columns + 5 CHECK + 5 FK SET NULL) | Accepted |
| 007 | Chroma stable single collection + saga boundary | Accepted |
| 008 | Durable Storage Saga — states, compensation, crash semantics | Accepted |
| 009 | Temporal semantics + schema v1→v2 migration | Accepted |
| 010 | Composite PK for meetings (meeting_pk) | **Superseded** (replaced by copy scheme, Task 39) |
| 011 | Project-level summary (secondary aggregation + rolling update) | Accepted |
| 012 | Contradiction detection (Pass3) incremental pairing + decision-path backfill | Accepted |
| 013 | Temporal fact layer + rule-based factual/stance detection | Accepted |

## Current status (as of 2026-08-01)

All 42 Tasks (W1 0-20, W2 21-28, W3 29-30, W3.5 31, W4 32-34, W5 35-36, W5.5 37, W5.6 38, W5.7 39, W5.8 40, W5.9 41, W5.10 42) plus 4 bugfixes are **done**. 117 tests pass (ruff 0, mypy 0). The Streamlit app has 6 pages with durable ingest, meeting list/detail, cross-meeting QA with CitationEnforcer, commitment tracker + Kanban, meeting copy, delete buttons, project page with summary/timeline/dashboard, and auto-updating project summary.

### Eval dataset

`evals/run_loreal_eval.py` — end-to-end eval script for 12 L'Oréal meeting transcripts. Reads the transcript doc, splits into 12 individual meetings, runs each through `run_pipeline` + `persist_meeting`. Requires real DeepSeek API key (not in CI). Has a 3s rate-limit guard between meetings.

The following are **not implemented yet**, do not assume they exist:

- Cost aggregation (`PipelineOutput.cost_usd` hard-coded 0.0)
- Long-meeting map-reduce (raw text > 40k chars is fail-fast, not chunked)
- Pass2 parallelism (serial across L2 chunks)
- Anthropic backend (LLMClient supports only DeepSeek via openai SDK)
- Contradiction detection, decision-path visualization
- `run_due_date_scan` periodic scheduling (time-driven, not event-driven; needs cron)
- Multi-turn QA conversation history beyond in-session state
