# RegLens: Project Brief

## 1. Summary
RegLens answers questions about RBI regulations with paragraph-level citations, refuses when the answer is not in its sources, and detects what changed between versions of a regulation (added, removed, tightened, relaxed), with effective dates. It uses only public RBI documents. It is an MVP built in phases by an AI/ML intern at Saksoft.

## 2. Problem
Banks, NBFCs and fintechs receive frequent RBI circulars and amendments. Compliance teams read them manually to find what changed and which policies are affected. This is slow, costly and error-prone; missed changes create regulatory risk.

## 3. Users
Compliance analysts, risk teams, and consultants delivering BFS compliance projects.

## 4. Business relevance (public information only)
BFS is a core Saksoft vertical. Saksoft has publicly described regulation-focused compliance work for a credit bureau and a cloud-native RegTech platform it co-developed. RegLens explores AI regulatory intelligence in this space. It does NOT build on any client engagement and uses no client or internal data.

## 5. Scope
In scope: RBI only; 3 documents (KYC Master Direction, Digital Lending Directions, one Credit Information Companies direction), current in-force versions; cited Q&A; refusal; change detection between document versions/circulars; evaluation; FastAPI + Streamlit; Cloud Run deployment if a GCP project is available.
Out of scope: legal advice, other regulators, client data, authentication, automated policy rewriting, mapping changes to bank policies (stretch goal only).

## 6. Architecture
Pipeline: sources.yaml -> fetch -> parse (structure-aware) -> chunk -> embed + BM25 index -> hybrid retrieve (RRF) -> generate with citations -> verify citations -> answer.
Change pipeline: version A + version B -> paragraph alignment (deterministic: ids + text similarity) -> LLM change classification -> change report with evidence.
Modules in src/reglens/: config, models, sources, fetch, parse, chunk, index, retrieve, generate, verify, diff, cli, api, ui; evaluation in eval/.

## 7. Stack
Python 3.13; LangChain (embeddings, vector store, BM25 + hybrid retrieval, answer chain; ADR-002) over google-genai via langchain-google-genai (model names in config, verified against current docs); ChromaDB (local, persistent) via langchain-chroma; rank_bm25; SQLite (audit log, eval runs, versions, change records; ADR-002); httpx; beautifulsoup4 + lxml (PDF fallback: pymupdf); pydantic; FastAPI; Streamlit; pytest; ruff; Docker; GitHub Actions; Google Cloud Run.

## 8. Data model
Paragraph: doc_id, para_id, seq, chapter, heading_path, text, footnotes, amendment_refs, source_url, version_date. (seq and chapter approved 2026-12-03 for ordering and chapter scoping.)
Chunk: chunk_id, doc_id, para_id, heading_path, text, content_hash.
Answer: text, citations[{doc_id, para_id, url}], refused (bool), confidence, latency_ms, tokens_in, tokens_out, cost_inr.
ChangeRecord: doc_id, old_para_id, new_para_id, change_type (added|removed|modified|tightened|relaxed|renumbered), summary, effective_date, evidence_old, evidence_new, confidence.

## 9. Targets (measured on held-out eval sets)
Retrieval hit@5 >= 90% | Faithfulness >= 95% | Refusal accuracy >= 90% | Change detection recall >= 90%, precision >= 85% | p95 latency < 6 s | cost < Rs 1 per query.
Every output shows citations, document version date and "Informational only, verify against the official RBI text".

## 10. Evaluation
eval/qa.jsonl: 60+ questions (50 answerable with expected doc_id + para_id + reference answer; 10+ not covered), reviewed by a human.
eval/changes.jsonl: 15-20 real amendment pairs with human-labelled changes.
Faithfulness: claim-level check of each answer sentence against cited text (LLM judge with a strict rubric) plus 20 manual spot checks.
Tuning uses a dev split; final numbers are reported on a held-out split only.

## 11. Risks
Messy RBI HTML/PDF (budget time for parsing); intern's limited domain knowledge (read the KYC Master Direction first); Gemini free-tier rate limits (cache, batch, backoff); legal-accuracy risk (citations, refusal, disclaimer); Cloud Run needs a GCP project with billing (fallback: local demo); scope (Phases 1-4 are the core; Phases 5-6 are product and release).

## 12. Deliverables
Working CLI + API + UI; eval reports with metrics; architecture doc; README; demo script; final report and presentation for the manager.
