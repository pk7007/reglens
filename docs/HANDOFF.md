# Handoff (2026-12-03)

State: Phases 0-4, P5.2, P5.4, P6.1-6.2, P7.1, P7.4-7.5, P8 done and pushed (origin/main 25e5bf5+).
217 tests pass, 91% cov. Dev metrics: all met except p95 latency 15.8 s (< 6 s target).

## Resume (full steps: docs/SOP_RESUME.md)
```powershell
git pull; .venv\Scripts\Activate.ps1; pytest -q
```
`.env` (not in git) holds GEMINI_API_KEY and QUESTION_HASH_KEY. On a new machine copy `.env`
or recreate it from `.env.example`, then run fetch, parse, db migrate, db load, index.

## Open items (in order)
1. APPROVED by user 2026-12-03 (eval/qa.jsonl as committed). First attempt 2026-12-03 stopped on the Gemini free-tier DAILY embed quota (1000 requests/day, gemini-embedding-2) before any report; no held-out results were produced. Retry after the quota resets. Run once:
   `python -m reglens.cli eval --stage full --split heldout --approved-heldout` -> eval/qa_report.md (P5.1, P5.3). Never tune after.
2. You: older RBI versions + 15-20 labels in `eval/changes.jsonl` (eval/CHANGES_LABELLING.md) -> build P6.3/P6.4.
3. DONE: GitHub Actions run 47093727666 (73a69e6): test + docker jobs green; P7.3 ticked.
4. Latency fix (try on dev only; revert if any dev metric drops).
5. Optional P7.2 FastAPI; low items in docs/AUDIT.md.
