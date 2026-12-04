# RegLens: Target architecture

Decision: keep the current stack (Python 3.13, LangChain for model plumbing, Gemini, Chroma
embedded, rank_bm25, SQLite via one repository module, Streamlit, Docker). No replacement is
justified by the audit: every gap is a missing layer, not a wrong technology. FastAPI is added
only in checkpoint C5 (already pinned as the planned API framework in the project brief).

## Layers

```mermaid
flowchart TB
  subgraph Sources["1. Source registry (sources.py)"]
    REG[sources.yaml: approved docs, type, ref, dates] --> FL[fetch_log: every attempt, status, hash]
  end
  subgraph Store["2. Version store with provenance (versions.py, repository.py)"]
    DV[document_versions: publication_date, effective_date, source_url, raw_path, fetched_at]
    PA[paragraphs: id, heading path, TEXT, hash]
    AM[paragraph_amendments: action, instrument, effective_date, footnote text]
    PR[parse_reports]
  end
  subgraph Retrieval["3. Retrieval + answers (retrieve, generate, verify)"]
    IDX[Chroma + BM25 + RRF, metadata: doc, version, dates]
    ANS[answer = source text block + AI summary, citations, dates, caveats]
  end
  subgraph Change["4. Change intelligence (align.py + classify.py)"]
    AL[deterministic alignment] --> CL[classification: rules first, LLM optional, human correction]
    CL --> CR[change_records + change_label_history]
  end
  subgraph Later["5-7. Applicability, impact, actions (later, labelled not-ready)"]
    AP[applicability: explicit entity categories only]
    IM[potential impact mapping]
    AC[actions: status workflow + history]
  end
  AUD[(audit: queries, citations, eval_runs)]
  UI[Streamlit modules] & API[FastAPI C5] --> Retrieval & Change & Store
  Retrieval --> AUD
  Sources --> Store --> Retrieval
  Store --> Change --> Later
```

## Principles
1. **Three kinds of content, never mixed:** source text (verbatim, from the stored version),
   deterministic transformations (alignment, counts, dates from source footnotes), AI
   interpretation (summaries, classifications), each labelled in storage and UI.
2. **Dates:** `publication_date` (issue / "updated as on") and `effective_date` (only from explicit
   source text, e.g. amendment footnotes, or a user-confirmed registry entry) are separate fields;
   unknown stays NULL, never guessed.
3. **Provenance:** every paragraph row links to a version, which links to a source URL, raw file
   hash and fetch time.
4. **All SQL in `db/repository.py`**, additive numbered migrations in `schema.sql`.
5. **Trust logic framework-independent** (refusal, citation validation, alignment, evaluation).
6. **Human in the loop** for change classification, applicability and impact; AI output is a
   suggestion with evidence and confidence, never a determination.

## Out of scope for the MVP
Multi-tenant identity, enterprise GRC features, OCR (unless a scanned source is approved),
non-RBI regulators, automated legal conclusions.
