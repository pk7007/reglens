# Parity: custom RRF vs LangChain EnsembleRetriever (dev split)

Same Documents (966 chunks), same vector store (Chroma, cosine), same BM25 (`BM25Retriever`,
shared `tokenize`), same weights and k=60. Source: `reglens eval --stage retrieval --split dev`
(2026-12-03, eval_runs rows qa-retrieval-rrf / qa-retrieval-ensemble).

| Retriever | dev hit@5 (n=30, 25 answerable) |
|---|---|
| custom `rrf()` (default) | 1.00 |
| LangChain `EnsembleRetriever` | 1.00 |
| vector only | 1.00 |
| BM25 only | 0.88 |

Top-5 lists for the three demo queries in `eval/retrieval_comparison.md` are **identical** between
`rrf` and `ensemble` (same paragraphs, same order).

Decision: keep the custom `rrf()` as default. It matches the ensemble, is deterministic (ties broken
by best rank, then id) and unit-tested; the ensemble stays selectable via `RETRIEVAL_MODE=ensemble`.

Caveat: dev questions were written with BM25 lookups by the developer, so hit@5 may be optimistic;
held-out numbers are pending question approval.
