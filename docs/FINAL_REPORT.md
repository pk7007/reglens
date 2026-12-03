# RegLens: Final report

Informational only, verify against the official RBI text. Not compliance advice.

## Problem
Bank compliance teams need fast, traceable answers from long RBI Master Directions and need to see
what changed between versions. RegLens answers questions over public RBI documents with a citation to
the exact paragraph and its version date, refuses when the documents do not cover the question, and
aligns document versions paragraph by paragraph.

## Scope delivered
- Sources: KYC Master Direction, Credit (digital lending chapter), Credit Information Companies;
  961 paragraphs, 966 chunks.
- Pipeline: fetch (RBI host allowlist) -> parse (paragraph ids, footnotes) -> chunk -> embed
  (`gemini-embedding-2`, cached by content hash) -> hybrid retrieval (Chroma + BM25, custom RRF) ->
  cited answer (`gemini-3.5-flash-lite`) -> citation validation -> claim verification -> audit log.
- Trust logic is our own code, framework-independent: refusal gate, citation validation,
  verification, evaluation, alignment, SQLite repository (parameterised SQL in one module).
- Interfaces: CLI (`python -m reglens.cli ...`) and Streamlit UI (Ask, Change report).
- Delivery: pinned non-root Dockerfile, CI (ruff, pytest + coverage, pip-audit, migration check,
  image smoke test). See docs/ARCHITECTURE.md, docs/RUNBOOK.md, docs/DEMO_SCRIPT.md.

## Metrics vs targets (dev split, n=30; held-out not yet run)
| Metric | Value | Target | Status |
|---|---|---|---|
| hit@5 | 1.00 | >= 0.90 | met |
| Refusal accuracy | 1.00 | >= 0.90 | met |
| Faithfulness | 0.97 | >= 0.95 | met |
| p95 latency | 15.8 s | < 6 s | **missed** |
| Mean cost per query | Rs 0.051 | < Rs 1 | met |

Retrieval comparison (dev hit@5): vector 1.00, BM25 0.88, custom RRF 1.00, LangChain ensemble 1.00
(identical top-5 on demo queries; eval/parity_report.md). Refusal threshold 0.6865, calibrated on dev
only (eval/calibration.json). Live UI question: cited `[KYC §42(1)]`, 5.4 s, Rs 0.059.

## Limitations
1. Latency misses its target: answer and verification are two sequential model calls on free-tier
   rate limits.
2. Eval questions were written by the developer; held-out numbers wait for user approval, and dev
   scores may be optimistic.
3. Change classification (tightened / relaxed) is not built: it needs user-labelled pairs and older
   document versions. Alignment works and is tested.
4. Only three documents, only current consolidated versions indexed.
5. Docker build and GitHub CI green not verified locally.

## Next steps
1. User approves `eval/qa.jsonl`; run `reglens eval --stage full --split heldout --approved-heldout`
   once and write eval/qa_report.md (no tuning afterwards).
2. Source older versions and label 15-20 pairs per eval/CHANGES_LABELLING.md; then build P6.3/P6.4.
3. Latency: run verification in parallel per claim or make it optional for low-risk queries; measure
   on dev before adopting (revert if any dev metric drops).
4. Confirm CI and the Docker build on GitHub Actions.
