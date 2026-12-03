# RegLens: Audit (written in Phase 7)

## Known dependency findings (open; resolve or document in P6.9)
- 2026-12-03, `pip-audit -r requirements.txt`: chromadb 1.5.9 has PYSEC-2026-311, PYSEC-2026-3813, PYSEC-2026-3814, PYSEC-2026-3815; no fix version published. Not suppressed, so the CI pip-audit step fails until resolved.
