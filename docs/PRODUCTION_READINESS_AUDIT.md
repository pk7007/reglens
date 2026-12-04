# RegLens production-readiness audit (Phase 0)

Date: 2026-12-04. Baseline commit: `7898aea` (C4a). Scope: the whole repository and the local
database, checked against the "Production Readiness Transformation" brief. Earlier audits
(`AUDIT.md`, `COMPREHENSIVE_AUDIT.md`) were not taken on trust. Every claim below was re-checked
against the code or a command run on 2026-12-04. Anything that was not checked is marked
UNVERIFIED.

Status labels:
- IMPLEMENTED: works and is tested.
- PARTIAL: some of it exists, or it works only under conditions.
- MISSING: not present.
- BROKEN: present but wrong.
- UNVERIFIED: not checked by running it.

Gap IDs (`PR-xx`) refer to [PRODUCTION_GAP_REGISTER.md](PRODUCTION_GAP_REGISTER.md).

## Evidence collected

| Check | Command | Result |
|---|---|---|
| Unit tests | `pytest -q --cov=reglens` | 300 passed, 93% line coverage |
| Lint | `ruff check .` | clean |
| Dependencies | `pip-audit -r requirements.txt` | 5 advisories, all for chromadb 1.5.9 (PYSEC-2026-311 reported twice, -3813, -3814, -3815). No fixed version is published. They are documented in AUDIT.md and ignored in CI (`ci.yml:45-46`). |
| Database | read-only SQL on `data/reglens.db` | schema v4; 3 document versions, one per document; no duplicate (doc, version_date); `fetch_log` empty; 58 queries and 23 eval runs logged |
| Source registry | `data/sources.yaml` | 3 documents (KYC, CB_CREDIT, CIC), all HTML on rbi.org.in. `last_amended` is maintained by hand. |
| CI | `.github/workflows/ci.yml` | runs on push and pull request only; no scheduled job |
| Container | `Dockerfile` | one process (Streamlit on 8501); non-root user; health check on `/_stcore/health` |
| Held-out evaluation | `eval --stage full --split heldout` | NOT COMPLETED. Attempts 11:48–12:04 hit the Gemini daily quota. The 12:14 attempt crashed on a half-edited working tree, so no results were written. It is now re-running from a frozen worktree of `7898aea`. |
| Live fetch, ask, monitor | none | UNVERIFIED in this audit: no RBI requests were made |

## Pipeline as implemented

```
data/sources.yaml (manual registry, RBI host allowlist)
  -> reglens fetch       manual CLI; retries + backoff + Retry-After; overwrites data/raw/<doc_id>.<ext>
  -> reglens parse       HTML (PDF fallback) -> data/processed/<doc_id>.jsonl + parse_reports row
  -> register_version    version_date := sources.yaml last_amended; idempotent by content hash
  -> reglens index       chunk -> Gemini embeddings (cache) -> Chroma + BM25 (CURRENT version only)
  -> ask                 hybrid retrieval (RRF) -> refusal gate -> Gemini answer -> citation check
                         -> claim verifier -> verbatim source view (C4a) -> queries/query_citations
  -> UI / CLI            Streamlit (no login) or CLI. api.py is a stub.
```

Every stage is started by hand. Nothing runs on a schedule.

## Status by area (A–Z)

| Area | Status | Evidence and key gap |
|---|---|---|
| A Architecture and code quality | IMPLEMENTED | Layered modules. All SQL is in `db/repository.py` (a guard test enforces it). Typed errors; ruff clean; 93% coverage. |
| B Source reliability, integrity | PARTIAL | SHA-256 is recorded, the host is allowlisted and writes are atomic. But raw bytes are **overwritten** on every fetch (`fetch.py:202-204`), so a previous version's original bytes are lost (PR-02). |
| C Live monitoring | MISSING | No scheduler, job table or conditional requests (no ETag / Last-Modified). Fetch is manual (PR-01). |
| D Parsing | PARTIAL | HTML parser with a PDF fallback and parse reports. Tables flatten to text. Coverage on other RBI layouts is UNVERIFIED. |
| E Versioning | BROKEN (latent) | `version_date` comes from the hand-edited registry (`cli.py:250`). If content changes while `last_amended` does not, a second version is stored under the same date and the per-date JSONL snapshot is overwritten (PR-03). Not yet triggered: the real DB has 0 duplicates. |
| F Amendment detection | PARTIAL | Amendment footnotes are parsed with instrument and effective date. There are no links between amending instruments and versions (PR-12). |
| G Change classification | PARTIAL | Rules-first, 10 types, evidence and confidence, human correction history (C3). **Not evaluated**: no human labels and no older versions (PR-09). No UNCLASSIFIED type. |
| H Retrieval / RAG | PARTIAL | Dev hit@5 = 1.00. RRF ranks worse than vector-only (MRR 0.878 vs 0.980); the default decision is open. Only the current version is indexed. |
| I Citations, verification | IMPLEMENTED (dev) | Invalid citations are dropped; unsupported claims removed by an LLM verifier; verbatim source text shown (C4a). The verifier is not proof of correctness. |
| J Historical / effective-date queries | MISSING for Q&A | `versions.paragraphs_as_of` works for diffs, but Q&A always uses the current index. Future-effective provisions are not modelled (PR-04). |
| K Evaluation | PARTIAL | Dev set: 30 questions. Held-out not completed. Adversarial set has 16 cases (run pending). Change classification has no labels. |
| L Security | PARTIAL | Prompt-injection rules, markdown escaping, SSRF allowlist, no secrets in the repo. Open: no auth (PR-05), chromadb advisories. |
| M AuthN / AuthZ | MISSING | Streamlit has no login. The only abuse control is a per-session question cap (PR-05). |
| N Database | PARTIAL | SQLite with WAL and foreign keys, migrations and transactions. Fine for a single user or a small pilot. No multi-writer story (PR-11). |
| O Background processing | MISSING | No worker process, job states or restart recovery (PR-01). |
| P Observability | PARTIAL | Logs, per-query audit rows, latency, tokens and cost. No health or readiness endpoints beyond Streamlit's, no correlation IDs, no dashboard (PR-08). |
| Q Performance and cost | PARTIAL | Dev p95 15.8 s against a 6 s target. Cost per query is logged in Rs. No stage breakdown (PR-10). |
| R Deployment | PARTIAL | The Docker image builds in CI. One Streamlit process; no worker; no volume or secrets guidance for production (PR-06). |
| S Backup and recovery | PARTIAL | `db backup` uses the SQLite backup API. There is **no restore command and no restore verification** (PR-07). Chroma and raw files are not backed up. |
| T UX | PARTIAL | Q&A with a verbatim source view, plus a change report tab. No monitor, library or health pages. |
| U API | MISSING | `api.py` is a stub (FastAPI is pinned) (PR-13). |
| V Applicability | MISSING | Out of scope until labelled entity categories exist (PR-14). |
| W Impact and actions | MISSING | (PR-14) |
| X Auditability | PARTIAL | Query and citation logs; label history; fetch log (empty so far). The audit log can be changed (PR-15). |
| Y Scalability | PARTIAL | 3 documents, 966 chunks. Embedded Chroma and SQLite are adequate at this scale. |
| Z Docs and operations | PARTIAL | RUNBOOK, SOP and HANDOFF exist. No operations runbook for a monitoring service. |

## Answers to the 16 questions

1. **Can RegLens monitor RBI automatically?** No. Fetching is a manual CLI command (`reglens fetch`). There is no scheduler, no job table and no cron in CI (`ci.yml` triggers on push and pull request only).
2. **What happens when RBI modifies an existing document?** Nothing, until someone runs `fetch`. Then:
   - The new bytes overwrite `data/raw/<doc_id>.html`, so the old original is lost.
   - `fetch_log` records `changed`.
   - `parse` overwrites `data/processed/<doc_id>.jsonl` and registers a new version, but under the registry's `last_amended` date.
   - If nobody updated `sources.yaml`, that date is the old one. The new version then shares a date with the old one, and the old version's JSONL snapshot is overwritten (PR-03).
   - The index is not rebuilt until `reglens index` is run.
3. **Can it tell publication date from effective date?** In storage, yes: separate columns since C1. Effective dates come only from the registry or amendment footnotes, never inferred. But `publication_date` is just copied from the registry's `last_amended`, which is not an RBI-stated publication date (PR-03).
4. **Can it reproduce the regulation in force on a past date?** Only for diffs, and only for versions that were stored (`paragraphs_as_of`). Q&A cannot: the index holds only the current version, and as-of retrieval does not exist (PR-04).
5. **How does it prevent duplicate versions?** `UNIQUE(doc_id, content_sha256)` plus hash-idempotent registration. Identical content is never stored twice. Two different contents with the same date are not prevented (PR-03).
6. **How does it recover after a failed fetch?**
   - Retries with exponential backoff, honouring Retry-After, with timeouts.
   - Atomic file writes, so a failed download never replaces a good file.
   - A `failed` row in `fetch_log`.
   - No automatic retry later; a person must re-run the command.
7. **Can monitoring run independently of Streamlit?** Fetching already runs from the CLI, not Streamlit. But no monitoring service exists to run at all (PR-01).
8. **Can multiple users use it safely?** No. There is no authentication, authorisation or per-user data separation. SQLite allows one writer at a time. The only abuse control is a per-session question cap. Suitable for one local user (PR-05, PR-11).
9. **Is the database architecture appropriate?** For a single user or a small read-mostly internal pilot on one host: yes (SQLite WAL, foreign keys, migrations, transactions). For concurrent multi-user writes or several hosts: no; plan a PostgreSQL path (PR-11).
10. **Are answers grounded in the correct regulatory version?** In the current version, yes: chunks carry `version_date`. Since C4a the cited stored text is checked against what was retrieved, and the version is never guessed when ambiguous. Not for historical questions (Q4).
11. **Has the held-out evaluation been run and passed?** No. It is not completed (see Evidence) and is re-running now. No held-out number exists.
12. **Is change classification evaluated on human labels?** No. `eval/changes.jsonl` is empty and no older RBI versions are stored. Its accuracy is unknown.
13. **Can it recover from database and model-provider failures?**
    - Model: typed errors, retries with backoff, a daily-quota abort that writes no partial eval results, and a refusal on generation failure.
    - Database: writes roll back on error. There is no restore procedure or check (PR-07).
14. **Can it run continuously on a deployed server?** Not as a monitoring system: the container runs only the UI, with no worker, schedule or persistent-volume guidance (PR-01, PR-06).
15. **What must be fixed before an internal pilot?** Critical and High gaps:
    - PR-01 monitoring worker and job table.
    - PR-02 immutable raw archive.
    - PR-03 version identity and dates.
    - PR-05 authentication in front of the UI.
    - PR-07 verified restore.
    - A completed held-out evaluation.
16. **What must be fixed before compliance professionals rely on it?** Everything in 15, plus:
    - PR-04 as-of Q&A and future-effective handling.
    - PR-09 human-labelled change-classification evaluation meeting its targets.
    - PR-12 amendment linkage.
    - PR-15 tamper-evident audit.
    - PR-10 latency within target.
    - Approved document coverage beyond 3 documents.
    - A documented human-review workflow.

## Unverified claims (not tested in this audit)

- Behaviour against live RBI pages: no fetch was made.
- Parser coverage of RBI documents other than the three registered.
- Docker container behaviour at runtime: only the CI build is known to pass.
- Held-out answer quality, adversarial robustness, and any production latency.
