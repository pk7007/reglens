# RegLens: Local demo script (about 10 minutes)

No GCP project with billing is configured, so the demo runs locally. Informational only, verify against
the official RBI text.

## Before the demo (once)
```powershell
.venv\Scripts\Activate.ps1
python -m reglens.cli fetch; python -m reglens.cli parse
python -m reglens.cli db migrate; python -m reglens.cli db load
python -m reglens.cli index          # embeddings are cached; reruns are free
```
`.env` needs `GEMINI_API_KEY` and `QUESTION_HASH_KEY` (never shown on screen).

## 1. Cited answer (CLI)
```powershell
python -m reglens.cli ask "How often must a bank update the KYC of high-risk customers?"
```
Point out: `[KYC §42(1)]` citation with URL and version date, the disclaimer, and the log line with
latency, tokens and cost in Rs.

## 2. Verification
```powershell
python -m reglens.cli verify "What must a digital lending app not access on a borrower's phone?"
```
Each claim is checked against its cited paragraph by a separate prompt; unsupported claims are removed.

## 3. Refusal
```powershell
python -m reglens.cli ask "What is the current policy repo rate?"
```
Expect "Not covered in the indexed RBI documents." with the closest paragraphs.

## 4. UI
```powershell
streamlit run src/reglens/ui.py
```
Ask tab: same answer with sources and version dates. Change report tab: stored versions or a pasted
circular, aligned paragraph by paragraph.

## 5. Audit trail
```powershell
python -m reglens.cli db show --last 5
```
Every question above is one row (question stored only as an HMAC digest).

## 6. Evaluation
Show `eval/retrieval_comparison.md`, `eval/qa_dev_report.md` and `eval/calibration.json`; explain that
held-out numbers wait for question approval and that thresholds were set on dev only.
