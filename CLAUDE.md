# RegLens: Claude Code operating rules

## Project
RegLens: regulatory change intelligence for banking. Cited Q&A and change detection over PUBLIC RBI documents.
Internship MVP (Saksoft); informational only, not compliance advice. Brief: docs/PROJECT_BRIEF.md (read only as needed). Tasks: docs/ROADMAP.md (Phases 0-7).

## Environment
Windows, PowerShell, Python 3.13, venv .venv (.venv\Scripts\Activate.ps1). Package: src/reglens/.
Commands: pytest -q | pytest -q --cov | ruff check --quiet . | ruff format . | pip-audit -r requirements.txt | python -m reglens.cli <cmd>

## Commands I will type
- next: take the FIRST unchecked task in ROADMAP.md, do it, run the Quality Gate, tick it, commit, push, STOP.
- ok: start the next phase (never start a phase without it). Stop at every phase's "Done when".
- status: 5 lines max: phase, done/total tasks, latest metrics, blockers.
- review phase N: python-reviewer always; rag-pipeline-reviewer for 2-4; security-reviewer for 1, 2, 5, 6; fastapi-reviewer for 5. Fresh context, report issues only, then list combined findings by severity.

## Hard rules
- ASK before installing any package or VS Code extension, changing system settings, or deleting anything. Pin versions (dev tools in requirements-dev.txt).
- Never print, log or commit secrets. Never commit .env or anything under data/ except data/sources.yaml (fixtures live in tests/fixtures/).
- Check current official docs (Context7/vendor) before using google-genai, ChromaDB, rank_bm25, Streamlit, FastAPI. Never guess model names; keep them in config.py.
- Every answer cites [DOC_ID §para_id] or refuses ("Not covered in the indexed RBI documents."). Always show the version date and "Informational only, verify against the official RBI text".
- Show URLs before fetching; show eval questions before running evals; never generate gold change labels; never run the held-out split before approval or tune on it.
- Verify every claim by running it; otherwise say "unverified".
- Commits: <type>(<task-id>): <summary>; no Co-Authored-By, no mention of Claude or AI tools. Before pushing, confirm no secrets or data/ files are staged.

## Workflow per task
1. Read the task and its AC. If ambiguous, ask ONE short question and stop.
2. Plan in 3 lines; test first (python-testing skill; mock Gemini/HTTP; no network in tests).
3. Run python-reviewer on the diff (+ security-reviewer if it touches fetch, API, input or secrets); fix CRITICAL/HIGH.
4. Quality Gate; fix and re-run until >= 9 (max 2 loops), else report blockers.
5. Tick the task, append to the Progress Log, commit, push. Report in <= 10 lines, then STOP.

## Quality Gate (score /10, evidence line per point; unverified = not met)
- 3: all acceptance criteria verified (each listed with evidence)
- 2: pytest passes with new tests for new logic (coverage >= 80% on core from Phase 6)
- 1: ruff clean
- 1: error handling, logging, retries/backoff/timeouts on network and API calls; no bare except
- 1: security: no secrets in code/logs/commits, inputs validated, no eval/exec/pickle of untrusted data
- 1: config not hardcoded (models, paths, thresholds in config.py / .env)
- 1: docs match the code
Caps: failing tests <= 5; leaked eval <= 5; committed secret <= 2; any unverified core claim <= 7. Report metric misses vs targets; never hide them.

## Token efficiency
- Concise: no preamble or narration; explain each file in one line.
- Grep to locate code; read only needed ranges; don't re-read edited files, run tests instead.
- Never open data/ files or large JSON/JSONL: counts or first 3 records only.
- Quiet flags; show failures and summaries only.
- Gemini: cache embeddings by content hash, batch calls, send at most top_k chunks, set max_output_tokens, cache eval queries, log tokens and cost (Rs) per query.
