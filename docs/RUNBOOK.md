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
  safe while the worker writes); refuses to overwrite an existing file. The copy is a single
  file (no -wal). It is integrity-checked, and `<backup>.manifest.json` is written next to it
  (sha256, size, schema version, row counts). Keep backups outside git (`data/` and `backups/` hold
  answer text).
- `reglens db verify --from FILE` checks a backup against its manifest: the hash, `PRAGMA
  integrity_check`, the schema version, the row counts, and that the file holds exactly the
  tables, indexes, triggers and views this code creates (an extra trigger or view is refused).
  The file is opened read-only with defensive SQLite settings. It exits 0 when ok and 1 with every problem listed. Run it after copying backups elsewhere.
  The manifest detects corruption and accidental edits, not tampering: anyone who can change the
  backup can also change its manifest.
- `reglens db restore --from FILE`:
  1. refuses while the monitor worker or a recent RUNNING monitor run is live (`--force`
     overrides; a worker stopped with SIGTERM/Ctrl+C records `stopped_at` and no longer
     counts), and always refuses while another process holds a write lock on the database;
     while it runs, `data/.maintenance.lock` makes monitor runs skip;
  2. refuses a backup that fails verification;
  3. copies the backup beside the database and checks the copy's hash;
  4. moves `reglens.db`, `-wal` and `-shm` to `data/pre-restore/<UTC time>/`, swaps the copy in,
     and checks the hash again.
  Any failure (also Ctrl+C) puts the original files back; if that itself fails, the error names
  the files to move back by hand. Nothing is deleted: a copy that failed its check is kept as
  `.reglens.db.restore-<time>`, a failed backup as `.<name>.failed`. On POSIX, also stop the UI
  and API: an idle open connection does not hold a lock and would keep writing to the moved file. Close the UI first (on Windows an
  open database cannot be moved). Then run `reglens db migrate` if the backup's schema is older,
  and `reglens health`.
- Not in the database backup: the Chroma index (rebuild with `reglens index`; the embedding cache
  makes it cheap) and `data/raw/archive/` (copy the folder; its files are write-once and named by
  their sha256).
- Restore only backups you made yourself.
- Verified on 2026-12-04: a backup of the real database (schema 4, 961 paragraphs) was made,
  verified and restored into an empty scratch data folder, with identical row counts. Tests also
  cover restoring a corrupted live database.

## Monitoring and health
- `reglens monitor loop` is the worker; `reglens monitor run` does one pass; `reglens monitor
  status` shows recent runs.
- `reglens health [--json] [--require-worker]` exits 0 when ok, 1 on a warning and 2 on a failure.
- The worker's state is in `data/monitor/worker.json`. Events are in `data/monitor/outbox.jsonl`.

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
