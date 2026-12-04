# RegLens: Comprehensive baseline audit (Phase 0)

Date: 2026-12-04. Commit audited: `83ffdbf` (main). Method: read every module in `src/reglens/`,
the schema, tests, eval files, CI and Dockerfile; re-ran the checks below. Nothing here is taken
from the README alone.

| Check (run 2026-12-04) | Result |
|---|---|
| `pytest -q --cov=reglens` | 217 passed, 91% line+branch coverage |
| `ruff check` / `ruff format --check` | clean |
| `pip-audit -r requirements.txt` (4 documented chromadb-server ignores, see AUDIT.md) | no other known vulnerabilities |
| `reglens db status` | schema v2; 3 documents, 3 versions, 961 paragraphs, 38 queries, 11 eval runs, 0 change records |
| GitHub Actions (run 47093727666) | test + docker jobs green |
| Live `ask` / held-out eval | **UNVERIFIED today**: Gemini free-tier daily embed quota (1000/day) exhausted on 2026-12-03 |

Status labels: IMPLEMENTED, PARTIAL, MISSING, BROKEN, UNVERIFIED.

## A. Current architecture and execution flow

```mermaid
flowchart LR
  Y[data/sources.yaml] --> S[sources.py\nregistry + RBI allowlist]
  S --> F[fetch.py\nhttpx, per-hop allowlist,\nsize cap, retries]
  F --> R[(data/raw)]
  R --> P[parse.py\nHTML / PDF fallback,\nparagraph ids, footnotes,\namendment refs, ParseReport]
  P --> J[(data/processed/*.jsonl)]
  J --> V[versions.py\nregister_version] --> DB[(SQLite\nrepository.py)]
  J --> C[chunk.py] --> E[embed.py\nGemini + cache] --> I[retrieve.py\nChroma + BM25 + RRF]
  Q[question] --> I --> G[generate.py\nrefusal gate, citations] --> VF[verify.py\nLLM claim check]
  VF --> AU[audit.py] --> DB
  DB --> UI[ui.py Streamlit / cli.py]
  V --> AL[align.py\ndeterministic version alignment]
```

| Stage | Module | Status | How | Tests | Main failure modes / assumptions |
|---|---|---|---|---|---|
| Source registry | `sources.py`, `models.SourceDoc` | PARTIAL | YAML list; pydantic validation; https RBI host allowlist; sha256 written after fetch | `test_sources.py` | No doc_type, no effective date, no fetch status history, no "approved" flag separate from presence in file |
| Fetching | `fetch.py` | IMPLEMENTED | httpx with per-redirect host check, size cap, content-type validation, tenacity retries honouring Retry-After, HTML first then PDF | `test_fetch.py` (mocked) | Fetch outcomes only logged, not stored; changed/missing sources not reported as such |
| Parsing | `parse.py` | IMPLEMENTED (HTML) / PARTIAL (PDF) | BeautifulSoup structure parser: chapters, numbered paragraph ids, tables as blocks, footnotes, amendment footnotes -> `AmendmentRef` (action, instrument, effective date); `ParseReport` counts | `test_parse.py` (fixtures) | PDF path is best-effort, no OCR; `ParseReport` only logged, never persisted; 15 duplicate ids in CIC §41 reported, kept as `#2` |
| Version store | `versions.py`, `repository.py` | PARTIAL | Version per (doc, content hash); JSONL snapshot per version; `as_of` lookup; `mark_latest_current` | `test_versions.py`, `test_repository.py` | DB stores paragraph text hash only (text lives in JSONL); amendment refs, publication vs effective date, amending instrument, supersession not stored; only one (current) version per document loaded |
| Chunking | `chunk.py` | IMPLEMENTED | Paragraph-level chunks, split by sub-clause/sentence/word at 1500 chars; id `DOC:para:part` | `test_chunk.py` | — |
| Embedding | `embed.py` | IMPLEMENTED | `gemini-embedding-2` via LangChain, content-hash cache (doc + query stores), sliding-window throttle, transient-error retries | indirect + unit | Free-tier daily quota stops all live work (observed) |
| Retrieval | `retrieve.py` | IMPLEMENTED | Chroma cosine + BM25, own weighted RRF (default), LangChain ensemble for parity; dedupe by paragraph; incremental sync by content hash | `test_retrieve.py` | No metadata filter (doc / version / date), no rerank, no historical-version retrieval |
| Answer generation | `generate.py` | IMPLEMENTED | Refusal gate on best vector relevance (0.6865, dev-calibrated); numbered context; system prompt forbids following instructions in context; cited ids validated against retrieved set; cost/tokens logged | `test_generate.py` (fake LLM) | Answer shows version date but not publication/effective date, title, or supporting source text |
| Verification | `verify.py` | IMPLEMENTED | Separate LLM prompt, per-claim JSON verdicts (pydantic); unsupported claims removed; invalid verifier output -> unverified + flagged | `test_generate.py` | Same model family judges itself: not independent proof; no contradiction detection |
| Audit log | `audit.py`, `privacy.py` | IMPLEMENTED | One row per ask (ok or error), HMAC question digest, citations with verified flag, fail-open storage, eval_runs with config hash | `test_audit.py` | Rows are not tamper-evident (no hash chain) |
| Change detection | `align.py`, `versions.diff` | PARTIAL | Deterministic alignment: exact, same id, split, merge, moved, added/removed | `test_align.py` | No classification (tightened/relaxed...), no formatting-vs-substantive distinction, no labelled data; `change_records` table unused |
| Evaluation | `evaluate.py`, `eval_run.py` | PARTIAL | 72 questions (dev 30 / held-out 42), hit@5, refusal accuracy, faithfulness, p95 latency, cost; dev-only calibration; held-out lock | `test_evaluate.py` | Questions developer-written (lexical bias risk); no MRR/nDCG/citation precision; held-out never completed |
| CLI | `cli.py` | IMPLEMENTED | fetch, parse, db, index, search, ask, verify, diff, eval | `test_cli.py` | — |
| UI | `ui.py` | IMPLEMENTED (minimal) | Streamlit: Ask tab, Change report tab; markdown escaping; per-session cap | `test_ui.py` + one live run 2026-12-03 | No login; no document library, no side-by-side diff text |
| API | `api.py` | MISSING | Docstring stub only | — | — |
| Delivery | `Dockerfile`, CI | IMPLEMENTED | Pinned digest, non-root, healthcheck; CI lint/test/cov/migration/pip-audit/docker smoke; actions pinned by SHA | CI green | No resource limits documented; no volume backup procedure beyond `db backup` |

## B. Feature-by-feature status (master-prompt capabilities)

| # | Capability | Status | Evidence / gap |
|---|---|---|---|
| 1 | Discover and monitor official RBI documents | PARTIAL | Allowlisted registry + fetch; no monitoring of changes or failures over time |
| 2 | Search and understand requirements | IMPLEMENTED | `reglens search`, hybrid retrieval, dev hit@5 1.00 (dev only) |
| 3 | Evidence-backed Q&A | IMPLEMENTED | Cited answers, refusal, verification; held-out UNVERIFIED |
| 4 | Trace answer to exact source and paragraph | IMPLEMENTED | `[DOC §para]` + URL + version date; paragraph text not in DB |
| 5 | Understand amendments | PARTIAL | Amendment footnotes parsed (18 refs, 17 with instrument + effective date) but not stored or shown |
| 6 | Compare historical vs current | PARTIAL | Alignment works; only one version per document loaded, so no real comparison yet |
| 7 | Affected entity types (applicability) | MISSING | — |
| 8 | Operational / compliance impact | MISSING | — |
| 9 | Compliance action tracking | MISSING | — |
| 10 | Traceable audit history | IMPLEMENTED | queries / query_citations / eval_runs |

## C. Critical defects and risks
No BROKEN component found. Highest risks, in order:
1. **Held-out quality unknown.** All metrics are dev-only on developer-written questions.
2. **Provenance lost at load.** Amendment instruments and effective dates are parsed, then dropped;
   publication date and effective date are not distinguished in the DB; paragraph text is only in
   JSONL files, so a lost `data/processed` breaks citation text recovery.
3. **Parse quality invisible after the run.** `ParseReport` is logged, not stored.
4. **Single-version corpus.** Change intelligence cannot be demonstrated without older versions.
5. **Free-tier quota** (1000 embeds/day) blocks evaluation and demos; no offline fallback.
6. **p95 latency 15.8 s** vs < 6 s target (two sequential LLM calls).
7. **No authentication** on the UI: safe only on localhost (documented); must not be exposed.

## D. Missing capabilities
Applicability engine, impact mapping, action workflow, API, change classification + human
correction history, historical-version retrieval / as-of Q&A, metadata filtering, retrieval metrics
beyond hit@5, citation precision/completeness, adversarial and historical eval sets, fetch/parse
monitoring, tamper-evident audit log, OCR.

## E. Redundant or unnecessarily complex components
- `EnsembleRetriever` mode duplicates own RRF (identical dev results); keep only as parity check.
- `docs/` has overlapping status files (AUDIT, FINAL_REPORT, HANDOFF, SOP_RESUME, ROADMAP);
  acceptable but should point to one source of truth for status (ROADMAP Progress Log).
- `api.py` stub: either implement (C5) or delete; harmless now.
- Nothing else is over-engineered: no unused dependency found.

## F. Security assessment
| Area | Status | Notes |
|---|---|---|
| Secrets | OK | `.env` git-ignored; SecretStr; masked in logs; no key in repo (fake test key only) |
| SSRF / URL handling | OK | https + RBI host allowlist checked on every redirect hop; size cap |
| Input validation | OK | Question 3-1000 chars; doc ids / para ids pattern-checked; dates typed |
| Prompt injection | PARTIAL | System prompt rule + citation validation + verifier; no injection test set |
| SQL injection | OK | Parameterised SQL only in `db/repository.py` |
| Output rendering | OK | UI escapes model markdown |
| AuthN / AuthZ / sessions | MISSING | No login; localhost-only binding documented; per-session question cap only |
| Audit-log integrity | PARTIAL | Append-only by convention, not tamper-evident |
| Dependencies | OK with exception | 4 chromadb-server advisories ignored, unreachable code path, guard test |
| Container | OK | Pinned digest, non-root uid 10001, no data baked in, healthcheck |
| Rate limiting | PARTIAL | LLM client-side limiter; UI per-session cap; no per-IP limit |
| Backup / recovery | PARTIAL | `db backup` (SQLite backup API, 0600); no documented restore drill |

## G. Evaluation quality assessment
- Strengths: dev/held-out split with hashes and leakage check, dev-only calibration, held-out lock,
  errors counted as failures, unverified claims counted as unsupported, eval runs logged with config hash.
- Weaknesses: 72 questions written by the developer using BM25 lookups (optimistic hit@5); only
  hit@5 for retrieval; faithfulness judged by the same model family; no citation precision /
  completeness; no adversarial, historical-version or contradiction cases; held-out not yet run;
  change-detection evaluation impossible without user labels.

## H. Recommended target architecture
See `docs/TARGET_ARCHITECTURE.md`. Keep the stack; add provenance-rich storage first, then
evaluation depth, change intelligence, API, UI modules, and only then applicability / impact / actions.

## I. Prioritised enhancement roadmap
See `docs/ENHANCEMENT_ROADMAP.md` (checkpoints C1-C8) and `docs/IMPLEMENTATION_GAP_ANALYSIS.md`.

## J. Files for the first implementation checkpoint (C1: regulatory data foundation)
`src/reglens/db/schema.sql` (migration 3), `src/reglens/db/records.py`, `src/reglens/db/repository.py`,
`src/reglens/models.py` (SourceDoc doc_type / effective_date), `src/reglens/versions.py`,
`src/reglens/fetch.py` (fetch log), `src/reglens/cli.py` (parse report storage, `db status`,
`sources check`), tests in `tests/unit/test_repository.py`, `test_versions.py`, `test_fetch.py`,
`test_cli.py`, docs README / ARCHITECTURE / ROADMAP.
