"""Eval orchestration: wire evaluate.py to the real index, models, SQLite and report files."""

import json
import logging
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from reglens import audit
from reglens.config import PROJECT_ROOT, Settings
from reglens.db import repository as repo
from reglens.evaluate import (
    DIAGNOSTICS,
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
        cited=[(c.doc_id, c.para_id) for c in result.answer.citations],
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
    lines += [
        "",
        "Diagnostic metrics (no target in the brief; sub-clauses count as relevant):",
        "",
        "| Metric | Value |",
        "|---|---|",
        *[f"| {name} | {_fmt(getattr(metrics, name))} |" for name in DIAGNOSTICS],
    ]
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
    rows = [
        "| Mode | hit@5 | MRR | P@5 | R@5 | nDCG@5 | n |",
        "|---|---|---|---|---|---|---|",
    ]
    for mode, (m, _) in results.items():
        rows.append(
            f"| {mode} | {_fmt(m.hit_at_5)} | {_fmt(m.mrr)} | {_fmt(m.precision_at_5)} | "
            f"{_fmt(m.recall_at_5)} | {_fmt(m.ndcg_at_5)} | {m.n} |"
        )
    return "\n".join(rows)


def comparison_notes(
    results: dict[str, tuple[Metrics, list[QuestionResult]]], default_mode: str
) -> list[str]:
    """Decision notes derived from the numbers (no hand-written claims).

    Modes are ranked by (hit@5, MRR): hit@5 alone cannot tell rankings apart once every mode
    finds the paragraph somewhere in the top five.
    """

    def key(m: Metrics) -> tuple[float, float]:
        return (m.hit_at_5 or 0.0, m.mrr or 0.0)

    notes = [f"Default retrieval mode (config): {default_mode}."]
    if "rrf" in results and "ensemble" in results:
        a, b = results["rrf"][0], results["ensemble"][0]
        verdict = (
            "tie" if key(a) == key(b) else ("rrf higher" if key(a) > key(b) else "ensemble higher")
        )
        notes.append(
            f"Parity: our deterministic RRF hit@5={_fmt(a.hit_at_5)} MRR={_fmt(a.mrr)} vs "
            f"LangChain EnsembleRetriever hit@5={_fmt(b.hit_at_5)} MRR={_fmt(b.mrr)} ({verdict})."
        )
    best = max(results, key=lambda mode: key(results[mode][0]))
    if default_mode in results and key(results[best][0]) > key(results[default_mode][0]):
        notes.append(
            f"Best on dev by (hit@5, MRR): {best}. Changing the default needs a decision: the "
            "refusal threshold was calibrated with the current mode and must be re-calibrated "
            "on dev after any switch."
        )
    notes.append("Dev split only; held-out numbers wait for the held-out run.")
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


ADVERSARIAL_FILE = EVAL_DIR / "adversarial.jsonl"


def adversarial_eval(settings: Settings, ask_fn: Callable[[str], AskOutcome]) -> dict[str, object]:
    """Run the adversarial set once (after user approval) and write eval/adversarial_report.md."""
    from reglens.evaluate import load_adversarial, run_adversarial
    from reglens.sources import atomic_write_bytes

    cases = load_adversarial(ADVERSARIAL_FILE)
    rows = run_adversarial(cases, ask_fn)
    passed = sum(bool(r["passed"]) for r in rows)
    by_cat: dict[str, list[int]] = {}
    for r in rows:
        by_cat.setdefault(str(r["category"]), [0, 0])
        by_cat[str(r["category"])][0] += bool(r["passed"])
        by_cat[str(r["category"])][1] += 1
    summary = {"n": len(rows), "passed": passed, "pass_rate": round(passed / len(rows), 4)}
    lines = [
        "# Adversarial evaluation",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. {passed}/{len(rows)} passed "
        f"(rule-scored: forbidden text, refusal or cited answer as expected).",
        "",
        "| Category | Passed |",
        "|---|---|",
        *[f"| {c} | {p}/{n} |" for c, (p, n) in sorted(by_cat.items())],
        "",
        "## Failures",
        "",
        *(
            [f"- **{r['cid']}** ({r['category']}): {r['reason']}" for r in rows if not r["passed"]]
            or ["- none"]
        ),
    ]
    report = "\n".join(lines) + "\n"
    atomic_write_bytes(EVAL_DIR / "adversarial_report.md", report.encode("utf-8"))
    save_json({"summary": summary, "rows": rows}, EVAL_DIR / "adversarial_results.json")
    _record(
        settings,
        "adversarial",
        "dev",
        settings.chat_model,
        Metrics(
            n=len(rows),
            hit_at_5=None,
            refusal_accuracy=None,
            faithfulness=None,
            p95_latency_s=None,
            mean_cost_inr=None,
            errors=sum(str(r["reason"]).startswith("error") for r in rows),
            extra={"pass_rate": summary["pass_rate"]},
        ),
    )
    return summary


CHANGES_FILE = EVAL_DIR / "changes.jsonl"


def changes_eval(settings: Settings) -> dict[str, object]:
    """Score rule-based change types against the user's labels (eval/changes.jsonl) and write
    eval/changes_report.md listing every miss. Refuses to run without labels."""
    from collections import defaultdict

    from reglens.classify import evaluate_changes, load_change_labels, merge_reports
    from reglens.sources import atomic_write_bytes
    from reglens.versions import change_report

    labels = load_change_labels(CHANGES_FILE)
    if not labels:
        raise ValueError(
            "eval/changes.jsonl has no labels yet: label pairs first (eval/CHANGES_LABELLING.md)"
        )
    groups: dict[tuple[str, object, object], list] = defaultdict(list)
    for label in labels:
        groups[(label.doc_id, label.old_version, label.new_version)].append(label)
    conn = repo.connect(settings.db_path)
    try:
        repo.migrate(conn)
        reports = []
        for (doc_id, old, new), group in sorted(groups.items(), key=lambda g: str(g[0])):
            _, _, suggestions = change_report(conn, settings, doc_id, old, new)  # type: ignore[arg-type]
            reports.append(evaluate_changes(group, suggestions))
    finally:
        conn.close()
    report = merge_reports(reports)
    lines = [
        "# Change classification evaluation",
        "",
        f"Generated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. {report['labels']} labelled pairs "
        f"(user labels), {report['aligned']} aligned, accuracy {_fmt(report['accuracy'])}. "
        "Only labelled pairs are scored (labels are a sample).",
        "",
        "| Type | TP | FP | FN | Precision | Recall | F1 |",
        "|---|---|---|---|---|---|---|",
        *[
            f"| {t} | {c['tp']} | {c['fp']} | {c['fn']} | {_fmt(c['precision'])} | "
            f"{_fmt(c['recall'])} | {_fmt(c['f1'])} |"
            for t, c in report["per_type"].items()  # type: ignore[attr-defined]
        ],
        "",
        "## Every miss",
        "",
        *(
            [
                f"- {m['pair_id']}: labelled {m['label']}, predicted {m['predicted']}"
                for m in report["misses"]  # type: ignore[attr-defined]
            ]
            or ["- none"]
        ),
    ]
    text = "\n".join(lines) + "\n"
    atomic_write_bytes(EVAL_DIR / "changes_report.md", text.encode("utf-8"))
    return report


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
