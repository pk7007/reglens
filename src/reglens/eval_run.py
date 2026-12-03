"""Eval orchestration: wire evaluate.py to the real index, models, SQLite and report files."""

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from reglens import audit
from reglens.config import PROJECT_ROOT, Settings
from reglens.db import repository as repo
from reglens.evaluate import (
    TARGETS,
    AskOutcome,
    Metrics,
    Question,
    QuestionResult,
    calibrate_threshold,
    compute_metrics,
    leakage_check,
    load_questions,
    run_full,
    run_retrieval,
    save_json,
    select_split,
    split_hash,
    target_status,
)
from reglens.retrieve import HybridIndex

logger = logging.getLogger(__name__)

EVAL_DIR = PROJECT_ROOT / "eval"
QA_FILE = EVAL_DIR / "qa.jsonl"
MODES = ("vector", "bm25", "rrf", "ensemble")


def _record(settings: Settings, eval_set: str, split: str, model: str, metrics: Metrics) -> str:
    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        return audit.record_eval_run(
            conn,
            settings,
            eval_set=eval_set,
            split=split,  # type: ignore[arg-type]
            model_name=model,
            metrics={k: v for k, v in asdict(metrics).items() if k != "extra"} | metrics.extra,
        )
    finally:
        conn.close()


def retrieval_eval(
    settings: Settings, index: HybridIndex, split: str, *, allow_heldout: bool, modes=MODES
) -> dict[str, tuple[Metrics, list[QuestionResult]]]:
    questions = load_questions(QA_FILE)
    leak = leakage_check(questions)
    chosen = select_split(questions, split, allow_heldout=allow_heldout)
    out: dict[str, tuple[Metrics, list[QuestionResult]]] = {}
    for mode in modes:

        def search(text: str, mode: str = mode) -> tuple[list[tuple[str, str]], float]:
            result = index.search(text, mode=mode)
            return [(h.chunk.doc_id, h.chunk.para_id) for h in result.hits], result.max_relevance

        results = run_retrieval(chosen, search)
        metrics = compute_metrics(results)
        metrics.extra = {
            "mode": mode,
            "split_hash": leak[f"{split}_hash"] if split != "all" else "",
        }
        run_id = _record(settings, f"qa-retrieval-{mode}", split, settings.embedding_model, metrics)
        logger.info("retrieval %s %s: hit@5=%s run_id=%s", split, mode, metrics.hit_at_5, run_id)
        out[mode] = (metrics, results)
    return out


def calibrate(settings: Settings, index: HybridIndex) -> dict[str, object]:
    """Calibrate the refusal threshold on dev with the configured retrieval mode."""
    questions = load_questions(QA_FILE)
    dev = select_split(questions, "dev", allow_heldout=False)
    mode = settings.retrieval_mode
    results = retrieval_eval(settings, index, "dev", allow_heldout=False, modes=(mode,))[mode][1]
    cal = calibrate_threshold(results, split_hash(dev))
    save_json(cal, EVAL_DIR / "calibration.json")
    logger.info(
        "calibrated refusal threshold on dev: %.4f (dev_hash=%s)", cal.threshold, cal.dev_hash
    )
    return asdict(cal)


def full_eval(
    settings: Settings, index: HybridIndex, split: str, *, allow_heldout: bool, ask_fn
) -> tuple[Metrics, list[QuestionResult]]:
    questions = load_questions(QA_FILE)
    leak = leakage_check(questions)
    chosen = select_split(questions, split, allow_heldout=allow_heldout)
    pause = 2 * 60.0 / settings.chat_requests_per_minute
    results = run_full(chosen, ask_fn, pause_s=pause)
    metrics = compute_metrics(results)
    metrics.extra = {
        "mode": settings.retrieval_mode,
        "refusal_threshold": settings.refusal_threshold,
        "split_hash": leak.get(f"{split}_hash", ""),
    }
    _record(settings, "qa-full", split, settings.chat_model, metrics)
    save_json(
        {"metrics": asdict(metrics), "results": [asdict(r) for r in results]},
        EVAL_DIR / f"qa_{split}_results.json",
    )
    return metrics, results


def ask_outcome(result) -> AskOutcome:  # result: service.AskResult
    ver = result.verification
    claims = ver.claims if ver else []
    judged = claims  # unverified claims (supported=None) count as not supported
    return AskOutcome(
        retrieved=[(h.chunk.doc_id, h.chunk.para_id) for h in result.generation.hits],
        max_relevance=result.answer.confidence or 0.0,
        refused=result.answer.refused,
        answer=result.answer.text,
        supported_claims=sum(bool(c.supported) for c in judged),
        judged_claims=len(judged),
        cost_inr=result.answer.cost_inr,
    )


def _fmt(value: object) -> str:
    if value is None:
        return "not measured"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def write_report(
    path: Path,
    title: str,
    split: str,
    metrics: Metrics,
    results: list[QuestionResult],
    notes: list[str],
) -> None:
    """Markdown report: each metric vs target, the five worst failures, leakage check."""
    questions = {q.qid: q for q in load_questions(QA_FILE)}
    leak = leakage_check(list(questions.values()))
    status = target_status(metrics)
    lines = [
        f"# {title}",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. Split: **{split}** "
        f"({metrics.n} questions, {metrics.errors} errors).",
        "",
        "| Metric | Value | Target | Status |",
        "|---|---|---|---|",
    ]
    for name, (op, target) in TARGETS.items():
        lines.append(
            f"| {name} | {_fmt(getattr(metrics, name))} | {op} {target} | {status[name]} |"
        )
    lines += ["", "## Five worst failures", ""]
    failures = [
        r
        for r in results
        if r.error
        or (r.answerable and (r.hit is False or r.refused))
        or (not r.answerable and r.refused is False)
        or (r.judged_claims > r.supported_claims)
    ]
    for r in failures[:5]:
        q = questions[r.qid]
        expected = ", ".join(f"{e.doc_id} §{e.para_id}" for e in q.expected) or "refusal"
        got = ", ".join(f"{d} §{p}" for d, p in r.retrieved[:5]) or "-"
        lines.append(
            f"- **{r.qid}** {q.question} | expected {expected} | top-5 {got} | "
            f"refused={r.refused} hit={r.hit} relevance={r.max_relevance:.3f} "
            f"claims {r.supported_claims}/{r.judged_claims} | error={r.error}"
        )
    if not failures:
        lines.append("- none")
    lines += [
        "",
        "## Leakage check",
        "",
        f"- dev {leak['dev']} / held-out {leak['heldout']} questions; duplicate ids "
        f"{leak['duplicate_qids'] or 'none'}; shared question text "
        f"{leak['shared_questions'] or 'none'}.",
        f"- dev hash {leak['dev_hash']}, held-out hash {leak['heldout_hash']}.",
        "- The refusal threshold was calibrated on dev only "
        "(eval/calibration.json records the dev hash).",
        "",
        "## Notes",
        "",
        *[f"- {n}" for n in notes],
    ]
    from reglens.sources import atomic_write_bytes

    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode("utf-8"))


def comparison_table(results: dict[str, tuple[Metrics, list[QuestionResult]]]) -> str:
    rows = ["| Mode | hit@5 | n |", "|---|---|---|"]
    for mode, (m, _) in results.items():
        rows.append(f"| {mode} | {_fmt(m.hit_at_5)} | {m.n} |")
    return "\n".join(rows)


def comparison_notes(
    results: dict[str, tuple[Metrics, list[QuestionResult]]], default_mode: str
) -> list[str]:
    """Decision notes derived from the numbers (no hand-written claims)."""
    scores = {mode: m.hit_at_5 for mode, (m, _) in results.items()}
    notes = [f"Default retrieval mode (config): {default_mode}."]
    if "rrf" in scores and "ensemble" in scores:
        a, b = scores["rrf"], scores["ensemble"]
        verdict = "tie" if a == b else ("rrf higher" if (a or 0) > (b or 0) else "ensemble higher")
        notes.append(
            f"Parity: our deterministic RRF hit@5={_fmt(a)} vs LangChain EnsembleRetriever "
            f"hit@5={_fmt(b)} ({verdict}). RRF stays default unless the ensemble is higher."
        )
    notes.append("Dev split only; held-out numbers wait for question approval.")
    return notes


DEMO_QUERIES = (
    "How often must high-risk customers' KYC be updated?",
    "Into which account must a digital loan be disbursed?",
    "What compensation is paid if a credit information complaint is not resolved in 30 days?",
)


def retrieval_comparison_report(
    index: HybridIndex,
    results: dict[str, tuple[Metrics, list[QuestionResult]]],
    path: Path,
    notes: list[str],
) -> None:
    """eval/retrieval_comparison.md: dev hit@5 per mode plus top-5 for three demo queries."""
    from reglens.sources import atomic_write_bytes

    lines = [
        "# Retrieval comparison (dev split)",
        "",
        comparison_table(results),
        "",
        "## Top 5 for three demo queries",
    ]
    for query in DEMO_QUERIES:
        lines += ["", f"**{query}**", "", "| Mode | Top 5 (doc §para) | best relevance |"]
        lines.append("|---|---|---|")
        for mode in results:
            res = index.search(query, mode=mode)
            top = ", ".join(f"{h.chunk.doc_id} §{h.chunk.para_id}" for h in res.hits)
            lines.append(f"| {mode} | {top} | {res.max_relevance:.3f} |")
    lines += ["", "## Decision", "", *[f"- {n}" for n in notes]]
    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode("utf-8"))


def dump(obj: object) -> str:
    return json.dumps(obj, indent=2, default=str)


__all__ = [
    "AskOutcome",
    "Question",
    "ask_outcome",
    "calibrate",
    "comparison_table",
    "dump",
    "full_eval",
    "retrieval_eval",
    "write_report",
]
