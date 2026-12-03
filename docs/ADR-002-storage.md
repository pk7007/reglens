# ADR-002: Storage and retrieval framework

- Status: Accepted (approved by the project owner on 2026-12-03); packages pending install approval
- Date: 2026-12-03
- Scope: RegLens MVP (Saksoft internship). Not production compliance software.

## Context

RegLens needs four kinds of data:

1. **Parsed paragraphs:** the citable units, written once per document version by the parser.
2. **Vectors:** embeddings of paragraph chunks for semantic search.
3. **Relational records:** the audit log of questions and answers with citations, evaluation runs, document versions and change records. These need foreign keys, transactions and ad-hoc SQL queries.
4. **Keyword index:** BM25 over the same chunks.

The MVP runs on one Windows laptop and, optionally, one Cloud Run container. It has one writer, no concurrent users, and a few thousand paragraphs.

## Decision

| Data | Store | Location | Committed to git |
|---|---|---|---|
| Parsed paragraphs | JSONL, one file per document | `data/processed/<doc_id>.jsonl` | No |
| Vectors | ChromaDB (persistent, local), through `langchain-chroma` | `data/index/` | No |
| Keyword index | `BM25Retriever` (`langchain-community`, backed by `rank_bm25`), rebuilt in memory from the same LangChain Documents | In memory | No |
| Embedding cache | Content-hash cache, separate from Chroma, so re-runs don't re-embed unchanged text | `data/cache/` | No |
| Relational data | SQLite, standard library `sqlite3` | `data/reglens.db` | No |

- **Framework:** LangChain is used for embeddings (`langchain-google-genai`), the vector store (`langchain-chroma`), keyword retrieval, hybrid retrieval and the answer chain.
- **Framework-independent code:** parsing, evaluation, citation verification, the refusal threshold and the refusal text stay outside LangChain, so they can be tested and swapped.

### SQLite rules

- **One module writes:** `src/reglens/db/repository.py` is the only module that runs SQL. It uses parameterised queries only, never SQL built with string formatting.
- **Schema:** the schema lives in `src/reglens/db/schema.sql`. Numbered migrations are recorded in a `schema_version` table, and applying them twice is a no-op.
- **Connection setup (checked locally on Python 3.13.17, SQLite 3.50.4):**
  - Connect with `autocommit=True`.
  - Set `PRAGMA journal_mode=WAL` and `PRAGMA foreign_keys=ON` first. Both are refused or ignored inside an open transaction. With `autocommit=False`, Python opens a transaction immediately, and switching to WAL fails with "cannot change into wal mode from within a transaction".
  - Run each write inside explicit `BEGIN ... COMMIT`, with `ROLLBACK` on error. A foreign-key violation was confirmed to roll back the whole transaction.
  - WAL is unavailable for `:memory:` databases, which tests use, and that is expected.
- **Privacy:** the `queries` table stores a SHA-256 of the question, not raw personal data. See the open question below.

## Why not PostgreSQL + pgvector now

| | SQLite + ChromaDB (MVP) | PostgreSQL + pgvector (production) |
|---|---|---|
| Setup | None: one file and one folder | Server, users, backups, network |
| Concurrency | One writer (WAL allows concurrent readers) | Many writers, row-level locking |
| Vectors and relational data | Two stores; joined in code by `(doc_id, para_id)` | One store; vector search and SQL joins in one query |
| Hybrid search | BM25 in memory plus RRF in code | `tsvector`/full-text search plus pgvector in SQL |
| Operations | Copy the file to back up | Managed service (Cloud SQL), point-in-time recovery |
| Cloud Run fit | The container filesystem doesn't persist, so the data must be baked in or mounted | Natural fit |

For a single-user MVP with a few thousand paragraphs, a server database adds operational work and no measurable benefit. PostgreSQL + pgvector is the production path once there are several users, concurrent writes, a hosted deployment with persistent state, or audit-retention requirements.

## Migration path to PostgreSQL + pgvector

1. **Keep the seams.** All SQL lives in `db/repository.py`, and all vector access goes through LangChain's `VectorStore` interface. No other module knows which engine is underneath.
2. **Port the schema.** `schema.sql` uses portable types (TEXT, INTEGER, REAL; booleans as 0/1). Convert it to PostgreSQL types (`BOOLEAN`, `TIMESTAMPTZ`, `JSONB` for `metrics_json`) as migration `0001` in the new engine, and keep the same numbered migrations.
3. **Swap the repository driver.** Use `psycopg` in place of `sqlite3`, with the same function signatures. The placeholder style changes from `?` to `%s`, inside the repository only.
4. **Swap the vector store.** Use `langchain-postgres` `PGVector` in place of `langchain-chroma` `Chroma`. Re-index from the JSONL files and the embedding cache, so no paid re-embedding is needed.
5. **Move keyword search into SQL** with PostgreSQL full-text search, keeping RRF in code or in SQL.
6. **Copy the data.** Export the SQLite tables to CSV and load them with `COPY`. Verify row counts and foreign keys.
7. **Run the parity check.** Run the same eval split on both paths before switching (as in phase D3).

## Consequences

- **Benefits:**
  - Nothing to install or run beyond Python packages.
  - Single-file backup (`data/reglens.db`).
  - Easy inspection with the `sqlite3` CLI.
  - Tests run on an in-memory database with no network.
- **Costs:**
  - Two stores, so the `(doc_id, para_id)` links between Chroma and SQLite are kept consistent in code, not by foreign keys.
  - One writer at a time.
  - Cloud Run needs the data baked into the image or mounted.
- **LangChain dependency surface:**
  - `langchain-community` and `langchain-classic` pull in `SQLAlchemy` and `langsmith`.
  - LangSmith tracing stays **off**: `LANGSMITH_TRACING` is unset, so no prompts or document text leave the machine.
  - Pins are in `requirements.txt` and audited by `pip-audit` in CI.

## Findings from the docs check (2026-12-03)

- **BM25:** `BM25Retriever` is in `langchain_community.retrievers` and needs `rank_bm25`, which is already pinned.
- **Hybrid search:** the current LangChain 1.x docs for hybrid search show a hand-written reciprocal rank fusion over a vector retriever and `BM25Retriever`, not `EnsembleRetriever`. `EnsembleRetriever` appears to live in the legacy `langchain-classic` package.
  - Its import path and its fusion method (weighted RRF) are **unverified** until the package is installed. That check is part of L2.
  - The custom RRF function stays available either way.
- **Token usage:** chat model responses expose token counts as `AIMessage.usage_metadata` with `input_tokens`, `output_tokens` and `total_tokens`. This is re-checked against the installed `langchain-google-genai` in L3.
- **Embeddings:** `GoogleGenerativeAIEmbeddings` takes `model` and `task_type` (`RETRIEVAL_DOCUMENT` / `RETRIEVAL_QUERY`). The model name goes in `config.py` and is verified against the Gemini docs before use, not guessed.

## Open questions for the project owner

1. **Raw question text:** D1 lists a `question` column in `queries`, but D2 says to store the question hash, not raw personal data. The proposal is to store `question_sha256` always, and `question` only when the setting `STORE_QUESTION_TEXT` is on (default off).
2. **No previous path to compare against:** Phase 2 (custom index, retrieve and generate) has not been built. So L1 ("same results as the custom path"), L2 ("custom RRF") and the D3 parity report have nothing to compare against yet. Two options:
   - (a) Build a minimal custom baseline (direct `google-genai` embeddings, `rank_bm25`, custom RRF) first, so parity is meaningful.
   - (b) Redefine parity as LangChain ensemble vs. the custom RRF on the same LangChain Documents, and LangChain vs. the targets in PROJECT_BRIEF §9.
3. **`Paragraph` model fields:** the parser's `Paragraph` model adds `chapter` and `seq` to the PROJECT_BRIEF §8 data model. These are needed for chapter scoping and stable ordering. They need approval or removal.
4. **`confidence` field:** the `queries` table has no `confidence` column, but `Answer.confidence` is in PROJECT_BRIEF §8. Add it?

## Findings after install (2026-12-03)

- **Install:** the packages installed and `pip check` is clean.
- **Imports:** `from langchain_classic.retrievers import EnsembleRetriever` and `from langchain_community.retrievers import BM25Retriever` both import.
- **Risk:** importing `langchain-community` 0.4.2 emits `DeprecationWarning: langchain-community is being sunset and is no longer actively maintained` (langchain-ai/langchain-community issue #674).
  - Decision for L2: use `BM25Retriever` as approved, but keep it behind our own `retrieve.py` interface.
  - If it is removed or flagged by pip-audit, replace it with a small `BaseRetriever` wrapper around `rank_bm25`, which is already pinned. Retrieval results do not change, because `BM25Retriever` uses `rank_bm25` underneath.

## Privacy decision (approved 2026-12-03)

- **Keyed hash:** `queries.question_sha256` holds an **HMAC-SHA256** of the normalised question (case-folded, whitespace collapsed). It is keyed by `QUESTION_HASH_KEY` (a secret in `.env`, at least 32 characters) and computed in `reglens/privacy.py`.
  - A plain SHA-256 was rejected because short, predictable regulatory questions could be recovered by hashing guesses.
  - The keyed hash still matches identical questions for de-duplication and eval caching.
  - If the key is missing or shorter than 32 characters, logging stops with a `ConfigError`, rather than falling back to a plain hash.
- **Raw question text:** `queries.question` is NULL unless `STORE_QUESTION_TEXT=true`.
- **Answer text:** `queries.answer_text` is always stored. It is built from public RBI text plus citations. It can restate the question, which is an accepted trade-off, because the answer is needed for audit and eval review.
- **File protection:** the database and its `-wal`/`-shm` sidecar files inherit the folder's permissions. There is no extra file-permission hardening in the MVP. `data/` is git-ignored.
- **Key rotation:** rotating `QUESTION_HASH_KEY` breaks matching against older rows. The RUNBOOK will cover this in D4.

## Audit log behaviour (D2)
- `answer_text` is always stored (user decision, 2026-12-03). An answer may paraphrase the question, so treat `data/reglens.db` as confidential; only `question` is gated by `STORE_QUESTION_TEXT`.
- `audit.audited()` fails open on storage errors: the answer (or the original generation error) still reaches the caller, the failure is logged at ERROR, and `query_id` is `None`. Missing `QUESTION_HASH_KEY` fails closed before any tokens are spent.
- Rotating `QUESTION_HASH_KEY` changes every digest: old and new rows can no longer be matched by question. Record the rotation date (see RUNBOOK).
- `config_hash` covers every non-`SecretStr` setting; secret fields are derived from annotations.
- `data/cache/embeddings/queries` holds vectors of asked questions (cache for eval and repeat queries).
  Like `data/reglens.db`, treat `data/cache/` as confidential: git-ignored, excluded from the image,
  and not shared in backups.
