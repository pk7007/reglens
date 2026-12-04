# Production target architecture

This design keeps the current stack: Python 3.13, LangChain + Gemini, Chroma (embedded),
SQLite, Streamlit, and FastAPI (already pinned). Components are added only where a gap requires
them. See [PRODUCTION_GAP_REGISTER.md](PRODUCTION_GAP_REGISTER.md).

```mermaid
flowchart LR
  subgraph Worker["monitor worker (reglens monitor loop)"]
    S[scheduler: interval from config] --> R[monitor run: one per tick]
    R --> C["check each source: conditional GET, hash compare"]
    C --> A["raw archive: content-addressed, write-once"]
    C --> P["parse + register version: refuse same-date conflicts"]
    P --> X[change report: rules classifier]
    P --> I[re-index on change]
  end
  subgraph Store["data volume"]
    DB[(SQLite WAL: versions, paragraphs, monitor_runs/checks, audit)]
    RA[(raw/archive/doc/sha256)]
    CH[(Chroma + chunks.jsonl)]
  end
  subgraph Front["access (behind SSO proxy)"]
    UI[Streamlit UI] --> SV[service layer]
    API[FastAPI] --> SV
  end
  C --> DB
  A --> RA
  I --> CH
  SV --> DB
  SV --> CH
```

## Decisions

| Concern | Decision | Why |
|---|---|---|
| Background processing | One worker process with an in-process interval scheduler. State lives in the `monitor_runs` / `monitor_checks` tables. | 3 sources polled hourly. A job table gives restart recovery and history without Redis, Celery or Kafka. |
| Idempotency | A version is identified by (doc_id, content_sha256). Different content on an existing date is rejected and needs human review. A stale RUNNING run is closed as FAILED (interrupted) on start. | No duplicate versions, and no silently corrupted history. |
| Polling etiquette | Conditional GET (If-None-Match / If-Modified-Since), the configured delay between sources, Retry-After honoured, fixed User-Agent, RBI host allowlist. | Respectful use of RBI servers. |
| Dates | Each date stores where it came from: `registry` (user-confirmed) or `rbi_text` (parsed from the document). "Unknown" is a valid value. | Dates are never invented. |
| Notifications | A `Notifier` protocol with a `LogNotifier` (default) and a JSON-lines outbox file. Email and webhook come later; credentials only from the environment. | No provider is invented. |
| Database | SQLite (WAL) for single-host deployments. The repository module is the only SQL boundary, so PostgreSQL can replace it when there are concurrent writers. | Fits the measured scale. |
| Auth | An identity-aware proxy (SSO) for the pilot. Roles: viewer, reviewer, admin. API tokens. | No home-grown password store. |
| Deployment | One image with two commands (UI, worker). Compose with a named volume for `data/`, secrets from the environment, health checks for both. | Reproducible, with no developer laptop dependency. Hosting choice and cost need approval. |
| Observability | Structured log fields with a correlation ID (run_id / query_id); `reglens health`; API `/health` and `/ready`. | Failures become visible. |

## Out of scope until data exists
Applicability, impact assessment and action tracking (PR-14). These need verified entity
categories and organisation workflows. Without them the output would be guesswork.
