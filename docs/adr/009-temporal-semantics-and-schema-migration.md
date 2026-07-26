# ADR-009: Temporal semantics and SQLite migration

- Status: Accepted
- Date: 2026-07-26
- Task: 31

## Context

MeetingBridge needs to answer cross-meeting questions such as whether a team member completed a task and how its deadline changed. The current implementation conflates three different timestamps:

- `MeetingMeta.started_at`: an exact meeting instant supplied by the source;
- `Pass1Result.meeting_date`: a date inferred from transcript text;
- SQLite `meetings.created_at`: the persistence/import instant.

Pass1 dates are currently discarded during persistence, while hybrid retrieval substitutes `created_at` when event time is unknown. Pass2 is also asked to normalize relative deadlines without receiving a meeting date or timezone.

## Decision

### Temporal taxonomy

- `MeetingMeta.started_at` remains an optional timezone-aware instant supplied by source metadata.
- `SourceInfo.fetched_at` and SQLite `created_at` are operational timestamps only. They must not become meeting dates or deadline anchors.
- `Pass1Result.meeting_date` is an optional calendar `date`, supported by an exact transcript expression.
- Pipeline resolves one `MeetingTemporalContext` with:
  - `meeting_date`;
  - `source`: `source_started_at`, `transcript_inferred`, or `unknown`;
  - the IANA meeting timezone;
  - optional source expression.
- Source `started_at` wins over a conflicting Pass1 inference. Otherwise Pass1 is accepted only when a deterministic parser recognizes a complete year-month-day expression that occurs in the transcript. Unknown remains `None`.
- The application default meeting timezone is `Asia/Shanghai`. It is explicit configuration and is persisted with the meeting.

### Deadline semantics

- `Commitment.deadline` remains a resolved timezone-aware UTC instant.
- `deadline_expression` preserves the minimal source expression such as “下周三前”.
- With no trustworthy meeting date, relative expressions remain unresolved: expression retained, `deadline=None`.
- A full absolute date may be accepted without a meeting-date anchor when it matches the cited source expression.
- Task 31 does not implement a general natural-language date resolver. Prompt output is post-validated and unsafe deadline values are cleared without dropping the commitment.

### Retrieval semantics

- `RetrievedChunk.meeting_date` becomes nullable.
- SQLite is authoritative for display and freshness. Chroma's existing `meeting_started_at_ts` remains a legacy exact-source timestamp/sentinel and does not override SQLite.
- Unknown dates use neutral time weight `1.0`; they remain retrievable but no concrete date is fabricated.

### Persistence and migration

SQLite schema version 1 adds:

- `meetings.meeting_date`
- `meetings.meeting_date_source`
- `meetings.meeting_timezone`
- `meetings.meeting_date_expression`
- `commitments.deadline_expression`

Migrations use `PRAGMA user_version`, run transactionally and idempotently, tolerate partially upgraded schemas, reject future schema versions, and never backfill from `created_at`. Legacy rows with `started_at` derive a calendar date and source `source_started_at`; rows without it remain unknown.

## Consequences

- A field type changes from `AwareDatetime | None` to `date | None`; this ADR authorizes the frozen-schema change.
- Existing callers constructing Pass1/commitment/pipeline fixtures require additive updates.
- Monologues still use hard-split L2 segmentation but run Pass1 for temporal metadata.
- No Chroma rebuild is required.
- Date correction UI, arbitrary locale parsing, sparse project recall, durable Pass4 summary, QA/CitationEnforcer, and commitment state tracking remain separate tasks.
