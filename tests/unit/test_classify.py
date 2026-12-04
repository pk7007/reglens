"""C3: rules-first change classification and change-label evaluation.

All paragraphs below are SYNTHETIC fixtures, not real RBI text.
"""

import json
from datetime import date

import pytest

from reglens.align import Alignment
from reglens.classify import (
    ChangeLabel,
    classify_changes,
    evaluate_changes,
    load_change_labels,
    quantities,
)


def _one(kind, old_text, new_text, *, old_eff=None, new_eff=None, old_id="1", new_id="1"):
    al = Alignment(kind, (old_id,) if old_text else (), (new_id,) if new_text else (), 0.9)
    old = {old_id: old_text} if old_text else {}
    new = {new_id: new_text} if new_text else {}
    (s,) = classify_changes(
        [al], old, new, old_effective={old_id: old_eff}, new_effective={new_id: new_eff}
    )
    return s


def test_quantities_parse_numbers_words_and_money() -> None:
    q = quantities("within seven (7) working days or 2 years, and Rs. 5,000 or ₹2 lakh")
    assert [(x.kind, x.value) for x in q] == [
        ("duration", 7.0),
        ("duration", 730.0),
        ("money", 5000.0),
        ("money", 200000.0),
    ]


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        # retention: "at least" -> longer is stricter
        (
            "Records shall be preserved for at least five years.",
            "Records shall be preserved for at least ten years.",
            "tightened",
        ),
        # periodic updation: "once in every" -> shorter is stricter
        (
            "KYC shall be updated at least once in every ten years.",
            "KYC shall be updated at least once in every eight years.",
            "tightened",
        ),
        # deadline: "within" -> longer is more relaxed
        (
            "Complaints shall be resolved within 30 days.",
            "Complaints shall be resolved within 45 days.",
            "relaxed",
        ),
        # cap: "not exceeding" -> higher is more relaxed
        (
            "Loans not exceeding Rs 50,000 may be sanctioned.",
            "Loans not exceeding Rs 1,00,000 may be sanctioned.",
            "relaxed",
        ),
        # obligation strength: may -> shall
        (
            "The bank may obtain a declaration from the customer.",
            "The bank shall obtain a declaration from the customer.",
            "tightened",
        ),
        (
            "The bank shall obtain a declaration from the customer.",
            "The bank may obtain a declaration from the customer.",
            "relaxed",
        ),
    ],
)
def test_direction_rules(old: str, new: str, expected: str) -> None:
    s = _one("modified", old, new)
    assert s.change_type == expected and s.substantive and s.evidence
    assert s.method == "rules" and 0 < s.confidence < 1


def test_conflicting_signals_stay_modified() -> None:
    s = _one(
        "modified",
        "Resolve within 30 days and hold at least 10 per cent as margin.",
        "Resolve within 45 days and hold at least 15 per cent as margin.",
    )
    assert s.change_type == "modified" and "conflicting" in " ".join(s.evidence)


def test_two_changed_quantities_of_one_kind_give_no_direction() -> None:
    s = _one(
        "modified",
        "Resolve within 30 days and retain records for at least five years.",
        "Resolve within 45 days and retain records for at least eight years.",
    )
    assert s.change_type == "modified" and "pairing ambiguous" in " ".join(s.evidence)


def test_hyphenated_number_words_and_money_multipliers() -> None:
    q = quantities("within thirty-five days, Rs 2 crores, Rs. 3 cr. and INR 1.5 million")
    assert [(x.kind, x.value) for x in q] == [
        ("duration", 35.0),
        ("money", 2e7),
        ("money", 3e7),
        ("money", 1.5e6),
    ]
    assert [x.value for x in quantities("Rs 4 lakhs")] == [4e5]


def test_cues_match_whole_words_only() -> None:
    # "everyone" and "backup to" must not act as the cues "every" / "up to"
    (q,) = quantities("notify everyone in 30 days")
    assert q.cue is None
    (q,) = quantities("keep a backup to 30 days")
    assert q.cue is None
    (q,) = quantities("at least once in every 2 years")
    assert q.cue == "lower"  # the cue ending closest to the number wins


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("The bank may share the data.", "The bank may not share the data.", "tightened"),
        ("The bank shall file a return.", "The bank need not file a return.", "relaxed"),
    ],
)
def test_negated_modals(old: str, new: str, expected: str) -> None:
    assert _one("modified", old, new).change_type == expected


def test_set_phrase_may_be_is_not_permissive() -> None:
    s = _one(
        "modified",
        "The bank shall inform the RBI.",
        "The bank shall inform the RBI or the NHB, as the case may be.",
    )
    assert s.change_type != "relaxed"


def test_unexplained_modification_is_low_confidence_modified() -> None:
    s = _one("modified", "The bank shall report to the board.", "The bank shall report to the RBI.")
    assert s.change_type == "modified" and s.confidence <= 0.5


def test_clarification() -> None:
    s = _one(
        "modified",
        "The bank shall verify the address.",
        "The bank shall verify the address. Explanation: address includes the current address.",
    )
    assert s.change_type == "clarification"


def test_formatting_only_is_not_substantive() -> None:
    s = _one(
        "unchanged", "The bank shall verify  the address.", "The Bank shall verify the address"
    )
    assert s.change_type == "formatting" and not s.substantive and s.confidence == 1.0


def test_identical_text_without_date_change_yields_nothing() -> None:
    al = Alignment("unchanged", ("1",), ("1",), 1.0)
    assert classify_changes([al], {"1": "Same."}, {"1": "Same."}) == []


def test_effective_date_change_from_footnotes_only() -> None:
    s = _one(
        "unchanged", "Same text.", "Same text.", old_eff=date(2024, 1, 1), new_eff=date(2025, 4, 1)
    )
    assert s.change_type == "effective_date_change" and s.effective_date == date(2025, 4, 1)
    assert "footnote" in " ".join(s.evidence)


@pytest.mark.parametrize(
    ("kind", "expected", "substantive"),
    [
        ("added", "added", True),
        ("removed", "removed", True),
        ("renumbered", "renumbered", False),
        ("split", "replaced", True),
    ],
)
def test_structural_kinds(kind: str, expected: str, substantive: bool) -> None:
    old = "" if kind == "added" else "Old synthetic text."
    new = "" if kind == "removed" else "New synthetic text."
    s = _one(kind, old, new, new_id="2" if kind == "renumbered" else "1")
    assert (s.change_type, s.substantive) == (expected, substantive)


LABELS = [
    {
        "pair_id": "S-1",
        "doc_id": "SYN",
        "old_version": "2024-01-01",
        "new_version": "2025-01-01",
        "old_para_id": "1",
        "new_para_id": "1",
        "change_type": "tightened",
    },
    {
        "pair_id": "S-2",
        "doc_id": "SYN",
        "old_version": "2024-01-01",
        "new_version": "2025-01-01",
        "old_para_id": "2",
        "new_para_id": "2",
        "change_type": "relaxed",
    },
    {
        "pair_id": "S-3",
        "doc_id": "SYN",
        "old_version": "2024-01-01",
        "new_version": "2025-01-01",
        "old_para_id": None,
        "new_para_id": "9",
        "change_type": "added",
    },
]


def test_load_labels(tmp_path) -> None:
    path = tmp_path / "changes.jsonl"
    path.write_text("", encoding="utf-8")
    assert load_change_labels(path) == []
    path.write_text("\n".join(json.dumps(x) for x in LABELS), encoding="utf-8")
    assert [x.pair_id for x in load_change_labels(path)] == ["S-1", "S-2", "S-3"]
    bad = LABELS[0] | {"old_para_id": None, "new_para_id": None}
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError):
        load_change_labels(path)


def test_evaluate_changes_per_type() -> None:
    labels = [ChangeLabel.model_validate(x) for x in LABELS]
    al = [
        Alignment("modified", ("1",), ("1",), 0.9),
        Alignment("modified", ("2",), ("2",), 0.9),
        Alignment("added", (), ("9",), 0.0),
    ]
    old = {"1": "Keep records for at least five years.", "2": "Resolve within 30 days."}
    new = {
        "1": "Keep records for at least ten years.",
        "2": "Resolve within 20 days.",
        "9": "New synthetic rule.",
    }
    report = evaluate_changes(labels, classify_changes(al, old, new))
    # S-2 is labelled relaxed but 30 -> 20 days "within" is tightened: one miss, one false positive
    assert report["per_type"]["tightened"] == {
        "tp": 1,
        "fp": 1,
        "fn": 0,
        "precision": 0.5,
        "recall": 1.0,
        "f1": 0.6667,
    }
    assert report["per_type"]["relaxed"]["fn"] == 1 and report["per_type"]["added"]["tp"] == 1
    assert report["aligned"] == 3 and report["labels"] == 3 and report["accuracy"] == 0.6667
    assert report["misses"] == [{"pair_id": "S-2", "label": "relaxed", "predicted": "tightened"}]
    # a type that was only labelled (never predicted) has F1 0.0, not None
    assert report["per_type"]["relaxed"]["f1"] == 0.0
    assert report["per_type"]["relaxed"]["precision"] is None


def test_joined_ids_match_split_and_merge() -> None:
    base = {k: v for k, v in LABELS[0].items() if k not in ("old_para_id", "new_para_id")}
    label = ChangeLabel.model_validate(
        base | {"old_para_id": "3", "new_para_id": "3, 4", "change_type": "replaced"}
    )
    sugg = classify_changes(
        [Alignment("modified", ("3",), ("3",), 0.9), Alignment("split", ("3",), ("3", "4"), 0.8)],
        {"3": "Old text."},
        {"3": "New text.", "4": "More text."},
    )
    report = evaluate_changes([label], sugg)
    assert report["accuracy"] == 1.0 and report["per_type"]["replaced"]["tp"] == 1


def test_merge_reports_recomputes_ratios() -> None:
    from reglens.classify import merge_reports

    a = {
        "labels": 2,
        "aligned": 2,
        "accuracy": 0.5,
        "misses": [{"pair_id": "x"}],
        "per_type": {"added": {"tp": 1, "fp": 1, "fn": 0}, "removed": {"tp": 0, "fp": 0, "fn": 1}},
    }
    b = {"labels": 1, "aligned": 1, "accuracy": 1.0, "misses": [],
         "per_type": {"added": {"tp": 1, "fp": 0, "fn": 0}}}  # fmt: skip
    m = merge_reports([a, b])
    assert m["labels"] == 3 and m["accuracy"] == 0.6667 and len(m["misses"]) == 1
    assert m["per_type"]["added"] == {
        "tp": 2, "fp": 1, "fn": 0, "precision": 0.6667, "recall": 1.0, "f1": 0.8,
    }  # fmt: skip
    assert m["per_type"]["removed"]["f1"] == 0.0
