# RegLens: Enhancement roadmap (checkpoints, not dates)

Order: accuracy -> traceability -> reliability -> UX -> features. Each checkpoint: tests first,
full regression, python-reviewer (+ security-reviewer where input/fetch/API change), docs updated,
commit only with the user's permission. Status of the existing MVP: `docs/ROADMAP.md`.

| CP | Prompt phase | Objective | Acceptance criteria | Blockers |
|---|---|---|---|---|
| C0 | 0 | Baseline audit | 4 audit docs; checks re-run | done 2026-12-04 |
| C1 (done 010e122) | 1 | Regulatory data foundation | Migration 3 additive, data preserved; every paragraph row has text + version provenance; amendment refs stored with instrument and effective date; publication vs effective date separate (NULL when unknown); fetch log (new / changed / unchanged / failed) + parse report stored; `db status` warns on failed fetch, missing raw file or unparsed blocks (a separate `sources check` command was not needed) | none |
| C2 (code done; held-out + adversarial runs pending) | 9 (part) | Evaluation depth | MRR, nDCG@5, precision@k, recall@k; citation precision / completeness; unsupported-claim rate; adversarial, out-of-scope and injection questions (dev/held-out split preserved); held-out run once | Quota; user approval of new questions |
| C3 | 2 | Change intelligence | Older versions loaded; extended change types (added, removed, modified, tightened, relaxed, replaced, renumbered, clarification, effective-date change, superseded); formatting-only vs substantive flag; rules first, LLM optional with pydantic output; human correction with history; precision / recall / F1 per type on user labels | User: older RBI versions + labels |
| C4 | 3 | Answer reliability and presentation | Answer shows verbatim source text separately from AI summary, title, version, publication and effective dates, related provisions; contradiction flag; metadata filter by doc / date; as-of retrieval; latency work measured on dev (revert on any dev regression) | C1; C3 for as-of |
| C5 | 10 | API | FastAPI `/search`, `/ask`, `/documents`, `/diff`, `/changes`; documented contracts and errors; same service functions as CLI; rate limit | C1, C4 |
| C6 | 7, 8 | UI modules + security | Dashboard, Q&A, Change Intelligence (side by side), Library, Audit & Evaluation; empty / loading / error states; login decision before any non-localhost deployment | C1-C5 |
| C7 | 4 | Applicability (limited) | Institution profile; only entity categories stated in source text; direct text vs inferred labelled; human review flag; tests for applicable / not / conditional / ambiguous | C3 |
| C8 | 5, 6 | Potential impact + actions | "Potential impact" records with source, evidence, confidence, review status; action workflow (Identified ... Completed, Not Applicable, No Action Required) with history | C7 |

Not ready until built and validated: applicability, impact mapping, action tracking (C7-C8).
