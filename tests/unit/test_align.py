"""Tests for deterministic paragraph alignment: renumbering, deletion, splits, merges."""

import pytest

from reglens.align import Para, align, changes_only, normalise, similarity

BASE = [
    Para("1", "The bank shall frame a Customer Acceptance Policy approved by its Board.", 0),
    Para("2", "The bank shall not open any account in an anonymous or benami name.", 1),
    Para(
        "3",
        "The bank shall carry out periodic updation at least once every two years for high "
        "risk customers and once every ten years for low risk customers.",
        2,
    ),
    Para("4", "Records shall be preserved for at least five years.", 3),
]


def _kinds(result):
    return [(a.kind, a.old_ids, a.new_ids) for a in result]


def test_identical_versions_are_unchanged() -> None:
    result = align(BASE, BASE)
    assert {a.kind for a in result} == {"unchanged"} and changes_only(result) == []


def test_renumbering_detected_by_text() -> None:
    new = [Para("1A", BASE[0].text, 0), Para("1", BASE[1].text, 1), *BASE[2:]]
    kinds = _kinds(align(BASE, new))
    assert ("renumbered", ("1",), ("1A",)) in kinds
    assert ("renumbered", ("2",), ("1",)) in kinds  # text wins over the reused id


def test_deleted_and_added_paragraphs() -> None:
    new = [
        BASE[0],
        BASE[2],
        BASE[3],
        Para("5", "Banks shall report cyber incidents in six hours.", 4),
    ]
    kinds = _kinds(align(BASE, new))
    assert ("removed", ("2",), ()) in kinds and ("added", (), ("5",)) in kinds


def test_modified_same_id_tightened_text() -> None:
    new = [*BASE[:3], Para("4", "Records shall be preserved for at least eight years.", 3)]
    (change,) = changes_only(align(BASE, new))
    assert change.kind == "modified" and change.old_ids == ("4",) and 0.8 < change.similarity < 1


def test_split_paragraph() -> None:
    new = [
        *BASE[:2],
        Para(
            "3(a)",
            "The bank shall carry out periodic updation at least once every two years "
            "for high risk customers.",
            2,
        ),
        Para(
            "3(b)",
            "The bank shall carry out periodic updation once every ten years for low "
            "risk customers.",
            3,
        ),
        Para("4", BASE[3].text, 4),
    ]
    kinds = _kinds(align(BASE, new))
    assert ("split", ("3",), ("3(a)", "3(b)")) in kinds


def test_merged_paragraphs_mirror_split() -> None:
    old = [
        Para("7", "Video recordings shall carry geo-tagging of the customer.", 0),
        Para("8", "Video recordings shall carry a date and time stamp.", 1),
    ]
    new = [
        Para(
            "7",
            "Video recordings shall carry geo-tagging of the customer and a date and time stamp, "
            "and shall be stored in India.",
            0,
        )
    ]
    kinds = _kinds(align(old, new))
    # para 7 keeps its id (modified); 8 is folded into it -> merged needs >= 2 parts, so removed
    assert kinds[0][0] == "modified" and ("removed", ("8",), ()) in kinds
    new2 = [Para("9", old[0].text[:-1] + " and a date and time stamp.", 0)]
    old2 = [
        Para("7", old[0].text, 0),
        Para("8", "Video recordings shall carry a date and time stamp.", 1),
    ]
    merged = _kinds(align(old2, new2))
    assert merged == [("merged", ("7", "8"), ("9",))]


def test_output_is_deterministic_and_ordered() -> None:
    new = [BASE[3], BASE[1], BASE[0], BASE[2]]
    assert align(BASE, new) == align(BASE, new)
    assert [a.old_ids for a in align(BASE, new)] == [("1",), ("2",), ("3",), ("4",)]


def test_duplicate_ids_rejected_and_helpers() -> None:
    with pytest.raises(ValueError):
        align([Para("1", "a"), Para("1", "b")], [])
    assert normalise("The  Bank, shall!") == "the bank shall"
    assert similarity("", "x") == 0.0 and similarity("a b", "a b") == 1.0
