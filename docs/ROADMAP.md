# RegLens Roadmap (tick tasks as done)
Phases run in order; no fixed dates. Move to the next task as soon as the current one passes the Quality Gate.
Tags: [MUST] / [SHOULD] mark production-hardening items.

## Phase 1: Foundation
- [x] P1.1 [MUST] Config and secrets: pydantic-settings replaces ad-hoc config; .env.example lists every key. AC: `pytest -q tests/test_config.py` passes, including a test that GEMINI_API_KEY never appears in captured log output.
- [ ] P1.2 [MUST] Structured JSON logging setup used by all modules. AC: `pytest -q -k logging` passes; a sample log line is valid JSON with level, module and message.
- [ ] P1.3 [MUST] Resilience helper: retries with exponential backoff and timeouts (tenacity) for Gemini and HTTP calls; graceful "service unavailable" error. AC: `pytest -q -k resilience` passes with mocked timeouts, 429s and 5xx errors.
- [ ] P1.4 [MUST] CI: GitHub Actions workflow running ruff, pytest and pip-audit on push; pinned requirements. AC: `gh run list --limit 1` shows the latest run on main as success.

## Phase 2: Ingestion and cited Q&A
- [ ] P2.1 Sources: find current in-force RBI versions of the 3 docs; write data/sources.yaml (doc_id, title, url, format, issue_date, last_amended). AC: URLs shown to user and confirmed before fetching; HTML preferred. If rbi.org.in blocks automated fetching, stop and ask the user to download manually into data/raw_manual/.
- [ ] P2.2 Fetch + parse: polite fetch through the P1.3 helper (only URLs from sources.yaml); structure-aware parser keeping the numbering hierarchy, headings, footnotes and amendment_refs; output data/processed/<doc_id>.jsonl. AC: fixture-based tests for numbering, heading_path and amendment refs; per-doc paragraph counts; unparsed items logged.
- [ ] P2.3 Chunk + index: paragraph-preserving chunks with heading prefix; Gemini embeddings cached by hash; Chroma + BM25; RRF fusion. AC: tests for chunk rules and fusion; vector vs BM25 vs hybrid compared on 3 queries.
- [ ] P2.4 Cited Q&A: answers only from context with [DOC_ID §para_id] citations, refusal below a threshold, disclaimer; CLI fetch|parse|index|ask. AC: 5 demo questions incl. 1 refusal shown; `ask` emits one JSON log line with latency, tokens, cost, model version and sources.
- [ ] P2.5 Smoke eval: 15 questions (12 answerable, 3 not covered), shown to user for review before running; report hit@5, refusal, latency, cost in eval/smoke_report.md.

## Phase 3: Evaluation and quality
- [ ] P3.1 Full QA eval set: 60+ questions per brief section 10, dev/held-out split; user reviews them.
- [ ] P3.2 Citation verifier: claim-level check; unsupported sentences removed or flagged. AC: faithfulness measured.
- [ ] P3.3 Tuning experiments on the dev split only (chunking, top_k, fusion weights, optional LLM rerank of top 20); keep a change only if it measurably helps; log cost impact.
- [ ] P3.4 Held-out eval report eval/qa_report.md: all metrics vs targets, 5 worst failures diagnosed.

## Phase 4: Change detection
- [ ] P4.1 Collect 15-20 real amendment pairs (old/new text or circular + affected paragraphs); human-labelled gold changes in eval/changes.jsonl. Show to user for review.
- [ ] P4.2 Version store: multiple versions per doc with version_date; query "as of" a date.
- [ ] P4.3 Deterministic paragraph alignment (ids + text similarity), handling renumbering. AC: unit tests.
- [ ] P4.4 LLM change classification + summary with evidence_old/evidence_new; CLI `diff`.
- [ ] P4.5 Change eval: precision/recall vs gold in eval/changes_report.md.

## Phase 5: Product
- [ ] P5.1 [MUST] FastAPI: /ask, /diff and /health with pydantic schemas and error handling; input validation (question length limit, upload size limit, clear errors). AC: `pytest -q -k api` passes with one test per limit and per error.
- [ ] P5.2 [SHOULD] API access control: API key header on all endpoints except /health. AC: `pytest -q -k api_key` passes, covering missing and wrong keys (401) and a valid key (200).
- [ ] P5.3 Streamlit UI: ask, view citations, paste/select circular, view change report.
- [ ] P5.4 [SHOULD] Dockerfile for the API. AC: `docker build` succeeds and `curl localhost:8000/health` returns 200 from the running container.
- [ ] P5.5 Cloud Run deployment if a GCP project is available; otherwise a documented local demo.

## Phase 6: Release
- [ ] P6.1 [MUST] Test coverage: pytest-cov, target 80% on src/reglens core modules. AC: `pytest -q --cov=src/reglens --cov-fail-under=80` passes; report added to the Progress Log.
- [ ] P6.2 [SHOULD] Reproducibility: content hashes in sources.yaml, eval results stamped with model and config version. AC: rebuilding the index twice gives the same index hash.
- [ ] P6.3 [MUST] Runbook (docs/RUNBOOK.md): rebuild index, rotate key, read logs, roll back. AC: each step run once, with the result recorded in the runbook.
- [ ] P6.4 Docs: README, docs/architecture.md, docs/demo_script.md, final report with metrics and limitations.

## Progress Log
(task id | date | gate score | key metrics | notes)
- P1.1 | 2026-12-03 | 10/10 | 16 tests pass (14 config), ruff clean | pydantic-settings Settings + get_settings(); SecretStr key masked in logs/repr/dump/ValidationError; app.py migrated
