"""The dashboard's review: Claude's changes coloured in the tree, reviewed on the note's own
page (Read or Changes, the review bar), Keep, Undo (a whole note, part of one, several),
Redo, Save State, a save's page (compare, restore a note, restore everything), and a note's
history. Claude writes through the real MCP tools; the vault has a real git remote and a
phone clone (see test_dashboard)."""

from __future__ import annotations

import html
import re
from typing import Any

import pytest

pytest.importorskip("fasthtml", reason="the dashboard extra is not installed")

from obsidian_mcp.dashboard.changes import folder_tints, tint  # noqa: E402
from obsidian_mcp.review import Change  # noqa: E402
from test_dashboard import Web, call_tools, log_of, make_server, run, sign_in, vault_env  # noqa: E402,F401
from test_http import git  # noqa: E402


def csrf(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def field(page: str, form_id: str, name: str) -> str:
    form = re.search(rf'<form[^>]*id="{form_id}".*?</form>', page, re.S).group(0)
    return html.unescape(re.search(rf'name="{name}" value="([^"]*)"', form).group(1))


async def claude_writes(server: Any) -> None:
    await call_tools(server, [
        ("write_note", {"path": "Inbox/Meeting", "content": "# Meeting\nagreed on a plan\n",
                        "summary": "Added notes from today's call"}),
        ("append_note", {"path": "Other", "content": "a line from Claude"}),
    ])


def test_changes_are_coloured_reviewed_on_the_note_and_saved(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        await claude_writes(server)
        async with Web(server) as web:
            await sign_in(web)
            wikis = await web.get("/dash/wikis")
            assert "2 changes</b> from Claude to review" in wikis.text
            assert 'class="f unrev k-new"' in wikis.text and 'class="f unrev k-changed"' in wikis.text
            folder = r'<summary class="k-new" title="1 change from Claude to review">.*?Inbox'
            assert re.search(folder, wikis.text, re.S)  # the folder takes the colour
            assert "Click a note" not in wikis.text and "Review →" in wikis.text

            # Reviewing starts at the newest change, on the note's own page.
            start = await web.get("/dash/wikis/changes")
            assert start.status_code == 303 and "/dash/wikis/note/principal?path=" in start.headers["location"]

            page = (await web.get("/dash/wikis/note/principal", params={"path": "Inbox/Meeting.md"})).text
            assert 'class="review-float"' in page and "Added by Claude" in page
            assert "“Added notes from today&#x27;s call”" in page or "“Added notes from today's call”" in page
            assert "Changed together with 1 other note" in page and "Keep all 2" in page
            assert 'class="note view-read"' in page and 'class="note view-changes"' in page
            assert 'data-view="read"' in page and 'data-view="changes"' in page

            other = (await web.get("/dash/wikis/note/principal", params={"path": "Other.md"})).text
            assert "Edited by Claude" in other and 'data-chg="edit"' in other
            assert '<ins class="w">a line from Claude</ins>' in other  # added to the paragraph that was there
            assert 'class="blk-undo"' in other and 'id="part-form"' in other
            assert "Changed it in 1 place" in other  # Claude gave no summary for this one

            # Keep needs the page's CSRF token, and goes on to the next change.
            forged = await web.post("/dash/wikis/accept", data={"csrf": "x", "vault": "principal", "path": "Other.md"})
            assert forged.status_code == 403
            keep_next = field(other, "keep-form", "next")
            resp = await web.post("/dash/wikis/accept", data={
                "csrf": csrf(other), "vault": "principal", "path": "Other.md", "next": keep_next})
            assert resp.status_code == 303 and resp.headers["location"].startswith(keep_next)
            wikis = await web.get("/dash/wikis")
            assert wikis.text.count('class="f unrev') == 1 and "1 change</b>" in wikis.text

            # Save State, in one click: everything kept, and a save to come back to.
            resp = await web.post("/dash/wikis/save", data={"csrf": csrf(other), "next": "/dash/wikis"})
            assert resp.headers["location"] == "/dash/wikis?done=saved"
            wikis = await web.get("/dash/wikis?done=saved")
            assert "All changes reviewed" in wikis.text and 'class="f unrev' not in wikis.text
            saves = await web.get("/dash/wikis/saves")
            link = re.search(r'href="(/dash/wikis/saves/principal\?tag=[^"]+)"', saves.text).group(1)
            assert "Saved " in saves.text
            save = await web.get(html.unescape(link))
            assert "Nothing has changed since this save" in save.text
            assert (await web.get("/dash/wikis/changes")).headers["location"] == "/dash/wikis?done=clear"

        # The review state and the save are on the remote; the notes' branch only has Claude's two commits.
        refs = git("for-each-ref", "--format=%(refname)", cwd=vault_env["remote"])
        assert "refs/heads/kintex/state" in refs and "refs/tags/kintex/save/" in refs
        body = git("log", "-1", "--format=%B", "main~1", cwd=vault_env["remote"])
        assert "Added notes from today's call" in body  # Claude's summary, kept in its commit
        events = [e for e in log_of(vault_env).events() if e["kind"] == "review"]
        assert sorted(e["tool"] for e in events) == ["accept_change", "save_state"]

    run(check())


def test_keep_all_the_changes_made_together(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        await claude_writes(server)
        async with Web(server) as web:
            await sign_in(web)
            page = (await web.get("/dash/wikis/note/principal", params={"path": "Other.md"})).text
            together = re.search(r'<div class="together">.*?</div>', page, re.S).group(0)
            form = re.findall(r"<form.*?</form>", together, re.S)[1]  # Undo all, then Keep all
            paths = re.findall(r'name="path" value="([^"]+)"', form)
            assert sorted(paths) == ["Inbox/Meeting.md", "Other.md"]
            resp = await web.post("/dash/wikis/accept", data={"csrf": csrf(page), "vault": "principal", "path": paths,
                                                              "next": "/dash/wikis"})
            assert resp.headers["location"] == "/dash/wikis?done=reviewed"
            assert "All changes reviewed" in (await web.get("/dash/wikis?done=reviewed")).text

    run(check())


def test_undo_part_redo_undo_and_restore_a_save(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        async with Web(server) as web:
            await sign_in(web)
            token = csrf((await web.get("/dash/wikis")).text)
            await web.post("/dash/wikis/save", data={"csrf": token, "name": "Clean"})
            await call_tools(server, [
                ("write_note", {"path": "Other", "overwrite": True,
                                "content": "Intro from Claude\n\nno tags\n\nOutro from Claude\n"}),
                ("write_note", {"path": "Inbox/Meeting", "content": "# Meeting\n"}),
            ])

            # Undo one part of Claude's change (the outro): the rest stays waiting.
            page = (await web.get("/dash/wikis/note/principal", params={"path": "Other.md"})).text
            hunks = re.findall(r'class="blk-undo"', page)
            assert len(hunks) == 2
            last = re.findall(r'name="hunks" value="([\d,]+)"', page)[-1]
            resp = await web.post("/dash/wikis/undo-part/principal", data={
                "csrf": token, "path": "Other.md", "blob": field(page, "part-form", "blob"), "hunks": last,
                "next": field(page, "part-form", "next")})
            assert resp.status_code == 303 and "done=undone" in resp.headers["location"]
            redo = re.search(r"redo=([0-9a-f]{40})", resp.headers["location"]).group(1)
            git("pull", "-q", cwd=vault_env["phone"])
            assert (vault_env["phone"] / "Other.md").read_text() == "Intro from Claude\n\nno tags\n"
            after = await web.get(resp.headers["location"])
            assert "Undone." in after.text and ">Redo<" in after.text and "Edited by Claude" in after.text

            # A stale page can't undo a part of what's there now.
            stale = await web.post("/dash/wikis/undo-part/principal", data={
                "csrf": token, "path": "Other.md", "blob": field(page, "part-form", "blob"), "hunks": "0"})
            assert stale.status_code == 409

            # Redo puts Claude's version back, waiting again.
            resp = await web.post("/dash/wikis/redo", data={"csrf": token, "vault": "principal", "sha": redo})
            assert resp.headers["location"] == "/dash/wikis/note/principal?path=Other.md&done=redone"
            git("pull", "-q", cwd=vault_env["phone"])
            assert "Outro from Claude" in (vault_env["phone"] / "Other.md").read_text()

            # Undo the new note: it's deleted, on the phone too.
            resp = await web.post("/dash/wikis/undo", data={
                "csrf": token, "vault": "principal", "path": "Inbox/Meeting.md", "next": "/dash/wikis"})
            assert resp.headers["location"].startswith("/dash/wikis?done=undone&redo=")
            git("pull", "-q", cwd=vault_env["phone"])
            assert not (vault_env["phone"] / "Inbox" / "Meeting.md").exists()

            # The save: what's different now, then Restore everything, as one new commit.
            saves = await web.get("/dash/wikis/saves")
            link = html.unescape(re.search(r'href="(/dash/wikis/saves/principal\?tag=[^"]+)"', saves.text).group(1))
            save = await web.get(link)
            assert "Other" in save.text and 'class="f k-changed"' in save.text and "Restore everything" in save.text
            tag = re.search(r'name="tag" value="([^"]+)"', save.text).group(1)
            resp = await web.post("/dash/wikis/saves/principal/restore", data={"csrf": token, "tag": tag})
            assert resp.headers["location"] == "/dash/wikis/saves?done=restored"
            git("pull", "-q", cwd=vault_env["phone"])
            assert (vault_env["phone"] / "Other.md").read_text() == "no tags\n"
            saves = await web.get("/dash/wikis/saves?done=restored")
            assert "Before restoring Clean" in saves.text and "Restored." in saves.text

    run(check())


def test_compare_a_note_with_a_save_and_restore_it(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        async with Web(server) as web:
            await sign_in(web)
            token = csrf((await web.get("/dash/wikis")).text)
            await web.post("/dash/wikis/save", data={"csrf": token, "name": "Before"})
            await call_tools(server, [("write_note", {"path": "Other", "overwrite": True, "content": "no labels\n"})])
            saves = await web.get("/dash/wikis/saves")
            link = html.unescape(re.search(r'href="(/dash/wikis/saves/principal\?tag=[^"]+)"', saves.text).group(1))
            save = await web.get(link)
            compare = html.unescape(re.search(r'href="(/dash/wikis/note/principal\?path=Other\.md&amp;against=[^"]+)"',
                                              save.text).group(1))
            page = await web.get(compare)
            assert "Compared with the save" in page.text and "“Before”" in page.text
            assert 'class="note view-changes"' in page.text and "<ins" in page.text and "blk-undo" not in page.text
            restore = re.search(r'<form[^>]*restore-version.*?</form>', page.text, re.S).group(0)
            values = dict(re.findall(r'name="(\w+)" value="([^"]*)"', restore))
            resp = await web.post("/dash/wikis/restore-version/principal", data=values)
            assert resp.status_code == 303
            git("pull", "-q", cwd=vault_env["phone"])
            assert (vault_env["phone"] / "Other.md").read_text() == "no tags\n"

    run(check())


def test_history_window_diff_version_and_restore(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        await call_tools(server, [("append_note", {"path": "Other", "content": "first from Claude"}),
                                  ("append_note", {"path": "Other", "content": "second from Claude"})])
        async with Web(server) as web:
            await sign_in(web)
            window = await web.get("/dash/wikis/history/principal", params={"path": "Other.md"},
                                   headers={"HX-Request": "true"})
            assert window.text.startswith("<dialog") and 'class="modal"' in window.text
            assert window.text.count('class="h-item"') == 3  # two from Claude, one from the phone
            assert window.text.count("Not reviewed") == 2
            assert window.text.count('class="who ai"') == 2
            page = await web.get("/dash/wikis/history/principal", params={"path": "Other.md"})
            assert page.status_code == 200 and "<dialog" not in page.text and "History" in page.text

            shas = re.findall(r"sha=([0-9a-f]{40})", window.text)
            diff = await web.get("/dash/wikis/history/principal/diff", params={"path": "Other.md", "sha": shas[0]})
            assert "second from Claude" in diff.text and 'class="add"' in diff.text
            oldest = shas[-1]
            version = await web.get("/dash/wikis/version/principal", params={"path": "Other.md", "sha": oldest})
            assert "This is how the note was on" in version.text and "first from Claude" not in version.text

            resp = await web.post("/dash/wikis/restore-version/principal", data={
                "csrf": csrf(version.text), "path": "Other.md", "sha": oldest, "source": "Other.md"})
            assert resp.status_code == 303 and resp.headers["location"].endswith("done=version")
            git("pull", "-q", cwd=vault_env["phone"])
            assert (vault_env["phone"] / "Other.md").read_text() == "no tags\n"
            assert 'class="f unrev' not in (await web.get("/dash/wikis")).text

    run(check())


def test_a_deleted_note_is_reviewed_as_it_was(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        await call_tools(server, [("delete_note", {"path": "Other", "summary": "Merged into Welcome"}),
                                  ("write_note", {"path": "Inbox/Meeting", "content": "# Meeting\n"}),
                                  ("delete_note", {"path": "Inbox/Welcome"})])
        async with Web(server) as web:
            await sign_in(web)
            wikis = await web.get("/dash/wikis")
            assert wikis.text.count('class="f unrev k-deleted gone"') == 2 and 'class="f unrev k-new"' in wikis.text
            folder = r'<summary class="k-changed" title="2 changes from Claude to review">.*?Inbox'
            assert re.search(folder, wikis.text, re.S)  # added and deleted: yellow
            page = await web.get("/dash/wikis/note/principal", params={"path": "Other.md"})
            assert page.status_code == 200 and "Deleted by Claude" in page.text and "deleted-note" in page.text
            assert "no tags" in page.text and "“Merged into Welcome”" in page.text

    run(check())


def test_folders_take_the_colour_of_whats_inside() -> None:
    def colours(*changes: tuple[str, str]) -> dict[str, str]:
        return {d: colour for d, (_, colour) in folder_tints([Change(p, k) for p, k in changes]).items()}

    assert colours(("A/one.md", "new"), ("A/B/two.md", "new")) == {"A": "k-new", "A/B": "k-new"}
    assert colours(("A/one.md", "deleted")) == {"A": "k-deleted"}
    assert colours(("A/one.md", "new"), ("A/B/two.md", "deleted")) == {"A": "k-changed", "A/B": "k-deleted"}
    assert colours(("A/one.md", "changed"), ("A/two.md", "new")) == {"A": "k-changed"}
    assert colours(("A/one.md", "moved")) == {"A": "k-changed"} and tint("moved") == "k-changed"  # a move is an edit
    assert colours(("top.md", "new")) == {}  # the top level has no folder row
    assert folder_tints([Change("A/one.md", "new"), Change("A/B/two.md", "new")])["A"] == (2, "k-new")


def test_review_pages_need_sign_in(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        async with Web(server) as web:
            for path in ("/dash/wikis/changes", "/dash/wikis/saves", "/dash/wikis/saves/principal?tag=x",
                         "/dash/wikis/history/principal?path=Other.md"):
                assert (await web.get(path)).status_code == 303, path
            for path in ("/dash/wikis/accept", "/dash/wikis/undo", "/dash/wikis/redo", "/dash/wikis/undo-part/principal"):
                assert (await web.post(path, data={})).status_code == 303, path

    run(check())
