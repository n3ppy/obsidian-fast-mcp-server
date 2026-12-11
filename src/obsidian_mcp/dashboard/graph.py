"""The Wikis graph: a vault's notes and the wikilinks between them, from the link index.

It is drawn by ``static/graph.js`` (Cytoscape.js, vendored) and kept small on purpose: the
most connected notes first, then whatever the viewer searches for or clicks, never the
whole vault at once. Daily notes and other date-titled notes, templates and attachments
are left out: they would connect everything to everything.

The JSON is the same shape an embedding app's layer uses (``external.GraphLayer``):

    {"total": 412, "more": 262, "summary": [{"n": 412, "label": "notes"}, ...],
     "nodes": [{"id", "name", "kind", "note", "importance", "x"?, "y"?, "changed"?}],
     "edges": [{"from", "to", "type": "link", "count"}]}

``importance`` is 1 to 3 (degree, in three steps); a node without ``x`` is laid out by the
browser. An app's own layer adds ``"type": "fact"`` edges, nodes without a note, and more.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath
from typing import Any

# Daily notes and other date-titled notes: a name that starts with a year and month, or holds a
# full date anywhere ("2026-03-02", "2026-03 review", "Notes 2026-03-02", "Tern sync 2026-03-02").
DATED = re.compile(r"(^|/)\d{4}-\d{2}(-\d{2})?[^/]*\.md$|\d{4}-\d{2}-\d{2}[^/]*\.md$")
TEMPLATES = re.compile(r"(^|/)_?templates?(/|$)", re.IGNORECASE)
SIZES = (0.05, 0.25)  # the top 5% are large, the next 20% medium
NEAR = 30  # neighbours shown around a focus


def left_out(path: str) -> bool:
    return bool(DATED.search(path) or TEMPLATES.search(path)) or not path.lower().endswith(".md")


def title(path: str) -> str:
    return PurePosixPath(path).stem


class NoteGraph:
    """The notes of a ``links.VaultIndex`` and their resolved links, ready to show."""

    def __init__(self, index: Any) -> None:
        self.paths = sorted(p for p in index.notes if not left_out(p))
        kept = set(self.paths)
        counted: Counter = Counter()
        for p in self.paths:
            for link in index.notes[p].links:
                if link.resolved in kept and link.resolved != p:
                    counted[(p, link.resolved)] += 1
        self.edges = [{"from": a, "to": b, "type": "link", "count": n} for (a, b), n in sorted(counted.items())]
        self.out: dict[str, list[str]] = defaultdict(list)
        self.into: dict[str, list[str]] = defaultdict(list)
        degree: Counter = Counter()
        for (a, b), _ in sorted(counted.items()):
            self.out[a].append(b)
            self.into[b].append(a)
            degree[a] += 1
            degree[b] += 1
        self.order = sorted(self.paths, key=lambda p: (-degree[p], title(p).casefold(), p))
        self.place = {p: i for i, p in enumerate(self.order)}
        n = len(self.order)
        large, medium = (math.ceil(n * s) for s in (SIZES[0], SIZES[0] + SIZES[1]))
        self.importance = {p: 3 if i < large else 2 if i < medium else 1 for i, p in enumerate(self.order)}

    def node(self, p: str) -> dict[str, Any]:
        return {"id": p, "name": title(p), "kind": "note", "note": p, "importance": self.importance[p]}

    def neighbours(self, p: str) -> list[str]:
        return sorted(set(self.out.get(p, [])) | set(self.into.get(p, [])), key=self.place.__getitem__)

    def view(self, focus: str | None = None, limit: int = 150, near: int = NEAR) -> dict[str, Any]:
        """The ``limit`` most connected notes, or ``focus`` and up to ``near`` of its neighbours."""
        if focus is not None:
            if focus not in self.place:
                ids, more = [], 0
            else:
                around = self.neighbours(focus)
                ids, more = [focus, *around[:near]], max(0, len(around) - near)
        else:
            ids = self.order[:limit]
            more = max(0, len(self.order) - len(ids))
        chosen = set(ids)
        return {"total": len(self.order), "more": more,
                "summary": [{"n": len(self.order), "label": "note" if len(self.order) == 1 else "notes"},
                            {"n": len(self.edges), "label": "link" if len(self.edges) == 1 else "links"}],
                "nodes": [self.node(p) for p in ids],
                "edges": [e for e in self.edges if e["from"] in chosen and e["to"] in chosen]}

    def find(self, q: str, limit: int = 20) -> list[dict[str, Any]]:
        k = " ".join(q.casefold().split())
        if not k:
            return []
        hits = [p for p in self.order if k in title(p).casefold()]
        hits.sort(key=lambda p: (not title(p).casefold().startswith(k), self.place[p]))
        return [{"id": p, "name": title(p), "kind": "note"} for p in hits[:limit]]
