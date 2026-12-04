# RegLens: Architecture

Decisions: ADR-001 (LangChain for model plumbing, our code for trust-critical logic) and ADR-002
(SQLite for relational data, Chroma for vectors, JSONL for paragraphs; PostgreSQL is the production path).

## Question path

```mermaid
flowchart LR
  Q[Question] --> V{validate}
  V --> R[retrieve.py<br/>Chroma vector + BM25<br/>our rrf, top 5 paragraphs]
  R -->|max relevance < threshold| X[Refusal + closest paragraphs]
  R --> G[generate.py<br/>LangChain prompt | Gemini<br/>numbered context blocks]
  G --> C[citation validation<br/>drop ids not retrieved]
  C --> F[verify.py<br/>separate prompt, claim by claim<br/>remove unsupported]
  F --> O[Answer + sources + version date<br/>+ disclaimer]
  X --> L[(SQLite queries,<br/>query_citations)]
  O --> L
```

| Step | Module | Framework | Notes |
|---|---|---|---|
| Fetch | `fetch.py` | httpx + tenacity | RBI host allowlist per redirect hop, size cap, delay, retries |
| Parse | `parse.py` | BeautifulSoup / pymupdf | Numbering state machine; heading_path, footnotes, amendment_refs; nothing dropped silently |
| Chunk | `chunk.py` | ours | One paragraph per chunk; long ones split at sub-clauses; heading-path prefix |
| Embed | `embed.py` | LangChain `GoogleGenerativeAIEmbeddings` + `CacheBackedEmbeddings` | Content-hash cache (JSON), quota throttle, retries on transient errors |
| Index | `retrieve.py` | LangChain `Chroma`, `BM25Retriever` | Same Documents in both; metadata doc_id, para_id, heading_path, source_url, version_date |
| Fuse | `retrieve.rrf` | ours | Deterministic RRF (k=60); LangChain `EnsembleRetriever` kept for comparison |
| Generate | `generate.py` | LangChain chain | Refusal threshold, citation validation, tokens/cost from `usage_metadata` |
| Verify | `verify.py` | LangChain chain | JSON verdicts validated with pydantic; invalid output = "unverified" |
| Log | `audit.py` -> `db/repository.py` | sqlite3 | One transaction per query; HMAC question hash; error rows on failure |

## Change path

```mermaid
flowchart LR
  A[versions.py<br/>versions as of a date] --> B[align.py<br/>ids, text hash, similarity,<br/>splits/merges - no AI]
  B --> C[classify<br/>LLM + pydantic, invalid = unclassified<br/>BLOCKED: needs user labels]
  C --> D[(change_records)]
```

## Storage

| Data | Where | Why |
|---|---|---|
| Raw HTML/PDF | `data/raw/<doc_id>.*` (latest), `data/raw/archive/<doc_id>/<sha256>.*` (every download, write-once) | Re-parse without refetching; original bytes of every version kept |
| Paragraphs | `data/processed/*.jsonl`, version snapshots in `data/processed/versions/` | Human-readable, diffable |
| Chunks | `data/index/chunks.jsonl` | BM25 and Chroma built from the same list |
| Vectors | `data/index/chroma/` | Embedded Chroma, cosine space |
| Embedding cache | `data/cache/embeddings/` | Unchanged text is never re-embedded |
| Documents, versions (publication / effective date, source URL), paragraph text and hashes, amendment footnotes, fetch log, parse reports, monitor runs and checks, queries, citations, eval runs, change records | `data/reglens.db` | Relational, auditable, migrations in `db/schema.sql` |

## Interfaces
CLI (`reglens fetch | parse | index | search | ask | verify | eval | diff | db`) and the Streamlit UI
(`src/reglens/ui.py`) both call `service.py` / `versions.py`, so behaviour is identical.
