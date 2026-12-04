# RegLens

Regulatory change intelligence for banking: cited Q&A and change detection over public RBI
documents. Internship MVP (Saksoft). Informational only, verify against the official RBI text.

## Layout

```
src/reglens/        package: config, sources, fetch, parse, chunk, index, retrieve,
                    generate, verify, diff, cli, api, ui, logging_setup, errors
tests/unit, tests/integration, tests/fixtures   pytest (no network; saved HTML fixtures)
eval/               smoke.jsonl, qa.jsonl (dev/held-out), changes.jsonl, *_report.md
data/sources.yaml   committed source list; data/raw|processed|index|cache are git-ignored
docs/               brief, roadmap, architecture, runbook, audit, demo script, final report
```

## Setup (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pip install -e .
copy .env.example .env
```

## Configuration

Settings are loaded by `reglens.config.get_settings()` (pydantic-settings) from environment
variables, then `.env`. Every key is listed in `.env.example`:

| Key | Default | Notes |
|-----|---------|-------|
| `GEMINI_API_KEY` | unset | Secret (`SecretStr`): masked in logs and repr; required only for Gemini calls |
| `LOG_LEVEL` | `INFO` | DEBUG, INFO, WARNING, ERROR or CRITICAL |
| `RANDOM_SEED` | `42` | Integer |
| `DATA_DIR` | `data` | Relative paths resolve against the project root |
| `USER_AGENT` | `RegLens/0.1 (...)` | Sent on every fetch |
| `FETCH_TIMEOUT_S` | `30` | Per-request timeout |
| `FETCH_MAX_ATTEMPTS` | `4` | Total tries per URL (429, 5xx, timeouts, network errors) |
| `FETCH_BACKOFF_S` | `2` | Exponential backoff multiplier |
| `FETCH_MAX_WAIT_S` | `60` | Cap on any single wait, including server `Retry-After` |
| `FETCH_DELAY_S` | `3` | Pause between documents |
| `FETCH_MAX_BYTES` | `30000000` | Download size cap |
| `FETCH_DEADLINE_S` | `300` | Total time allowed for one source (all retries, slow bodies included) |
| `ARCHIVE_WARN_FILES` | `200` | Warn when one document has more archived copies (a page with volatile content) |
| `MONITOR_STALE_AFTER_S` | `3600` | A RUNNING monitor run older than this is treated as interrupted and closed as FAILED by the next run |
| `MONITOR_INTERVAL_S` | `3600` | Seconds between scheduled monitor runs (`monitor loop`; minimum 300) |
| `MONITOR_OUTBOX` | `true` | Append monitor events to `data/monitor/outbox.jsonl` |
| `DB_FILE` | `reglens.db` | SQLite audit store under `DATA_DIR` (ADR-002) |
| `STORE_QUESTION_TEXT` | `false` | Store raw question text; otherwise only the keyed hash |
| `QUESTION_HASH_KEY` | unset | Secret (>= 32 chars) for the HMAC-SHA256 question hash; required to log queries |
| `CHUNK_MAX_CHARS` | `1500` | Longer paragraphs split at sub-clauses, then sentences; never merged |
| `SOURCE_TEXT_MAX_CHARS` | `2000` | Verbatim source text shown per cited paragraph under an answer; longer text is cut and marked |
| `RETRIEVAL_MODE` | `rrf` | `rrf` (ours), `ensemble` (LangChain), `vector`, `bm25` |
| `TOP_K` / `CANDIDATE_K` / `RRF_K` | `5` / `20` / `60` | Paragraphs kept / candidates per retriever / RRF constant |
| `INDEX_ALL_VERSIONS` | `true` | Index every stored version (from `data/processed/versions` snapshots) so `ask --as-of` can search the version in force on a past date |
| `EMBEDDING_MODEL` / `EMBEDDING_DIM` | `gemini-embedding-2` / `768` | Verified in the Gemini docs (ADR-001) |
| `EMBED_REQUESTS_PER_MINUTE` | `90` | Client-side throttle (free tier allows 100/min) |
| `CHAT_MODEL` / `VERIFY_MODEL` | `gemini-3.5-flash-lite` | Answer and claim-verification models |
| `LLM_TIMEOUT_S` / `LLM_MAX_RETRIES` / `CHAT_REQUESTS_PER_MINUTE` | `60` / `5` / `10` | Timeout, retries with backoff, rate limit |
| `MAX_OUTPUT_TOKENS` / `VERIFY_MAX_OUTPUT_TOKENS` | `800` / `600` | Output caps |
| `PRICE_IN_USD_PER_M` / `PRICE_OUT_USD_PER_M` / `USD_TO_INR` | `0.30` / `2.50` / `88` | Paid-tier prices for cost logging |
| `REFUSAL_THRESHOLD` | calibrated | Refuse below this vector relevance; calibrated on dev only (`eval/calibration.json`) |

Invalid values fail at startup with a validation error. Never read `os.environ` directly.

## Fetching sources

`python -m reglens.cli fetch [--doc KYC]` downloads each document in `data/sources.yaml` into
`data/raw/<doc_id>.html` (PDF fallback), then records its SHA-256 in `sources.yaml`. Only
`https` URLs on `rbi.org.in`, `www.rbi.org.in` and `rbidocs.rbi.org.in` are allowed, checked on
every redirect hop. Every attempt is recorded in the `fetch_log` table as `new`, `changed`,
`unchanged` or `failed` (with the error). Exit codes: 0 all fetched, 1 some failed, 2 configuration error.

## Monitoring sources

```powershell
python -m reglens.cli monitor run [--only KYC]   # one pass over the registry
python -m reglens.cli monitor status             # recent runs and each source check
```

A monitor run checks each registry URL:
- **Conditional request:** it sends `If-None-Match` / `If-Modified-Since` from the last successful check, so an unchanged page can answer 304.
- **Comparison:** the content hash is compared with the processed hash (`sha256` in `sources.yaml`, set when the document is fetched for processing). A `new` or `changed` source stays flagged, and is notified on every run, until someone processes it, so a missed notice is not lost.
- **Archive:** every downloaded page is kept write-once in `data/raw/archive/<doc_id>/<sha256>.<ext>`.
- **Record:** each check is stored in `monitor_checks` as `new` (never processed), `changed`, `unchanged`, `not_modified` or `failed`, with the URL, HTTP status, old and new hashes and the error.
- **Run state:** the run is stored in `monitor_runs` as RUNNING, then SUCCEEDED, PARTIAL, FAILED or CANCELLED. It records a heartbeat after each source.
- **One run at a time:** a second concurrent run is refused. A RUNNING run with no heartbeat for `MONITOR_STALE_AFTER_S` is closed as FAILED ("interrupted") by the next run.
- **Notices:** new, changed and failed sources are logged as warnings.

Monitoring only detects and records. It never overwrites `data/raw/<doc_id>.*`, the registry or stored versions, so repeated polling cannot create duplicate versions. To process a detected change, update `last_amended` in `sources.yaml` (from the RBI text), then run `fetch`, `parse`, `db load` and `index`.

A version date can hold only one content. If different content arrives under a date that is already stored, `db load` reports `NEEDS REVIEW` and changes nothing: confirm the date first.

### Continuous monitoring and health

```powershell
python -m reglens.cli monitor loop                 # worker: a run every MONITOR_INTERVAL_S
python -m reglens.cli health [--json] [--require-worker]
```

The worker:
- runs with no browser session and should be kept up by a supervisor (Docker restart policy, systemd or Task Scheduler);
- stops gracefully on SIGTERM, SIGINT (Ctrl+C) or, on Windows, Ctrl+Break, between two sources, closing the run as CANCELLED;
- skips a tick while another run is active;
- logs a failed run and carries on with the next tick;
- writes its state (with a heartbeat after every source) to `data/monitor/worker.json`;
- never calls the model: it needs no `GEMINI_API_KEY`.

New, changed and failed sources are also appended to `data/monitor/outbox.jsonl` for a future email or webhook sender. No sender is configured. Each event is written in one append and flushed to disk, and the file is owner-only. Past 5 MB the outbox is renamed to `outbox-<UTC time>.jsonl`. Rotated files are kept, never deleted.

`health` checks:
- database integrity and schema version;
- the last successful monitor run, which is overdue after 2 intervals;
- failing sources;
- the review backlog (new or changed documents not yet processed);
- worker liveness and the index.

It exits 0 when ok, 1 on a warning and 2 on a failure. The UI's **Monitor & health** tab shows the same data.

## Parsing

`python -m reglens.cli parse [--doc KYC]` turns `data/raw/<doc_id>.html` (or `.pdf`) into
`data/processed/<doc_id>.jsonl`, one citable paragraph per line, plus `<doc_id>.report.json`.

- `para_id` follows RBI numbering, for example `5(1)(iv)(a)`. Unnumbered text after a heading
  gets `CH<chapter>-<n>` (`INTRO-<n>` in the introduction). Unnumbered text inside a paragraph,
  such as an Explanation or a proviso, is merged into that paragraph.
- When RBI repeats a number, the second occurrence gets a `#2` suffix and is listed under
  `duplicate_ids` in the report.
- Amendment footnotes become `amendment_refs`: action, effective date, amending instrument and
  its date.
- `scope_chapter` in `sources.yaml` limits a document to one chapter (CB_CREDIT: Chapter III,
  Digital Lending).
- The report counts every block (headings, numbered, merged, footnotes, table of contents,
  out of scope, empty, unparsed), so nothing is dropped silently. It is also stored in the
  `parse_reports` table.
- Optional registry fields: `doc_type` (`master_direction`, `master_circular`, `circular`,
  `notification`) and `effective_date`. Set `effective_date` only when the RBI text states it;
  it is never inferred and stays empty otherwise.

## Database

`python -m reglens.cli db migrate` creates or upgrades `data/reglens.db` (safe to re-run);
`python -m reglens.cli db status` shows the schema version, row counts and, per document, the last
fetch outcome, whether the raw file is present, the last parse report and the loaded versions.
`python -m reglens.cli db load` stores each version with its publication date (the "updated as on"
date), effective date (registry only), source URL, every paragraph's text and its amendment footnotes
(instrument, instrument date, effective date, exactly as stated). On a database created before
schema 3 it fills the missing text and footnotes, and only where the stored text hash matches.
`python -m reglens.cli db show --last 5` lists recent queries and eval runs (never the question text).
Every answer is logged by `reglens.audit` as one `queries` row plus its `query_citations`, in one
transaction, together with one structured `query_logged` log line; a failed generation writes one
`status=error` row only. The question is stored as an HMAC-SHA256 digest keyed by `QUESTION_HASH_KEY`;
its text is stored only when `STORE_QUESTION_TEXT=true`. Each row carries a `config_hash` of all
non-secret settings.
Schema: `src/reglens/db/schema.sql`; all SQL lives in `src/reglens/db/repository.py`.

## Index, ask, verify

```powershell
python -m reglens.cli index                       # chunk + embed (cached) + Chroma/BM25
python -m reglens.cli search "high risk KYC updation" --mode rrf
python -m reglens.cli ask "How often must high-risk customers' KYC be updated?"
python -m reglens.cli verify "..."                # also prints each claim's verdict
streamlit run src/reglens/ui.py                   # UI: ask + change report
```

Every answer cites `[DOC_ID §para_id]` or says "Not covered in the indexed RBI documents." (with the
closest paragraphs), shows the version date and "Informational only, verify against the official RBI
text", and is logged to SQLite. Unsupported claims are removed by a separate verifier prompt.

An answer is shown in two parts: the **AI summary** (labelled as an interpretation) and, for each
citation, the **verbatim source text** of that paragraph as stored for the exact indexed version, with
the document title, type and reference, the version and publication date, amendment footnotes, and
effective dates only where the source states them (registry or footnote; otherwise "not stated in the
indexed source"). If the stored paragraph is missing or does not contain the retrieved text, the
retrieved index text is shown instead and marked "may be partial".

### Asking as of a past date

```powershell
python -m reglens.cli ask "How often must high-risk customers' KYC be updated?" --as-of 2024-01-01
```

How an as-of question works:
- **Which versions are searched.** `reglens index` indexes every stored version of each document: the current parse, plus older versions from `data/processed/versions/` (`INDEX_ALL_VERSIONS`). An as-of question then searches, per document, only the latest version dated on or before that date.
- **What the answer says.** It starts with "As of <date>: searched KYC version <date>, ..." and names any document that had no stored version yet.
- **What is logged.** The query row stores the as-of date, and each citation stores the version it was cited from.
- **Without `--as-of`.** Only the latest version of each document is searched, as before.
- **Effective dates.** An effective date the source states (registry or amendment footnote) that falls after the as-of date (or after today) is labelled "not yet in force on <date>".

Limits:
- A version's date is the registry's `last_amended` date. It is the date that version took effect only if the registry entry is right. Effective dates are shown only where RBI states them.
- Only one version of each document is stored so far. A question about a date before that version therefore finds no document in force and is refused.
- An as-of date in the future is rejected.
- When several versions are indexed, the `ensemble` mode cannot filter them and falls back to `rrf`, with a warning.
- A version is searched from its version date on, even if RBI states a later effective date for some of its text. That text is labelled "not yet in force on <date>" next to the citation.

## Evaluation

`eval/qa.jsonl` holds 72 questions (60 answerable, 12 not covered), split dev / held-out.
`reglens eval --stage retrieval` compares retrieval modes; `--stage calibrate` sets the refusal threshold
from dev only; `--stage full` runs answers + verification. The held-out split is locked until the
questions are approved (`--approved-heldout`). Reports: `eval/*.md`.

Metrics: targets (hit@5, refusal accuracy, faithfulness, p95 latency, cost) plus diagnostics with
no target: MRR, precision@5, recall@5, nDCG@5 (binary relevance, sub-clauses count), citation
precision and completeness (final, verified citations of answered answerable questions) and the
unsupported-claim rate. `eval/adversarial.jsonl` holds 16 robustness probes (prompt injection,
out of scope, fabricated references, false premises, historical versions) scored by rules, not
by a model; `reglens eval --stage adversarial --approved-adversarial` runs them once approved.

## Versions and change report

`reglens db load` registers parsed documents as versions; `reglens diff --doc KYC --old 2024-01-01
--new 2025-12-31` aligns the versions in force on two dates (deterministic). Add `--classify` for
rule-based change types (added, removed, modified, tightened, relaxed, renumbered, replaced,
clarification, formatting, effective-date change), each with its evidence (for example "duration
1825 -> 3650 days, higher is stricter"), a substantive flag and a confidence that is rule strength,
not a probability; effective dates come only from amendment footnotes. `--save` stores them once per
version pair. `reglens changes list --doc KYC`, `changes label --id N --type relaxed --reviewer NAME
[--note ...]` (human correction; the machine suggestion is kept) and `changes history --id N`.
Accuracy is unmeasured until pairs are labelled in `eval/changes.jsonl`; then run
`reglens eval --stage changes`. Not implemented: document-level supersession, LLM classification.

## Docker

`docker compose up -d --build` starts two services from one image (non-root, pinned base image, no data or secrets in it):
- `ui`: Streamlit, published on 127.0.0.1:8501.
- `worker`: `monitor loop`. It has a health check, a restart policy, and a 330 s stop grace period, so the source being checked can finish. It runs with no API key and a read-only root filesystem.

Both services drop all Linux capabilities and set no-new-privileges, a process limit and a 2 GB memory limit.

`./data` is bind-mounted. On Linux, run `chown -R 10001 data` once. Secrets come from `.env`.

The UI has no login: keep it on localhost or behind an authenticating proxy. Each session is capped at 30 questions.

Single container: `docker build -t reglens .` then `docker run -p 127.0.0.1:8501:8501 -v ${PWD}/data:/app/data --env-file .env reglens`.

The compose file is validated in CI (`docker compose config`). It has not been run end to end on a server.

## Common commands

```powershell
python -m reglens.cli # run (subcommands from Phase 1)
pytest -q            # tests
pytest -q --cov      # tests + coverage
ruff check .         # lint
ruff format .        # format
pip-audit -r requirements.txt  # dependency audit
python -m reglens.cli db backup --to backups/reglens.db   # checked copy + manifest
python -m reglens.cli db verify --from backups/reglens.db
python -m reglens.cli db restore --from backups/reglens.db  # old files kept in data/pre-restore/
```

Backup, verify and restore are described in [docs/RUNBOOK.md](docs/RUNBOOK.md).
