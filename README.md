# Saksoft AI/ML Internship Project

## Layout

```
app.py                     entry point
src/reglens/               project package (config.py holds paths/settings)
data/raw, data/processed   datasets (git-ignored)
models/                    trained model artifacts (git-ignored)
notebooks/                 exploration notebooks
tests/                     pytest tests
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
python app.py        # run
pytest               # tests
ruff check .         # lint
ruff format .        # format
```
