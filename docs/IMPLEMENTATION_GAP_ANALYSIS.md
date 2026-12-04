# RegLens: Implementation gap analysis

Source: `docs/COMPREHENSIVE_AUDIT.md` (2026-12-04). Severity: Critical / High / Medium / Low.
Complexity: S (< 1 day), M (1-3 days), L (> 3 days).

| ID | Gap | Severity | Business impact | Technical impact | Complexity | Dependencies |
|---|---|---|---|---|---|---|
| G1 | Held-out evaluation never completed | High | Quality claims rest on dev questions only | Unknown generalisation; threshold margin untested | S (run) | Gemini daily quota reset |
| G2 | Amendment refs, effective dates, instruments parsed but not stored | High | Users cannot see which instrument changed a provision or when it took effect | Provenance lost after parse; change intelligence has no anchor | M | none |
| G3 | Publication vs effective date not modelled | High | Risk of presenting the wrong date as legally effective | Version rows carry one `version_date` only | S | G2 |
| G4 | Paragraph text not in DB (JSONL only) | Medium | Citation text unrecoverable if processed files are lost | Two sources of truth | S | none |
| G5 | Parse report not persisted | Medium | Silent extraction gaps invisible to reviewers | No history of parse quality | S | none |
| G6 | Fetch outcomes not persisted; no changed/missing/inaccessible check | Medium | Source changes go unnoticed | No monitoring | S-M | none |
| G7 | Only current versions loaded | High | Change comparison cannot be demonstrated | `diff` has nothing to compare | M | User: older RBI version URLs |
| G8 | No change classification, no human correction history | High | Core differentiator missing | `change_records` unused; types incomplete | L | G7, user labels |
| G9 | Retrieval metrics limited to hit@5 | Medium | Reviewers cannot judge ranking quality | No MRR/nDCG/precision@k | S | none |
| G10 | No citation precision/completeness, unsupported-claim rate, adversarial/historical sets | Medium | Reliability claims incomplete | Eval blind spots | M | User approval of new questions |
| G11 | Answers lack title, publication/effective date, supporting source text; AI text not separated from source text | Medium | Compliance reader must click through to verify | Presentation gap | S-M | G2, G3, G4 |
| G12 | p95 latency 15.8 s vs < 6 s | Medium | Slow demo | Two sequential LLM calls | M | Measure on dev only |
| G13 | No API | Low | No integration path | `api.py` stub | M | C1-C4 contracts |
| G14 | No authentication | Medium (if exposed) / Low (localhost) | Unsafe beyond localhost | — | M | Deployment scope decision |
| G15 | Audit log not tamper-evident | Low | Weak forensic value | — | S | none |
| G16 | No metadata filter / historical (as-of) retrieval | Medium | Cannot answer "what applied on date X" | Index holds current versions only | M | G7 |
| G17 | Applicability engine | Low (MVP) | Product vision item | New module + data | L | Explicit entity categories in source text; human review |
| G18 | Impact mapping | Low (MVP) | Product vision item | New module | L | G8, G17 |
| G19 | Action workflow | Low (MVP) | Product vision item | New tables + UI | M | G18 |
| G20 | No OCR for scanned PDFs | Low | Current sources are HTML | — | M | Only if a scanned source is approved |

Ordering principle: accuracy -> traceability -> reliability -> UX -> features. G2-G6 (C1) are first
because they are low risk, need no external input and unblock G8, G11 and G16.
