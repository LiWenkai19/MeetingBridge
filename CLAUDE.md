# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Common commands

All commands run from the repo root (`MeetingBridge/`). The project uses `uv` for dependency management — if `uv` is not on PATH, install it first (`pip install uv`).

```powershell
# Install dependencies (uv workspace, 6 members + dev group)
uv sync --group dev

# Run all tests (uses FakeLLM throughout, no real API calls, ~13s)
uv run pytest -q

# Smoke tests — offline, ~0.2s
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
mb-retrieval       (hybrid retrieval) — depends on mb-storage
mb-web             (Streamlit UI) — depends on mb-core, mb-llm, mb-shared, mb-storage
apps/web           (streamlit_app.py + pages + services) — served from mb-web package root
```

**Naming contract** (Task 0, frozen): distribution name is `mb-<slug>` (kebab), Python import is `mb_<slug>` (snake), bridged by each package's `[tool.hatch.build.targets.wheel] packages = ["src/mb_<slug>"]`. Adding a member requires editing `pyproject.toml` `[tool.uv.workspace]` **members**, `[tool.uv.sources]`, and top-level `dependencies` — all three, or resolution silently breaks.

### The pipeline (`mb_core.pipeline.run_pipeline`)

Single entrypoint, 7-step data flow, fed by an `IngestionAdapter` (Upload/Mock/…):

1. `adapter.fetch()` → `RawTranscript` (BOM stripped; `meeting_id = blake3(canonical)[:16]` — **hashing is idempotent**, same transcript → same id)
2. `to_l1_chunks` — one Chunk per utterance (L1 = source anchor for citations)
3. L2 segmentation decision:
   - Monologue (unique speaker == 1) → `fallback_hard_split` (800-token hard-cut)
   - Multi-speaker → Pass1 LLM segmentation → assemble Chunks; on `confidence < 0.6` / exception / all-drafts-skipped → `to_l2_chunks` heuristic fallback
4. `_assemble_l2_chunks_from_pass1` — reverse-lookup raw.utterances to fill Chunk fields
5. `_run_pass2_across_chunks` — serial per-chunk decision/commitment extraction; single-chunk failure → skip + continue
6. `_run_pass4_safe` — global summary; on failure returns a **~470-char placeholder** (schema needs `meeting_summary >= 300`)
7. Assemble `MeetingExtraction` + `PipelineMeta` → `PipelineOutput` dataclass

**The pipeline never crashes** except on adapter rejection or raw text > 40k chars — every LLM failure has a fallback path.

### Two schemas that anchor everything

- `RawTranscript / Utterance / Chunk / MeetingExtraction` in `mb_core/schemas.py` — **permanent base #1**. All models inherit `MBBaseModel` (`extra="forbid" + str_strip_whitespace + validate_assignment`). Fields once accepted are frozen for W1; adding fields is fine, renaming/removing is not.
- `IngestionAdapter` Protocol in `mb_core/ingest/base.py` — **permanent base #2**. `source_platform: str` + `fetch() -> RawTranscript`. `runtime_checkable`, so duck-typing works; on unparseable input raise `IngestionRejectedError` (pipeline catches → degradation).

### ID pattern (utterance_id is the source of truth for citations)

```
meeting_id      ^[a-f0-9]{16}$                        blake3(canonical_text)[:16]
utterance_id    ^[a-f0-9]{16}#\d{5,10}$              e.g. a1b2...h8#00042
chunk_id (L1)   same as utterance_id
chunk_id (L2)   ^[a-f0-9]{16}#L2#\d{5,10}$
decision_id     ^[a-f0-9]{16}#dec#\d{5,10}$
commitment_id   ^[a-f0-9]{16}#com#\d{5,10}$
```

Use factories in `mb_shared.ids` — never format IDs by hand. Every Pass1ChunkDraft.utterance_ids **must** be a subset of raw.utterances.

### LLMClient — the single LLM entrypoint

`mb_llm.client.LLMClient` is the **only** module allowed to import `openai` / `anthropic`. Everything else calls `client.complete(...)` or `client.structured(prompt, PydanticModel, ...)`.

- W1 provider: DeepSeek via openai SDK + `base_url=https://api.deepseek.com`. Anthropic path is stubbed for stage 2.
- `structured()` uses `response_format={"type":"json_object"}` (ADR-005), **not** strict json_schema. Because of this, **every prompt sent to `structured()` MUST literally contain the word "JSON"** or DeepSeek returns 400.
- On `ValidationError` the client re-runs the prompt with the error injected (Pydantic reflow retry, up to 3 rounds).
- `FakeLLM` (`mb_llm.testing`) is a duck-typed test double — scripted `structured_responses` / `complete_responses` consumed in order, throws `IndexError` when queue exhausts. Tests use it exclusively; **never call real DeepSeek from tests**.

### Chunker specifics (`mb_core.chunker`)

- `to_l2_chunks` greedy split: cuts at `max_utterances >= 8`, `time_gap > 120s`, or `cur_chars` hitting `[300, 600]` target with a `5000` hard-max. Adds **trailing 1-utterance overlap** to preserve context across cuts.
- `to_l2_chunks` does not detect monologues — pipeline decides based on unique speaker count and routes to `fallback_hard_split`.
- All three chunker functions fail-fast if `utterances[0].utterance_id` doesn't start with `meeting_id + '#'` (prevents silent id-mismatch bugs).

### Storage layer (`mb_storage`) — 3 durable stores + saga

**SQLite** (source of truth): 8 main tables (`projects`, `meetings`, `participants`, `utterances`, `decisions`, `commitments`, `state_transitions` + FTS5 `utterances_fts`) via `mb_storage.schema`. `insert_meeting(conn, output)` writes a full `PipelineOutput` in one explicit transaction (6 phases). Read APIs: `get_meeting`, `list_meetings`, `get_utterances_by_meeting`, `get_decisions_by_meeting`, `get_commitments_by_meeting`, `search_utterances` (FTS5 BM25), `get_decision_ancestors` (recursive CTE with cycle guard).

**Chroma** (rebuildable index): stable `mb_chunks` collection with cosine distance. `ChromaRepo` wraps `chromadb>=1.0,<2.0` with typed `query_chunks`, `get_chunks`, `upsert_chunks` (record-level via pre-computed embedding map), `delete_chunks_by_meeting`, `delete_chunks_by_ids`. Embedding is pre-computed by the caller — chroma_repo never calls the network.

**Saga** (`mb_storage.saga.persist_meeting`): durable 3-state machine (`ingested → ready | failed`). Frozen `PreparedChunkUpsert` prevents TOCTOU on mutable PipelineOutput. Chroma failure after SQLite commit → CAS to `failed` → exact-ID compensation (not meeting-wide delete). `ready` is the only business-visible state.

**Reconcile** (`mb_storage.reconcile`): startup crash recovery. Scans `ingested`/`failed` rows, cleans orphan Chroma records conservatively (never auto-promotes to `ready`).

### Retrieval layer (`mb_retrieval`)

`hybrid_retrieve`: dense (Chroma cosine top-50 L1) + sparse (jieba-tokenized FTS5 BM25 top-50 L1) → equal-weight RRF (k=60) → 30-day half-life time decay → top-8 `RetrievedChunk`. Both channels operate on L1 granularity. Sparse channel failure degrades silently to dense-only.

### Web layer (`apps/web`) — multi-page Streamlit

`streamlit_app.py` uses `st.navigation` with pages under `apps/web/pages/`. Application boundary is `apps.web.services` — pages must not import mb_* directly (enforced by `test_page_imports.py` AST check).

- **`lifecycle.py`**: `init_resources()` opens SQLite + Chroma + SiliconFlowEmbedding under `ExitStack` rollback safety, runs startup reconcile, returns a `ResourceContext` (shared `threading.RLock`).
- **`ingest.py`**: `run_ingest_pipeline()` — creates fresh `LLMClient` + event loop per ingest, runs pipeline → embedding → saga in a background thread.
- **`meetings.py`**: read-only query facade — `list_ready_meetings`, `get_meeting_detail`.
- **Pages**: `1_ingest.py` (paste/upload + privacy consent + progress), `2_meeting_list.py` (project-filtered list), `3_meeting_detail.py` (meeting_id lookup + display), `5_kanban.py` (commitment Kanban board).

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

ADRs live in `docs/adr/` and are the record of decisions the code diverged toward (schema/SQL decoupling, chromadb 1.x upgrade, json_object over json_schema strict, etc.). When a Pass or contract changes, write an ADR before editing schemas.

## Current status (as of 2026-07-26)

All Tasks (W1 0-20, W2 Storage 21-28, W3 Retrieval+UI 29-30, W3.5 Temporal 31, W4 QA 32-34, W5 Tracker 35-36) are **done**. Tests pass. The Streamlit app runs with durable ingest (SQLite + Chroma via saga), meeting list, meeting detail, hybrid retrieval, recovery/reset, cross-meeting QA with CitationEnforcer, commitment tracker state machine, and commitment Kanban board.

The following are **not implemented yet**, do not assume they exist:

- Cost aggregation (`PipelineOutput.cost_usd` hard-coded 0.0)
- Long-meeting map-reduce (raw text > 40k chars is fail-fast, not chunked)
- Pass2 parallelism (serial across L2 chunks)
- Anthropic backend (LLMClient supports only DeepSeek via openai SDK)
- Contradiction detection, decision-path visualization
- Real-data eval (12 meeting business competition dataset planned but not yet loaded)
- Multi-turn QA conversation history beyond in-session state
