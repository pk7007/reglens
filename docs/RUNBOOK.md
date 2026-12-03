# RegLens: Runbook

All commands run from the project root with the venv active (`.venv\Scripts\Activate.ps1`).
`python -m reglens.cli` is abbreviated `reglens`.

## First run / rebuild everything
1. `reglens fetch` downloads the RBI documents in `data/sources.yaml` (polite: delay, retries, size cap).
2. `reglens parse` writes `data/processed/<DOC_ID>.jsonl` and a parse report per document.
3. `reglens db migrate` then `reglens db load` registers each parsed document as a version.
4. `reglens index` chunks, embeds (cached in `data/cache/embeddings`) and syncs Chroma (`data/index`).
   Free tier: about 50-90 chunks a minute; a rerun resumes from the cache and re-embeds nothing.
5. `reglens ask "question"`, or `streamlit run src/reglens/ui.py`.

## Rebuild the index only
`reglens index` is idempotent: it upserts new chunks and deletes stale ids. To start clean, delete
`data/index/` (the embedding cache in `data/cache/` makes the rebuild free and fast).

## Inspect the database (`data/reglens.db`)
- `reglens db status`: schema version and row counts (never creates the file).
- `reglens db show --last 10`: recent queries (no question text) and eval runs.
- All reads and writes go through `src/reglens/db/repository.py`; use the commands above rather
  than ad hoc SQL.

## Back up and restore
- `reglens db backup --to backups/reglens-YYYYMMDD.db`: consistent online copy (SQLite backup API,
  safe with WAL); refuses to overwrite an existing file. Keep backups outside git (`data/` and
  `backups/` hold answer text).
- Restore: stop the app, replace `data/reglens.db`, run `reglens db migrate` (idempotent).

## Reset
Stop the app, move `data/reglens.db*` aside, run `reglens db migrate` and `reglens db load`.

## Rotate QUESTION_HASH_KEY
1. Generate a new key: `python -c "import secrets; print(secrets.token_hex(32))"`.
2. Replace `QUESTION_HASH_KEY` in `.env` (never commit it); restart the app.
3. Note the rotation date in the Progress Log: digests before and after it cannot be matched.

## Read the logs
Each answer writes one `query_logged` line (query id, refused, latency, tokens, cost, model,
config hash, sources) and one `queries` row. Errors write `status=error` rows with the error type.

## Roll back a change
`git revert <commit>`; if a migration was added, restore the pre-change database backup (migrations
are forward-only). Rebuild the index if chunking or embedding settings changed.

## Eval regression check
`reglens eval --stage retrieval` (dev, no LLM cost) and `reglens eval --stage full` (dev). Compare with
the last `eval_runs` rows (`reglens db show`). Held-out runs need `--approved-heldout` and only after the
questions are approved; never tune on held-out results.
