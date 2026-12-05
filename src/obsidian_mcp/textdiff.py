"""Line diffs of a note, in hunks: what changed between two versions of its text, and how
to put some of it back. Review uses it to undo one part of an agent's change; the dashboard
uses the same hunks to mark the changed paragraphs of a note."""

from __future__ import annotations

import difflib
from dataclasses import dataclass


@dataclass(frozen=True)
class Hunk:
    """One change: old lines [i1, i2) became new lines [j1, j2) (0-based)."""

    index: int
    i1: int
    i2: int
    j1: int
    j2: int

    @property
    def kind(self) -> str:
        return "add" if self.i1 == self.i2 else "del" if self.j1 == self.j2 else "edit"


def lines(text: str | None) -> list[str]:
    """A text's lines, each with its own line ending."""
    return (text or "").splitlines(keepends=True)


def hunks(old: str | None, new: str | None) -> list[Hunk]:
    """Every change from `old` to `new`, in order."""
    ops = difflib.SequenceMatcher(None, lines(old), lines(new), autojunk=False).get_opcodes()
    changed = [op for op in ops if op[0] != "equal"]
    return [Hunk(n, i1, i2, j1, j2) for n, (_, i1, i2, j1, j2) in enumerate(changed)]


def revert(old: str | None, new: str | None, which: set[int]) -> str:
    """`new` with the hunks numbered in `which` put back as they were in `old`."""
    a, b = lines(old), lines(new)
    out: list[str] = []
    at = 0
    for h in hunks(old, new):
        out += b[at:h.j1]
        out += a[h.i1:h.i2] if h.index in which else b[h.j1:h.j2]
        at = h.j2
    out += b[at:]
    return "".join(out)
