# Production implementation plan

The plan is ordered by the brief's principles: accuracy, evidence, version integrity, reliability,
then security. Work is split into checkpoints, not dates. Each checkpoint stops for approval.
Gap IDs refer to [PRODUCTION_GAP_REGISTER.md](PRODUCTION_GAP_REGISTER.md).

| Checkpoint | Gaps | Objective | Acceptance (verified by) | Blockers |
|---|---|---|---|---|
| **P1 Version integrity + monitoring foundation** | PR-02, PR-03, PR-01 (core) | Archive raw bytes write-once. Reject same-date content conflicts. Add monitor run/check tables with explicit states. Add `reglens monitor run` with conditional GET and change detection. Recover interrupted runs. | Mocked-HTTP unit tests: 304, same hash, new hash, 5xx, timeout, restart. Migration test on a copy of the real DB. | none |
| P2 Worker + notifications + health | PR-01 (loop), PR-06, PR-08 | `monitor loop` with graceful stop. Notifier outbox. `reglens health`. Compose file with a worker service. | Loop test with a fake clock; SIGTERM test; compose config validated | hosting choice for a real deployment |
| P3 Verified backup and restore | PR-07 | `db backup --verify`, `db restore` | Corrupt-and-restore test | none |
| P4 As-of Q&A | PR-04 | Index all versions. Retrieval filtered by version in force. Future-effective labelling. | Synthetic multi-version fixtures | older RBI versions for real use |
| P5 API + auth | PR-13, PR-05 | FastAPI over the service layer. Token auth and roles. Rate limit. | 401/403 tests. Contract tests. | SSO choice for the UI |
| P6 Change review workflow | PR-09, PR-12 | Approve / correct / reject. `unclassified`. Amendment links. | Unit tests; metrics once labels exist | user labels |
| P7 Latency | PR-10 | Per-stage timings, measured optimisations | Before/after on dev (never held-out) | Gemini quota |
| P8 Audit integrity | PR-15 | Hash-chained audit rows and a `verify` command | Tamper test | none |
| P9 Final review | all | The docs listed in brief §17, with a scorecard backed by evidence | — | — |

The plan doesn't use calendar dates. Applicability, impact and actions (PR-14) wait for
verified entity data.
