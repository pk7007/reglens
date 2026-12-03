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
| `DB_FILE` | `reglens.db` | SQLite audit store under `DATA_DIR` (ADR-002) |
| `STORE_QUESTION_TEXT` | `false` | Store raw question text; otherwise only the keyed hash |
| `QUESTION_HASH_KEY` | unset | Secret (>= 32 chars) for the HMAC-SHA256 question hash; required to log queries |

Invalid values fail at startup with a validation error. Never read `os.environ` directly.

## Fetching sources

`python -m reglens.cli fetch [--doc KYC]` downloads each document in `data/sources.yaml` into
`data/raw/<doc_id>.html` (PDF fallback), then records its SHA-256 in `sources.yaml`. Only
`https` URLs on `rbi.org.in`, `www.rbi.org.in` and `rbidocs.rbi.org.in` are allowed, checked on
every redirect hop. Exit codes: 0 all fetched, 1 some failed, 2 configuration error.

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
  out of scope, empty, unparsed), so nothing is dropped silently.

## Database

`python -m reglens.cli db migrate` creates or upgrades `data/reglens.db` (safe to re-run);
`python -m reglens.cli db status` shows the schema version and row counts without writing.
`python -m reglens.cli db show --last 5` lists recent queries and eval runs (never the question text).
Every answer is logged by `reglens.audit` as one `queries` row plus its `query_citations`, in one
transaction, together with one structured `query_logged` log line; a failed generation writes one
`status=error` row only. The question is stored as an HMAC-SHA256 digest keyed by `QUESTION_HASH_KEY`;
its text is stored only when `STORE_QUESTION_TEXT=true`. Each row carries a `config_hash` of all
non-secret settings.
Schema: `src/reglens/db/schema.sql`; all SQL lives in `src/reglens/db/repository.py`.

## Common commands

```powershell
python -m reglens.cli # run (subcommands from Phase 1)
pytest -q            # tests
pytest -q --cov      # tests + coverage
ruff check .         # lint
ruff format .        # format
pip-audit -r requirements.txt  # dependency audit
```
