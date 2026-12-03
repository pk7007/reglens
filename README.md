# RegLens

Regulatory change intelligence for banking: cited Q&A and change detection over public RBI
documents. Internship MVP (Saksoft). Informational only, verify against the official RBI text.

## Layout

```
src/reglens/        package: config, sources, fetch, parse, chunk, index, retrieve,
                    generate, verify, diff, cli, api, ui, logging_setup, errors
tests/unit, tests/integration, tests/fixtures   pytest (no network; saved HTML fixtures)
eval/               smoke.jsonl, qa.jsonl (dev/held-out), changes.jsonl, *_report.md
data/sources.yaml   committed source list; data/raw|processed|index|cache are git-ignored
docs/               brief, roadmap, architecture, runbook, audit, demo script, final report
```

## Setup (Windows PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pip install -e .
copy .env.example .env
```

## Configuration

Settings are loaded by `reglens.config.get_settings()` (pydantic-settings) from environment
variables, then `.env`. Every key is listed in `.env.example`:

| Key | Default | Notes |
|-----|---------|-------|
| `GEMINI_API_KEY` | unset | Secret (`SecretStr`): masked in logs and repr; required only for Gemini calls |
| `LOG_LEVEL` | `INFO` | DEBUG, INFO, WARNING, ERROR or CRITICAL |
| `RANDOM_SEED` | `42` | Integer |
| `DATA_DIR` | `data` | Relative paths resolve against the project root |

Invalid values fail at startup with a validation error. Never read `os.environ` directly.

## Common commands

```powershell
python -m reglens.cli # run (subcommands from Phase 1)
pytest -q            # tests
pytest -q --cov      # tests + coverage
ruff check .         # lint
ruff format .        # format
pip-audit -r requirements.txt  # dependency audit
```
