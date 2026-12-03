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

## Common commands

```powershell
python app.py        # run
pytest               # tests
ruff check .         # lint
ruff format .        # format
```
