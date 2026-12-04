# Parity: custom RRF vs LangChain EnsembleRetriever (dev split)

Same Documents (966 chunks), same vector store (Chroma, cosine), same BM25 (`BM25Retriever`,
shared `tokenize`), same weights and k=60. Source: `reglens eval --stage retrieval --split dev`
(2026-12-03, eval_runs rows qa-retrieval-rrf / qa-retrieval-ensemble).

| Retriever | hit@5 | MRR | P@5 | R@5 | nDCG@5 |
|---|---|---|---|---|---|
| custom `rrf()` (default) | 1.00 | 0.878 | 0.248 | 1.00 | 0.908 |
| LangChain `EnsembleRetriever` | 1.00 | 0.918 | 0.256 | 1.00 | 0.938 |
| vector only | 1.00 | 0.980 | 0.256 | 1.00 | 0.985 |
| BM25 only | 0.88 | 0.787 | 0.200 | 0.88 | 0.811 |

Dev split, 25 answerable questions (n=30 incl. 5 unanswerable); re-run 2026-12-04 with ranking
metrics (C2).

**Correction (2026-12-04).** The earlier version of this report compared hit@5 only and called RRF
and the ensemble a tie. Ranking metrics show they are not equivalent: the ensemble ranks the
expected paragraph higher (MRR 0.918 vs 0.878), and vector-only ranks it highest (MRR 0.980).
The three demo queries happened to produce identical top-5 lists; the full dev set does not.
Why the two fusions differ (weighting, candidate depth or tie handling) is not yet diagnosed.

Decision: **open, not changed silently.** Switching the default mode changes which paragraphs the
refusal gate sees, so the threshold must be re-calibrated on dev, and the dev set is small
(25 answerable questions). Recommended next step: diagnose the RRF/ensemble difference, then
compare `vector` and the fixed fusion on dev with re-calibration, and decide with the user.

Caveat: dev questions were written by the developer with BM25 lookups (which would favour BM25,
yet vector still ranks best); held-out numbers are pending.
