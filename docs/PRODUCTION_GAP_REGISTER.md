# Production gap register

Source: [PRODUCTION_READINESS_AUDIT.md](PRODUCTION_READINESS_AUDIT.md), 2026-12-04, baseline `7898aea`.

- **Severity:**
  - Critical: data could be wrong or lost without anyone noticing.
  - High: blocks an internal pilot.
  - Medium: blocks reliance by professionals.
  - Low: quality of life.
- **Complexity:** S (small), M (medium), L (large).
- **Rule:** a gap closes only when its acceptance criteria are verified by a test or a recorded run.

## PR-01 No automated source monitoring (Critical) — ADDRESSED in P2 (code + tests): `monitor run`, job tables, `monitor loop` worker with heartbeat and graceful stop; no approved live RBI run yet
- **Current:** `reglens fetch` runs only when a person types it. No scheduler, no job table, no conditional requests. CI runs on push only.
- **Evidence:** `fetch.py:fetch_all`; `.github/workflows/ci.yml` triggers; no job-state code anywhere.
- **Failure scenario:** RBI amends the KYC Direction. RegLens keeps answering from the superseded text for weeks.
- **Impact:** stale regulatory answers presented as current.
- **Proposed solution:**
  - A persistent `monitor_runs` and `monitor_checks` job table with explicit states (PENDING, RUNNING, SUCCEEDED, PARTIAL, FAILED, CANCELLED).
  - A `reglens monitor run` command for one idempotent pass, and `reglens monitor loop` for a simple in-process scheduler run under a supervisor.
  - Conditional GETs (ETag / Last-Modified), content-hash comparison, and restart recovery: a stale RUNNING run is marked FAILED with the reason "interrupted".
  - No Redis or Kafka: 3 sources polled hourly do not need them.
- **Dependencies:** PR-02 and PR-03, so that detected changes are stored safely.
- **Complexity:** M.
- **Acceptance criteria:**
  - Runs with no browser open.
  - A run interrupted mid-way is recovered on the next start.
  - Two runs in a row create no duplicate versions.
  - A changed page is recorded as `changed`, with the old and new hashes and the source URL.
  - A failed check is recorded and retried next run.
- **Verification:** unit tests with mocked HTTP (304, 200 same hash, 200 new hash, 5xx, timeout); a restart test; a log of an approved live run.

## PR-02 Raw source bytes are overwritten (Critical) — ADDRESSED in P1 for monitored downloads (`fetch` still keeps only the latest working copy; the archive keeps every version)
- **Current:** every fetch writes `data/raw/<doc_id>.<ext>`. Only the latest original survives.
- **Evidence:** `fetch.py:202-204`.
- **Failure scenario:** a dispute about what a past version said. The original downloaded bytes are gone; only parsed text remains.
- **Impact:** provenance cannot be proven.
- **Proposed solution:** a content-addressed archive `data/raw/archive/<doc_id>/<sha256>.<ext>`. Write once, never overwrite, re-verify the hash on read. Its path is recorded per fetch. The existing `data/raw/<doc_id>.<ext>` is kept as the "latest" copy for parse.
- **Dependencies:** none.
- **Complexity:** S.
- **Acceptance criteria:**
  - Two different contents give two archive files.
  - The same content is written once.
  - A tampered archive file is detected.
- **Verification:** unit tests.

## PR-03 Version identity depends on a hand-edited date (Critical, latent) — ADDRESSED in P1: same-date conflicts refused (unique index + VersionConflictError); dates still come from the registry
- **Current:** `version_date` = `sources.yaml` `last_amended` (`cli.py:250`). New content with an unchanged registry date is stored as a second version on the same date, and the per-date snapshot file is overwritten. `publication_date` is set from the same registry date.
- **Evidence:** `versions.register_version`, `snapshot_path`. The schema has `UNIQUE(doc_id, content_sha256)` only. The C4a review found the same ambiguity.
- **Failure scenario:** RBI edits a page without anyone updating `sources.yaml`. The old version's snapshot is replaced by new text, and as-of diffs then compare new text with itself.
- **Impact:** history silently corrupted.
- **Proposed solution:**
  - Refuse to register different content under an existing (doc_id, version_date). Record the check as `needs_review` ("content changed; confirm last_amended in sources.yaml").
  - Add a unique index on (doc_id, version_date); the real DB has 0 duplicates.
  - Store where each date came from (`registry` or `rbi_text`).
  - Never write a snapshot over a different hash.
- **Dependencies:** none.
- **Complexity:** S.
- **Acceptance criteria:**
  - Different content on the same date is rejected with a clear reason, and nothing is overwritten.
  - The migration keeps existing rows.
- **Verification:** unit tests and a migration test on a copy of the real DB.

## PR-04 No as-of Q&A; future-effective provisions not modelled (High) — PARTIAL after P4: all stored versions indexed, `ask --as-of` searches the version in force, as-of date and cited version logged (migration 6), future effective dates labelled; real use needs older RBI versions (only one stored per document)
- **Current:** the index holds the current version only. `paragraphs_as_of` is used by diffs only. Effective dates are stored but not used to filter answers.
- **Failure scenario:** a user asks about the rule on 2024-01-01 and gets today's text. An amendment effective next month is presented as already in force.
- **Proposed solution:**
  - Index every stored version, with `version_id` in the metadata.
  - Retrieval filtered to the versions in force on the as-of date.
  - Answers state "in force from" or "effective from (stated)".
  - A provision effective in the future is labelled, not applied.
- **Dependencies:** PR-03 and older stored versions.
- **Complexity:** L.
- **Acceptance criteria:** a historical question cites only paragraphs of the version in force on that date. Synthetic fixtures with future-effective footnotes are labelled.

## PR-05 No authentication or authorisation (High)
- **Current:** Streamlit has no login; there is a per-session question cap.
- **Failure scenario:** a deployed URL is used by anyone, consuming the paid API quota and seeing the query logs.
- **Proposed solution:**
  - For a pilot: put it behind the organisation's identity-aware reverse proxy (SSO/OIDC). Streamlit's built-in OIDC `st.login` is an option, but it must be checked in the current docs before use.
  - Roles: viewer, reviewer, admin.
  - The API uses tokens.
  - No tenant data exists yet, so tenant isolation is not needed until organisation data is stored.
- **Dependencies:** a hosting decision.
- **Complexity:** M.
- **Acceptance criteria:** an unauthenticated request gets 401 or a redirect, and a reviewer-only action is refused for a viewer.

## PR-06 No deployable worker or production configuration (High) — PARTIAL after P2: hardened compose (ui + worker, health check, SIGTERM grace); validated by `docker compose config` in CI only, not run end to end (no Docker locally)
- **Current:** the Dockerfile runs Streamlit only.
- **Proposed solution:**
  - A second service command (`reglens monitor loop`) in the same image.
  - Compose with a persistent volume for `data/`, secrets from the environment, graceful shutdown on SIGTERM, and a health file or endpoint for the worker.
  - A hosting cost note; nothing is provisioned without approval.
- **Dependencies:** PR-01.
- **Complexity:** M.
- **Acceptance criteria:** `docker compose up` runs the UI and the worker. Killing the worker mid-run, then restarting, recovers.

## PR-07 Backups are never restored or verified (High) — ADDRESSED in P3: `db backup` (integrity check + manifest), `db verify`, `db restore` (liveness guard, staged swap, old files kept, rollback); corrupt-and-restore test; real DB backup verified and restored into a scratch dir
- **Current:** `db backup` copies the DB. There is no restore, no `PRAGMA integrity_check`, and no backup of Chroma or raw files.
- **Proposed solution:**
  - `db backup --verify`: open the copy, run integrity_check, compare row counts.
  - `db restore --from` into a new path, then swap after the check.
  - Document a backup of `data/raw/archive` and a Chroma rebuild from chunks.
- **Complexity:** S.
- **Acceptance criteria:** a test backs up, corrupts the live DB, restores, and checks counts and integrity.

## PR-08 Limited observability (Medium) — PARTIAL after P2: `reglens health` (exit 0/1/2, JSON) and the UI Monitor & health tab; API `/health` and correlation IDs pending
- **Current:** logs; per-query latency, tokens and cost rows.
- **Proposed solution:**
  - Correlation ID per run and per query.
  - `reglens health`: DB check, last successful poll, backlog, failed sources.
  - A system-health page.
  - API `/health` and `/ready`.
- **Complexity:** M.

## PR-09 Change classification not evaluated (Medium)
- **Current:** `eval/changes.jsonl` is empty; no older versions are stored.
- **Proposed solution:**
  - Add an `unclassified` outcome when no rule applies.
  - A reviewer workflow to approve, correct or reject (corrections exist; approve and reject do not).
  - Users supply the labels. RegLens never generates them.
- **Dependencies:** the user's labels and older RBI versions.
- **Complexity:** M.

## PR-10 p95 latency 15.8 s against a 6 s target (Medium)
- **Current:** dev measurement. There is no breakdown by stage.
- **Proposed solution:**
  - Per-stage timings (retrieve, generate, verify) in the queries table.
  - Measure, then optimise, for example by running verification in parallel or using a smaller verify context.
  - Report p50/p95/p99 from real runs only.
- **Complexity:** M.

## PR-11 SQLite for multi-user writes (Medium)
- **Proposed solution:** keep SQLite for single-host use. All SQL is already in one repository module, so design a PostgreSQL path (repository interface, migrations translated) only when concurrent writers are needed.
- **Complexity:** L.

## PR-12 Amendment linkage missing (Medium)
- **Current:** footnotes are stored, but there are no links between instruments and versions and no supersession.
- **Complexity:** M.

## PR-13 No API (Medium)
- **Current:** `api.py` stub; FastAPI is pinned.
- **Proposed solution:** FastAPI over the same service functions; token auth; rate limit.
- **Complexity:** M.

## PR-14 Applicability, impact and actions (Low until data exists)
Not built. It needs verified entity categories and user-defined workflows. It must never infer legal applicability from keyword similarity.

## PR-15 Audit log is mutable (Medium)
- **Proposed solution:** an append-only hash chain over audit rows (query, label history, monitor checks), with a `verify` command that detects edits.
- **Complexity:** S–M.

## PR-16 Dependency advisories in chromadb 1.5.9 (Medium)
- **Current:** 5 advisories with no fix published; they are documented and ignored in CI.
- **Proposed solution:** re-check at every checkpoint, and keep Chroma embedded with no network exposure.
- **Complexity:** S.
