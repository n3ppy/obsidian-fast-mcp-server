"""Pieces of the dashboard's review pages: line diffs of a note's Markdown, and the words
for changes and who made them. The routes are in ``app.py``; the git side is ``review.py``."""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable
from typing import Any

from fasthtml.common import Del, Div, Ins, P, Table, Tbody, Td, Tr

from ..review import Change, Version

CONTEXT = 3  # unchanged lines shown around each change
MAX_ROWS = 1500  # a longer diff is cut short
_WORDS = re.compile(r"(\s+|[^\w\s])")

STATUS_WORDS = {"A": "Created", "M": "Changed", "T": "Changed", "D": "Deleted", "R": "Moved"}


def tint(kind: str) -> str:
    """The colour class of a kind of change: green for new, red for deleted, yellow for
    edited. A move counts as an edit, so there are only three colours."""
    return f"k-{kind}" if kind in ("new", "deleted") else "k-changed"


def folder_tints(changes: Iterable[Change]) -> dict[str, tuple[int, str]]:
    """Each folder holding a change, at any depth: (changes inside, colour class). Green
    when everything inside is new, red when it's all deleted, otherwise yellow."""
    folders: dict[str, tuple[int, str]] = {}
    for c in changes:
        colour = tint(c.kind)
        parts = c.path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            key = "/".join(parts[:i])
            n, was = folders.get(key, (0, colour))
            folders[key] = (n + 1, was if was == colour else "k-changed")
    return folders


def who(version: Version) -> tuple[str, str]:
    """(label, tooltip) for whoever made a change."""
    if version.agent:
        return "Claude", "Made by Claude"
    if version.action:
        return "You", f"{version.action.capitalize()} from this dashboard"
    return "You", f"From {version.author}" if version.author else "From one of your devices"


def _split_words(line: str) -> list[str]:
    return [t for t in _WORDS.split(line) if t]


def _inline(old: str, new: str) -> tuple[list[Any], list[Any]]:
    """The two versions of a changed line, with the changed words marked."""
    a, b = _split_words(old), _split_words(new)
    left: list[Any] = []
    right: list[Any] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            left.append("".join(a[i1:i2]))
            right.append("".join(b[j1:j2]))
            continue
        if i2 > i1:
            left.append(Del("".join(a[i1:i2])))
        if j2 > j1:
            right.append(Ins("".join(b[j1:j2])))
    return left, right


def _row(kind: str, old_no: int | None, new_no: int | None, content: Any) -> Any:
    sign = {"add": "+", "del": "−", "ctx": ""}[kind]
    return Tr(Td(str(old_no) if old_no else "", cls="no"), Td(str(new_no) if new_no else "", cls="no"),
              Td(sign, cls="sign"), Td(*(content if isinstance(content, list) else [content]), cls="code"),
              cls=kind)


def diff_view(before: str | None, after: str | None, binary: bool = False) -> Any:
    """A line diff of two versions of a note (None: it didn't exist)."""
    if binary:
        return P("This file isn't text, or is too big to compare here.", cls="muted small")
    a = (before or "").splitlines()
    b = (after or "").splitlines()
    if a == b:
        if before is None and after is not None:
            return P("An empty note.", cls="muted small")
        return P("No changes to the text.", cls="muted small")
    rows: list[Any] = []
    groups = list(difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(CONTEXT))
    for n, group in enumerate(groups):
        if n:
            rows.append(Tr(Td("", cls="no"), Td("", cls="no"), Td("", cls="sign"), Td("⋯", cls="code"), cls="gap"))
        for op, i1, i2, j1, j2 in group:
            if op == "equal":
                rows += [_row("ctx", i1 + k + 1, j1 + k + 1, a[i1 + k]) for k in range(i2 - i1)]
                continue
            old, new = a[i1:i2], b[j1:j2]
            pairs = min(len(old), len(new)) if op == "replace" else 0
            marked = [_inline(old[k], new[k]) for k in range(pairs)]
            for k, line in enumerate(old):
                rows.append(_row("del", i1 + k + 1, None, marked[k][0] if k < pairs else line))
            for k, line in enumerate(new):
                rows.append(_row("add", None, j1 + k + 1, marked[k][1] if k < pairs else line))
        if len(rows) > MAX_ROWS:
            break
    cut = P(f"Showing the first {MAX_ROWS} lines of the comparison.", cls="muted small") if len(rows) > MAX_ROWS else ""
    return Div(Table(Tbody(*rows[:MAX_ROWS]), cls="diff"), cut, cls="diff-wrap")
