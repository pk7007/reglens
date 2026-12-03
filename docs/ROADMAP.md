# RegLens Roadmap (tick tasks as done)

## Week 1: Ingestion and cited Q&A
- [ ] W1.1 Sources: find current in-force RBI versions of the 3 docs; write data/sources.yaml (doc_id, title, url, format, issue_date, last_amended). AC: URLs shown to user and confirmed before fetching; HTML preferred. If rbi.org.in blocks automated fetching, stop and ask the user to download manually into data/raw_manual/.
- [ ] W1.2 Fetch + parse: polite fetch; structure-aware parser keeping the numbering hierarchy, headings, footnotes and amendment_refs; output data/processed/<doc_id>.jsonl. AC: fixture-based tests for numbering, heading_path and amendment refs; per-doc paragraph counts; unparsed items logged.
- [ ] W1.3 Chunk + index: paragraph-preserving chunks with heading prefix; Gemini embeddings cached by hash; Chroma + BM25; RRF fusion. AC: tests for chunk rules and fusion; vector vs BM25 vs hybrid compared on 3 queries.
- [ ] W1.4 Cited Q&A: answers only from context with [DOC_ID §para_id] citations, refusal below a threshold, disclaimer; CLI fetch|parse|index|ask; token and cost logging. AC: 5 demo questions incl. 1 refusal shown.
- [ ] W1.5 Smoke eval: 15 questions (12 answerable, 3 not covered), shown to user for review before running; report hit@5, refusal, latency, cost in eval/smoke_report.md.

## Week 2: Evaluation and quality
- [ ] W2.1 Full QA eval set: 60+ questions per brief section 10, dev/held-out split; user reviews them.
- [ ] W2.2 Citation verifier: claim-level check; unsupported sentences removed or flagged. AC: faithfulness measured.
- [ ] W2.3 Tuning experiments on the dev split only (chunking, top_k, fusion weights, optional LLM rerank of top 20); keep a change only if it measurably helps; log cost impact.
- [ ] W2.4 Held-out eval report eval/qa_report.md: all metrics vs targets, 5 worst failures diagnosed.

## Week 3: Change detection
- [ ] W3.1 Collect 15-20 real amendment pairs (old/new text or circular + affected paragraphs); human-labelled gold changes in eval/changes.jsonl. Show to user for review.
- [ ] W3.2 Version store: multiple versions per doc with version_date; query "as of" a date.
- [ ] W3.3 Deterministic paragraph alignment (ids + text similarity), handling renumbering. AC: unit tests.
- [ ] W3.4 LLM change classification + summary with evidence_old/evidence_new; CLI `diff`.
- [ ] W3.5 Change eval: precision/recall vs gold in eval/changes_report.md.

## Week 4: Product and delivery
- [ ] W4.1 FastAPI: /ask and /diff with pydantic schemas, input validation, error handling.
- [ ] W4.2 Streamlit UI: ask, view citations, paste/select circular, view change report.
- [ ] W4.3 Docker + GitHub Actions CI (ruff + pytest on push).
- [ ] W4.4 Cloud Run deployment if a GCP project is available; otherwise a documented local demo.
- [ ] W4.5 Docs: README, docs/architecture.md, docs/demo_script.md, final report with metrics and limitations.

## Progress Log
(task id | date | gate score | key metrics | notes)
