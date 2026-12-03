# RegLens: Audit

## Dependency findings (pip-audit)
- 2026-12-03, `pip-audit -r requirements.txt`: chromadb 1.5.9 has PYSEC-2026-311, PYSEC-2026-3813,
  PYSEC-2026-3814, PYSEC-2026-3815; no fix version published.
- All four affect the **ChromaDB server**: pre-auth/auth code injection via a remote model repository
  with `trust_remote_code` (311, 3814), and missing tenant authorisation in the server's RBAC provider
  (3813, 3815). RegLens runs Chroma **embedded in-process** (langchain-chroma, `persist_directory`),
  exposes no Chroma HTTP server, uses no Chroma auth provider and no Chroma embedding functions
  (embeddings come from LangChain). The vulnerable code paths are not reachable.
- Decision (2026-12-03): CI runs pip-audit with exactly these four IDs ignored. Guard:
  `tests/unit/test_repository.py::test_chroma_is_embedded_only` fails if `HttpClient`,
  `chromadb.Client(` or `trust_remote_code` appear in `src/`. Re-check monthly and remove the
  ignores when chromadb publishes a fix.
