"""Review: unreviewed agent changes, Accept, Save State, Undo, Restore and history.

A real bare remote stands in for GitHub (or Kintex's hosted git) and refuses force-pushes
and deletions, as hosted git does; a "phone" clone stands in for Obsidian Git."""

from __future__ import annotations

from pathlib import Path

import pytest

from obsidian_mcp import review, sync
from obsidian_mcp.review import Change
from obsidian_mcp.vault import use_vault
from test_http import git


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    remote = tmp_path / "remote.git"
    git("init", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    git("config", "receive.denyNonFastForwards", "true", cwd=remote)
    git("config", "receive.denyDeletes", "true", cwd=remote)
    phone = tmp_path / "phone"
    git("clone", str(remote), str(phone), cwd=tmp_path)
    git("config", "user.email", "me@phone", cwd=phone)
    git("config", "user.name", "Connor", cwd=phone)
    (phone / "Plan.md").write_text("# Plan\none\n", encoding="utf-8")
    (phone / "Notes").mkdir()
    (phone / "Notes" / "Old.md").write_text("old\n", encoding="utf-8")
    git("add", "-A", cwd=phone)
    git("commit", "-m", "vault backup", cwd=phone)
    git("push", "-u", "origin", "main", cwd=phone)
    for key, value in {
        "OBSIDIAN_VAULT": str(tmp_path / "server"), "OBSIDIAN_VAULT_REMOTE": str(remote),
        "OBSIDIAN_PULL_INTERVAL": "0",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("OBSIDIAN_EXTRA_VAULTS", "OBSIDIAN_VAULT_NAME", "OBSIDIAN_REVIEW_PREFIX"):
        monkeypatch.delenv(key, raising=False)
    sync.bootstrap_all()
    with use_vault(None) as v:
        review.forget(v.key)
    return {"remote": remote, "phone": phone, "server": tmp_path / "server"}


def agent_write(env: dict[str, Path], path: str, text: str | None) -> None:
    """What a tool does: change the file, then commit as obsidian-mcp and push."""
    with use_vault(None):
        sync.pull()
        target = env["server"] / path
        if text is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        sync.auto_commit("write", path)


def phone_write(env: dict[str, Path], path: str, text: str | None) -> None:
    phone = env["phone"]
    git("pull", "-q", "--rebase", cwd=phone)
    target = phone / path
    if text is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git("add", "-A", cwd=phone)
    git("commit", "-q", "-m", "vault backup", cwd=phone)
    git("push", "-q", cwd=phone)
    with use_vault(None):
        sync.pull()


def pending(env: dict[str, Path]) -> list[Change]:
    with use_vault(None):
        return review.changes()


def remote_ref(env: dict[str, Path], ref: str) -> str:
    return git("rev-parse", ref, cwd=env["remote"]).strip()


def phone_text(env: dict[str, Path], path: str) -> str | None:
    git("pull", "-q", "--rebase", cwd=env["phone"])
    target = env["phone"] / path
    return target.read_text(encoding="utf-8") if target.exists() else None


# -- what's waiting ------------------------------------------------------------------------


def test_starts_with_nothing_to_review(env) -> None:
    assert pending(env) == []
    with use_vault(None):
        assert review.available()


def test_an_agent_change_lands_at_once_and_waits_for_review(env) -> None:
    agent_write(env, "Inbox/Meeting.md", "# Meeting\n")
    agent_write(env, "Plan.md", "# Plan\ntwo\n")
    assert pending(env) == [Change("Inbox/Meeting.md", "new"), Change("Plan.md", "changed")]
    assert phone_text(env, "Inbox/Meeting.md") == "# Meeting\n"  # already on the phone


def test_your_own_edits_never_need_review(env) -> None:
    phone_write(env, "Plan.md", "# Plan\nmine\n")
    phone_write(env, "Journal.md", "today\n")
    phone_write(env, "Notes/Old.md", None)
    assert pending(env) == []
    # ... and stay in the history.
    with use_vault(None):
        versions, _ = review.history("Plan.md")
    assert [(v.agent, v.reviewed) for v in versions] == [(False, True), (False, True)]


def test_your_edit_on_top_of_an_agent_change_keeps_it(env) -> None:
    """Editing a note after Claude's change reached the device means you've seen it."""
    agent_write(env, "Plan.md", "# Plan\nagent\n")
    agent_write(env, "Other.md", "agent\n")
    phone_write(env, "Plan.md", "# Plan\nagent\nand me\n")
    assert pending(env) == [Change("Other.md", "new")]
    with use_vault(None):
        versions, _ = review.history("Plan.md")
    assert [(v.agent, v.reviewed) for v in versions][:2] == [(False, True), (True, True)]


def test_your_edit_made_alongside_an_agent_change_leaves_it_waiting(env) -> None:
    """An edit on a device that hadn't pulled Claude's change yet (merged later) didn't see it."""
    phone = env["phone"]
    (phone / "Plan.md").write_text("# Plan\none\nfrom the phone\n", encoding="utf-8")
    git("commit", "-qam", "vault backup", cwd=phone)
    agent_write(env, "Plan.md", "# Plan\nagent\none\n")
    git("pull", "-q", "--no-rebase", "--no-edit", cwd=phone)
    git("push", "-q", cwd=phone)
    with use_vault(None):
        sync.pull()
    assert pending(env) == [Change("Plan.md", "changed")]
    with use_vault(None):
        diff = review.diff_of(Change("Plan.md", "changed"))
    assert "agent" in diff.after and "from the phone" in diff.after and "agent" not in diff.before


def test_your_edit_before_an_agent_change_is_not_in_its_diff(env) -> None:
    phone_write(env, "Plan.md", "# Plan\nmine\n")
    agent_write(env, "Plan.md", "# Plan\nmine\nagent\n")
    with use_vault(None):
        diff = review.diff_of(Change("Plan.md", "changed"))
    assert diff.before == "# Plan\nmine\n"


def test_checking_twice_writes_nothing_new(env) -> None:
    phone_write(env, "Journal.md", "a\n")
    agent_write(env, "Plan.md", "x\n")
    pending(env)
    with use_vault(None):
        state = git("rev-parse", review.state_branch(), cwd=env["server"]).strip()
        review.forget(str(env["server"]))
        review.changes()
        assert git("rev-parse", review.state_branch(), cwd=env["server"]).strip() == state


def test_deletions_and_moves_are_shown(env) -> None:
    with use_vault(None):
        git("mv", "Notes/Old.md", "Notes/New.md", cwd=env["server"])
        sync.auto_commit("move", "Notes/New.md")
    agent_write(env, "Plan.md", None)
    assert pending(env) == [Change("Notes/New.md", "moved", "Notes/Old.md"), Change("Plan.md", "deleted")]


# -- accept and save -----------------------------------------------------------------------


def test_accept_clears_one_note_and_never_touches_the_branch(env) -> None:
    agent_write(env, "A.md", "a\n")
    agent_write(env, "B.md", "b\n")
    main = remote_ref(env, "main")
    with use_vault(None):
        assert review.accept(["A.md"]) is None
    assert pending(env) == [Change("B.md", "new")]
    assert remote_ref(env, "main") == main
    assert remote_ref(env, "kintex/state")  # pushed alongside the notes


def test_accepting_a_deletion(env) -> None:
    agent_write(env, "Plan.md", None)
    with use_vault(None):
        review.accept(["Plan.md"])
    assert pending(env) == []


def test_save_state_accepts_everything_and_leaves_a_tag(env) -> None:
    agent_write(env, "A.md", "a\n")
    agent_write(env, "Plan.md", "changed\n")
    with use_vault(None):
        save, error = review.save_state("  After the   kickoff ")
        assert error is None and save.name == "After the kickoff"
        assert [s.name for s in review.saves()] == ["After the kickoff"]
    assert pending(env) == []
    assert remote_ref(env, f"{save.tag}^{{commit}}") == save.commit


def test_a_later_change_after_a_save_is_pending_again(env) -> None:
    agent_write(env, "A.md", "a\n")
    with use_vault(None):
        review.save_state("one")
    agent_write(env, "A.md", "a2\n")
    phone_write(env, "B.md", "b\n")
    assert pending(env) == [Change("A.md", "changed")]


# -- undo and restore ----------------------------------------------------------------------


def test_undo_a_new_note_deletes_it_everywhere(env) -> None:
    agent_write(env, "Inbox/Meeting.md", "# Meeting\n")
    assert phone_text(env, "Inbox/Meeting.md") is not None
    with use_vault(None):
        assert review.undo(Change("Inbox/Meeting.md", "new")).startswith("pushed")
    assert pending(env) == []
    assert phone_text(env, "Inbox/Meeting.md") is None


def test_undo_a_change_and_a_deletion(env) -> None:
    agent_write(env, "Plan.md", "# Plan\nwrong\n")
    agent_write(env, "Notes/Old.md", None)
    with use_vault(None):
        review.undo(Change("Plan.md", "changed"))
        review.undo(Change("Notes/Old.md", "deleted"))
    assert pending(env) == []
    assert phone_text(env, "Plan.md") == "# Plan\none\n"
    assert phone_text(env, "Notes/Old.md") == "old\n"
    # After an undo, your next edit of the same note is yours again: nothing to review.
    phone_write(env, "Plan.md", "# Plan\nmine\n")
    assert pending(env) == []


def test_undo_a_move(env) -> None:
    with use_vault(None):
        git("mv", "Notes/Old.md", "Notes/New.md", cwd=env["server"])
        sync.auto_commit("move", "Notes/New.md")
        review.undo(Change("Notes/New.md", "moved", "Notes/Old.md"))
    assert pending(env) == []
    assert phone_text(env, "Notes/Old.md") == "old\n" and phone_text(env, "Notes/New.md") is None


def test_restore_a_save_is_one_new_commit_and_can_be_undone(env) -> None:
    with use_vault(None):
        first, _ = review.save_state("Before the gardener")
    agent_write(env, "Plan.md", "# Plan\nrewritten\n")
    agent_write(env, "Notes/Old.md", None)
    phone_write(env, "Phone.md", "from the phone\n")
    before = remote_ref(env, "main")
    with use_vault(None):
        status, safety = review.restore_save(first)
        assert status.startswith("pushed")
        assert safety.name == "Before restoring Before the gardener"
    # One commit on top: history isn't rewritten, so the phone just pulls it.
    assert git("rev-parse", "main~1", cwd=env["remote"]).strip() == before
    assert phone_text(env, "Plan.md") == "# Plan\none\n"
    assert phone_text(env, "Notes/Old.md") == "old\n"
    assert phone_text(env, "Phone.md") is None
    assert pending(env) == []
    # Restoring the automatic save brings the later notes back.
    with use_vault(None):
        review.restore_save(review.find_save(safety.tag))
    assert phone_text(env, "Phone.md") == "from the phone\n"
    assert phone_text(env, "Plan.md") == "# Plan\nrewritten\n"


def test_restore_one_version_from_history(env) -> None:
    agent_write(env, "Plan.md", "# Plan\ntwo\n")
    agent_write(env, "Plan.md", "# Plan\nthree\n")
    with use_vault(None):
        versions, more = review.history("Plan.md")
        assert not more
        assert [v.agent for v in versions] == [True, True, False]
        assert [v.reviewed for v in versions] == [False, False, True]
        review.restore_version("Plan.md", versions[1].sha)
    assert phone_text(env, "Plan.md") == "# Plan\ntwo\n"
    assert pending(env) == []


def test_history_follows_a_move(env) -> None:
    with use_vault(None):
        git("mv", "Notes/Old.md", "Notes/New.md", cwd=env["server"])
        sync.auto_commit("move", "Notes/New.md")
        versions, _ = review.history("Notes/New.md")
    assert [(v.status, v.path, v.old_path) for v in versions] == [
        ("R", "Notes/New.md", "Notes/Old.md"), ("A", "Notes/Old.md", None)]
    with use_vault(None):
        assert review.text_at(versions[-1].sha, "Notes/Old.md") == "old\n"


def test_a_fresh_clone_picks_up_the_review_state(env, tmp_path: Path, monkeypatch) -> None:
    agent_write(env, "A.md", "a\n")
    agent_write(env, "B.md", "b\n")
    with use_vault(None):
        review.accept(["A.md"])
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "server2"))
    sync.bootstrap_all()
    assert pending(env) == [Change("B.md", "new")]


def test_off_without_git_sync(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("OBSIDIAN_VAULT", str(tmp_path / "v"))
    monkeypatch.delenv("OBSIDIAN_VAULT_REMOTE", raising=False)
    monkeypatch.delenv("OBSIDIAN_EXTRA_VAULTS", raising=False)
    with use_vault(None):
        assert not review.available() and review.changes() == [] and review.saves() == []


def test_two_servers_on_one_repository_both_push_their_review(env, tmp_path: Path, monkeypatch) -> None:
    """Two clones of one repository (a self-hosted server and a hosted one, say) each keep
    their own review state, and each push goes through without a force."""
    one, two = str(env["server"]), str(tmp_path / "server2")

    def on(server: str) -> None:
        monkeypatch.setenv("OBSIDIAN_VAULT", server)
        env["server"] = Path(server)

    agent_write(env, "A.md", "a\n")
    with use_vault(None):
        assert review.accept(["A.md"]) is None
    on(two)
    sync.bootstrap_all()
    agent_write(env, "B.md", "b\n")
    with use_vault(None):
        assert review.accept(["B.md"]) is None  # on top of the first server's: a fast-forward
    on(one)
    agent_write(env, "C.md", "c\n")
    with use_vault(None):
        assert review.accept(["C.md"]) is None  # the second server pushed in between
        assert review.changes() == [Change("B.md", "new")]  # this server's own review
    assert remote_ref(env, "kintex/state") == git("rev-parse", "kintex/state", cwd=Path(one)).strip()
    on(two)
    with use_vault(None):
        save, error = review.save_state("from two")
        assert error is None and review.changes() == []


# -- parts, redo, summaries, saves ---------------------------------------------------------


def test_undo_one_part_of_a_change_and_the_rest_stays_waiting(env) -> None:
    agent_write(env, "Plan.md", "# Plan\nintro\none\noutro\n")
    with use_vault(None):
        blob = review.blob_at_head("Plan.md")
        review.undo_part("Plan.md", blob, {1})  # the outro
    assert phone_text(env, "Plan.md") == "# Plan\nintro\none\n"
    assert pending(env) == [Change("Plan.md", "changed")]
    with use_vault(None):
        with pytest.raises(review.ReviewError, match="changed since"):
            review.undo_part("Plan.md", blob, {0})  # numbered against a version that's gone
        review.undo_part("Plan.md", review.blob_at_head("Plan.md"), {0})
    assert phone_text(env, "Plan.md") == "# Plan\none\n"
    assert pending(env) == []  # nothing of Claude's is left


def test_redo_brings_an_undone_change_back_for_review(env) -> None:
    agent_write(env, "Inbox/Meeting.md", "# Meeting\n")
    with use_vault(None):
        review.undo(Change("Inbox/Meeting.md", "new"))
        sha = sync.head()
        status, paths = review.redo(sha)
    assert status.startswith("pushed") and paths == ["Inbox/Meeting.md"]
    assert phone_text(env, "Inbox/Meeting.md") == "# Meeting\n"
    assert pending(env) == [Change("Inbox/Meeting.md", "new")]
    with use_vault(None):
        with pytest.raises(review.ReviewError, match="only an undo"):
            review.redo(sync.head())  # the redo itself isn't an undo


def test_undo_several_notes_is_one_commit(env) -> None:
    agent_write(env, "A.md", "a\n")
    agent_write(env, "Plan.md", "# Plan\nwrong\n")
    before = remote_ref(env, "main")
    with use_vault(None):
        review.undo([Change("A.md", "new"), Change("Plan.md", "changed")])
    assert git("rev-parse", "main~1", cwd=env["remote"]).strip() == before
    assert pending(env) == []
    assert phone_text(env, "A.md") is None and phone_text(env, "Plan.md") == "# Plan\none\n"


def test_claude_says_why_and_a_redo_is_claude_s_again(env) -> None:
    with use_vault(None):
        sync.pull()
        (env["server"] / "Plan.md").write_text("# Plan\nnew\n", encoding="utf-8")
        sync.auto_commit("write", "Plan.md", "Tidied the plan\nKintex-Action: undo")
        found = review.changes()
        about = review.about(found)
    assert found == [Change("Plan.md", "changed")]  # a summary can't pass for one of Kintex's own actions
    assert about["Plan.md"].summary == "Tidied the plan Kintex-Action: undo"  # one line, as Claude wrote it


def test_what_differs_from_a_save(env) -> None:
    with use_vault(None):
        save, _ = review.save_state("start")
    agent_write(env, "A.md", "a\n")
    agent_write(env, "Plan.md", None)
    with use_vault(None):
        assert review.since(save) == [Change("A.md", "new"), Change("Plan.md", "deleted")]
