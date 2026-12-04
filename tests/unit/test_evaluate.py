"""Tests for reglens.evaluate: loading, leakage, metrics, calibration and split locking."""

import json

import pytest

from reglens.evaluate import (
    AskOutcome,
    EvalError,
    Question,
    QuestionResult,
    calibrate_threshold,
    compute_metrics,
    hit_at_k,
    leakage_check,
    load_questions,
    para_match,
    percentile,
    run_full,
    run_retrieval,
    select_split,
    split_hash,
    target_status,
)


def _q(qid: str, split: str = "dev", answerable: bool = True, text: str | None = None) -> Question:
    return Question(
        qid=qid,
        question=text or f"question {qid}?",
        answerable=answerable,
        expected=[{"doc_id": "KYC", "para_id": "42(1)"}] if answerable else [],
        reference="r",
        split=split,
    )


def test_load_questions_validates(tmp_path) -> None:
    path = tmp_path / "qa.jsonl"
    path.write_text(_q("K01").model_dump_json() + "\n\n", encoding="utf-8")
    assert [q.qid for q in load_questions(path)] == ["K01"]
    bad = _q("K02").model_dump(mode="json") | {"expected": []}
    path.write_text(json.dumps(bad) + "\n", encoding="utf-8")
    with pytest.raises(EvalError, match="K02"):
        load_questions(path)
    path.write_text('{"qid": "x"}\n', encoding="utf-8")
    with pytest.raises(EvalError, match="qa.jsonl:1"):
        load_questions(path)


def test_repo_eval_set_is_valid_and_leak_free() -> None:
    from reglens.config import PROJECT_ROOT

    questions = load_questions(PROJECT_ROOT / "eval" / "qa.jsonl")
    report = leakage_check(questions)
    assert report["ok"] and report["dev"] + report["heldout"] == len(questions) >= 60
    assert sum(q.answerable for q in questions) >= 50
    assert sum(not q.answerable for q in questions) >= 10


def test_leakage_detected() -> None:
    with pytest.raises(EvalError):
        leakage_check([_q("A1", "dev", text="Same?"), _q("A2", "heldout", text=" same? ")])
    with pytest.raises(EvalError):
        leakage_check([_q("A1"), _q("A1", "heldout")])


def test_split_hash_is_order_independent() -> None:
    a, b = _q("A1"), _q("A2")
    assert split_hash([a, b]) == split_hash([b, a]) != split_hash([a])


def test_para_match_and_hit() -> None:
    assert para_match("42(1)", "42(1)") and para_match("42", "42(1)")
    assert not para_match("42(1)", "42")  # a parent is not a hit
    assert para_match("41(3)", "41(3)#2") and not para_match("4", "42(1)")
    q = _q("A1")
    assert hit_at_k(q, [("CIC", "42(1)"), ("KYC", "42(1)(a)")])
    assert not hit_at_k(q, [("KYC", "1")] * 5 + [("KYC", "42(1)")])


def test_metrics_and_targets() -> None:
    results = [
        QuestionResult("A1", "dev", True, [], True, 0.8, False, "a", 2, 2, 1000, 0.05),
        QuestionResult("A2", "dev", True, [], False, 0.7, True, "r", 0, 0, 3000, 0.01),
        QuestionResult("U1", "dev", False, [], None, 0.2, True, "r", 0, 0, 7000, None),
        QuestionResult("A3", "dev", True, [], False, 0.0, error="GenerationError"),
    ]
    m = compute_metrics(results)
    assert m.hit_at_5 == pytest.approx(1 / 3, abs=1e-4)
    assert m.refusal_accuracy == pytest.approx(2 / 4, abs=1e-4)  # the error counts as a failure
    assert m.faithfulness == 1.0 and m.p95_latency_s == 7.0 and m.errors == 1
    assert m.mean_cost_inr == pytest.approx(0.03)
    status = target_status(m)
    assert status["faithfulness"] == "met" and status["p95_latency_s"] == "missed"
    assert percentile([], 95) is None and percentile([1, 2, 3, 4], 50) == 2


def test_calibration_dev_only_and_lowest_best_threshold() -> None:
    dev = [
        QuestionResult("A1", "dev", True, [], True, 0.80),
        QuestionResult("A2", "dev", True, [], True, 0.62),
        QuestionResult("U1", "dev", False, [], None, 0.40),
        QuestionResult("U2", "dev", False, [], None, 0.55),
    ]
    cal = calibrate_threshold(dev, "h")
    assert cal.threshold == pytest.approx(0.585)  # midpoint of 0.62 and 0.55
    assert cal.split == "dev" and cal.dev_hash == "h"
    assert max(row["accuracy"] for row in cal.curve) == 1.0
    with pytest.raises(EvalError):
        calibrate_threshold([*dev, QuestionResult("H1", "heldout", True, [], True, 0.9)], "h")


def test_heldout_locked_without_approval() -> None:
    qs = [_q("A1"), _q("A2", "heldout")]
    assert [q.qid for q in select_split(qs, "dev", allow_heldout=False)] == ["A1"]
    with pytest.raises(EvalError, match="locked"):
        select_split(qs, "heldout", allow_heldout=False)
    assert len(select_split(qs, "all", allow_heldout=True)) == 2


def test_runners() -> None:
    qs = [_q("A1"), _q("U1", answerable=False)]
    res = run_retrieval(qs, lambda text: ([("KYC", "42(1)")], 0.7))
    assert res[0].hit is True and res[1].hit is None and res[1].max_relevance == 0.7

    from reglens.errors import GenerationError

    def ask(text: str) -> AskOutcome:
        if "U1" in text:
            raise GenerationError("boom")
        return AskOutcome([("KYC", "42(1)")], 0.7, False, "a", 1, 1, 0.02)

    ticks = iter([0.0, 1.5, 10.0])
    slept: list[float] = []
    full = run_full(qs, ask, pause_s=3.0, sleep=slept.append, clock=lambda: next(ticks))
    assert full[0].latency_ms == 1500 and full[0].refused is False
    assert full[1].error == "GenerationError" and slept == [3.0]


def test_write_report_and_table(tmp_path) -> None:
    from reglens import eval_run

    results = [
        QuestionResult("K01", "dev", True, [("KYC", "1")], False, 0.4, True, "r", 0, 0, 900, 0.01),
        QuestionResult("U01", "dev", False, [], None, 0.2, True, "r", 0, 0, 800, None),
    ]
    metrics = compute_metrics(results)
    out = tmp_path / "r.md"
    eval_run.write_report(out, "T", "dev", metrics, results, ["note one"])
    text = out.read_text(encoding="utf-8")
    assert "| hit_at_5 | 0 | >= 0.9 | missed |" in text
    assert "**K01**" in text and "U01" not in text.split("## Leakage")[0].split("failures")[1]
    assert "note one" in text and "dev hash" in text
    table = eval_run.comparison_table({"rrf": (metrics, results)})
    assert "| rrf | 0 | not measured | not measured | not measured | not measured | 2 |" in table


def test_retrieval_comparison_report(tmp_path) -> None:
    from types import SimpleNamespace

    from reglens import eval_run

    hit = SimpleNamespace(chunk=SimpleNamespace(doc_id="KYC", para_id="42(1)"))
    index = SimpleNamespace(
        search=lambda q, mode=None: SimpleNamespace(hits=[hit], max_relevance=0.7)
    )
    metrics = compute_metrics([QuestionResult("K01", "dev", True, [], True, 0.7)])
    out = tmp_path / "cmp.md"
    eval_run.retrieval_comparison_report(index, {"rrf": (metrics, [])}, out, ["chosen: rrf"])
    text = out.read_text(encoding="utf-8")
    assert (
        "| rrf | 1 | not measured | not measured | not measured | not measured | 1 |" in text
        and "| rrf | KYC §42(1) | 0.700 |" in text
    )
    assert "chosen: rrf" in text


def test_comparison_notes_reports_parity_verdict() -> None:
    from reglens.eval_run import comparison_notes
    from reglens.evaluate import Metrics

    def m(hit: float) -> Metrics:
        return Metrics(30, hit, None, None, None, None, 0)

    tie = comparison_notes({"rrf": (m(1.0), []), "ensemble": (m(1.0), [])}, "rrf")
    assert any("(tie)" in n for n in tie) and tie[0].endswith("rrf.")
    lower = comparison_notes({"rrf": (m(0.8), []), "ensemble": (m(0.9), [])}, "rrf")
    assert any("ensemble higher" in n for n in lower)


def test_comparison_notes_break_hit_ties_with_mrr() -> None:
    from reglens.eval_run import comparison_notes
    from reglens.evaluate import Metrics

    def m(mrr: float) -> Metrics:
        return Metrics(30, 1.0, None, None, None, None, 0, mrr=mrr)

    notes = comparison_notes(
        {"vector": (m(0.98), []), "rrf": (m(0.88), []), "ensemble": (m(0.92), [])}, "rrf"
    )
    assert any("ensemble higher" in n for n in notes)
    assert any("Best on dev by (hit@5, MRR): vector" in n and "re-calibrated" in n for n in notes)
