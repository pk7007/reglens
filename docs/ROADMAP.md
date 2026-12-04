# RegLens Roadmap (tick tasks as done)
Phases run in order. Stop at each phase's "Done when" and wait for the user's "ok".
Targets (held-out split only): hit@5 >= 90% | faithfulness >= 95% | refusal accuracy >= 90% | change recall >= 90%, precision >= 85% | p95 latency < 6 s | cost < Rs 1/query.

## Phase 0: Foundation
- [x] P0.1 Layout, config files, .gitignore, pyproject (ruff, pytest, coverage). AC: every path in the agreed structure exists; `ruff check --quiet .` and `pytest -q` pass.
- [x] P0.2 Install approval: pinned package list shown and approved; installed; requirements*.txt pinned. AC: `pip check` clean; pins match `pip freeze`.
- [x] P0.3 VS Code extensions (python, pylance, ruff, GitHub PRs) installed after approval. AC: `code --list-extensions` shows all four.
- [x] P0.4 CLAUDE.md (< 60 lines) and this roadmap. AC: line count shown.
Done when: ruff and pytest pass on the skeleton; git status clean apart from intended files; commit `feat: scaffold` pushed with no secrets.

## Phase 1: Sources and parsing
- [x] P1.1 Find current in-force versions of the 3 RBI documents; record issue and amendment dates. AC: URLs shown to the user and confirmed before fetching. If rbi.org.in blocks automated access, stop and ask for a manual download into data/raw_manual/.
- [x] P1.2 data/sources.yaml: doc_id, title, url, format, issue_date, last_amended, sha256. AC: pydantic-validated by sources.py; unit tests.
- [x] P1.3 Polite fetch (delay, user-agent, timeouts, retries with backoff) into data/raw/. AC: tests with mocked HTTP for 200, 429, 5xx and timeout; sha256 recorded.
- [x] P1.4 Structure-aware parser: paragraphs with numbering hierarchy, heading_path, footnotes, amendment_refs, source_url, version_date; unparsed items logged; output data/processed/<doc_id>.jsonl. AC: fixture tests for numbering, heading path, amendment refs; no network.
Done when: parse report shows paragraph counts per document and zero silent drops; tests pass; user has reviewed 3 sample records per document.

## Phase 2: Storage (was Track D: D0-D2)
- [x] P2.1 ADR-002 (SQLite relational, ChromaDB vectors, JSONL paragraphs, PostgreSQL production path).
- [x] P2.2 schema.sql numbered migrations + schema_version; 7 tables; repository.py the only SQL module; parameterised; FK on, WAL, rollback. AC: migrations idempotent; FK violation rejected; failed write rolls back.
- [x] P2.3 Audit log (D2): one queries row + citations per ask in one transaction; error row on failure; eval_runs with config hash.
- [x] P2.4 Light audit (ruff, pytest, bare excepts, SQL outside repository, secrets in tracked files, real API calls in tests). Findings below.
Done when: migrations idempotent and tests pass; light audit has no open Critical/High.

## Phase 3: Chunking, indexing and hybrid retrieval (was L1-L2)
- [x] P3.1 docs/ADR-001-langchain.md: what LangChain replaces and what stays custom.
- [x] P3.2 LangChain APIs verified (Context7/vendor docs); pins shown (installed and approved in D0).
- [x] P3.3 chunk.py: paragraph kept whole where possible; long paragraphs split at sub-clauses; never merged across sections; heading-path prefix; Chunk(chunk_id, doc_id, para_id, heading_path, text, content_hash). AC: fixture spanning two sections.
- [x] P3.4 Embeddings (langchain-google-genai, model in config) behind a content-hash cache in data/cache. AC: fake-embedding test proves cache hits skip the API.
- [x] P3.5 Chroma (data/index) + BM25 over the same Documents (metadata doc_id, para_id, heading_path, source_url, version_date).
- [x] P3.6 rrf() as a tested function; vector vs keyword vs RRF vs LangChain EnsembleRetriever on 3 queries; choice in config with justification.
Done when: chunk counts, sample chunks and the retrieval comparison are reported; tests pass.

## Phase 4: Cited answers, verification and refusal (was L3)
- [x] P4.1 Answer chain (LangChain): numbered context blocks, [DOC_ID §para_id] citations, refusal otherwise; timeout, retries/backoff, max_output_tokens from config; tokens/cost from usage_metadata.
- [x] P4.2 Refusal threshold in config, calibrated on the DEV split only; threshold, curve and dev split hash saved. Refusal text + closest paragraphs.
- [x] P4.3 Citation validation: cited ids must be in the retrieved set; invalid ones dropped and logged.
- [x] P4.4 verify.py: separate prompt; claim split; each claim checked against its cited text; unsupported claims removed or flagged; faithfulness rate.
- [x] P4.5 Every query logged via audit.audited(). Fake-LLM tests: grounded, refusal, invalid citation dropped, unsupported claim removed.
- [x] P4.6 CLI: fetch | parse | index | ask | verify.
- [x] P4.7 Light audit (folded into P8.1; local CI replication, greps, pip-audit).
Done when: 5 demo questions (1 refusal) run and logged; threshold calibration reported.

## Phase 5: Evaluation (BLOCKED FOR USER INPUT: question approval)
- [ ] P5.1 eval/qa.jsonl: 60+ questions (50 answerable with doc_id, para_id, reference answer; 10+ not covered); dev ~40% / held-out ~60%. AC: user approves before held-out runs.
- [x] P5.2 Runner, metrics, leakage check, report template; tested on dev; eval_runs rows with config hash.
- [ ] P5.3 Held-out run (after approval only) -> eval/qa_report.md: each target met/missed, 5 worst failures diagnosed, leakage check.
- [x] P5.4 Parity (option b): custom RRF vs LangChain ensemble on the same Documents; eval/parity_report.md.
Done when: eval/qa_report.md marks every target met or missed and shows the leakage check.

## Phase 6: Change detection (BLOCKED FOR USER INPUT: user labels eval/changes.jsonl)
- [x] P6.1 Version store: several versions per document, queryable as of a date.
- [x] P6.2 align.py: deterministic alignment (ids first, then text similarity); tests for renumbering, deletion, split.
- [ ] P6.3 Classification with pydantic-validated output; invalid output -> "unclassified". (After labels exist.)
- [ ] P6.4 CLI diff; eval/changes_report.md with precision/recall and every miss explained.
Done when: the change report exists and every miss is explained.

## Phase 7: Product and delivery
- [x] P7.1 Streamlit UI: ask (citations, version dates) and change report; same functions as the CLI; run once with a sample question.
- [ ] P7.2 FastAPI /ask and /diff (only if time allows).
- [x] P7.3 Dockerfile (non-root, pinned base, no data baked in), .dockerignore.
- [x] P7.4 CI: ruff, pytest, pip-audit, migration check on a fresh database.
- [x] P7.5 docs/DEMO_SCRIPT.md (no GCP billing project known).
Done when: clean clone builds the image, UI answer shown with citations, CI green.

## Phase 8: Audit and final report
- [x] P8.1 Full audit -> docs/AUDIT.md (scorecard, top 10 findings, verdict); fix Critical/High; max 3 loops.
- [x] P8.2 docs/FINAL_REPORT.md: problem, architecture, metrics vs targets (incl. misses), limitations, disclaimer, next steps.
Done when: score reported with caps and evidence.

## Pending user input
- Eval questions APPROVED by user 2026-12-03 (eval/qa.jsonl as committed); held-out run unlocked, not yet run.
- Label 15-20 amendment pairs in eval/changes.jsonl (Phase 6); older document versions must be sourced first.

## Progress Log
(task id | date | gate score | key metrics | notes)
- P6.1 (was P1.1) | 2026-12-03 | 10/10 | 16 tests pass (14 config), ruff clean | pydantic-settings Settings + get_settings(); SecretStr key masked in logs/repr/dump/ValidationError; app.py migrated
- P0.1-P0.4 | 2026-12-03 | n/a (phase gate) | 16 tests pass, 100% cov on skeleton, ruff clean, pip check clean, CLAUDE.md 41 lines | pip-audit: 5 open chromadb 1.5.9 vulns (no fix; see docs/AUDIT.md); tenacity pinned 9.1.4 (9.2.1 conflicts with google-genai 3.7.0)
- P1.1 | 2026-12-03 | n/a (research) | URLs confirmed by user | KYC (id=13141), CB_CREDIT Ch. III digital lending (id=13156), CIC (id=12926); all 2025 consolidated directions; rbi.org.in served pages to automated fetch
- P1.2 | 2026-12-03 | 10/10 | 34 tests pass, ruff clean | SourceDoc/SourcesFile pydantic models; https-only RBI host allowlist (no userinfo/ports); atomic sha256 update; reviewer: 0 critical/high
- P1.3 | 2026-12-03 | 10/10 | 58 tests pass (cov 95%), ruff clean; real fetch: KYC 461 KB, CB_CREDIT 829 KB, CIC 265 KB, all HTML, 0 failures | per-hop RBI allowlist, size cap, Retry-After honoured; reviewers: 1 high (batch abort on OSError) fixed
- P1.4 | 2026-12-03 | 10/10 | 90 tests pass, ruff clean; KYC 569 / CB_CREDIT 111 (Ch. III) / CIC 281 paragraphs; unparsed 0, empty 0, unresolved footnote refs 0 | 15 duplicate ids, all in CIC §41 (source numbering restarts in illustrations; kept as #2); reviewers: 1 crash (security) + 1 high fixed; "(a)"-restart nesting left as reported duplicate by design
- D1 | 2026-12-03 | 10/10 | 128 tests pass (repository 93% cov), ruff clean; migrations applied twice on data/reglens.db (1 then 0) | schema v1 approved; HMAC-SHA256 question hash (QUESTION_HASH_KEY); reviewers: 0 critical/high, 7 medium fixed
- D2 | 2026-12-03 | 10/10 | 147 tests pass, ruff clean; migration 2 applied to data/reglens.db; sample query + eval run written and read back via `db show` | audit.py (log_answer/log_failure/audited/record_eval_run), HMAC key generated locally in .env (git-ignored); reviewers: 2 high (error masking, lost answer on DB error) fixed with fail-open; mediums fixed (asked_at, citation id patterns, error-row validator, secret fields derived)
- P3-P7 | 2026-12-03 | 9/10 (docs gate partial) | 216 tests pass, 91% cov, ruff clean, pip-audit clean with 4 documented chromadb-server ignores; index 966 chunks (KYC 573, CB_CREDIT 112, CIC 281); DEV only (n=30): hit@5 1.00 (vector 1.00, bm25 0.88, rrf 1.00, ensemble 1.00), refusal acc 1.00, faithfulness 0.97, p95 latency 15.8 s (MISSED < 6 s), cost Rs 0.05/query | refusal threshold 0.6865 calibrated on dev (eval/calibration.json); RRF kept as default (ties ensemble, deterministic, tested); reviewers: 3 high (stale vectors, verifier fail-open, calibration margin) fixed; held-out LOCKED pending user approval of eval/qa.jsonl; change classification BLOCKED on user labels + older versions; Docker build and GitHub CI green unverified (no Docker locally, private repo); UI run with a live question pending
- P5.4, P7.1, P8 | 2026-12-03 | 9/10 | 217 tests pass, 91% cov, ruff clean, pip-audit clean (4 documented ignores); parity: rrf 1.00 = ensemble 1.00 dev hit@5, identical demo top-5; db load: 3 versions / 961 paragraphs, idempotent on rerun; live UI (streamlit on 127.0.0.1, health ok): cited [KYC §42(1)] version 2026-11-27, claim supported, 5.4 s, Rs 0.059 | eval/retrieval_comparison.md + eval/parity_report.md written; AUDIT.md scorecard + top 10 (no critical/high open); FINAL_REPORT.md; p95 latency 15.8 s still MISSED; Docker/CI unverified; held-out + change labels still blocked on user
- P7.3/P7.4 | 2026-12-03 | verified | GitHub Actions run 47093727666 on 73a69e6: jobs test (lint, pytest+cov, migration, pip-audit) and docker (build, non-root, CLI, UI import) both success | repo made public by user; verified via GitHub REST API
- C0-C1 (master prompt) | 2026-12-04 | 9/10 (not committed yet) | 233 tests pass, 92% cov, ruff clean; python + security review: 0 critical/high, 5 medium + 2 low fixed (hash-gated amendment backfill, loaded_at not faked, repeated footnote ids logged, error text single-line, doc_id validated, typed CLI helpers, tests for storage-failure, v2 status, parse report) | Phase 0 docs (COMPREHENSIVE_AUDIT, IMPLEMENTATION_GAP_ANALYSIS, TARGET_ARCHITECTURE, ENHANCEMENT_ROADMAP); migration 3 provenance (doc_type, ref, publication/effective date, source URL, paragraph text, paragraph_amendments, fetch_log, parse_reports); real data on a backup copy: 961/961 paragraph texts backfilled, 18 amendment footnotes stored, effective dates left empty (none stated in registry); test isolation fix (CLI tests used the real data dir; only the additive migration reached data/reglens.db, no rows written)
- C2 (master prompt) | 2026-12-04 | 9/10 (not committed yet) | 249 tests pass, 92% cov; review: 2 high (forbidden-text false positive on refusals, refusal with citations) + 4 medium fixed, ruff clean; dev retrieval (n=30): hit@5 vector 1.00 / bm25 0.88 / rrf 1.00 / ensemble 1.00; MRR 0.980 / 0.787 / 0.878 / 0.918; nDCG@5 0.985 / 0.811 / 0.908 / 0.938 | ranking + citation metrics, unsupported-claim rate, 16-case adversarial set (rule-scored, gated by --approved-adversarial, not yet run); CORRECTION: RRF does not tie the ensemble on ranking (parity_report.md updated); default mode left as rrf pending a decision (threshold would need dev re-calibration); held-out still blocked by the daily embed quota
- C2 fix | 2026-12-04 | n/a | 253 tests pass, 92% cov, ruff clean | held-out + adversarial attempts at 11:48 IST hit the Gemini free-tier DAILY quota; the SDK error was untyped and crashed the runner. Added QuotaExhaustedError: daily-quota 429s are detected through the exception chain, never retried, raised from embed and chat paths, and abort run_full / run_adversarial before any results are written (aborted runs produce no held-out numbers, so "run once" holds). Orphaned adversarial processes stopped. Verified live: abort in 214 ms with one audit error row
- C3 (master prompt) | 2026-12-04 | python-reviewer: no CRITICAL; 3 HIGH + 5 MEDIUM + 2 low fixed (hyphenated number words, whole-word cues, joined split/merge ids, F1 = 2tp/(2tp+fp+fn), shared scorer, negated modals, ambiguous same-kind pairing, cr/million/plurals, typed correct_change, atomic save_changes) | 285 tests pass, 92% cov, ruff clean | classify.py: rules-first change types (10 types) from deterministic alignment, quantity + cue direction rules, obligation-wording strength, clarification cue, formatting-only (non-substantive), effective-date change from amendment footnotes only; evidence + rule-strength confidence; migration 4 (change_records rebuilt with new types, substantive / method / evidence / created_at; change_label_history); human corrections keep the machine suggestion; diff --classify/--save, changes list/label/history, eval --stage changes (P/R/F1 per type, every miss listed). NOT MEASURED: no user labels and no older RBI versions yet. Not built: supersession, LLM classifier
- C4a (master prompt) | 2026-12-04 | python + security review: no CRITICAL; 2 HIGH (ambiguous version on one date, corrupt row crashing ask) + escaping/URL/quote/cut/dedupe findings fixed | 300 tests pass, 93% cov, ruff clean | present.py: answers show the AI summary (labelled interpretation) apart from the verbatim stored paragraph of the exact indexed version, with title, type, ref, version and publication date, amendment footnotes, and effective dates only where stated (else 'not stated in the indexed source'); falls back to marked index text when the version is ambiguous, the row is missing or corrupt, or the stored text does not contain the retrieved parts; RBI-only safe links; SOURCE_TEXT_MAX_CHARS. Remaining C4: doc/date filters, as-of retrieval (needs older versions), contradiction flag, latency. Incident: held-out run at 12:14 crashed mid-run on a half-edited working tree (no results written); evals now run from a frozen worktree
- PR Phase 0 (production prompt) | 2026-12-04 | docs | 320 tests, 93% cov, ruff clean, pip-audit 5 known chromadb advisories (no fix) | PRODUCTION_READINESS_AUDIT (A-Z status + 16 answers), PRODUCTION_GAP_REGISTER (PR-01..PR-16), PRODUCTION_TARGET_ARCHITECTURE, PRODUCTION_IMPLEMENTATION_PLAN (P1..P9), PRODUCTION_TEST_STRATEGY
- P1 version integrity + monitoring foundation | 2026-12-04 | python + security review: 1 HIGH (change reported once) + medium/low fixed | 320 tests pass, 93% cov | write-once content-addressed raw archive; migration 5 (UNIQUE doc+version_date with a precheck, date_source, monitor_runs with heartbeat and one-RUNNING lock, monitor_checks); VersionConflictError instead of overwriting a dated snapshot; reglens monitor run|status with conditional GET, processed-hash baseline (new/changed re-notified until processed), per-source deadline, safe validators, interrupted-run recovery. Migration 5 verified on a backup copy of the real DB (counts equal, integrity ok); real DB not migrated. NOT DONE: scheduler/worker, processing pipeline from the archive, live RBI run (no requests made)
- P2 continuous monitoring worker + health | 2026-12-04 | python + security review: HIGH/MEDIUM fixed (per-source heartbeat, stop re-check, atomic outbox appends with rotation, tail-only reads, type-only error details, crash-safe health) | 338 tests pass, 93% cov, ruff clean | reglens monitor loop (interval >= 300 s, busy ticks skipped, errors keep the worker alive, SIGTERM/SIGINT/SIGBREAK stop between sources), data/monitor/worker.json state, outbox.jsonl notifications (no sender configured), reglens health [--json] [--require-worker] (exit 0/1/2), UI Monitor & health tab, docker-compose ui + worker (cap_drop ALL, no-new-privileges, read-only worker, no API key in the worker). NOT VERIFIED: compose end to end (no Docker locally; CI validates config), live RBI run
- P3 verified backup and restore | 2026-12-04 | python review: 2 HIGH (busy DB treated as idle; check-then-swap race) + medium fixed; security review: 0 high, medium fixed (schema-object check against hostile backups, defensive read-only open, O_EXCL owner-only files, honest rollback errors) | 358 tests pass, 92% cov, ruff clean | db backup (partial file then rename, journal DELETE, integrity check, manifest), db verify (hash, size, integrity, schema, counts, schema objects), db restore (liveness + write-lock guard, maintenance lock, staged fsynced copy, old files to data/pre-restore/, rollback incl. interrupt); worker records stopped_at on a clean exit. Real DB (schema 4, 961 paragraphs) backed up, verified and restored twice into a scratch dir. NOT DONE: Chroma/archive backup (documented: rebuild / copy), retention pruning
- P4 as-of Q&A | 2026-12-04 | python review: 1 HIGH (ensemble broke on a multi-version index) fixed; RAG review: 2 HIGH (BM25 IDF skew across versions; vector post-filter starvation) fixed + medium (honest scope wording, UI as-of guard) | 373 tests pass, 93% cov, ruff clean | migration 6 (queries.as_of_date, query_citations.version_date); every stored version indexed from snapshots (older chunk ids end in @date; INDEX_ALL_VERSIONS); search(as_of) keeps the version in force per document, BM25 built per version view, vector search widened until enough in-force hits; ask/verify --as-of and a UI date; answer scope line; future effective dates labelled 'not yet in force'. Default path unchanged with one version per document. NOT DONE: real older RBI versions (only one stored per document), real index rebuild and DB migration to 6 deferred until the held-out run (frozen code on the same data/) finishes, retrieval eval on a multi-version corpus
