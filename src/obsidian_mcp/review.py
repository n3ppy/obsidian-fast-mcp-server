"""Review: which changes the owner has seen, Save State, undo, restore and history.

Agents change notes straight away: their commits land on the vault's branch and reach
every device. This module keeps a second branch, ``kintex/state``, holding the version of
each note the owner has *accepted*. A note whose version on the vault's branch differs
from its accepted version is a change to review.

- Commits made by this server's tools (subject ``obsidian-mcp: ...``) are an agent's, and
  so is the dashboard's Redo of an undo. Every other commit (Obsidian Git on a device, a
  commit by hand, a restore) is the owner's, and is accepted automatically. An owner's
  edit made on top of an agent's waiting change accepts it too: they had it in front of
  them. The dashboard's own Undo is neither: what it leaves is still waiting.
- **Accept** adds a commit to ``kintex/state`` with the note's current version. The vault's
  branch is never touched, so devices see nothing.
- **Save State** accepts everything at once (a merge of the vault's branch into
  ``kintex/state``) and tags it ``kintex/save/<time>``: a point to go back to.
- **Undo** (of a whole note, part of one, or several), **Redo** and **Restore** add a new
  commit to the vault's branch. History is never rewritten, so devices pull them like any
  other change.

Each commit this module writes on ``kintex/state`` records how far it had looked
(``Kintex-Seen: <sha>``), so only newer commits are read the next time. Everything lives in
git; the caches below only save work.

Every function acts on the current vault (``vault.use_vault``), and needs git sync to be
on (a vault with a remote): without commits there is nothing to review.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import sync, textdiff
from .gitstats import CLAUDE_PREFIX
from .vault import VaultError, get_vault, resolve_inside_vault, vault_root

ZERO = "0" * 40
SEEN = "Kintex-Seen"
ACTION = "Kintex-Action"
MAX_TEXT = 1_000_000  # bigger blobs are not diffed or shown
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SEEN_RE = re.compile(rf"^{SEEN}: ([0-9a-f]{{40}})$", re.MULTILINE)
_ACTION_RE = re.compile(rf"^{ACTION}: (\w+)$", re.MULTILINE)

Entry = tuple[str, str]  # (mode, blob sha) of a file in a tree


class ReviewError(VaultError):
    pass


def prefix() -> str:
    """The namespace of the review branch and the save tags (``kintex`` by default)."""
    value = (os.environ.get("OBSIDIAN_REVIEW_PREFIX") or "kintex").strip().strip("/")
    return value or "kintex"


def state_branch() -> str:
    return f"{prefix()}/state"


def _state_ref() -> str:
    return f"refs/heads/{state_branch()}"


def _save_refs() -> str:
    return f"refs/tags/{prefix()}/save/"


# -- running git --------------------------------------------------------------------------


def _identity_env() -> dict[str, str]:
    """Author and committer of the commits and tags written here, when the clone has
    none configured (the vault's own identity first, as ``sync`` uses)."""
    vault = get_vault()
    name = vault.git_name or os.environ.get("OBSIDIAN_GIT_NAME") or "Obsidian MCP"
    email = vault.git_email or os.environ.get("OBSIDIAN_GIT_EMAIL") or "obsidian-mcp@local"
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email}


def _run(*args: str, input: bytes | None = None, env: dict[str, str] | None = None,  # noqa: A002
         check: bool = True) -> subprocess.CompletedProcess[bytes]:
    """A local git command in the current vault (never the network: no token needed)."""
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    full_env.pop("OBSIDIAN_GIT_TOKEN", None)
    result = subprocess.run(["git", *args], cwd=str(vault_root()), input=input, capture_output=True,
                            check=False, env=full_env)
    if check and result.returncode != 0:
        raise ReviewError(f"git {' '.join(args[:2])} failed: {result.stderr.decode(errors='replace').strip()}")
    return result


def _out(*args: str, check: bool = True) -> str:
    return _run(*args, check=check).stdout.decode("utf-8", errors="replace").strip()


def _rev(ref: str) -> str | None:
    result = _run("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
    sha = result.stdout.decode().strip()
    return sha if result.returncode == 0 and sha else None


def _is_ancestor(a: str, b: str) -> bool:
    return _run("merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def _tree(ref: str, paths: list[str] | set[str] | None = None) -> dict[str, Entry]:
    """The files of a commit: path -> (mode, blob). Only `paths` when given."""
    if paths is not None and not paths:
        return {}
    wanted = set(paths) if paths is not None else None
    found: dict[str, Entry] = {}
    out = _run("ls-tree", "-r", "-z", "--full-tree", ref).stdout.decode("utf-8", errors="surrogateescape")
    for item in out.split("\0"):
        if not item:
            continue
        meta, _, path = item.partition("\t")
        mode, kind, sha = meta.split(" ")
        if kind == "blob" and (wanted is None or path in wanted):
            found[path] = (mode, sha)
    return found


def _changed_paths(a: str, b: str) -> set[str]:
    out = _run("diff-tree", "-r", "-z", "--no-renames", "--name-only", a, b).stdout.decode(
        "utf-8", errors="surrogateescape")
    return {p for p in out.split("\0") if p}


@dataclass
class _Raw:
    """One file in a commit's ``--raw`` output."""

    status: str  # A, M, D, T, R
    path: str
    old_path: str | None
    old_blob: str | None  # None: the file didn't exist
    new_blob: str | None  # None: the file was deleted
    new_mode: str
    added: int | None = None  # lines, from --numstat (None for binary files)
    removed: int | None = None


@dataclass
class _LogEntry:
    sha: str
    ts: float
    author: str
    subject: str
    body: str
    files: list[_Raw] = field(default_factory=list)


def _blob(sha: str) -> str | None:
    return None if sha == ZERO else sha


def _parse_log(out: str, fields: int) -> list[_LogEntry]:
    """``git log -z --format=%x1e<fields separated by %x1f> --raw [--numstat]``."""
    entries: list[_LogEntry] = []
    for chunk in out.split("\x1e"):
        if not chunk:
            continue
        header, _, rest = chunk.partition("\0")
        parts = header.split("\x1f")
        if len(parts) != fields:
            continue
        sha, ts, author, subject, body = (parts + [""] * 5)[:5] if fields == 5 else (*parts[:4], "")
        entry = _LogEntry(sha=sha, ts=float(ts), author=author, subject=subject, body=body)
        tokens = rest.lstrip("\n").split("\0")
        i = 0
        numstats: list[tuple[int | None, int | None]] = []
        while i < len(tokens):
            token = tokens[i].lstrip("\n")
            i += 1
            if not token:
                continue
            if token.startswith(":"):
                src_mode, dst_mode, src, dst, status = token[1:].split(" ")
                if status[:1] in "RC":
                    old, new = tokens[i], tokens[i + 1]
                    i += 2
                else:
                    old, new = None, tokens[i]
                    i += 1
                entry.files.append(_Raw(status=status[:1], path=new, old_path=old, old_blob=_blob(src),
                                        new_blob=_blob(dst), new_mode=dst_mode if dst != ZERO else src_mode))
            elif token.count("\t") >= 2:
                added, removed, path = token.split("\t", 2)
                if not path:  # a rename: the two paths follow
                    i += 2
                numstats.append((int(added) if added.isdigit() else None,
                                 int(removed) if removed.isdigit() else None))
        for raw, (added, removed) in zip(entry.files, numstats):
            raw.added, raw.removed = added, removed
        entries.append(entry)
    return entries


def is_agent(subject: str) -> bool:
    return subject.startswith(CLAUDE_PREFIX)


def _action(body: str) -> str | None:
    found = _ACTION_RE.findall(body)
    return found[-1] if found else None


def _author_kind(entry: _LogEntry) -> str:
    """"agent" (a tool's commit, or a Redo), "undo" (the dashboard's Undo) or "owner"."""
    if is_agent(entry.subject):  # first: a tool's commit is an agent's whatever its message says
        return "agent"
    action = _action(entry.body)
    if action == "redo":
        return "agent"
    return "undo" if action == "undo" else "owner"


def _summary(body: str) -> str:
    """The one line an agent gave for its change (the commit's body, trailers left out)."""
    text = " ".join(line for line in body.splitlines() if not line.startswith("Kintex-"))
    return " ".join(text.split())[:200]


# -- the review branch -------------------------------------------------------------------


_lock = threading.Lock()
# vault key -> (state sha, head sha) known to need no catch-up commit
_settled: dict[str, tuple[str, str]] = {}
# vault key -> ((state sha, head sha), changes)
_changes_cache: dict[str, tuple[tuple[str, str], list["Change"]]] = {}


def forget(key: str) -> None:
    with _lock:
        _settled.pop(key, None)
        _changes_cache.pop(key, None)
        _about_cache.pop(key, None)


def available() -> bool:
    """Review works on vaults with git sync and at least one commit."""
    try:
        return sync.is_enabled() and (vault_root() / ".git").exists() and _rev("HEAD") is not None
    except (VaultError, OSError):
        return False


def start() -> None:
    """Create the review branch if it's missing, at the current commit. Called before an
    agent's first commit, so its change can't be taken as already accepted."""
    try:
        if sync.is_enabled() and (head := _rev("HEAD")) is not None:
            _ensure_state(head)
    except (VaultError, OSError):
        pass  # review is an extra: it never stops a write


def _head() -> str:
    head = _rev("HEAD")
    if head is None:
        raise ReviewError("this knowledge base has no commits yet")
    return head


def _ensure_state(head: str) -> str:
    """The review branch's commit, created at first use: from the remote's copy (a fresh
    clone), else at the current commit, so nothing starts out unreviewed."""
    state = _rev(_state_ref())
    if state is not None:
        return state
    remote = _rev(f"refs/remotes/origin/{state_branch()}")
    start = remote or head
    _run("update-ref", _state_ref(), start, ZERO)
    return start


def _seen(state: str, head: str) -> str:
    """The commit of the vault's branch the review branch was last brought up to date with."""
    body = _out("log", "-1", "--format=%B", state)
    found = _SEEN_RE.findall(body)
    seen = found[-1] if found else state  # a new review branch starts at a commit of the vault's branch
    if not _rev(seen):
        return head
    if _is_ancestor(seen, head):
        return seen
    base = _out("merge-base", seen, head, check=False)  # history was rewritten on a device
    return base if _SHA_RE.match(base) else head


def _catch_up(state: str, head: str) -> dict[str, Entry | None]:
    """The owner's own changes since the review branch last looked, to accept now.

    Commits are read oldest first. A note an agent changed is *pending* until it's
    accepted, or until a later commit puts it back to its accepted version. The owner's
    change to a note that isn't pending is accepted (that version, so a later agent change
    shows on its own). So is the owner's edit of a pending note made on top of the agent's
    version (the commit's parent had it): editing it means they've seen it. An edit made
    alongside (on a device that hadn't pulled the change yet) leaves it pending.
    """
    seen = _seen(state, head)
    if seen == head:
        return {}
    pending = _changed_paths(state, seen)
    accepts: dict[str, Entry | None] = {}
    out = _run("log", "-z", "--reverse", "--no-merges", "--no-renames", "--raw", "--no-abbrev",
               "--format=%x1e%H%x1f%ct%x1f%an%x1f%s%x1f%b", f"{seen}..{head}").stdout.decode(
        "utf-8", "surrogateescape")
    commits = _parse_log(out, 5)
    accepted = _tree(state, {raw.path for commit in commits for raw in commit.files})
    latest = {p: e[1] for p, e in _tree(seen, pending).items()}  # each pending note's blob, as read so far
    for commit in commits:
        kind = _author_kind(commit)
        for raw in commit.files:
            path = raw.path
            entry = (raw.new_mode, raw.new_blob) if raw.new_blob else None
            current = accepts[path] if path in accepts else accepted.get(path)
            if (entry[1] if entry else None) == (current[1] if current else None):
                pending.discard(path)  # back to its accepted version
            elif kind == "agent":
                pending.add(path)
            elif kind == "owner" and (path not in pending or raw.old_blob == latest.get(path)):
                accepts[path] = entry
                pending.discard(path)
            latest[path] = raw.new_blob
    # Anything else that differs and no agent touched (a merge's own changes) is the owner's.
    rest = [p for p in _changed_paths(state, head) if p not in pending and p not in accepts]
    if rest:
        head_files = _tree(head, rest)
        for path in rest:
            accepts[path] = head_files.get(path)
    return accepts


def _commit_state(state: str, head: str, changes: dict[str, Entry | None], message: str) -> str:
    """Write a commit on the review branch: `state` with `changes` applied, seen up to `head`."""
    index = vault_root() / ".git" / f"review-index-{secrets.token_hex(6)}"
    env = {"GIT_INDEX_FILE": str(index), **_identity_env()}
    try:
        _run("read-tree", state, env=env)
        if changes:
            lines = []
            for path, entry in changes.items():
                lines.append(f"{entry[0]} {entry[1]}\t{path}" if entry else f"0 {ZERO}\t{path}")
            payload = "\0".join(lines).encode("utf-8", "surrogateescape") + b"\0"
            _run("update-index", "-z", "--index-info", input=payload, env=env)
        tree = _out_env("write-tree", env=env)
    finally:
        index.unlink(missing_ok=True)
    commit = _out_env("commit-tree", tree, "-p", state, "-m", f"{message}\n\n{SEEN}: {head}", env=env)
    _run("update-ref", _state_ref(), commit, state)
    return commit


def _out_env(*args: str, env: dict[str, str]) -> str:
    return _run(*args, env=env).stdout.decode().strip()


def _settle() -> tuple[str, str]:
    """Bring the review branch up to date with the vault's branch; (state, head).
    Call with the vault's lock held."""
    head = _head()
    state = _ensure_state(head)
    key = get_vault().key
    with _lock:
        if _settled.get(key) == (state, head):
            return state, head
    accepts = _catch_up(state, head)
    if accepts:
        state = _commit_state(state, head, accepts, "Accept your own edits")
    with _lock:
        _settled[key] = (state, head)
    return state, head


def _push(*refs: str) -> str | None:
    """Push the review branch (and new tags). Returns an error, or None. A failure is only
    reported: the review state is safe in the server's clone and goes with the next push."""
    if not sync.is_enabled():
        return None
    root = vault_root()
    specs = [f"{_state_ref()}:{_state_ref()}", *[f"{r}:{r}" for r in refs]]
    result = sync._git("push", "origin", *specs, cwd=root, check=False)  # noqa: SLF001
    if result.returncode != 0 and _on_top_of_theirs():
        result = sync._git("push", "origin", *specs, cwd=root, check=False)  # noqa: SLF001
    if result.returncode != 0:
        return (result.stderr or result.stdout).strip() or "push failed"
    return None


def _on_top_of_theirs() -> bool:
    """Another server reviewing the same repository (a second clone of it) pushed its own
    review branch. Keep this server's review state, as a merge on top of theirs, so the push
    goes through without a force. True when there's something new to push."""
    remote = f"refs/remotes/origin/{state_branch()}"
    fetch = sync._git("fetch", "origin", f"+{_state_ref()}:{remote}", cwd=vault_root(), check=False)  # noqa: SLF001
    theirs, ours = _rev(remote), _rev(_state_ref())
    if fetch.returncode != 0 or not theirs or not ours or _is_ancestor(theirs, ours):
        return False
    found = _SEEN_RE.findall(_out("log", "-1", "--format=%B", ours))
    message = f"Keep this server's review state\n\n{SEEN}: {found[-1] if found else ours}"
    merged = _out_env("commit-tree", f"{ours}^{{tree}}", "-p", ours, "-p", theirs, "-m", message, env=_identity_env())
    _run("update-ref", _state_ref(), merged, ours)
    return True


# -- what's waiting ----------------------------------------------------------------------


KINDS = {"A": "new", "M": "changed", "T": "changed", "D": "deleted", "R": "moved"}


@dataclass(frozen=True)
class Change:
    path: str  # where the note is now (where it was, for a deletion)
    kind: str  # new | changed | deleted | moved
    old_path: str | None = None  # a move's old path

    @property
    def paths(self) -> list[str]:
        return [p for p in (self.old_path, self.path) if p]


def changes() -> list[Change]:
    """The notes waiting for review in the current vault, by path."""
    if not available():
        return []
    with sync.vault_lock():
        state, head = _settle()
    key = get_vault().key
    with _lock:
        hit = _changes_cache.get(key)
    if hit and hit[0] == (state, head):
        return hit[1]
    found = _diff_changes(state, head)
    with _lock:
        _changes_cache[key] = ((state, head), found)
    return found


def _diff_changes(a: str, b: str) -> list[Change]:
    """What differs from commit `a` to commit `b`, note by note (moves found), by path."""
    out = _run("diff-tree", "-r", "-z", "-M", "--raw", "--no-abbrev", a, b).stdout.decode(
        "utf-8", "surrogateescape")
    found: list[Change] = []
    tokens, i = out.split("\0"), 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if not token.startswith(":"):
            continue
        status = token.split(" ")[-1][:1]
        if status in "RC":
            old, new = tokens[i], tokens[i + 1]
            i += 2
            found.append(Change(new, "moved", old) if status == "R" else Change(new, "new"))
        else:
            found.append(Change(tokens[i], KINDS.get(status, "changed")))
            i += 1
    found.sort(key=lambda c: c.path.casefold())
    return found


@dataclass(frozen=True)
class About:
    """The latest agent commit behind a waiting change: when, and what the agent said."""

    sha: str
    ts: float
    summary: str  # the agent's one line ("" when it gave none)


_about_cache: dict[str, tuple[tuple[str, str], dict[str, About]]] = {}
ABOUT_DEPTH = 500  # commits looked through for the agent's latest change to each note


def about(found: list[Change] | None = None) -> dict[str, About]:
    """For each waiting change (by path): the agent's latest commit to it. A change older
    than the last ABOUT_DEPTH commits has none."""
    found = changes() if found is None else found
    if not found:
        return {}
    with sync.vault_lock():
        state, head = _settle()
    key = get_vault().key
    with _lock:
        hit = _about_cache.get(key)
    if hit and hit[0] == (state, head) and all(c.path in hit[1] for c in found):
        return hit[1]
    wanted = {c.path for c in found}
    out = _run("log", "-z", "--no-merges", "--no-renames", "--raw", "--no-abbrev", f"--max-count={ABOUT_DEPTH}",
               "--format=%x1e%H%x1f%ct%x1f%an%x1f%s%x1f%b", head).stdout.decode("utf-8", "surrogateescape")
    result: dict[str, About] = {}
    for entry in _parse_log(out, 5):
        if _author_kind(entry) != "agent":
            continue
        for raw in entry.files:
            if raw.path in wanted and raw.path not in result:
                result[raw.path] = About(entry.sha, entry.ts, _summary(entry.body))
        if len(result) == len(wanted):
            break
    with _lock:
        _about_cache[key] = ((state, head), result)
    return result


def since(save: Save) -> list[Change]:
    """Every note that differs now from a save, as a change from the save to now."""
    with sync.vault_lock():
        return _diff_changes(save.commit, _head())


@dataclass(frozen=True)
class Diff:
    path: str
    kind: str
    old_path: str | None
    before: str | None  # text, or None when the note didn't exist
    after: str | None
    binary: bool = False


def blob_text(sha: str | None) -> tuple[str | None, bool]:
    """(text, binary): a blob's text, or binary=True for a binary or very big file."""
    if not sha:
        return None, False
    size = _out("cat-file", "-s", sha, check=False)
    if not size.isdigit() or int(size) > MAX_TEXT:
        return None, True
    data = _run("cat-file", "blob", sha).stdout
    if b"\0" in data[:8000]:
        return None, True
    return data.decode("utf-8", errors="replace"), False


def diff_of(change: Change) -> Diff:
    """What changed in one note since it was last accepted."""
    with sync.vault_lock():
        state, head = _settle()
        before_path = change.old_path or change.path
        before = _tree(state, [before_path]).get(before_path)
        after = _tree(head, [change.path]).get(change.path) if change.kind != "deleted" else None
        before_text, b1 = blob_text(before[1] if before else None)
        after_text, b2 = blob_text(after[1] if after else None)
    return Diff(change.path, change.kind, change.old_path, before_text, after_text, b1 or b2)


# -- acting on changes --------------------------------------------------------------------


def accept(paths: list[str]) -> str | None:
    """Accept the current version of these notes (a deletion: their absence). Returns a
    push error, or None."""
    paths = [p for p in dict.fromkeys(paths) if p]
    if not paths:
        return None
    with sync.vault_lock():
        state, head = _settle()
        files = _tree(head, paths)
        changes = {p: files.get(p) for p in paths}
        label = paths[-1] if len(paths) <= 2 else f"{len(paths)} notes"
        _commit_state(state, head, changes, f"Accept {label}")
        forget(get_vault().key)
        return _push()


@dataclass(frozen=True)
class Save:
    ref: str  # refs/tags/kintex/save/...
    name: str
    ts: float
    commit: str  # the review branch's commit: its tree is every note as it was

    @property
    def tag(self) -> str:
        return self.ref.removeprefix("refs/tags/")


def _accept_all(state: str, head: str, message: str, action: str) -> str:
    """A merge of the vault's branch into the review branch: every note accepted."""
    env = _identity_env()
    commit = _out_env("commit-tree", f"{head}^{{tree}}", "-p", state, "-p", head, "-m",
                      f"{message}\n\n{ACTION}: {action}\n{SEEN}: {head}", env=env)
    _run("update-ref", _state_ref(), commit, state)
    return commit


def save_state(name: str) -> tuple[Save, str | None]:
    """Accept everything and tag it as a save called `name`. Returns (save, push error)."""
    name = " ".join(name.split())[:120] or "Saved"
    with sync.vault_lock():
        state, head = _settle()
        save, _ = _save_locked(state, head, name)
        forget(get_vault().key)
        return save, _push(save.ref)


def _save_locked(state: str, head: str, name: str) -> tuple[Save, str]:
    commit = _accept_all(state, head, f"Save: {name}", "save")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    ref, n = f"{_save_refs()}{stamp}", 1
    while _rev(ref):
        n += 1
        ref = f"{_save_refs()}{stamp}-{n}"
    _run("tag", "-a", ref.removeprefix("refs/tags/"), "-m", name, commit, env=_identity_env())
    return Save(ref=ref, name=name, ts=time.time(), commit=commit), commit


def saves() -> list[Save]:
    """Every save of the current vault, newest first."""
    if not available():
        return []
    out = _out("for-each-ref", "--sort=-creatordate",
               "--format=%(refname)%1f%(creatordate:unix)%1f%(*objectname)%1f%(contents:subject)", _save_refs())
    found = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 4 and parts[2]:
            found.append(Save(ref=parts[0], ts=float(parts[1] or 0), commit=parts[2], name=parts[3] or "Saved"))
    return found


def find_save(tag: str) -> Save | None:
    return next((s for s in saves() if s.tag == tag), None)


def changed_since(save: Save) -> int:
    """How many notes differ now from the save."""
    with sync.vault_lock():
        return len(_changed_paths(save.commit, _head()))


def _commit_on_branch(message: str) -> str:
    """Commit the working copy's changes on the vault's branch and push them, like a
    tool's write. Call with the lock held."""
    status = sync.commit_and_push(message)
    if status == "sync disabled":
        raise ReviewError("git sync is off for this knowledge base")
    return status


def _pull_first() -> None:
    try:
        sync.pull()
    except VaultError:
        pass  # answer from the local copy; the commit below rebases if needed


def undo(changes: Change | list[Change]) -> str:
    """Put notes back to their accepted version, as one new commit on the vault's branch."""
    items = [changes] if isinstance(changes, Change) else list(changes)
    if not items:
        return "nothing to commit"
    with sync.vault_lock():
        _pull_first()
        state, head = _settle()
        for change in items:
            before_path = change.old_path or change.path
            accepted = _tree(state, [before_path]).get(before_path)
            if change.kind in ("new", "moved") and (vault_root() / change.path).exists():
                _run("rm", "-q", "--ignore-unmatch", "--", f":(literal){change.path}")
            if accepted:
                _run("checkout", state, "--", f":(literal){before_path}")
        label = (f"Undo the change to {items[0].old_path or items[0].path}" if len(items) == 1
                 else f"Undo the changes to {len(items)} notes")
        status = _commit_on_branch(f"{label}\n\n{ACTION}: undo")
        forget(get_vault().key)
        return status


def undo_part(path: str, blob: str, which: set[int]) -> str:
    """Undo some hunks (textdiff.hunks, numbered from the accepted version to the current
    one) of the change waiting on one note. `blob` is the version they were numbered
    against: if the note has changed since, nothing is done. What's left stays waiting."""
    with sync.vault_lock():
        _pull_first()
        state, head = _settle()
        change = next((c for c in changes() if c.path == path), None)
        current = _tree(head, [path]).get(path)
        if change is None or change.kind == "deleted" or current is None:
            raise ReviewError("that change isn't waiting any more")
        if current[1] != blob:
            raise ReviewError("the note has changed since this page was opened: reload it and try again")
        before_path = change.old_path or change.path
        accepted = _tree(state, [before_path]).get(before_path)
        old, b1 = blob_text(accepted[1] if accepted else None)
        new, b2 = blob_text(current[1])
        if b1 or b2 or new is None:
            raise ReviewError("only part of a text note can be undone")
        text = textdiff.revert(old or "", new, which)
        resolve_inside_vault(path).write_bytes(text.encode("utf-8"))
        status = _commit_on_branch(f"Undo part of the change to {path}\n\n{ACTION}: undo")
        forget(get_vault().key)
        return status


def redo(sha: str) -> tuple[str, list[str]]:
    """Take back one of the dashboard's undos: the notes it touched go back to how the agent
    left them, waiting for review again. Refused when a note has changed since the undo.
    Returns (sync status, the notes' paths)."""
    if not _SHA_RE.match(sha):
        raise ReviewError("unknown change")
    with sync.vault_lock():
        _pull_first()
        out = _run("log", "-1", "-z", "--no-renames", "--raw", "--no-abbrev",
                   "--format=%x1e%H%x1f%ct%x1f%an%x1f%s%x1f%b", sha, check=False).stdout.decode(
            "utf-8", "surrogateescape")
        entries = _parse_log(out, 5)
        if not entries or _action(entries[0].body) != "undo" or not entries[0].files:
            raise ReviewError("only an undo can be redone")
        files = entries[0].files
        now = _tree(_head(), [raw.path for raw in files])
        if any((now[raw.path][1] if raw.path in now else None) != raw.new_blob for raw in files):
            raise ReviewError("the note has changed since the undo, so it can't be redone")
        for raw in files:
            if raw.old_blob:
                target = resolve_inside_vault(raw.path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_run("cat-file", "blob", raw.old_blob).stdout)
            else:
                _run("rm", "-q", "--ignore-unmatch", "--", f":(literal){raw.path}")
        paths = [raw.path for raw in files]
        label = paths[0] if len(paths) == 1 else f"{len(paths)} notes"
        status = _commit_on_branch(f"Redo the change to {label}\n\n{ACTION}: redo")
        forget(get_vault().key)
        return status, [raw.path for raw in files if raw.old_blob]


def restore_save(save: Save) -> tuple[str, Save]:
    """Make every note match a save: save the current state first ("Before restoring"),
    then one new commit on the vault's branch, then accept it."""
    with sync.vault_lock():
        _pull_first()
        state, head = _settle()
        before, _ = _save_locked(state, head, f"Before restoring {save.name}")
        _run("read-tree", "-u", "--reset", f"{save.commit}^{{tree}}")
        status = _commit_on_branch(f"Restore to the save {save.name}\n\n{ACTION}: restore")
        forget(get_vault().key)
        state, head = _settle()
        _accept_all(state, head, f"Accept the restore of {save.name}", "restore")
        forget(get_vault().key)
        error = _push(before.ref)
        return (f"{status}; review state not pushed: {error}" if error else status), before


def restore_version(path: str, sha: str, source: str | None = None) -> str:
    """Put a note back to how it was after commit `sha` (where it was then at `source`,
    for a note that has moved since), as a new commit; then accept it."""
    if not _SHA_RE.match(sha):
        raise ReviewError("unknown version")
    target = resolve_inside_vault(path)
    with sync.vault_lock():
        _pull_first()
        found = _run("cat-file", "blob", f"{sha}:{source or path}", check=False)
        if found.returncode != 0:
            raise ReviewError("that version of the note can't be found")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(found.stdout)
        when = datetime.fromtimestamp(float(_out("log", "-1", "--format=%ct", sha)), timezone.utc)
        status = _commit_on_branch(
            f"Restore {path} to its version of {when:%Y-%m-%d %H:%M} UTC\n\n{ACTION}: restore")
        state, head = _settle()
        _commit_state(state, head, {path: _tree(head, [path]).get(path)}, f"Accept {path}")
        forget(get_vault().key)
        error = _push()
        return f"{status}; review state not pushed: {error}" if error else status


# -- history ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Version:
    sha: str
    ts: float
    author: str
    subject: str
    agent: bool
    action: str | None  # undo | restore, for the dashboard's own commits
    status: str  # A M D R T
    path: str  # the note's path in this commit
    old_path: str | None
    old_blob: str | None
    new_blob: str | None
    added: int | None
    removed: int | None
    reviewed: bool = True


def history(path: str, skip: int = 0, limit: int = 50) -> tuple[list[Version], bool]:
    """Every change to a note, newest first, following renames. Returns (versions,
    more). An agent's change not yet accepted is marked reviewed=False."""
    if not available():
        return [], False
    with sync.vault_lock():
        state, head = _settle()
        pending = any(path in c.paths for c in changes())
        accepted = _tree(state, [path]).get(path)
        out = _run("log", "-z", "--follow", "-M", "--no-merges", "--raw", "--numstat", "--no-abbrev",
                   f"--skip={max(skip, 0)}", f"--max-count={limit + 1}",
                   "--format=%x1e%H%x1f%ct%x1f%an%x1f%s%x1f%b", head, "--", f":(literal){path}").stdout.decode(
            "utf-8", "surrogateescape")
    versions: list[Version] = []
    reached_accepted = not pending or skip > 0
    for entry in _parse_log(out, 5)[: limit + 1]:
        raw = entry.files[0] if entry.files else None
        if raw is None:
            continue
        agent = is_agent(entry.subject)
        if not reached_accepted and accepted and raw.new_blob == accepted[1]:
            reached_accepted = True
        action = _ACTION_RE.findall(entry.body)
        versions.append(Version(
            sha=entry.sha, ts=entry.ts, author=entry.author, subject=entry.subject, agent=agent,
            action=action[-1] if action else None, status=raw.status, path=raw.path, old_path=raw.old_path,
            old_blob=raw.old_blob, new_blob=raw.new_blob, added=raw.added, removed=raw.removed,
            reviewed=reached_accepted or not agent,
        ))
    more = len(versions) > limit
    return versions[:limit], more


def version_diff(sha: str, path: str) -> Diff | None:
    """What one commit changed in one note (`path`: the note's path in that commit)."""
    if not _SHA_RE.match(sha):
        return None
    out = _run("log", "-1", "-z", "-M", "--raw", "--no-abbrev", "--format=%x1e%H%x1f%ct%x1f%an%x1f%s", sha,
               check=False).stdout.decode("utf-8", "surrogateescape")
    entries = _parse_log(out, 4)
    raw = next((r for e in entries for r in e.files if path in (r.path, r.old_path)), None)
    if raw is None:
        return None
    before, b1 = blob_text(raw.old_blob)
    after, b2 = blob_text(raw.new_blob)
    kind = {"A": "new", "D": "deleted", "R": "moved"}.get(raw.status, "changed")
    return Diff(raw.path, kind, raw.old_path, before, after, b1 or b2)


def version_of(sha: str) -> tuple[float, str, bool] | None:
    """(time, author, by an agent) of a commit, or None."""
    if not _SHA_RE.match(sha):
        return None
    out = _out("log", "-1", "--format=%ct%x1f%an%x1f%s", sha, check=False)
    parts = out.split("\x1f")
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    return float(parts[0]), parts[1], is_agent(parts[2])


def blob_at_head(path: str) -> str | None:
    """The blob of a note in the vault's latest commit (what a page about it was made from)."""
    entry = _tree(_head(), [path]).get(path)
    return entry[1] if entry else None


def text_at(sha: str, path: str) -> str | None:
    """A note's text as it was after commit `sha`, or None."""
    if not _SHA_RE.match(sha):
        return None
    files = _tree(sha, [path])
    entry = files.get(path)
    if entry is None:
        return None
    text, binary = blob_text(entry[1])
    return None if binary else text
