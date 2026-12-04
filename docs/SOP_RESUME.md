# SOP: resume RegLens on another session or machine

## 1. Get the code (2 min)
Same laptop:
```powershell
cd C:\Users\praveenkeshavan.p\Projects\saksoft-internship
git pull
```
New machine:
```powershell
git clone https://github.com/pk7007/reglens.git; cd reglens
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt; pip install -e .
copy .env.example .env    # then fill GEMINI_API_KEY and QUESTION_HASH_KEY (never commit .env)
```
Use the SAME `QUESTION_HASH_KEY` as before if you want old audit rows to stay comparable.
To make a new one: `python -c "import secrets; print(secrets.token_urlsafe(48))"`

## 2. Check it works (1 min)
```powershell
.venv\Scripts\Activate.ps1
pytest -q                  # expect: all passed
ruff check --quiet .       # expect: no output
```

## 3. Rebuild data (new machine only, ~5 min; skip on the same laptop)
```powershell
python -m reglens.cli fetch
python -m reglens.cli parse
python -m reglens.cli db migrate
python -m reglens.cli db load
python -m reglens.cli index      # embeddings are cached; reruns cost nothing
```

## 4. Smoke test (1 min)
```powershell
python -m reglens.cli ask "How often must a bank update the KYC of high-risk customers?"
```
Expect: citation `[KYC §42(1)]`, a version date, "Informational only, verify against the official RBI text".

## 5. Tell Claude Code
Open Claude Code in the project folder and type: `read docs/HANDOFF.md and continue`.
Then, in this order:
1. `run held-out`: one-time held-out eval (questions already approved), writes `eval/qa_report.md`.
   Takes about 15 minutes. Never tune anything after seeing it.
2. Send older RBI document links (KYC, CB_CREDIT, CIC); Claude loads them and prints change pairs.
3. You label 15-20 pairs in `eval/changes.jsonl` (see `eval/CHANGES_LABELLING.md`); Claude builds
   change classification and `eval/changes_report.md`.
4. Optional: latency fix (dev split only; revert if any dev metric drops), FastAPI.

## 6. Before you stop for the day
```powershell
git status                 # nothing from data/ or .env must be listed as staged
git add -A; git commit -m "<type>(<task-id>): <summary>"; git push
```
Check CI: https://github.com/pk7007/reglens/actions (green = passed).

## If something breaks
- `429` per-minute errors: wait a minute and rerun; embeddings resume from cache.
- `429` "requests per day" (free tier, 1000 embeds/day): wait for the reset time in the message (next day), then rerun.
- `UnicodeEncodeError` in the console: `$env:PYTHONIOENCODING="utf-8"`.
- "index not ready": run `python -m reglens.cli index`.
- UI: `streamlit run src/reglens/ui.py` then open http://localhost:8501.
