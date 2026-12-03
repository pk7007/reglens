"""Deterministic paragraph alignment between two versions of a document (no AI).

Order of evidence, strongest first:
1. identical normalised text (same id -> unchanged; different id -> renumbered);
2. same para_id with enough text overlap -> modified;
3. one old paragraph covered by several new ones -> split (and the mirror case -> merged);
4. best remaining text similarity above a threshold -> renumbered (near-identical) or modified;
5. leftovers -> removed (old) or added (new).
Every step is greedy by score with stable tie-breaks, so the output is reproducible.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Literal

AlignKind = Literal["unchanged", "modified", "renumbered", "split", "merged", "added", "removed"]

_TOKEN = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class Para:
    """Minimal paragraph view for alignment (seq keeps document order)."""

    para_id: str
    text: str
    seq: int = 0


@dataclass(frozen=True)
class Alignment:
    kind: AlignKind
    old_ids: tuple[str, ...]
    new_ids: tuple[str, ...]
    similarity: float


@dataclass(frozen=True)
class AlignConfig:
    same_id_min: float = 0.3  # same id but texts this different -> treat as unrelated
    move_min: float = 0.6  # text similarity needed to pair different ids
    near_identical: float = 0.97  # at or above: renumbered rather than modified
    split_part_min: float = 0.8  # share of a new part's tokens found in the old paragraph
    split_cover_min: float = 0.7  # share of the old paragraph covered by all parts
    split_part_min_tokens: int = 5  # short clauses are too generic to prove a split


def normalise(text: str) -> str:
    return " ".join(_TOKEN.findall(text.lower()))


def similarity(a: str, b: str) -> float:
    """Order-aware similarity of two normalised texts in [0, 1]."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return round(SequenceMatcher(None, a, b, autojunk=False).ratio(), 4)


def _tokens(text: str) -> set[str]:
    return set(text.split())


@dataclass
class _State:
    old: dict[str, Para]
    new: dict[str, Para]
    norm_old: dict[str, str]
    norm_new: dict[str, str]
    out: list[Alignment] = field(default_factory=list)

    def take(self, kind: AlignKind, old: Sequence[str], new: Sequence[str], sim: float) -> None:
        self.out.append(Alignment(kind, tuple(old), tuple(new), sim))
        for pid in old:
            self.old.pop(pid)
        for pid in new:
            self.new.pop(pid)


def _exact(state: _State) -> None:
    by_text: dict[str, list[str]] = {}
    for pid in sorted(state.new, key=lambda p: state.new[p].seq):
        by_text.setdefault(state.norm_new[pid], []).append(pid)
    for pid in sorted(state.old, key=lambda p: state.old[p].seq):
        candidates = [n for n in by_text.get(state.norm_old[pid], []) if n in state.new]
        if not candidates:
            continue
        match = pid if pid in candidates else candidates[0]
        state.take("unchanged" if match == pid else "renumbered", [pid], [match], 1.0)


def _same_id(state: _State, cfg: AlignConfig) -> None:
    for pid in sorted(set(state.old) & set(state.new), key=lambda p: state.old[p].seq):
        sim = similarity(state.norm_old[pid], state.norm_new[pid])
        if sim >= cfg.same_id_min:
            state.take("modified", [pid], [pid], sim)


def _moved(state: _State, cfg: AlignConfig) -> None:
    scored: list[tuple[float, int, int, str, str]] = []
    new_tokens = {n: _tokens(state.norm_new[n]) for n in state.new}
    for o in state.old:
        ot = _tokens(state.norm_old[o])
        for n, nt in new_tokens.items():
            if not ot or not nt:
                continue
            jaccard = len(ot & nt) / len(ot | nt)
            if jaccard < cfg.move_min * 0.6:  # cheap pre-filter before the exact ratio
                continue
            sim = similarity(state.norm_old[o], state.norm_new[n])
            if sim >= cfg.move_min:
                scored.append((-sim, state.old[o].seq, state.new[n].seq, o, n))
    for neg_sim, _, _, o, n in sorted(scored):
        if o in state.old and n in state.new:
            kind: AlignKind = "renumbered" if -neg_sim >= cfg.near_identical else "modified"
            state.take(kind, [o], [n], -neg_sim)


def _split(state: _State, cfg: AlignConfig, *, reverse: bool) -> None:
    """One paragraph on one side covered by >= 2 consecutive-ish paragraphs on the other."""
    whole_side, part_side = (state.new, state.old) if reverse else (state.old, state.new)
    norm_whole, norm_part = (
        (state.norm_new, state.norm_old) if reverse else (state.norm_old, state.norm_new)
    )
    for w in sorted(list(whole_side), key=lambda p: whole_side[p].seq):
        wt = _tokens(norm_whole[w])
        if not wt:
            continue
        parts = []
        for p in sorted(part_side, key=lambda q: part_side[q].seq):
            pt = _tokens(norm_part[p])
            if (
                len(pt) >= cfg.split_part_min_tokens
                and len(pt & wt) / len(pt) >= cfg.split_part_min
            ):
                parts.append(p)
        if len(parts) < 2:
            continue
        covered = set().union(*(_tokens(norm_part[p]) for p in parts)) & wt
        cover = round(len(covered) / len(wt), 4)
        if cover >= cfg.split_cover_min:
            if reverse:
                state.take("merged", parts, [w], cover)
            else:
                state.take("split", [w], parts, cover)


def align(
    old: Sequence[Para], new: Sequence[Para], cfg: AlignConfig | None = None
) -> list[Alignment]:
    """Align two versions; returns alignments in old-document order, then additions."""
    cfg = cfg or AlignConfig()
    for side in (old, new):
        ids = [p.para_id for p in side]
        if len(ids) != len(set(ids)):
            raise ValueError("para_id values must be unique within a version")
    state = _State(
        old={p.para_id: p for p in old},
        new={p.para_id: p for p in new},
        norm_old={p.para_id: normalise(p.text) for p in old},
        norm_new={p.para_id: normalise(p.text) for p in new},
    )
    _exact(state)
    _same_id(state, cfg)
    _split(state, cfg, reverse=False)  # before pairing, or a split pairs with its first part
    _split(state, cfg, reverse=True)
    _moved(state, cfg)
    for pid in sorted(state.old, key=lambda p: state.old[p].seq):
        state.out.append(Alignment("removed", (pid,), (), 0.0))
    for pid in sorted(state.new, key=lambda p: state.new[p].seq):
        state.out.append(Alignment("added", (), (pid,), 0.0))
    old_seq = {p.para_id: p.seq for p in old}
    new_seq = {p.para_id: p.seq for p in new}

    def order(a: Alignment) -> tuple[int, int]:
        if a.old_ids:
            return (0, min(old_seq[i] for i in a.old_ids))
        return (1, min(new_seq[i] for i in a.new_ids))

    return sorted(state.out, key=order)


def changes_only(alignments: Sequence[Alignment]) -> list[Alignment]:
    return [a for a in alignments if a.kind != "unchanged"]
