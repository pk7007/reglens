"""Rules-first change classification over deterministic alignments (no AI), and its evaluation.

Every suggestion carries the rule evidence it was based on, a heuristic confidence (rule
strength, NOT a calibrated probability) and the method ("rules"). Suggestions are pointers for a
human reviewer: corrections are stored separately with their history (repository).

Direction rules for a changed quantity depend on the cue phrase closest before it:
- "within", "once in every", "not later than", "not exceeding", "up to", "maximum": a LOWER
  number is stricter (shorter deadline, smaller cap, more frequent updation);
- "at least", "not less than", "minimum", "for a period of": a HIGHER number is stricter.
Without a cue a changed quantity gives no direction. Conflicting directions stay "modified".
Effective dates come only from amendment footnotes in the source text, never inferred.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from reglens.align import Alignment
from reglens.db.records import ChangeType
from reglens.errors import RegLensError
from reglens.models import DOC_ID_PATTERN

Direction = Literal["tightened", "relaxed"]
_UNITS = [
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
    "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
]  # fmt: skip
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}  # fmt: skip
_NUM_WORDS: dict[str, int] = {w: n for n, w in enumerate(_UNITS, 1)} | _TENS
_NUM_WORDS |= {f"{t}-{u}": v + n for t, v in _TENS.items() for n, u in enumerate(_UNITS[:9], 1)}
# no letter, digit or hyphen before a number: "thirty-five" must not be read as "five"
_NUM = (
    r"(?<![\w-])(?:\d[\d,]*(?:\.\d+)?|" + "|".join(sorted(_NUM_WORDS, key=len, reverse=True)) + ")"
)
_DURATION = re.compile(
    rf"(?P<num>{_NUM})\s*(?:\(\d+\)\s*)?"
    r"(?P<unit>years?|months?|weeks?|(?:working\s+|calendar\s+)?days?|hours?)\b",
    re.IGNORECASE,
)
_PERCENT = re.compile(rf"(?P<num>{_NUM})\s*(?:per\s?cent|%)", re.IGNORECASE)
_MONEY = re.compile(
    r"(?:\brs\.?|₹|\binr)\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<mult>lakhs?\b|crores?\b|cr\b\.?|million\b)?",
    re.IGNORECASE,
)
_MULT = {"lakh": 1e5, "crore": 1e7, "cr": 1e7, "million": 1e6}
_DAYS = {"year": 365.0, "month": 30.0, "week": 7.0, "day": 1.0, "hour": 1 / 24}
_LOWER_STRICTER = (
    "once in every", "within", "not later than", "no later than", "not exceeding",
    "not more than", "up to", "upto", "maximum", "ceiling", "every",
)  # fmt: skip
_HIGHER_STRICTER = ("at least", "not less than", "minimum", "for a period of")
_CUES: tuple[tuple[re.Pattern[str], Literal["lower", "higher"]], ...] = tuple(
    (re.compile(r"\b(?:" + "|".join(re.escape(c) for c in cues) + r")\b"), direction)
    for cues, direction in ((_LOWER_STRICTER, "lower"), (_HIGHER_STRICTER, "higher"))
)
_CUE_WINDOW = 40
_OBLIGATION = re.compile(
    r"\bshall\b|\bmust\b|\bis required to\b|\bmandatory\b|\bprohibited\b|\bnot permitted\b"
)
_PERMISSIVE = re.compile(r"\bmay\b|\bis permitted to\b|\boptional\b|\bdiscretion\b")
_PROHIBITION = re.compile(r"\b(?:shall|must|may) not\b")  # a prohibition binds like "shall"
_NEED_NOT = re.compile(r"\bneed not\b")  # releases an obligation
_NEUTRAL_MODAL = re.compile(r"\bas the case may be\b|\bmay be noted\b")
_CLARIFY = re.compile(
    r"\bexplanation\b|\bclarification\b|for the removal of doubt|\bit is clarified\b|"
    r"\billustration\b"
)


@dataclass(frozen=True)
class Quantity:
    kind: Literal["duration", "percent", "money"]
    value: float
    start: int
    cue: Literal["lower", "higher"] | None


def _number(token: str) -> float:
    token = token.lower()
    return float(_NUM_WORDS[token]) if token in _NUM_WORDS else float(token.replace(",", ""))


def _cue(text: str, start: int) -> Literal["lower", "higher"] | None:
    """The whole-word cue phrase ending closest before the quantity (longer cue on a tie)."""
    window = text[max(0, start - _CUE_WINDOW) : start].lower()
    best: tuple[int, int, Literal["lower", "higher"] | None] = (-1, 0, None)
    for pattern, direction in _CUES:
        for m in pattern.finditer(window):
            key = (m.end(), len(m.group()))
            if key > best[:2]:
                best = (*key, direction)
    return best[2]


def quantities(text: str) -> list[Quantity]:
    """Durations (in days), percentages and rupee amounts, in document order."""
    found: list[Quantity] = []
    for m in _DURATION.finditer(text):
        unit = m.group("unit").lower().split()[-1].rstrip("s")
        found.append(
            Quantity(
                "duration", _number(m.group("num")) * _DAYS[unit], m.start(), _cue(text, m.start())
            )
        )
    for m in _PERCENT.finditer(text):
        found.append(Quantity("percent", _number(m.group("num")), m.start(), _cue(text, m.start())))
    for m in _MONEY.finditer(text):
        word = (m.group("mult") or "").lower().rstrip(".")
        mult = _MULT.get(word.removesuffix("s") if word != "cr" else word, 1.0)
        found.append(
            Quantity("money", _number(m.group("num")) * mult, m.start(), _cue(text, m.start()))
        )
    return sorted(found, key=lambda q: q.start)


def _strength(text: str) -> int:
    """Binding wording minus permissive wording. "shall/must/may not" binds, "need not"
    releases, and set phrases such as "as the case may be" are ignored."""
    low = _NEUTRAL_MODAL.sub(" ", text.lower())
    binding = len(_PROHIBITION.findall(low))
    low = _PROHIBITION.sub(" ", low)
    permissive = len(_NEED_NOT.findall(low))
    low = _NEED_NOT.sub(" ", low)
    return binding + len(_OBLIGATION.findall(low)) - permissive - len(_PERMISSIVE.findall(low))


@dataclass(frozen=True)
class ChangeSuggestion:
    change_type: ChangeType
    old_ids: tuple[str, ...]
    new_ids: tuple[str, ...]
    substantive: bool
    confidence: float  # rule strength, not a calibrated probability
    evidence: tuple[str, ...]
    old_text: str
    new_text: str
    effective_date: date | None = None  # from the new version's amendment footnote only
    method: Literal["rules"] = "rules"


@dataclass
class _Votes:
    directions: list[Direction] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)


def _quantity_votes(old: str, new: str) -> _Votes:
    votes = _Votes()
    oq, nq = quantities(old), quantities(new)
    for kind in ("duration", "percent", "money"):
        a = [q for q in oq if q.kind == kind]
        b = [q for q in nq if q.kind == kind]
        if len(a) != len(b):
            if a or b:
                votes.evidence.append(f"{kind} quantities {len(a)} -> {len(b)} (no direction)")
            continue
        changed = [(x, y) for x, y in zip(a, b, strict=True) if x.value != y.value]
        if len(changed) > 1:
            votes.evidence.append(f"{len(changed)} {kind} quantities changed (pairing ambiguous)")
            continue
        for x, y in changed:
            cue = y.cue or x.cue
            if cue is None:
                votes.evidence.append(f"{kind} {x.value:g} -> {y.value:g} without a cue")
                continue
            stricter = y.value < x.value if cue == "lower" else y.value > x.value
            direction: Direction = "tightened" if stricter else "relaxed"
            votes.directions.append(direction)
            votes.evidence.append(
                f"{kind} {x.value:g} -> {y.value:g} ({cue} is stricter): {direction}"
            )
    return votes


def _classify_modified(old: str, new: str) -> tuple[ChangeType, float, list[str]]:
    votes = _quantity_votes(old, new)
    if votes.directions:
        if len(set(votes.directions)) > 1:
            return "modified", 0.4, [*votes.evidence, "conflicting directions"]
        return votes.directions[0], 0.8, votes.evidence
    s_old, s_new = _strength(old), _strength(new)
    if s_old != s_new:
        direction: Direction = "tightened" if s_new > s_old else "relaxed"
        return (
            direction,
            0.6,
            [
                *votes.evidence,
                f"obligation wording strength {s_old} -> {s_new}: {direction}",
            ],
        )
    if _CLARIFY.search(new.lower()) and not _CLARIFY.search(old.lower()):
        return "clarification", 0.6, [*votes.evidence, "explanatory wording added"]
    return "modified", 0.4, [*votes.evidence, "text changed; no rule explains the direction"]


def classify_changes(
    alignments: Sequence[Alignment],
    old_texts: Mapping[str, str],
    new_texts: Mapping[str, str],
    *,
    old_effective: Mapping[str, date | None] | None = None,
    new_effective: Mapping[str, date | None] | None = None,
) -> list[ChangeSuggestion]:
    """One suggestion per alignment that changed something (identical paragraphs are skipped)."""
    old_eff, new_eff = old_effective or {}, new_effective or {}
    out: list[ChangeSuggestion] = []
    for a in alignments:
        old = " ".join(old_texts[i] for i in a.old_ids)
        new = " ".join(new_texts[i] for i in a.new_ids)
        e_old = max((d for i in a.old_ids if (d := old_eff.get(i))), default=None)
        e_new = max((d for i in a.new_ids if (d := new_eff.get(i))), default=None)
        evidence: list[str] = []
        if e_new is not None and e_new != e_old:
            evidence.append(f"effective date in amendment footnote: {e_old} -> {e_new}")
        ctype: ChangeType
        substantive, confidence = True, 1.0
        if a.kind == "added":
            ctype = "added"
        elif a.kind == "removed":
            ctype = "removed"
        elif a.kind in ("split", "merged"):
            ctype, confidence = "replaced", 0.7
            evidence.append(f"{a.kind}: {', '.join(a.old_ids)} -> {', '.join(a.new_ids)}")
        elif a.kind == "renumbered":
            ctype, substantive = "renumbered", False
            evidence.append(f"same text, id {', '.join(a.old_ids)} -> {', '.join(a.new_ids)}")
        elif a.kind == "unchanged":
            if evidence:
                ctype = "effective_date_change"
            elif old != new:
                ctype, substantive = "formatting", False
                evidence.append("only case, punctuation or spacing differ")
            else:
                continue
        else:
            ctype, confidence, more = _classify_modified(old, new)
            evidence.extend(more)
        out.append(
            ChangeSuggestion(
                change_type=ctype,
                old_ids=a.old_ids,
                new_ids=a.new_ids,
                substantive=substantive,
                confidence=confidence,
                evidence=tuple(evidence),
                old_text=old,
                new_text=new,
                effective_date=e_new,
            )
        )
    return out


# ------------------------------------------------------------------ labels and evaluation


class LabelError(RegLensError, ValueError):
    """eval/changes.jsonl is invalid."""


class ChangeLabel(BaseModel):
    """A human gold label (see eval/CHANGES_LABELLING.md). RegLens never generates these."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    pair_id: str = Field(min_length=1, max_length=40)
    doc_id: str = Field(pattern=DOC_ID_PATTERN)
    old_version: date
    new_version: date
    old_para_id: str | None
    new_para_id: str | None
    change_type: ChangeType
    effective_date: date | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _some_paragraph(self) -> "ChangeLabel":
        if self.old_para_id is None and self.new_para_id is None:
            raise ValueError("old_para_id or new_para_id is required")
        return self


def load_change_labels(path: Path) -> list[ChangeLabel]:
    labels: list[ChangeLabel] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                labels.append(ChangeLabel.model_validate_json(line))
            except ValidationError as exc:
                raise LabelError(f"{path.name}:{n}: invalid change label") from exc
    return labels


def _ids(value: str | None) -> frozenset[str] | None:
    """A label id may name several paragraphs ("3, 4") for a split or merge."""
    if value is None:
        return None
    return frozenset(part.strip() for part in value.split(",") if part.strip())


def _match(label: ChangeLabel, suggestions: Sequence[ChangeSuggestion]) -> ChangeSuggestion | None:
    """Exact id-set match first, then a suggestion whose ids include the labelled ones."""
    want_old, want_new = _ids(label.old_para_id), _ids(label.new_para_id)

    def fits(want: frozenset[str] | None, have: tuple[str, ...], exact: bool) -> bool:
        return want is None or (want == set(have) if exact else want <= set(have))

    for exact in (True, False):
        for s in suggestions:
            if fits(want_old, s.old_ids, exact) and fits(want_new, s.new_ids, exact):
                return s
    return None


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _score(
    counts: Mapping[str, Mapping[str, int]],
    *,
    labels: int,
    aligned: int,
    correct: int,
    misses: list[dict[str, str]],
) -> dict[str, object]:
    per_type: dict[str, dict[str, object]] = {}
    for t, c in sorted(counts.items()):
        tp, fp, fn = c["tp"], c["fp"], c["fn"]
        per_type[t] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": _ratio(tp, tp + fp),
            "recall": _ratio(tp, tp + fn),
            "f1": _ratio(2 * tp, 2 * tp + fp + fn),  # 0.0 when nothing of the type was right
        }
    return {
        "labels": labels,
        "aligned": aligned,
        "accuracy": _ratio(correct, labels),
        "per_type": per_type,
        "misses": misses,
    }


def evaluate_changes(
    labels: Sequence[ChangeLabel], suggestions: Sequence[ChangeSuggestion]
) -> dict[str, object]:
    """Per-type precision / recall / F1 over the LABELLED pairs only (labels are a sample, so
    suggestions for unlabelled paragraphs are not scored). A labelled pair with no suggestion
    counts as predicted "unchanged"."""
    counts: dict[str, dict[str, int]] = {}
    misses: list[dict[str, str]] = []
    aligned = correct = 0
    for label in labels:
        s = _match(label, suggestions)
        aligned += s is not None
        predicted = s.change_type if s else "unchanged"
        for t in (label.change_type, predicted):
            counts.setdefault(t, {"tp": 0, "fp": 0, "fn": 0})
        if predicted == label.change_type:
            counts[predicted]["tp"] += 1
            correct += 1
        else:
            counts[label.change_type]["fn"] += 1
            counts[predicted]["fp"] += 1
            misses.append(
                {"pair_id": label.pair_id, "label": label.change_type, "predicted": predicted}
            )
    return _score(counts, labels=len(labels), aligned=aligned, correct=correct, misses=misses)


def merge_reports(reports: Sequence[dict[str, object]]) -> dict[str, object]:
    """Combine per-version-pair reports by summing counts, then recomputing the ratios."""
    counts: dict[str, dict[str, int]] = {}
    labels = aligned = correct = 0
    misses: list[dict[str, str]] = []
    for r in reports:
        labels += int(r["labels"])  # type: ignore[call-overload]
        aligned += int(r["aligned"])  # type: ignore[call-overload]
        misses += r["misses"]  # type: ignore[operator]
        for t, c in r["per_type"].items():  # type: ignore[attr-defined]
            acc = counts.setdefault(t, {"tp": 0, "fp": 0, "fn": 0})
            for k in ("tp", "fp", "fn"):
                acc[k] += c[k]
            correct += c["tp"]
    return _score(counts, labels=labels, aligned=aligned, correct=correct, misses=misses)


def suggestion_json(s: ChangeSuggestion) -> str:
    return json.dumps(
        {
            "change_type": s.change_type,
            "old_ids": list(s.old_ids),
            "new_ids": list(s.new_ids),
            "substantive": s.substantive,
            "confidence": s.confidence,
            "evidence": list(s.evidence),
            "effective_date": s.effective_date.isoformat() if s.effective_date else None,
            "method": s.method,
        },
        ensure_ascii=False,
    )


__all__ = [
    "ChangeLabel",
    "ChangeSuggestion",
    "classify_changes",
    "evaluate_changes",
    "load_change_labels",
    "merge_reports",
    "quantities",
    "suggestion_json",
]
