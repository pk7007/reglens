# Labelling amendment pairs (Phase 6, user task)

RegLens never generates gold change labels. Please label 15-20 pairs in `eval/changes.jsonl`,
one JSON object per line:

```json
{"pair_id": "KYC-001", "doc_id": "KYC", "old_version": "2023-05-04", "new_version": "2025-06-12",
 "old_para_id": "42(1)", "new_para_id": "42(1)", "change_type": "relaxed",
 "effective_date": "2025-06-12", "note": "low-risk updation moved from 8 to 10 years"}
```

- `change_type`: one of `added`, `removed`, `modified`, `tightened`, `relaxed`, `renumbered`,
  `replaced` (split or merged), `clarification` (explanation added, obligation unchanged),
  `formatting` (case, punctuation or spacing only), `effective_date_change` (same text, new
  effective date in the amendment footnote).
- Use `null` for `old_para_id` (added) or `new_para_id` (removed).
- `tightened` = obligation stricter (shorter deadline, lower limit, new requirement);
  `relaxed` = less strict; `modified` = changed without a clear direction.

## Prerequisite: older versions
Only the current consolidated versions are indexed. Older versions must be fetched first:
add their RBI URLs (with dates) to `data/sources.yaml` under a version entry, or save the files in
`data/raw_manual/<DOC_ID>/<YYYY-MM-DD>.html`, then run `reglens parse` and `reglens db load`.
`reglens diff --doc KYC --old <date> --new <date>` then lists the aligned candidate pairs to label.
Label from the two texts yourself, not from `--classify` output (that would bias the labels).
`reglens eval --stage changes` then scores the rules per type (precision / recall / F1) and lists
every miss in `eval/changes_report.md`.
