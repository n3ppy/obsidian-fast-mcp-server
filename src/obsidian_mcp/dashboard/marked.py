"""A note with what changed in it shown in place, for the dashboard's review.

The note is rendered as usual (``render/``), twice, from the same line diff
(``textdiff.hunks``, from the accepted version to the current one):

- **Read**: the note as it is now. Each changed block (paragraph, heading, list item, code
  block, table) carries ``data-chg`` (``add`` for a new block, ``edit`` for a changed one)
  and ``data-hunks`` (the hunks in it), which the page shows as a bar in the margin, as
  Word's Simple Markup does. Where something was removed, a thin tick.
- **Changes**: the same note, with the changed words marked: added text as ``<ins>``,
  removed text as a small ``<del>`` mark that shows the words when tapped (short swaps show
  as ``old → new``), and removed blocks folded into a ``<details>``. Writers find full
  track-changes markup hard to read (Ink & Switch's Upwelling and Patchwork), so the note
  stays readable.

Words are marked by putting private-use characters around them in the Markdown before it's
rendered (never inside a link, code span, tag or a block's own marker), and turning them
into tags afterwards; the sanitiser then repairs any nesting. Blocks are found from the
renderer's own source map (``Token.map``), so the HTML is exactly the note's.
"""

from __future__ import annotations

import difflib
import html
import re
import string
from collections.abc import Callable
from dataclasses import dataclass

from markdown_it.token import Token

from .. import textdiff
from ..render import Context, Rendered, render_note

INS, INS_END = "", ""
DEL, SWAP, DEL_END = "", "", ""
_SENTINELS = (INS, INS_END, DEL, SWAP, DEL_END)
_TAGS = {INS: '<ins class="w">', INS_END: "</ins>", DEL: '<del class="w"><span class="t">',
         SWAP: '<del class="w sw"><span class="t">', DEL_END: "</span></del>"}

# Blocks a change is shown on, by their own attributes; and blocks wrapped in a <div> for it.
_MARKED = {"paragraph_open", "heading_open", "list_item_open", "blockquote_open", "table_open", "hr", "fence",
           "code_block"}
_WRAPPED = {"html_block", "math_block", "math_block_label", "note_embed"}
_TEXT = {"paragraph_open", "heading_open", "list_item_open", "blockquote_open", "table_open"}  # words marked

# A line's block marker (quote, callout, list item, task, heading): never inside a mark.
_PREFIX = re.compile(r"[ \t]*(?:>[ \t]?(?:\[![\w-]+\][+-]?[ \t]*)?)*"
                     r"(?:(?:[-*+]|\d{1,9}[.)])[ \t]+(?:\[.\][ \t]+)?|#{1,6}[ \t]+)?")
# What a line's words are split into. Links, embeds, code, URLs, math and tags stay whole.
_TOKEN = re.compile(r"!?\[\[[^\]\n]*\]\]|!?\[[^\]\n]*\]\([^)\n]*\)|`[^`\n]*`|https?://[^\s<>]+|\$[^$\n]+\$"
                    r"|#[\w/\-]+|\w+|\s+|.", re.UNICODE)
_MARKUP_ONLY = re.compile(r"[\s*_~=]*")
_LINE_ATTR = re.compile(r' data-line="\d+"')  # removed text's lines aren't the note's
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")  # a table's |---| row
SWAP_MAX = 30  # a replaced run this short on both sides shows as "old → new"


@dataclass
class Views:
    read: Rendered  # the note as it is, its changed blocks marked
    changes: Rendered  # the note with what changed shown
    hunks: list[textdiff.Hunk]
    properties_changed: bool  # the front matter changed


def _md_escape(text: str) -> str:
    return "".join("\\" + c if c in string.punctuation else c for c in text)


def _split(line: str) -> tuple[str, str, str]:
    """(block marker, words, line ending)."""
    body = line.rstrip("\r\n")
    end = line[len(body):]
    prefix = _PREFIX.match(body).group(0)
    return prefix, body[len(prefix):], end


def mark_line(old: str, new: str) -> str:
    """`new`, with the words that differ from `old` marked by sentinels."""
    _, old_words, _ = _split(old)
    prefix, new_words, end = _split(new)
    a, b = _TOKEN.findall(old_words), _TOKEN.findall(new_words)
    out: list[str] = [prefix]

    def inserted(text: str) -> str:
        if _MARKUP_ONLY.fullmatch(text):
            return text
        if text.startswith("#") and out and out[-1][-1:] in (" ", "\t"):  # a tag needs its space before it
            last = out.pop()
            out.append(last[:-1])
            text = last[-1] + text
        return INS + text + INS_END

    def removed(text: str, swap: bool = False) -> str:
        if _MARKUP_ONLY.fullmatch(text):
            return ""
        return (SWAP if swap else DEL) + _md_escape(text) + DEL_END

    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        before, after = "".join(a[i1:i2]), "".join(b[j1:j2])
        if op == "equal":
            out.append(after)
        elif op == "insert":
            out.append(inserted(after))
        elif op == "delete":
            out.append(removed(before))
        else:
            short = len(before.strip()) <= SWAP_MAX and len(after.strip()) <= SWAP_MAX
            out.append(removed(before, swap=short))
            out.append(inserted(after))
    return "".join(out) + end


def _pair(old: list[str], new: list[str]) -> list[tuple[int, int]]:
    """Which old line became which new line, in a replaced run: in order, most alike first."""
    if len(old) == len(new):
        return list(zip(range(len(old)), range(len(new))))
    pairs: list[tuple[int, int]] = []
    start = 0
    for j, line in enumerate(new):
        best, best_i = 0.5, None
        for i in range(start, len(old)):
            ratio = difflib.SequenceMatcher(None, old[i], line, autojunk=False).ratio()
            if ratio > best:
                best, best_i = ratio, i
        if best_i is not None:
            pairs.append((best_i, j))
            start = best_i + 1
    return pairs


@dataclass
class _Plan:
    """What the line diff says about each line of the new text."""

    hunk_of: dict[int, int]  # new line -> its hunk
    inserted: set[int]  # new lines with no old line
    paired: dict[int, int]  # new line -> the old line it replaced
    gone: list[tuple[int, int, list[int]]]  # (new line it was before, hunk, old lines removed)


def _plan(a: list[str], b: list[str], hunks: list[textdiff.Hunk], new_note: bool) -> _Plan:
    plan = _Plan({}, set(), {}, [])
    for h in hunks:
        for j in range(h.j1, h.j2):
            plan.hunk_of[j] = h.index
        if new_note or h.kind == "add":
            plan.inserted.update(range(h.j1, h.j2))
            continue
        if h.kind == "del":
            plan.gone.append((h.j1, h.index, list(range(h.i1, h.i2))))
            continue
        pairs = _pair(a[h.i1:h.i2], b[h.j1:h.j2])
        for i, j in pairs:
            plan.paired[h.j1 + j] = h.i1 + i
        used_new = {h.j1 + j for _, j in pairs}
        used_old = {h.i1 + i for i, _ in pairs}
        plan.inserted.update(j for j in range(h.j1, h.j2) if j not in used_new)
        left = [i for i in range(h.i1, h.i2) if i not in used_old]
        if left:  # shown where it was: after the new line that replaced the old line before it
            before = [j for i, j in ((h.i1 + i, h.j1 + j) for i, j in pairs) if i < left[0]]
            plan.gone.append(((max(before) + 1) if before else h.j1, h.index, left))
    return plan


def _close(tokens: list[Token], i: int) -> int:
    """The index of the token that closes tokens[i] (itself, for a block with no children)."""
    t = tokens[i]
    if t.nesting != 1:
        return i
    for k in range(i + 1, len(tokens)):
        if tokens[k].nesting == -1 and tokens[k].level == t.level:
            return k
    return i


def _candidates(tokens: list[Token]) -> list[int]:
    return [i for i, t in enumerate(tokens)
            if t.map and t.block and not t.hidden and (t.type in _MARKED or t.type in _WRAPPED)]


def _innermost(tokens: list[Token], candidates: list[int], line: int) -> int | None:
    best: int | None = None
    for i in candidates:
        start, end = tokens[i].map
        if start <= line < end:
            if best is None or (end - start, -tokens[i].level) < (tokens[best].map[1] - tokens[best].map[0],
                                                                    -tokens[best].level):
                best = i
    return best


def _after_block(tokens: list[Token], line: int) -> int:
    """Where to put something removed from before new line `line`: after the top-level block
    holding the line before it (a list or quote stays whole), else after the last block
    before it."""
    best = 0
    if tokens and tokens[0].type == "front_matter":
        best = 1
    for i, t in enumerate(tokens):
        if t.level != 0 or not t.map or t.nesting == -1:
            continue
        if t.map[0] < line:
            best = _close(tokens, i) + 1
        else:
            break
    return best


def _blank(lines: list[str]) -> bool:
    return not "".join(lines).strip()


def _preview(lines: list[str]) -> str:
    first = next((line.strip() for line in lines if line.strip()), "")
    first = first[len(_PREFIX.match(first).group(0)):] or first
    first = re.sub(r"[*_`=~\[\]]", "", first)
    return first if len(first) <= 70 else first[:67].rstrip() + "…"


def views(old: str | None, new: str, path: str, ctx: Context, *, strict_breaks: bool = False,
          undo_button: Callable[[str], str] | None = None) -> Views:
    """The note's two views. `old`: its accepted text (None: a new note). `undo_button`:
    the HTML of the button that undoes some hunks (given as "1,2"), or None for none."""
    for s in _SENTINELS:  # a note's own private-use characters can't pass for marks
        new = new.replace(s, "�")
        old = old.replace(s, "�") if old is not None else None
    hunks = textdiff.hunks(old, new)
    a, b = textdiff.lines(old), textdiff.lines(new)
    plan = _plan(a, b, hunks, old is None)
    changed_lines = sorted(plan.hunk_of)
    learned: dict[str, object] = {}
    text_lines: dict[int, str] = {}  # new line -> "pair" (words compared) or "new" (all its words added)

    def gone_snippet(old_lines: list[int]) -> str:
        text = "".join(a[i] for i in old_lines)
        return _LINE_ATTR.sub("", render_note(text, path, ctx, strict_breaks=strict_breaks).html)

    def annotate(tokens: list[Token], changes: bool) -> list[Token]:
        cands = _candidates(tokens)
        if not changes:  # first pass, on the text as it is: the front matter
            front = tokens[0].map if tokens and tokens[0].type == "front_matter" and tokens[0].map else None
            if front:
                lo, hi = front
                learned["props"] = any(lo <= j < hi for j in changed_lines) or any(
                    h.kind == "del" and lo <= h.j1 < hi for h in hunks)
        blocks: dict[int, set[int]] = {}
        block_lines: dict[int, set[int]] = {}
        for j in changed_lines:
            if not b[j].strip():
                continue
            inner = _innermost(tokens, cands, j)
            if inner is None:
                continue
            blocks.setdefault(inner, set()).add(plan.hunk_of[j])
            block_lines.setdefault(inner, set()).add(j)
        inserts: list[tuple[int, Token]] = []
        for i, found in blocks.items():
            t = tokens[i]
            start, end = t.map
            words = {j for j in range(start, end) if b[j].strip()}
            kind = "add" if words <= plan.inserted else "edit"
            if not changes and t.type in _TEXT:  # which lines can have their words marked
                for j in block_lines[i]:
                    if j in plan.paired:
                        text_lines[j] = "pair"
                    elif kind == "edit" and not _TABLE_RULE.match(b[j]):
                        text_lines[j] = "new"  # a line added to a block that was there
            hunk_ids = ",".join(str(h) for h in sorted(found))
            if t.type in _WRAPPED:
                inserts.append((i, Token("html_block", "", 0, block=True,
                                         content=f'<div class="chg-wrap" data-chg="{kind}" data-hunks="{hunk_ids}">\n')))
                inserts.append((_close(tokens, i) + 1, Token("html_block", "", 0, block=True, content="</div>\n")))
            else:
                t.attrs["data-chg"] = kind
                t.attrs["data-hunks"] = hunk_ids
        for at, hunk, old_lines in plan.gone:
            if _blank([a[i] for i in old_lines]):
                continue
            where = _after_block(tokens, at)
            if changes:
                label = html.escape(_preview([a[i] for i in old_lines]))
                content = (f'<details class="gone" data-hunks="{hunk}"><summary><span class="gone-what">Removed'
                           f'</span> {label}</summary><div class="gone-body">{gone_snippet(old_lines)}</div>'
                           f'</details>\n')
            else:
                content = f'<div class="gone-tick" data-hunks="{hunk}" title="Something was removed here"></div>\n'
            inserts.append((where, Token("html_block", "", 0, block=True, content=content)))
        for at, token in sorted(inserts, key=lambda x: x[0], reverse=True):
            tokens.insert(at, token)
        if changes:  # the page already has these ids, in the Read view
            for t in tokens:
                if t.attrs.get("id"):
                    del t.attrs["id"]
        return tokens

    read = render_note(new, path, ctx, strict_breaks=strict_breaks, annotate=lambda t: annotate(t, False))
    marked = list(b)
    for j, how in text_lines.items():
        marked[j] = mark_line(a[plan.paired[j]], b[j]) if how == "pair" else mark_line("", b[j])

    def tags(body: str) -> str:
        for s, tag in _TAGS.items():
            body = body.replace(s, tag)
        return body

    changes = render_note("".join(marked), path, ctx, strict_breaks=strict_breaks,
                          annotate=lambda t: annotate(t, True), post=tags)
    if undo_button is not None:
        changes.html = _with_buttons(changes.html, undo_button)
    return Views(read, changes, hunks, bool(learned.get("props")))


_HUNKED = re.compile(r'(<(?:p|li|h[1-6]|div|blockquote|details|table|hr)\b[^>]*\bdata-hunks="([\d,]+)"[^>]*>)')


def _with_buttons(body: str, button: Callable[[str], str]) -> str:
    """An Undo button at the start of every changed block (the page puts it in the margin)."""
    return _HUNKED.sub(lambda m: m.group(1) + button(m.group(2)), body)
