"""The dashboard's review pages: changes from Claude marked on Wikis, Review, Accept, Undo,
Save State, Saves and Restore, and a note's history. Claude writes through the real MCP
tools; the vault has a real git remote and a phone clone (see test_dashboard)."""

from __future__ import annotations

import re
from typing import Any

import pytest

pytest.importorskip("fasthtml", reason="the dashboard extra is not installed")

from test_dashboard import Web, call_tools, log_of, make_server, run, sign_in, vault_env  # noqa: E402,F401
from test_http import git  # noqa: E402


def csrf(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


async def claude_writes(server: Any) -> None:
    await call_tools(server, [
        ("write_note", {"path": "Inbox/Meeting", "content": "# Meeting\nagreed on a plan\n"}),
        ("append_note", {"path": "Other", "content": "a line from Claude"}),
    ])


def test_changes_are_marked_reviewed_and_saved(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        await claude_writes(server)
        async with Web(server) as web:
            await sign_in(web)
            wikis = await web.get("/dash/wikis")
            assert "2 changes</b> from Claude to review" in wikis.text.replace("<b>", "")\
                or "2 changes" in wikis.text
            assert wikis.text.count('class="f unrev"') == 2
            assert "dash.js" in wikis.text and 'id="modal"' in wikis.text

            review = await web.get("/dash/wikis/changes")
            assert review.status_code == 200 and "Changes to review" in review.text
            assert "Inbox/Meeting.md" in review.text  # the first change, selected
            picked = await web.get("/dash/wikis/changes", params={"vault": "principal", "path": "Other.md"})
            assert "a line from Claude" in picked.text and 'class="add"' in picked.text

            # Accept needs the page's CSRF token.
            forged = await web.post("/dash/wikis/accept", data={"csrf": "x", "vault": "principal", "path": "Other.md"})
            assert forged.status_code == 403
            resp = await web.post("/dash/wikis/accept", data={
                "csrf": csrf(picked.text), "vault": "principal", "path": "Other.md", "next": "/dash/wikis/changes"})
            assert resp.status_code == 303 and resp.headers["location"] == "/dash/wikis/changes?done=accepted"
            assert (await web.get("/dash/wikis")).text.count('class="f unrev"') == 1

            # Save State accepts the rest and leaves a save.
            resp = await web.post("/dash/wikis/save", data={"csrf": csrf(picked.text), "name": "After the meeting",
                                                            "next": "/dash/wikis"})
            assert resp.headers["location"] == "/dash/wikis?done=saved"
            wikis = await web.get("/dash/wikis?done=saved")
            assert "All changes reviewed" in wikis.text and "After the meeting" in wikis.text
            assert 'class="f unrev"' not in wikis.text
            saves = await web.get("/dash/wikis/saves")
            assert "After the meeting" in saves.text and "Restore…" in saves.text

        # The review state and the save are on the remote; the notes' branch only has Claude's two commits.
        refs = git("for-each-ref", "--format=%(refname)", cwd=vault_env["remote"])
        assert "refs/heads/kintex/state" in refs and "refs/tags/kintex/save/" in refs
        events = [e for e in log_of(vault_env).events() if e["kind"] == "review"]
        assert sorted(e["tool"] for e in events) == ["accept_change", "save_state"]

    run(check())


def test_undo_and_restore_a_save(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        async with Web(server) as web:
            await sign_in(web)
            page = await web.get("/dash/wikis")
            token = csrf(page.text)
            await web.post("/dash/wikis/save", data={"csrf": token, "name": "Clean"})
            await claude_writes(server)

            # Undo Claude's new note: it's deleted, on the phone too.
            note = await web.get("/dash/wikis/note/principal", params={"path": "Inbox/Meeting.md"})
            assert "You haven't reviewed it yet" in note.text and "History" in note.text
            resp = await web.post("/dash/wikis/undo", data={
                "csrf": token, "vault": "principal", "path": "Inbox/Meeting.md",
                "next": "/dash/wikis/note/principal?path=Inbox/Meeting.md"})
            assert resp.headers["location"] == "/dash/wikis/changes?done=undone"
            git("pull", "-q", cwd=vault_env["phone"])
            assert not (vault_env["phone"] / "Inbox" / "Meeting.md").exists()

            # Restore the save: the appended line goes, as one new commit.
            saves = await web.get("/dash/wikis/saves")
            link = re.search(r'href="(/dash/wikis/saves/principal/restore\?tag=[^"]+)"', saves.text).group(1)
            confirm = await web.get(link.replace("&amp;", "&"))
            assert "Nothing is lost" in confirm.text
            tag = re.search(r'name="tag" value="([^"]+)"', confirm.text).group(1)
            resp = await web.post("/dash/wikis/saves/principal/restore", data={"csrf": token, "tag": tag})
            assert resp.headers["location"] == "/dash/wikis/saves?done=restored"
            git("pull", "-q", cwd=vault_env["phone"])
            assert "a line from Claude" not in (vault_env["phone"] / "Other.md").read_text()
            saves = await web.get("/dash/wikis/saves?done=restored")
            assert "Before restoring Clean" in saves.text and "Restored." in saves.text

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
            assert 'class="f unrev"' not in (await web.get("/dash/wikis")).text

    run(check())


def test_review_pages_need_sign_in(vault_env) -> None:
    server = make_server()

    async def check() -> None:
        async with Web(server) as web:
            for path in ("/dash/wikis/changes", "/dash/wikis/saves", "/dash/wikis/history/principal?path=Other.md"):
                assert (await web.get(path)).status_code == 303, path
            assert (await web.post("/dash/wikis/accept", data={})).status_code == 303

    run(check())
