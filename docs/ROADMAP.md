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

## Track D/L: LangChain and SQLite (ADR-002; inserted 2026-12-03, runs before Phase 2)
- [x] D0 ADR-002 written; LangChain packages verified, approved, installed and pinned.
- [x] D1 SQLite schema (schema.sql, numbered migrations, schema_version) and db/repository.py. AC: migrations idempotent; tests for inserts, reads, FK enforcement, rollback; user reviewed schema.
- [x] D2 Log every ask() (queries + query_citations, one transaction, question hash) and eval runs. AC: one row per query; failed generation logs an error row only.
- [ ] L1 LangChain embeddings (langchain-google-genai) + Chroma (langchain-chroma) with separate content-hash cache. AC: fake-embedding tests; chunk counts and top-5 for 3 demo queries shown.
- [ ] L2 BM25Retriever + EnsembleRetriever vs custom RRF. AC: comparison on 3 demo queries; chosen retriever in config.
- [ ] L3 LangChain answer chain; refusal threshold/text and citation validation in our code; usage_metadata tokens and cost. AC: fake-LLM tests; 5 demo questions logged in data/reglens.db.
- [ ] D3 Parity (option b): LangChain ensemble vs custom RRF on the same Documents, and vs PROJECT_BRIEF targets; eval/parity_report.md; both saved as eval_runs.
- [ ] D4 Cleanup, docs (README, ARCHITECTURE, RUNBOOK, CLAUDE.md), CI migration check, ruff/pytest/pip-audit; step commits.
Done when: parity report committed and RUNBOOK explains the database.

## Phase 2: Index and cited answers
- [ ] P2.1 Paragraph-preserving chunks with heading prefix, never merged across sections. AC: unit tests for chunk rules.
- [ ] P2.2 Gemini embeddings (model in config), cached by content hash, batched, with retries. AC: mocked tests prove cache hits skip the API.
- [ ] P2.3 ChromaDB vector index (data/index) + BM25 + Reciprocal Rank Fusion; top_k and weights in config. AC: fusion unit tests; vector vs BM25 vs hybrid compared on 3 queries.
- [ ] P2.4 generate.py: answers only from retrieved chunks with [DOC_ID §para_id]; refusal below threshold with closest paragraphs; disclaimer and version date; invalid citations dropped. AC: mocked tests for citation validation and refusal.
- [ ] P2.5 CLI fetch | parse | index | ask; logs latency, tokens in/out, cost in Rs. AC: 5 demo questions (1 refusal) shown.
- [ ] P2.6 Smoke set eval/smoke.jsonl: 15 questions (12 answerable, 3 not covered), shown to the user BEFORE running. AC: eval/smoke_report.md.
Done when: retrieval modes compared on 3 queries; 5 demo questions shown; tests pass.

## Phase 3: Evaluation (user review)
- [ ] P3.1 eval/qa.jsonl: 50 answerable (doc_id, para_id, reference answer) + 10+ not covered; dev ~40% / held-out ~60%. AC: user approves questions and expected paragraphs.
- [ ] P3.2 verify.py: claim splitting, strict LLM judge against cited text, unsupported claims removed or flagged. AC: faithfulness rate reported; mocked tests.
- [ ] P3.3 Tuning on dev only (chunk size, top_k, fusion weights, optional rerank); keep a change only if it measurably helps; log cost.
- [ ] P3.4 Leakage check: code enforcing the split shown; final numbers from held-out only.
- [ ] P3.5 eval/qa_report.md: every metric vs target, 5 worst failures diagnosed.
Done when: held-out report exists, every target reported met or missed, leakage check shown.

## Phase 4: Change detection (user labels)
- [ ] P4.1 Collect 15-20 amendment pairs; eval/changes.jsonl from the user's template. AC: gold labels come from the user, never generated.
- [ ] P4.2 Version store: multiple versions per doc with version_date; "as of" query. AC: unit tests.
- [ ] P4.3 Deterministic alignment in code (IDs first, then text similarity; renumbering). AC: unit tests.
- [ ] P4.4 LLM classification per aligned pair: added, removed, modified, tightened, relaxed, renumbered, with evidence_old/evidence_new; CLI `diff`. AC: mocked tests.
- [ ] P4.5 eval/changes_report.md: precision and recall vs labels. AC: every miss explained.
Done when: change report shows precision and recall vs targets with misses explained.

## Phase 5: Product
- [ ] P5.1 Streamlit UI: ask (citations, version dates) and change report; calls the same functions as the CLI.
- [ ] P5.2 FastAPI /ask and /diff (only if Phase 4 is done): pydantic schemas, input validation, clear errors. AC: API tests per error.
- [ ] P5.3 Dockerfile (non-root, pinned base, no data baked in) + .dockerignore. AC: clean clone builds; UI answers a sample question.
- [ ] P5.4 CI ci.yml: ruff, pytest, pip-audit on push and PR. AC: latest run green.
Done when: clean clone builds the image, UI answers a sample question, CI green.

## Phase 6: Production hardening
- [x] P6.1 Secrets: pydantic-settings; .env.example with no values; test that secrets never appear in logs. (done early as old P1.1)
- [ ] P6.2 Input limits: question length, upload size, file type. AC: one test per limit.
- [ ] P6.3 Resilience: retries with backoff and timeouts on every network/API call; "service unavailable" on Gemini outage or 429. AC: mocked failure tests.
- [ ] P6.4 No bare except; errors in errors.py with clear messages. AC: grep shows none.
- [ ] P6.5 Structured JSON logs: latency, tokens, cost, model version, cited sources; no document dumps. AC: sample log line is valid JSON.
- [ ] P6.6 Coverage >= 80% on core modules. AC: `pytest -q --cov --cov-fail-under=80` passes; number reported.
- [ ] P6.7 Reproducibility: pinned versions, index hashes, eval reports stamped with model and config version.
- [ ] P6.8 docs/RUNBOOK.md: rebuild index, rotate key, read logs, roll back, eval regression. AC: each step run once.
- [ ] P6.9 pip-audit: every finding resolved or documented.
Done when: the Phase 7 audit shows no Critical or High findings.

## Phase 7: Audit, fix and delivery
- [ ] P7.1 Full audit (ruff, pytest+cov, git-history secret scan with filenames only, pip-audit, bare excepts, unpinned deps, real API calls in tests, eval/exec/pickle, README/RUNBOOK claims vs code); docs/AUDIT.md scorecard, top 10 findings, verdict.
- [ ] P7.2 Fix every Critical/High; re-audit; max 3 loops, then list what remains.
- [ ] P7.3 Final Quality Gate with evidence and caps applied.
- [ ] P7.4 Deployment: Cloud Run (max-instances cap, Secret Manager) only if a GCP project with billing exists; otherwise docs/DEMO_SCRIPT.md local demo.
- [ ] P7.5 docs/FINAL_REPORT.md: problem, architecture, metrics vs targets (incl. misses), limitations, legal disclaimer, next steps.
Done when: final score shown with evidence and caps applied.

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
