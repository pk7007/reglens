# Production test strategy

## Principles
- Deterministic tests use **mocked HTTP and mocked models**. No test touches the network: the existing guard fixtures and `httpx.MockTransport` are used.
- Fixtures are synthetic and say so in their docstrings. Real RBI text appears only in approved, reproducible integration runs.
- Held-out questions are never used for development or threshold tuning. Held-out runs need the `--approved-heldout` flag and run once, from a frozen worktree of a commit.
- Gold change labels are written by humans only. RegLens never generates them.
- A metric is reported only from a recorded run (an `eval_runs` row or a log file). Misses against targets are reported, never hidden.

## Test layers

| Layer | What | Where / how |
|---|---|---|
| Unit | Parsers, classifier, repository, presentation, scoring | `tests/unit`, about 300 tests, 93% line coverage (2026-12-04) |
| Monitoring (P1+) | 304 / 200-same / 200-new / 5xx / timeout / Retry-After; interrupted-run recovery; no duplicate versions after repeated runs | `tests/unit/test_monitor.py` (mock transport, temp DB) |
| Versioning | Same-date conflict rejected; write-once archive; tamper detection; as-of selection; future-effective labelling (P4) | unit tests with synthetic versions |
| Migration | Every migration on a DB at the previous version, with rows kept | existing pattern in `test_changes_store.py` / `test_provenance.py`; plus a manual run on a backup copy of the real DB |
| Retrieval / RAG | hit@5, MRR, nDCG@5, citation precision and completeness, refusal accuracy | `reglens eval` (dev for development; held-out once) |
| Claim verification | Unsupported-claim rate, adversarial set (16 cases) | `eval --stage full`, `--stage adversarial` |
| Security | Markdown/HTML escaping, URL allowlist, prompt-injection cases, no secrets in logs, auth 401/403 (P5) | unit tests + adversarial set + `pip-audit` + security reviewer |
| Concurrency | Two monitor runs at once: only one may hold the run lock (P1). SQLite busy handling. | unit tests with two connections |
| Failure recovery | Quota abort writes no results. Interrupted monitor run is recovered. DB restore (P3). | unit tests |
| Backup / restore | Backup, corrupt, restore, integrity_check and row counts (P3) | unit test |
| Performance | p50/p95/p99 per stage from real runs only (P7) | `eval` records; never fabricated |
| Deployment | Image build in CI; compose config check; worker SIGTERM test (P2) | CI + local |

## Targets (criteria, not results)
- Retrieval hit@5 >= 90%.
- Faithfulness >= 95%.
- Refusal accuracy >= 90%.
- Change classification precision and recall >= 90%, once human labels exist.
- Zero fabricated citations.
- No open Critical or High security findings.
- No duplicate versions from repeated polling.
- Verified restore.
