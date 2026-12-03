# ADR-001: LangChain for model plumbing, our own code for trust-critical logic

Status: accepted (2026-12-03). Supersedes the "raw google-genai + rank_bm25" plan in PROJECT_BRIEF §7.

## Decision
LangChain provides the replaceable plumbing; RegLens code owns everything that decides
whether an answer can be trusted or how it is measured.

| Concern | Owner | Module |
|---|---|---|
| Embedding calls | LangChain `GoogleGenerativeAIEmbeddings` (langchain-google-genai 4.5.4) | `embed.py` |
| Embedding cache (content hash, JSON, no pickle) | LangChain `CacheBackedEmbeddings` + `LocalFileStore` (langchain-classic 1.1.0) | `embed.py` |
| Vector store | LangChain `Chroma` (langchain-chroma 1.2.0, chromadb 1.5.9), cosine space | `retrieve.py` |
| Keyword search | LangChain `BM25Retriever` (langchain-community 0.4.2, wraps rank_bm25) | `retrieve.py` |
| Ensemble baseline | LangChain `EnsembleRetriever` (weighted RRF, c=60) for parity only | `retrieve.py` |
| Answer chain (prompt -> chat model -> text) | LangChain `ChatGoogleGenerativeAI` | `generate.py` |
| Parsing, chunking, RRF, refusal, citation validation, claim verification, alignment, change classification validation, evaluation, logging | **RegLens** | `parse.py`, `chunk.py`, `retrieve.rrf`, `generate.py`, `verify.py`, `align.py`, `evaluate.py`, `audit.py` |

## Verified API facts (installed sources and vendor docs, 2026-12-03)
- `gemini-embedding-2` (stable) takes no `task_type`; intent goes in the text: documents
  `title: {title} | text: {text}`, queries `task: search result | query: {text}` (templates in config).
  Output dimension configurable (768 used). Free tier: 100 embed requests/min, so `embed.py` throttles.
- Chat: `ChatGoogleGenerativeAI(model, timeout, max_retries, max_output_tokens, temperature)`; tokens
  in `AIMessage.usage_metadata["input_tokens" | "output_tokens"]`.
- `EnsembleRetriever.weighted_reciprocal_rank`: score = sum w / (c + rank), c=60, dedupe by `id_key`.
- Chroma relevance: we compute `1 - cosine distance` from `similarity_search_with_score` (clipped to [0,1]).
- Model names live only in `config.py` (`EMBEDDING_MODEL`, `CHAT_MODEL`, `VERIFY_MODEL`).

## Consequences
- langchain-community is in sunset: BM25Retriever is isolated behind `HybridIndex`; the fallback is a
  20-line `rank_bm25` retriever with the same tokenizer.
- Our `rrf()` is deterministic (tie-break by best rank, then id) and unit-tested; the ensemble runs
  only as a comparison (see eval/retrieval_comparison.md and eval/parity_report.md).
- Unit tests never touch the network: fake embeddings (`DeterministicFakeEmbedding`), fake chat models,
  ephemeral Chroma collections.
