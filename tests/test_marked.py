"""A note with its changes shown in place (dashboard/marked.py), and the line hunks under it
(textdiff.py)."""

from __future__ import annotations

import pytest

pytest.importorskip("fasthtml", reason="the dashboard extra is not installed")

from obsidian_mcp import textdiff  # noqa: E402
from obsidian_mcp.dashboard.marked import DEL, DEL_END, INS, INS_END, SWAP, mark_line, views  # noqa: E402
from obsidian_mcp.render import Context  # noqa: E402

CTX = Context(resolve_note=lambda t, f: None, resolve_file=lambda t, f: None, read=lambda p: None,
              note_url=lambda p: "/n/" + p, file_url=lambda p: "/f/" + p, open_url=lambda n: "/o/" + n,
              tag_url=lambda t: "/t/" + t, own_prefix="/")


def test_revert_puts_back_only_the_hunks_asked_for() -> None:
    old, new = "a\nb\nc\n", "A\nb\nc\nd\n"
    assert [h.kind for h in textdiff.hunks(old, new)] == ["edit", "add"]
    assert textdiff.revert(old, new, {1}) == "A\nb\nc\n"
    assert textdiff.revert(old, new, {0, 1}) == old
    assert textdiff.revert(None, "x\n", {0}) == ""


def test_words_are_marked_but_never_inside_a_link_code_tag_or_marker() -> None:
    marked = mark_line("- [ ] call [[Bob]] about `x` today\n", "- [x] call [[Bobby]] about `y` and #work today\n")
    assert marked.startswith("- [x] call ")  # the task's marker stays outside any mark
    assert f"{SWAP}\\[\\[Bob\\]\\]{DEL_END}{INS}[[Bobby]]{INS_END}" in marked  # links swap whole
    assert f"{INS}`y` and #work{INS_END} today" in marked  # code whole, and a tag keeps its space before it
    assert mark_line("## Old title\n", "## New title\n").startswith("## ")
    assert mark_line("plain\n", "**plain**\n") == "**plain**\n"  # only emphasis added: no mark
    assert f"{DEL}" in mark_line("a long sentence that is going away now\n", "short\n")


def test_views_mark_blocks_and_fold_what_was_removed() -> None:
    old = "Intro.\n\nKeep me.\n\nGone paragraph.\n\n- one\n"
    new = "Intro, longer.\n\nKeep me.\n\n- one\n- two\n"
    shown = views(old, new, "N.md", CTX, undo_button=lambda h: f'<button data-h="{h}"></button>')
    read, changes = shown.read.html, shown.changes.html
    assert '<p data-line="1" data-chg="edit"' in read and 'data-chg="add"' in read  # "- two" is new
    assert "<p data-line=\"3\">Keep me.</p>" in read  # untouched blocks aren't marked
    assert 'class="gone-tick"' in read and "Gone paragraph" not in read
    assert '<details class="gone"' in changes and "Gone paragraph" in changes
    assert '<ins class="w">' in changes and "data-h=" in changes and "data-h=" not in read
    assert 'id="' not in changes  # the Read view has the ids


def test_a_new_note_is_all_added_and_private_use_characters_are_harmless() -> None:
    shown = views(None, f"# T\n\nHello {INS}there\n", "T.md", CTX)
    assert 'data-chg="add"' in shown.read.html and "<ins" not in shown.changes.html
