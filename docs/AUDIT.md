# RegLens: Audit

## Phase 8 full audit (2026-12-03)

### Scorecard (Quality Gate, /10)
| Point | Score | Evidence |
|---|---|---|
| Acceptance criteria verified (3) | 2 | Phases 0-4, P5.2, P5.4, P6.1-6.2, P7.1, P7.4-7.5 verified by runs (below). Not verified: Docker build (no Docker locally), GitHub CI green (private repo, no `gh`), held-out eval and change classification (blocked on user input). |
| Tests (2) | 2 | `pytest -q --cov`: 217 passed, 91% total; core: generate 88%, verify 94%, retrieve 97%, evaluate 97%, align 90%, audit 95%, repository 94%. |
| Ruff (1) | 1 | `ruff check --quiet .` and `ruff format --check .` clean. |
| Errors / retries / timeouts (1) | 1 | Tenacity retries on transient embed errors; chat `timeout`, `max_retries`, rate limiter; typed `GenerationError`; audit fails open; grep: no bare `except:`. |
| Security (1) | 1 | No key-shaped strings outside a fake test key; only `data/sources.yaml` + `.gitkeep` tracked under data/; no eval/exec/pickle/shell=True in src/; no raw SQL outside `db/repository.py`; question length validated; UI escapes model markdown; pip-audit clean with 4 documented ignores. |
| Config not hardcoded (1) | 1 | Models, thresholds, prices, paths in `config.py` / `.env`; `.env.example` completeness enforced by a test. |
| Docs match code (1) | 1 | README, ARCHITECTURE, RUNBOOK, DEMO_SCRIPT commands re-run in this audit (fetch/parse already done, `db load`, `index`, `ask`, `eval`, `streamlit run`). |
| **Total** | **9/10** | Cap check: no failing tests, no held-out leakage (held-out never run), no committed secret. Unverified core claims (Docker, CI) are delivery items, reported as such. |

### Metrics vs targets (dev only, n=30)
hit@5 1.00 (met), refusal accuracy 1.00 (met), faithfulness 0.97 (met), p95 latency 15.8 s
(**missed**, target < 6 s), mean cost Rs 0.051 (met). Live UI question: 5.4 s, Rs 0.059.

### Top 10 findings (open after audit; all Medium or Low, no Critical/High open)
1. **Medium:** p95 latency 15.8 s vs < 6 s: two sequential model calls (answer + verify) on free tier.
2. **Medium:** dev questions written by the developer with BM25 lookups; possible lexical bias.
3. **Medium:** refusal margin is thin on dev (0.674 unanswerable vs 0.699 answerable); held-out will tell.
4. **Medium:** Docker image build and GitHub CI green unverified locally.
5. **Low:** retries can multiply (tenacity x SDK `max_retries`); bounded by timeouts.
6. **Low:** CI actions pinned by tag, not commit SHA.
7. **Low:** `db backup` destination inherits default file permissions.
8. **Low:** missing type hints in `ui.py`, `eval_run.py`, `cli.py` helpers.
9. **Low:** UI default "old version" date is hardcoded (2024-01-01).
10. **Low:** `db load` logs "registered" even when the version already exists (behaviour is idempotent; row counts unchanged on rerun).

Earlier High findings (stale vectors, verifier fail-open, calibration margin, D2 error masking) were
fixed with tests; see the Progress Log in ROADMAP.md.

### Verdict
Fit for an internal informational demo on the three indexed RBI directions. Not ready for any
compliance use: held-out evaluation and change classification are pending user input, and latency
misses its target.

## Dependency findings (pip-audit)
- 2026-12-03, `pip-audit -r requirements.txt`: chromadb 1.5.9 has PYSEC-2026-311 (reported twice),
  PYSEC-2026-3813, PYSEC-2026-3814, PYSEC-2026-3815; no fix version published.
- All four affect the **ChromaDB server**: pre-auth/auth code injection via a remote model repository
  with `trust_remote_code` (311, 3814), and missing tenant authorisation in the server's RBAC provider
  (3813, 3815). RegLens runs Chroma **embedded in-process** (langchain-chroma, `persist_directory`),
  exposes no Chroma HTTP server, uses no Chroma auth provider and no Chroma embedding functions
  (embeddings come from LangChain). The vulnerable code paths are not reachable.
- Decision (2026-12-03): CI runs pip-audit with exactly these four IDs ignored. Guard:
  `tests/unit/test_repository.py::test_chroma_is_embedded_only` fails if `HttpClient`,
  `chromadb.Client(` or `trust_remote_code` appear in `src/`. Re-check monthly and remove the
  ignores when chromadb publishes a fix.
