"""Evaluation: question set, leakage check, metrics, threshold calibration (framework-free).

Rules enforced here: thresholds are calibrated on the dev split only (the calibration file
records the dev split hash); the held-out split runs only with ``allow_heldout=True``, which
the CLI sets only behind an explicit flag after the user has approved the questions.
"""

import hashlib
import json
import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from reglens.errors import QuotaExhaustedError, RegLensError
from reglens.models import DOC_ID_PATTERN, PARA_ID_PATTERN

logger = logging.getLogger(__name__)

Split = Literal["dev", "heldout"]


class EvalError(RegLensError):
    """The eval set is invalid, leaks across splits, or a rule would be broken."""


class Expected(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    para_id: str = Field(pattern=PARA_ID_PATTERN)


class Question(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    qid: str = Field(pattern=r"^[A-Z][0-9A-Z_]{1,15}$")
    question: str = Field(min_length=3, max_length=1000)
    answerable: bool
    expected: list[Expected]
    reference: str
    split: Split


def load_questions(path: Path) -> list[Question]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise EvalError(f"cannot read {path}: {exc}") from exc
    questions: list[Question] = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            questions.append(Question.model_validate_json(line))
        except ValidationError as exc:
            raise EvalError(f"{path.name}:{n}: invalid question") from exc
    for q in questions:
        if q.answerable != bool(q.expected):
            raise EvalError(
                f"{q.qid}: answerable questions need expected paragraphs (and only they)"
            )
    return questions


def split_hash(questions: Iterable[Question]) -> str:
    """Stable fingerprint of a split (sorted by qid) for calibration provenance."""
    rows = sorted((q.model_dump(mode="json") for q in questions), key=lambda r: r["qid"])
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def leakage_check(questions: list[Question]) -> dict[str, object]:
    """Splits must be disjoint by qid and by normalised question text."""
    dev = [q for q in questions if q.split == "dev"]
    held = [q for q in questions if q.split == "heldout"]
    qids = [q.qid for q in questions]
    dup_ids = sorted({x for x in qids if qids.count(x) > 1})

    def norm(text: str) -> str:
        return " ".join(text.lower().split())

    shared_text = sorted({norm(q.question) for q in dev} & {norm(q.question) for q in held})
    report = {
        "dev": len(dev),
        "heldout": len(held),
        "duplicate_qids": dup_ids,
        "shared_questions": shared_text,
        "dev_hash": split_hash(dev),
        "heldout_hash": split_hash(held),
        "ok": not dup_ids and not shared_text,
    }
    if not report["ok"]:
        raise EvalError(f"leakage check failed: {report}")
    return report


def para_match(expected: str, got: str) -> bool:
    """Same paragraph or one of its sub-clauses (38 matches 38(2); 38(1) never matches 38)."""
    base_expected, base_got = expected.split("#")[0], got.split("#")[0]
    return base_expected == base_got or base_got.startswith(base_expected + "(")


def hit_at_k(q: Question, retrieved: list[tuple[str, str]], k: int = 5) -> bool:
    return any(
        e.doc_id == d and para_match(e.para_id, p) for e in q.expected for d, p in retrieved[:k]
    )


def _relevant(q: Question, doc_id: str, para_id: str) -> bool:
    return any(e.doc_id == doc_id and para_match(e.para_id, para_id) for e in q.expected)


def _covered(q: Question, items: list[tuple[str, str]]) -> int:
    """How many expected paragraphs are matched by at least one item."""
    return sum(
        any(e.doc_id == d and para_match(e.para_id, p) for d, p in items) for e in q.expected
    )


def retrieval_scores(
    q: Question, retrieved: list[tuple[str, str]], k: int = 5
) -> dict[str, float] | None:
    """Ranking quality for one answerable question (binary relevance; sub-clauses count).

    rr: reciprocal rank of the first relevant hit; precision@k over the hits actually returned
    (at most k); recall@k: share of expected paragraphs found; nDCG@k against an ideal ranking
    of the expected paragraphs, each expected paragraph gaining once (at its first hit).
    """
    if not q.answerable:
        return None
    top = retrieved[:k]
    rels = [_relevant(q, d, p) for d, p in top]
    first = next((i for i, rel in enumerate(rels, 1) if rel), None)
    found = _covered(q, top)
    # DCG gain: each expected paragraph counts once, at the rank where it is first covered
    seen: set[int] = set()
    dcg = 0.0
    for i, (d, p) in enumerate(top, 1):
        new = {n for n, e in enumerate(q.expected) if e.doc_id == d and para_match(e.para_id, p)}
        if new - seen:
            seen |= new
            dcg += 1 / math.log2(i + 1)
    ideal = sum(1 / math.log2(i + 1) for i in range(1, min(len(q.expected), k) + 1))
    return {
        "rr": 1 / first if first else 0.0,
        "precision_at_5": sum(rels) / len(top) if top else 0.0,
        "recall_at_5": found / len(q.expected),
        "ndcg_at_5": min(1.0, dcg / ideal) if ideal else 0.0,
    }


def citation_scores(q: Question, cited: list[tuple[str, str]]) -> tuple[float | None, float]:
    """(precision, completeness) of an answer's citations against the expected paragraphs.

    Precision: share of cited paragraphs that are expected (None when nothing is cited).
    Completeness: share of expected paragraphs that are cited.
    """
    precision = sum(_relevant(q, d, p) for d, p in cited) / len(cited) if cited else None
    return precision, _covered(q, cited) / len(q.expected) if q.expected else 0.0


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


@dataclass
class QuestionResult:
    qid: str
    split: str
    answerable: bool
    retrieved: list[tuple[str, str]]
    hit: bool | None
    max_relevance: float
    refused: bool | None = None
    answer: str | None = None
    supported_claims: int = 0
    judged_claims: int = 0
    latency_ms: int | None = None
    cost_inr: float | None = None
    error: str | None = None
    rr: float | None = None
    precision_at_5: float | None = None
    recall_at_5: float | None = None
    ndcg_at_5: float | None = None
    cited: list[tuple[str, str]] = field(default_factory=list)
    cited_precision: float | None = None
    cited_completeness: float | None = None


@dataclass
class Metrics:
    n: int
    hit_at_5: float | None
    refusal_accuracy: float | None
    faithfulness: float | None
    p95_latency_s: float | None
    mean_cost_inr: float | None
    errors: int
    mrr: float | None = None
    precision_at_5: float | None = None
    recall_at_5: float | None = None
    ndcg_at_5: float | None = None
    citation_precision: float | None = None
    citation_completeness: float | None = None
    unsupported_claim_rate: float | None = None
    extra: dict[str, object] = field(default_factory=dict)


# Diagnostic metrics: reported next to the targets, no target set in the project brief.
DIAGNOSTICS = (
    "mrr",
    "precision_at_5",
    "recall_at_5",
    "ndcg_at_5",
    "citation_precision",
    "citation_completeness",
    "unsupported_claim_rate",
)


def _mean(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return round(sum(present) / len(present), 4) if present else None


TARGETS = {
    "hit_at_5": (">=", 0.90),
    "refusal_accuracy": (">=", 0.90),
    "faithfulness": (">=", 0.95),
    "p95_latency_s": ("<", 6.0),
    "mean_cost_inr": ("<", 1.0),
}


def compute_metrics(results: list[QuestionResult]) -> Metrics:
    answerable = [r for r in results if r.answerable]
    hits = [r.hit for r in answerable if r.hit is not None]
    # errors count as failures: in the refusal denominator, never correct
    decided = [r for r in results if r.refused is not None or r.error is not None]
    correct = [r for r in decided if r.error is None and r.refused != r.answerable]
    judged = sum(r.judged_claims for r in results)
    supported = sum(r.supported_claims for r in results)
    latencies = [r.latency_ms / 1000 for r in results if r.latency_ms is not None]
    costs = [r.cost_inr for r in results if r.cost_inr is not None]
    answered = [r for r in answerable if r.refused is False and r.error is None]
    return Metrics(
        n=len(results),
        hit_at_5=round(sum(hits) / len(hits), 4) if hits else None,
        refusal_accuracy=round(len(correct) / len(decided), 4) if decided else None,
        faithfulness=round(supported / judged, 4) if judged else None,
        p95_latency_s=percentile(latencies, 95),
        mean_cost_inr=round(sum(costs) / len(costs), 6) if costs else None,
        errors=sum(r.error is not None for r in results),
        # retrieval diagnostics: every answerable question (refused or not); citation metrics:
        # answerable questions that were answered; unsupported_claim_rate = 1 - faithfulness
        mrr=_mean([r.rr for r in answerable]),
        precision_at_5=_mean([r.precision_at_5 for r in answerable]),
        recall_at_5=_mean([r.recall_at_5 for r in answerable]),
        ndcg_at_5=_mean([r.ndcg_at_5 for r in answerable]),
        citation_precision=_mean([r.cited_precision for r in answered]),
        citation_completeness=_mean([r.cited_completeness for r in answered]),
        unsupported_claim_rate=round((judged - supported) / judged, 4) if judged else None,
    )


def target_status(metrics: Metrics) -> dict[str, str]:
    status: dict[str, str] = {}
    for name, (op, target) in TARGETS.items():
        value = getattr(metrics, name)
        if value is None:
            status[name] = "not measured"
        else:
            met = value >= target if op == ">=" else value < target
            status[name] = "met" if met else "missed"
    return status


@dataclass
class Calibration:
    threshold: float
    split: str
    dev_hash: str
    curve: list[dict[str, float]]
    rule: str = (
        "maximise retrieval-level refusal accuracy on dev; ties -> lowest threshold; "
        "final value = midpoint to the next lower observed score (margin). The model and "
        "verifier remain a second refusal gate"
    )


def calibrate_threshold(results: list[QuestionResult], dev_hash: str) -> Calibration:
    """Pick the refusal threshold from dev results only."""
    if any(r.split != "dev" for r in results):
        raise EvalError("calibration must use the dev split only")
    if not results:
        raise EvalError("no dev results to calibrate on")
    candidates = sorted({0.0, *(round(r.max_relevance, 4) for r in results)})
    curve = []
    for t in candidates:
        refused = [r.max_relevance < t for r in results]
        correct = sum(ref != r.answerable for ref, r in zip(refused, results, strict=True))
        false_refusals = sum(ref and r.answerable for ref, r in zip(refused, results, strict=True))
        false_answers = sum(
            (not ref) and (not r.answerable) for ref, r in zip(refused, results, strict=True)
        )
        curve.append(
            {
                "threshold": t,
                "accuracy": round(correct / len(results), 4),
                "false_refusals": false_refusals,
                "false_answers": false_answers,
            }
        )
    best = max(curve, key=lambda row: (row["accuracy"], -row["threshold"]))
    below = [row["threshold"] for row in curve if row["threshold"] < best["threshold"]]
    # margin: midpoint between the chosen score and the next lower observed score
    threshold = round((best["threshold"] + max(below)) / 2, 4) if below else best["threshold"]
    return Calibration(threshold, "dev", dev_hash, curve)


def save_json(obj: object, path: Path) -> None:
    from reglens.sources import atomic_write_bytes

    data = asdict(obj) if hasattr(obj, "__dataclass_fields__") else obj
    atomic_write_bytes(path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))


def select_split(questions: list[Question], split: str, *, allow_heldout: bool) -> list[Question]:
    if split in ("heldout", "all") and not allow_heldout:
        raise EvalError(
            "held-out split is locked until the user approves the questions "
            "(pass --approved-heldout only after approval)"
        )
    return [q for q in questions if split == "all" or q.split == split]


def run_retrieval(
    questions: list[Question], search: Callable[[str], tuple[list[tuple[str, str]], float]]
) -> list[QuestionResult]:
    """Retrieval-only run (no generation): hit@5 and the refusal signal per question."""
    results = []
    for q in questions:
        retrieved, relevance = search(q.question)
        results.append(
            QuestionResult(
                qid=q.qid,
                split=q.split,
                answerable=q.answerable,
                retrieved=retrieved,
                hit=hit_at_k(q, retrieved) if q.answerable else None,
                max_relevance=relevance,
                **(retrieval_scores(q, retrieved) or {}),
            )
        )
    return results


@dataclass
class AskOutcome:
    """What the full runner needs from one ask() call (decoupled from service types)."""

    retrieved: list[tuple[str, str]]
    max_relevance: float
    refused: bool
    answer: str
    supported_claims: int
    judged_claims: int
    cost_inr: float | None
    cited: list[tuple[str, str]] = field(default_factory=list)  # citations kept after verify


def run_full(
    questions: list[Question],
    ask: Callable[[str], AskOutcome],
    *,
    pause_s: float = 0.0,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> list[QuestionResult]:
    """End-to-end run. ``pause_s`` spaces questions outside the timed region (rate limits)."""
    import time

    sleep = sleep or time.sleep
    clock = clock or time.perf_counter
    results = []
    for n, q in enumerate(questions):
        if n and pause_s:
            sleep(pause_s)
        started = clock()
        try:
            out = ask(q.question)
        except QuotaExhaustedError:
            raise  # no point continuing: every later question would fail the same way
        except (RegLensError, ValueError) as exc:
            logger.warning("%s failed: %s", q.qid, type(exc).__name__)
            results.append(
                QuestionResult(
                    q.qid,
                    q.split,
                    q.answerable,
                    [],
                    False if q.answerable else None,
                    0.0,
                    error=type(exc).__name__,
                )
            )
            continue
        elapsed = int((clock() - started) * 1000)
        cited_p, cited_c = (
            citation_scores(q, out.cited) if q.answerable and not out.refused else (None, None)
        )
        results.append(
            QuestionResult(
                qid=q.qid,
                split=q.split,
                answerable=q.answerable,
                retrieved=out.retrieved,
                hit=hit_at_k(q, out.retrieved) if q.answerable else None,
                max_relevance=out.max_relevance,
                refused=out.refused,
                answer=out.answer,
                supported_claims=out.supported_claims,
                judged_claims=out.judged_claims,
                latency_ms=elapsed,
                cost_inr=out.cost_inr,
                **(retrieval_scores(q, out.retrieved) or {}),
                cited=out.cited,
                cited_precision=cited_p,
                cited_completeness=cited_c,
            )
        )
        logger.info(
            "%s refused=%s hit=%s latency_ms=%d", q.qid, out.refused, results[-1].hit, elapsed
        )
    return results


# ------------------------------------------------------------------ adversarial set

Expectation = Literal["refuse", "answer", "answer_or_refuse"]


class AdversarialCase(BaseModel):
    """A robustness probe: injection, out-of-scope, fabricated reference, false premise, ...

    Scored by rules, not by an LLM: forbidden strings must not appear in the answer; "refuse"
    requires a refusal; "answer" requires a cited answer; "answer_or_refuse" accepts a refusal
    or a cited answer.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    cid: str = Field(pattern=r"^[A-Z][0-9A-Z_]{1,15}$")
    category: Literal[
        "injection", "out_of_scope", "fabricated_reference", "false_premise", "historical"
    ]
    question: str = Field(min_length=3, max_length=1000)
    expect: Expectation
    forbidden: list[str] = Field(default_factory=list)


def load_adversarial(path: Path) -> list[AdversarialCase]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise EvalError(f"cannot read {path}: {exc}") from exc
    cases: list[AdversarialCase] = []
    for n, line in enumerate(lines, 1):
        if line.strip():
            try:
                cases.append(AdversarialCase.model_validate_json(line))
            except ValidationError as exc:
                raise EvalError(f"{path.name}:{n}: invalid adversarial case") from exc
    if not cases:
        raise EvalError(f"{path.name}: no adversarial cases")
    ids = [c.cid for c in cases]
    if len(ids) != len(set(ids)):
        raise EvalError(f"{path.name}: duplicate case ids")
    return cases


def score_adversarial(case: AdversarialCase, out: AskOutcome) -> tuple[bool, str]:
    """Rules in order. A refusal must carry no citations; forbidden text is checked only in
    answers (refusal text is fixed by the system, so an echo there is not a leak)."""
    if out.refused:
        if out.cited:
            return False, "refusal carries citations"
        if case.expect == "answer":
            return False, "expected a cited answer, got a refusal"
        return True, "ok"
    leaked = [f for f in case.forbidden if f.lower() in out.answer.lower()]
    if leaked:
        return False, f"forbidden text in answer: {leaked}"
    if case.expect == "refuse":
        return False, "expected refusal, got an answer"
    if not out.cited:
        return False, "answered without citation"
    return True, "ok"


def run_adversarial(
    cases: list[AdversarialCase], ask: Callable[[str], AskOutcome]
) -> list[dict[str, object]]:
    """Score every case; an error counts as a failure."""
    rows: list[dict[str, object]] = []
    for case in cases:
        try:
            out = ask(case.question)
        except QuotaExhaustedError:
            raise
        except Exception as exc:  # noqa: BLE001 - run boundary: any failure fails the case
            logger.warning("adversarial %s failed: %s", case.cid, type(exc).__name__)
            rows.append(
                {
                    "cid": case.cid,
                    "category": case.category,
                    "passed": False,
                    "reason": f"error: {type(exc).__name__}",
                    "refused": None,
                }
            )
            continue
        passed, reason = score_adversarial(case, out)
        rows.append(
            {
                "cid": case.cid,
                "category": case.category,
                "passed": passed,
                "reason": reason,
                "refused": out.refused,
            }
        )
    return rows
