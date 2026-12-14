"""The dashboard web app (FastHTML), mounted at ``/dash`` inside the MCP server.

Sign-in is separate from the MCP's OAuth: a dashboard session never grants MCP access,
and an MCP token never opens the dashboard.

- GitHub mode: "Sign in with GitHub" through the same OAuth App as the MCP, limited to
  ``OBSIDIAN_MCP_ALLOWED_USERS``. GitHub returns to the App's ``/auth/callback``;
  the ``dash.`` state prefix lets ``GitHubCallbackRouter`` forward it to
  ``/dash/callback``. The GitHub token is used once to read the login, then dropped.
- Password mode: the server password, sharing the MCP login's lockout.

The session is a signed cookie limited to ``/dash`` (7 days). The allowlist is checked
again on every request, so removing a name locks that person out at once.

- External mode (``external=ExternalAuth(...)``): an embedding app signs people in and
  chooses their workspace; the dashboard has no login of its own (see ``external.py``).
"""

from __future__ import annotations

import re
import secrets
from html import escape as html_escape
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx2 as httpx
from fasthtml.common import (
    H3, H4, A, Article, Aside, B, Beforeware, Body, Button, Code, Details, Dialog, Div, FastHTML, Form, H1, H2, Head,
    Html, Input, Label, Li, Link, NotStr, Option, P, Script, Section, Select, Small, Span, Summary, Table, Tbody, Td,
    Th, Thead, Tr, Ul, to_xml,
)
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import __version__, gitstats, links, review, sync, workspace
from ..activity import ActivityLog, Event, ScopedLog
from ..config import Settings
from ..render import render_note
from ..vault import VaultError, configured_vaults, use_vault, vault_root
from . import assets, charts, marked, stats, viewer
from .graph import NoteGraph
from .changes import STATUS_WORDS, diff_view, folder_tints, tint, who
from .external import ExternalAuth
from .ui import (
    BASE, FOCUS_COOKIE, THEME_COOKIE, THEMES, VAULT_WORDS, Fmt, ThemeMiddleware, base, bytes_label, cap, empty, focused,
    head, login_page, page, plural, safe_next, theme_attrs, tool_label,
)

GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN = "https://github.com/login/oauth/access_token"
GITHUB_USER = "https://api.github.com/user"
CALLBACK_PATH = "/auth/callback"  # the OAuth App's own callback, shared with MCP login
STATE_PREFIX = "dash."  # marks a dashboard sign-in so the server routes it to /dash
SESSION_SECONDS = 7 * 24 * 3600
COOKIE = "obsidian_dash"
PAGE_SIZE = 50
PUBLIC_PATHS = ("/login", "/login/github", "/callback")

# Scripts: htmx from its CDN, and the note viewer's own (assets.py: note.js, KaTeX, Pele),
# never inline ones. Fonts: KaTeX's, from this site. Images: this site and data: URIs only,
# so a note can't load another site's image (no tracking pixels).
CSP = (
    "default-src 'none'; script-src 'self' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline'; "
    "font-src 'self'; img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; "
    "base-uri 'none'"
)
STATIC_CACHE = b"public, max-age=31536000, immutable"  # static/<digest>/...: a new digest for any change

ClientNames = Callable[[str], Awaitable[str | None]]


async def github_login(code: str, redirect_uri: str, client_id: str, client_secret: str) -> str | None:
    """Exchange an OAuth code for the GitHub login it belongs to (the token is discarded)."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            GITHUB_TOKEN,
            data={"client_id": client_id, "client_secret": client_secret, "code": code,
                  "redirect_uri": redirect_uri},
            headers={"Accept": "application/json"},
        )
        token = resp.json().get("access_token") if resp.status_code == 200 else None
        if not token:
            return None
        user = await client.get(
            GITHUB_USER, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        )
        login = user.json().get("login") if user.status_code == 200 else None
        return login if isinstance(login, str) else None


class _SecurityHeaders:
    """ASGI middleware: no caching (except the static files, whose addresses change with
    their content), no framing, strict CSP on every dashboard response."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        root, path = scope.get("root_path", ""), scope.get("path", "")
        static = (path[len(root):] if root and path.startswith(root) else path).startswith("/static/")

        async def wrapped(message: dict) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [
                    (b"cache-control", STATIC_CACHE if static and message.get("status") == 200 else b"no-store"),
                    (b"x-frame-options", b"DENY"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"content-security-policy", CSP.encode()),
                ]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, wrapped)


def _rel(path: str) -> str:
    """The path inside the dashboard ("/dash/activity" -> "/activity")."""
    root = base()
    return path[len(root):] if path.startswith(root) else path


def _zone(name: str, fallback: ZoneInfo) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown name: keep the server's zone
        return fallback


def build_app(
    settings: Settings,
    log: ActivityLog,
    *,
    password_check: Any = None,
    client_names: ClientNames | None = None,
    secret_key: str,
    external: ExternalAuth | None = None,
) -> FastHTML:
    """The FastHTML app. `password_check` is the password provider (password mode);
    `external` hands sign-in to an embedding app (see ``external.py``)."""
    server_tz = ZoneInfo(settings.timezone)

    def zone() -> ZoneInfo:
        """The viewer's time zone: their workspace's, else the server's."""
        ws = workspace.current()
        return _zone(ws.timezone, server_tz) if ws is not None and ws.timezone else server_tz

    clock = stats.Clock(zone)
    fmt = Fmt(zone)
    log = ScopedLog(log)  # the viewer's own log when the embedding app chose one
    github = settings.auth == "github" and external is None
    brand = external.brand if external else "Vault dashboard"
    # What the pages call a vault: "vault" here, an embedding app's own word ("knowledge base").
    words = external.vault_words if external is not None else VAULT_WORDS
    one, many = words

    def tool_name(tool: str) -> str:
        return tool_label(tool, words)
    login_target = external.login_url if external else f"{BASE}/login"

    # -- session and access ----------------------------------------------------------

    def current_user(session) -> str | None:
        if external is not None:
            return external.user()
        user, at = session.get("user"), session.get("at", 0)
        if not isinstance(user, str) or time.time() - float(at) > SESSION_SECONDS:
            return None
        if github and user.lower() not in settings.allowed_users:
            return None
        return user

    def before(req: Request, session) -> Response | None:
        if _rel(req.url.path) in PUBLIC_PATHS:
            return None
        if current_user(session) is None:
            if external is None:
                session.clear()
            if req.headers.get("hx-request"):
                return Response(status_code=401, headers={"HX-Redirect": login_target})
            return RedirectResponse(login_target, status_code=303)
        return None

    def start_session(session, user: str) -> None:
        session.clear()
        session.update(user=user, at=time.time(), csrf=secrets.token_urlsafe(24))

    app = FastHTML(
        default_hdrs=False,
        hdrs=head(brand),
        canonical=False,
        surreal=False,
        htmx=False,
        secret_key=secret_key,
        session_cookie=COOKIE,
        max_age=SESSION_SECONDS,
        sess_path=BASE,
        same_site="lax",
        sess_https_only=(settings.public_url or "").startswith("https://"),
        before=Beforeware(before),
        title=brand,
    )
    app.add_middleware(_SecurityHeaders)
    app.add_middleware(ThemeMiddleware)

    def shell(title: str, active: str, session, *content: Any) -> Any:
        choices = tuple((name, where(vault)) for name, vault in _vaults().items())
        if external is not None:
            return page(title, active, external.user(), external.csrf(), *content, brand=brand,
                        extra_nav=external.nav, logout_action=external.logout_url, masthead=external.masthead,
                        menu=external.menu(), vaults=choices, vault_links=external.vault_links(),
                        vault_words=external.vault_words, tabs=external.tabs())
        return page(title, active, current_user(session), session.get("csrf"), *content, vaults=choices)

    # -- which vaults the pages are about (the header's switcher) ----------------------

    def scope() -> str | None:
        """The one vault the viewer picked, or None: all of theirs."""
        return focused(list(_vaults()))

    def in_scope() -> dict[str, Any]:
        vaults = _vaults()
        name = focused(list(vaults))
        return {name: vaults[name]} if name else vaults

    @app.get("/focus")
    def set_focus(req: Request, vault: str = "", next: str = "") -> Response:  # noqa: A002 - the query's name
        """Pick the vault the pages are about (a cookie, limited to the dashboard's path),
        or none, for all of them; then back to the page the viewer was on."""
        response = RedirectResponse(safe_next(next, f"{base()}/"), status_code=303)
        if vault in _vaults():
            response.set_cookie(FOCUS_COOKIE, vault, max_age=365 * 24 * 3600, path=base(), samesite="lax",
                                httponly=True, secure=req.url.scheme == "https")
        else:
            response.delete_cookie(FOCUS_COOKIE, path=base())
        return response

    # -- sign in ---------------------------------------------------------------------

    def login_form(error: str | None = None, status: int = 200) -> Any:
        intro = P(f"See what Claude has done in your {one}.", cls="muted")
        if github:
            body = [H1("Vault dashboard"), intro]
            if error:
                body.append(P(error, cls="err-text"))
            body.append(A("Sign in with GitHub", href=f"{base()}/login/github", cls="primary"))
        else:
            body = [
                H1("Vault dashboard"), intro,
                P(error, cls="err-text") if error else "",
                Form(
                    Input(type="password", name="password", placeholder="Password",
                          autocomplete="current-password", autofocus=True, required=True),
                    Button("Sign in", cls="primary"),
                    method="post", action=f"{base()}/login",
                ),
            ]
        return _html(login_page(*body), status)

    def _html(content: tuple[Any, ...], status: int = 200) -> HTMLResponse:
        """A full page with a chosen status code (FastHTML renders 200 by default)."""
        titles = [c for c in content if getattr(c, "tag", None) == "title"]
        body = [c for c in content if getattr(c, "tag", None) != "title"]
        doc = Html(Head(*titles, *head("")), Body(*body), lang="en", **theme_attrs())
        return HTMLResponse(to_xml(doc), status_code=status)  # Html() brings its own doctype

    @app.get("/theme")
    def set_theme(req: Request, mode: str = "", next: str = "") -> Response:  # noqa: A002 - the query's name
        """Remember the viewer's light/dark choice in a site-wide cookie; any other mode
        forgets it, back to light, the default."""
        response = RedirectResponse(safe_next(next, f"{base()}/"), status_code=303)
        if mode in THEMES:
            response.set_cookie(THEME_COOKIE, mode, max_age=365 * 24 * 3600, path="/", samesite="lax", httponly=True,
                                secure=req.url.scheme == "https")
        else:
            response.delete_cookie(THEME_COOKIE, path="/")
        return response

    @app.get("/login")
    def login_get(session) -> Any:
        if current_user(session):
            return RedirectResponse(f"{base()}/", status_code=303)
        if external is not None:
            return RedirectResponse(external.login_url, status_code=303)
        return login_form()

    @app.post("/login")
    async def login_post(request: Request, session) -> Any:
        if github or password_check is None or external is not None:
            return Response(status_code=404)
        form = await request.form()
        if password_check.locked_out():
            return login_form("Too many attempts. Try again in 15 minutes.", 429)
        if not password_check.check_password(str(form.get("password", ""))):
            return login_form("Incorrect password.", 401)
        start_session(session, "owner")
        return RedirectResponse(f"{base()}/", status_code=303)

    @app.get("/login/github")
    def login_github(session) -> Any:
        if not github:
            return Response(status_code=404)
        state = STATE_PREFIX + secrets.token_urlsafe(24)
        session["oauth_state"] = state
        query = urlencode({
            "client_id": settings.github_client_id, "redirect_uri": settings.public_url + CALLBACK_PATH,
            "scope": "read:user", "state": state, "allow_signup": "false",
        })
        return RedirectResponse(f"{GITHUB_AUTHORIZE}?{query}", status_code=303)

    @app.get("/callback")
    async def callback(session, code: str = "", state: str = "") -> Any:
        if not github:
            return Response(status_code=404)
        expected = session.pop("oauth_state", None)
        if not code or not expected or not secrets.compare_digest(state, expected):
            return login_form("That sign-in link has expired. Try again.", 400)
        try:
            login = await github_login(
                code, settings.public_url + CALLBACK_PATH,
                settings.github_client_id or "", settings.github_client_secret or "",
            )
        except (httpx.HTTPError, ValueError):
            login = None
        if login is None:
            return login_form("GitHub sign-in failed. Try again.", 502)
        if login.lower() not in settings.allowed_users:
            return login_form("This GitHub account isn't allowed on this server.", 403)
        start_session(session, login)
        return RedirectResponse(f"{base()}/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request, session) -> Any:
        if external is not None:
            return Response(status_code=404)  # the embedding app signs people out
        form = await request.form()
        token = session.get("csrf")
        if not token or not secrets.compare_digest(str(form.get("csrf", "")), token):
            return Response("Invalid request", status_code=403)
        session.clear()
        return RedirectResponse(f"{base()}/login", status_code=303)

    # -- pieces ----------------------------------------------------------------------

    # -- where things open ------------------------------------------------------------

    def query(**params: str) -> str:
        return urlencode(params, quote_via=quote, safe="/")  # folders stay readable: ?path=Inbox/Note.md

    def note_url(vault: str, path: str) -> str:
        return f"{base()}/wikis/note/{quote(vault, safe='')}?{query(path=path)}"

    def file_url(vault: str, path: str) -> str:
        return f"{base()}/wikis/file/{quote(vault, safe='')}?{query(path=path)}"

    def open_url(vault: str, name: str, src: str | None = None) -> str:
        return f"{base()}/wikis/open/{quote(vault, safe='')}?" + (query(name=name, src=src) if src else query(name=name))

    def tag_url(vault: str, tag: str) -> str:
        return f"{base()}/wikis/tag/{quote(vault, safe='')}?{query(tag=tag)}"

    def asset(name: str) -> str:
        return f"{base()}/static/{assets.digest()}/{name}"

    def path_link(vault: str | None, path: str | None) -> Any:
        """A note in a table: it opens in the viewer (a PDF opens the file itself)."""
        if not path:
            return Span("—", cls="muted")
        if vault and path.lower().endswith(".md"):
            return A(path, href=note_url(vault, path))
        if vault and path.lower().endswith(".pdf"):
            return A(path, href=file_url(vault, path))
        return path

    def path_cell(vault: str | None, path: str | None) -> Any:
        """A note in a table, and which vault it's in when the page shows several."""
        where_from = Small(f" · {vault}", cls="muted") if vault and scope() is None and len(_vaults()) > 1 else ""
        return Td(path_link(vault, path), where_from, cls="path")

    def commit_link(vault: str | None, sha: str | None) -> Any:
        if not sha:
            return ""
        url = gitstats.web_url(vault, sha) if vault else None
        label = Code(sha[:7])
        return A(label, href=url, target="_blank", rel="noopener") if url else label

    def result_badge(event: dict) -> Any:
        if not event["ok"]:
            return Span("error", cls="badge err", title=event.get("error") or "")
        if (event.get("sync") or "").startswith("error"):
            return Span("not pushed", cls="badge warn", title=event["sync"])
        return Span("ok", cls="badge ok")

    def event_rows(events: list[dict], expandable: bool = False) -> list[Any]:
        rows = []
        multi = scope() is None and len(_vaults()) > 1  # all of several: say which vault each was in
        for e in events:
            detail = ""
            if not e["ok"] and e.get("error"):
                detail = Div(e["error"], cls="err-text")
            elif (e.get("sync") or "").startswith("error"):
                detail = Div(e["sync"][7:], cls="err-text")
            what = [tool_name(e["tool"])]
            if multi and e.get("vault"):
                what.append(Small(f" · {e['vault']}", cls="muted"))
            extra = ""
            if expandable and e.get("commit_sha"):
                target = f"stat-{e['id']}"
                extra = Div(
                    Button("Show files", cls="link", hx_get=f"{base()}/commit/{e['vault']}/{e['commit_sha']}",
                           hx_target=f"#{target}", hx_swap="innerHTML"),
                    Div(id=target),
                )
            rows.append(Tr(
                Td(Span(fmt.short(e["ts"]), title=fmt.when(e["ts"])), cls="when"),
                Td(*what, cls="what"),
                Td(result_badge(e), cls="res"),
                Td(path_link(e.get("vault"), e.get("path")), detail, extra, cls="path"),
                Td(commit_link(e.get("vault"), e.get("commit_sha")), cls="commit"),
            ))
        return rows

    def event_table(events: list[dict], expandable: bool = False) -> Any:
        if not events:
            return empty("Nothing yet. Activity appears here as soon as Claude reads or writes a note.")
        return Div(Table(
            Thead(Tr(Th("When"), Th("What"), Th("Result"), Th("Note"), Th("Commit"))),
            Tbody(*event_rows(events, expandable)),
            cls="events",
        ), cls="scroll")

    def status_strip(health: list[dict]) -> Any:
        synced = [h for h in health if h["remote"]]
        if not synced:
            return Div("Sync is off: no git remote is configured.", cls="strip local")
        broken = [h for h in synced if h["state"] == "error"]
        if broken:
            h = broken[0]
            if h["push_error"]:
                text = f"Push failing since {fmt.short(h['push_error_at'])}: {h['push_error']}"
            else:
                text = f"Pull failing since {fmt.short(h['pull_error_at'])}: {h['pull_error']}"
            prefix = f"{h['vault']}: " if len(synced) > 1 else ""
            return Div(prefix + text, cls="strip error")
        waiting = sum(h["ahead"] for h in synced)
        last_pull = max((h["last_pull"] or 0) for h in synced) or None
        last_push = max((h["last_push"] or 0) for h in synced) or None
        parts = [f"Synced {fmt.ago(last_pull)}"]
        parts.append(f"pushed {fmt.ago(last_push)}" if last_push else "nothing pushed since the server started")
        if waiting:
            parts.append(f"{plural(waiting, 'commit')} waiting to be pushed")
            return Div(" · ".join(parts), cls="strip warn")
        parts.append("no errors")
        return Div(" · ".join(parts), cls="strip ok")

    def tile(t: dict) -> Any:
        avg = t["avg"]
        if t["value"] == 0 and avg == 0:
            delta = "none this week"
        else:
            delta = f"7-day avg {avg:.1f}".removesuffix(".0")
        return Div(Div(str(t["value"]), cls="n"), Div(t["label"] + " today", cls="l"), Div(delta, cls="d"), cls="tile")

    def day_label(d: Any) -> str:
        return d.strftime("%d %b")

    # -- pages -----------------------------------------------------------------------

    @app.get("/")
    @app.get("/overview")
    def overview(session) -> Any:
        focus = scope()
        daily = stats.daily_activity(log, clock, 30, vault=focus)
        health = stats.sync_health(log, vault=focus)
        week = clock.start_of(clock.days(7)[0])
        errors = stats.errors_by_type(log, week, vault=focus)
        reads_series = [("reads", "Claude reads")]
        change_series = [("claude_commits", "By Claude"), ("device_commits", "From your devices")]
        banner = external.banner() if external is not None and external.banner is not None else None

        return shell(
            "Overview", "Overview", session,
            banner if banner is not None else "",
            status_strip(health),
            Div(*[tile(t) for t in stats.tiles(daily)], cls="tiles"),
            Div(
                # One series: its title names it, so no legend; today's bar stands out.
                Section(H2("Claude's reads", Small("last 30 days")),
                        NotStr(charts.stacked_bars(daily, reads_series, label_fmt=day_label, aria="Reads per day",
                                                   emphasize_last=True, label_last=True))),
                Section(H2("Changes", Small("git commits, last 30 days")),
                        NotStr(charts.stacked_bars(daily, change_series, label_fmt=day_label,
                                                   aria="Commits per day", label_last=True)),
                        NotStr(charts.legend(change_series))),
                cls="grid2",
            ),
            Section(H2("Recent activity", Small("refreshes every 30 s")),
                    Div(recent_fragment(), hx_get=f"{base()}/fragment/recent", hx_trigger="every 30s",
                        hx_swap="innerHTML"),
                    P(A("All activity →", href=f"{base()}/activity"), cls="small")),
            Section(H2("Errors", Small("last 7 days")), errors_table(errors)),
        )

    @app.get("/insights")
    def insights(session, days: int = 30) -> Any:
        """Size, growth and link health of what's in scope, first: all of several vaults as
        one summary, or the one vault on screen in detail. Then the most read and changed."""
        days = days if days in (7, 30, 90) else 30
        stats.ensure_snapshots(log, clock)
        sizes = all_section() if len(in_scope()) > 1 else vault_sections()
        return shell("Insights", "Insights", session, *sizes, *top_notes(days))

    def growth_chart(snaps: list[dict[str, Any]]) -> Any:
        if len(snaps) < 2:
            return empty("Growth appears here after a second day of snapshots.")
        return NotStr(charts.stacked_bars(snaps, [("notes", "Notes")], label_key="day", label_fmt=lambda d: d[5:],
                                          aria="Notes over time"))

    def all_section() -> list[Any]:
        """Every vault in scope in one table: a row each, then their total, in even columns
        (on phones, notes and size only). A name opens that vault alone, with its growth
        and link health. Then the notes of all of them over time."""
        vaults = in_scope()
        keys = ("notes", "words", "attachments", "bytes")
        total = dict.fromkeys(keys, 0)
        rows = []
        by_day: dict[str, int] = {}

        def cells(size: dict[str, Any]) -> tuple[Any, ...]:
            return (Td(f"{size['notes']:,}", cls="num"), Td(f"{size['words']:,}", cls="num opt"),
                    Td(f"{size['attachments']:,}", cls="num opt"), Td(bytes_label(size["bytes"]), cls="num"))

        for name, vault in vaults.items():
            size = stats.vault_size(vault)
            for key in keys:
                total[key] += size[key]
            for snap in log.snapshots(name, 90):
                by_day[snap["day"]] = by_day.get(snap["day"], 0) + snap["notes"]
            focus = f"{base()}/focus?vault={quote(name, safe='')}&next={quote(base() + '/insights', safe='/')}"
            rows.append(Tr(Td(A(name, href=focus, title=f"{where(vault)}. Show it alone.")), *cells(size)))
        rows.append(Tr(Td("Total"), *cells(total), cls="total"))
        snaps = [{"day": day, "notes": n} for day, n in sorted(by_day.items())]
        return [Section(
            H2(f"All {many}", Small("pick one to see it alone")),
            Div(Table(Thead(Tr(Th(cap(one)), Th("Notes", cls="num"), Th("Words", cls="num opt"),
                               Th("Attachments", cls="num opt"), Th("On disk", cls="num"))),
                      Tbody(*rows), cls="sizes"), cls="scroll"),
            H2("Notes over time", Small(f"all {many}"), style="margin-top:20px"), growth_chart(snaps),
        )]

    def top_notes(days: int) -> list[Any]:
        since = time.time() - days * 86400
        top_read = stats.top_read(log, since, vault=scope())
        top_changed = stats.top_changed(days, vault=scope())
        switch = Div(*[A(f"{d} days", href=f"{base()}/insights?days={d}", cls="on" if d == days else None)
                       for d in (7, 30, 90)], cls="switch")
        read_table = Div(Table(
            Thead(Tr(Th("Note"), Th("Reads", cls="num"), Th("Last read"))),
            Tbody(*[Tr(path_cell(r["vault"], r["path"]), Td(str(r["n"]), cls="num"),
                       Td(fmt.short(r["last_ts"]), cls="when")) for r in top_read]),
        ), cls="scroll") if top_read else empty("No notes read by Claude in this period.")
        changed_table = Div(Table(
            Thead(Tr(Th("File"), Th("Commits", cls="num"), Th("By Claude", cls="num"), Th("From devices", cls="num"))),
            Tbody(*[Tr(path_cell(r["vault"], r["path"]), Td(str(r["n"]), cls="num"),
                       Td(str(r["claude"]), cls="num"), Td(str(r["device"]), cls="num")) for r in top_changed]),
        ), cls="scroll") if top_changed else empty("No commits in this period.")
        return [
            Div(H2("Wikis", Small("most read and changed")), switch, cls="bar"),
            Div(Section(H2("Most read by Claude"), read_table), Section(H2("Most changed"), changed_table),
                cls="grid2"),
        ]

    def vault_sections() -> list[Any]:
        sections = []
        vaults = in_scope()
        for name, vault in vaults.items():
            size = stats.vault_size(vault)
            try:
                links_ = stats.link_health(name)
            except VaultError:
                continue
            growth = growth_chart(log.snapshots(name, 90))
            summary = " · ".join([
                plural(links_["orphan_count"], "orphan"), plural(links_["broken_count"], "broken link"),
                plural(links_["untagged_count"], "untagged note"),
            ])
            sections.append(Section(
                H2(f"{cap(one)}: {name}" if len(_vaults()) > 1 else cap(one)),
                Div(*[Div(Tag(v), Span(k)) for k, v in (
                    ("notes", f"{size['notes']:,}"), ("words", f"{size['words']:,}"),
                    ("folders", f"{size['folders']:,}"), ("attachments", f"{size['attachments']:,}"),
                    ("PDFs", f"{size['pdfs']:,}"), ("on disk", bytes_label(size["bytes"])),
                )], cls="stats"),
                H2("Notes over time", style="margin-top:16px"), growth,
                Details(
                    Summary(B("Link health"), Span(f" · {summary}", cls="muted"), cls="small"),
                    _list_details(f"{plural(links_['orphan_count'], 'orphan')}: notes nothing links to",
                                  [Li(path_link(name, p)) for p in links_["orphans"]], links_["orphan_count"]),
                    _list_details(f"{plural(links_['broken_count'], 'broken link')}: links to notes that don't exist",
                                  [Li(path_link(name, b["note"]), Span(" → ", cls="muted"), b["target"])
                                   for b in links_["broken"]], links_["broken_count"]),
                    _list_details(plural(links_["untagged_count"], "untagged note"),
                                  [Li(path_link(name, p)) for p in links_["untagged"]], links_["untagged_count"]),
                    cls="health",
                ),
            ))
        return sections

    def recent_fragment() -> Any:
        return event_table(log.events(limit=20, vault=scope()))

    @app.get("/fragment/recent")
    def recent(session) -> Any:
        return recent_fragment()

    def errors_table(errors: list[dict]) -> Any:
        if not errors:
            return empty("No errors. ")
        return Div(Table(
            Thead(Tr(Th("Type"), Th("Count", cls="num"), Th("Last"), Th("Last message"))),
            Tbody(*[Tr(Td(e["type"]), Td(str(e["count"]), cls="num"),
                       Td(f"{fmt.short(e['last_ts'])} · {tool_name(e['last_tool'])}", cls="when"),
                       Td(e["last_error"] or "", cls="path small")) for e in errors]),
        ), cls="scroll")

    @app.get("/activity")
    def activity(session, days: int = 7, kind: str = "", tool: str = "", errors: str = "",
                 q: str = "", page_no: int = 1) -> Any:
        days = days if days in (1, 7, 30, 90) else 7
        kind = kind if kind in ("read", "write", "sync", "review") else ""
        since = time.time() - days * 86400
        page_no = max(page_no, 1)
        focus = scope()
        filters = dict(since=since, kind=kind or None, tool=tool or None, errors_only=bool(errors),
                       path_contains=q or None, vault=focus)
        total = log.count(**filters)
        events = log.events(**filters, limit=PAGE_SIZE, offset=(page_no - 1) * PAGE_SIZE)
        tools = sorted({r["tool"] for r in (log.query("SELECT DISTINCT tool FROM events WHERE vault = ?", (focus,))
                                            if focus else log.query("SELECT DISTINCT tool FROM events"))})

        def opt(value: str, label: str, current: str) -> Any:
            return Option(label, value=value, selected=(value == current))

        form = Form(
            Select(*[opt(str(d), label, str(days)) for d, label in
                     ((1, "Last 24 h"), (7, "Last 7 days"), (30, "Last 30 days"), (90, "Last 90 days"))],
                   name="days", aria_label="Period"),
            Select(opt("", "Reads and changes", kind), opt("read", "Reads", kind), opt("write", "Changes", kind),
                   opt("sync", "Syncs", kind), opt("review", "Reviews", kind), name="kind", aria_label="Kind"),
            Select(opt("", "All tools", tool), *[opt(t, tool_name(t), tool) for t in tools],
                   name="tool", aria_label="Tool"),
            Input(type="search", name="q", value=q, placeholder="Path contains…", aria_label="Path contains"),
            Label(Input(type="checkbox", name="errors", value="1", checked=bool(errors)), " Errors only",
                  cls="small"),
            Button("Filter"),
            method="get", action=f"{base()}/activity", cls="filters",
        )
        params = {k: v for k, v in dict(days=days, kind=kind, tool=tool, errors=errors, q=q).items() if v}
        pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
        prev_link = A("← Newer", href=f"{base()}/activity?{urlencode({**params, 'page_no': page_no - 1})}") \
            if page_no > 1 else Span("")
        next_link = A("Older →", href=f"{base()}/activity?{urlencode({**params, 'page_no': page_no + 1})}") \
            if page_no < pages else Span("")
        return shell(
            "Activity", "Activity", session,
            Section(H2("Activity", Small(plural(total, "event"))), form),
            Section(event_table(events, expandable=True),
                    Div(prev_link, Span(f"Page {page_no} of {pages}", cls="muted"), next_link, cls="pager")),
        )

    @app.get("/commit/{vault}/{sha}")
    def commit(session, vault: str, sha: str) -> Any:
        if vault not in _vaults():
            return Response(status_code=404)
        info = gitstats.commit_stat(vault, sha)
        if info is None:
            return P("Commit not found (it may have been rewritten).", cls="muted small")
        items = []
        for f in info["files"]:
            change = Span("binary", cls="muted") if f["added"] is None else \
                Span(Span(f"+{f['added']}", cls="add"), " ", Span(f"−{f['removed']}", cls="del"))
            items.append(Li(change, " ", f["path"]))
        return Ul(*items, cls="plain stat-files") if items else P("No file changes.", cls="muted small")

    @app.get("/notes")
    def notes_moved(session) -> Any:
        return RedirectResponse(f"{base()}/insights", status_code=301)

    # -- wikis: the vault as a file tree ---------------------------------------------

    def wiki_context(name: str) -> dict[str, Any]:
        return {"vault": name, "changes": _safe(lambda: gitstats.last_changes(name), {}),
                "reads": stats.read_counts(log, time.time() - 30 * 86400),
                "github": gitstats.web_url(name) is not None, "review": review_state(name)}

    def history_button(vault: str, path: str) -> Any:
        """The clock at the right of a file: its history, in a window over the page."""
        url = history_url(vault, path)
        return A(icon("history"), href=url, hx_get=url, hx_target="#modal", hx_swap="innerHTML", cls="hist",
                 title="History", aria_label=f"History of {path.rsplit('/', 1)[-1]}")

    def ghost_item(ctx: dict[str, Any], change: review.Change, show_dir: bool = False) -> Any:
        """A note an agent deleted, kept in the tree (struck through) until it's accepted."""
        name = change.path.rsplit("/", 1)[-1]
        label = [icon("note" if name.lower().endswith(".md") else "file"),
                 Span(name[:-3] if name.lower().endswith(".md") else name, cls="nm")]
        if show_dir and "/" in change.path:
            label.append(Span(change.path.rsplit("/", 1)[0], cls="dir"))
        link = A(*label, href=note_url(ctx["vault"], change.path), cls="file",
                 title=pending_tip(change, ctx["review"]["about"].get(change.path)))
        return Li(link, history_button(ctx["vault"], change.path), cls=f"f unrev {tint('deleted')} gone")

    def pending_tip(change: review.Change, about: review.About | None) -> str:
        """What a coloured name in the tree means, on hover."""
        what = {"new": "Added", "deleted": "Deleted", "moved": "Moved"}.get(change.kind, "Edited")
        when = f" {fmt.ago(about.ts)}" if about else ""
        moved = f" from {change.old_path}" if change.old_path else ""
        return f"{change.path}: {what}{moved} by Claude{when}, not reviewed yet"

    def file_item(ctx: dict[str, Any], f: dict[str, Any], show_dir: bool = False) -> Any:
        """A file in the tree. A note opens in the viewer; an image or another file opens
        the file itself. With a GitHub remote, a GitHub button shows at the far right on
        hover (always, on touch screens)."""
        vault = ctx["vault"]
        name = f["name"][:-3] if f["kind"] == "note" else f["name"]
        label = [icon(f["kind"]), Span(name, cls="nm")]
        if show_dir and "/" in f["path"]:
            label.append(Span(f["path"].rsplit("/", 1)[0], cls="dir"))
        pending = ctx["review"]["by_path"].get(f["path"])
        tip = pending_tip(pending, ctx["review"]["about"].get(f["path"])) if pending else f["path"]
        if f["kind"] == "note" or pending:  # a changed file opens on its review page
            link = A(*label, href=note_url(vault, f["path"]), cls="file", title=tip)
        else:
            link = A(*label, href=file_url(vault, f["path"]), cls="file", title=tip, target="_blank",
                     rel="noopener")
        github = gitstats.file_url(vault, f["path"]) if ctx["github"] else None
        gh = A(NotStr(GITHUB_MARK), href=github, cls="gh", target="_blank", rel="noopener", title="Open on GitHub",
               aria_label=f"Open {name} on GitHub") if github else ""
        meta = []
        reads = ctx["reads"].get((vault, f["path"]))
        if reads:
            meta.append(Span(plural(reads, "read"), cls="reads", title="Claude's reads, last 30 days"))
        change = ctx["changes"].get(f["path"])
        if change:
            if change[1]:
                meta.append(Span("Claude", cls="badge ai", title="Claude made the last change"))
            meta.append(Span(fmt.ago(change[0]).replace(" ago", ""), title=f"Last changed {fmt.when(change[0])}"))
        hist = history_button(vault, f["path"]) if ctx["review"]["on"] else ""
        return Li(link, Span(*meta, cls="meta"), hist, gh, cls=f"f unrev {tint(pending.kind)}" if pending else "f")

    def dir_items(ctx: dict[str, Any], node: dict[str, Any], lazy: bool, depth: int = 0) -> list[Any]:
        items = []
        waiting = ctx["review"]["folders"]
        for d in node["dirs"]:
            n, colour = waiting.get(d["path"], (0, ""))
            summary = Summary(icon("folder"), Span(d["name"], cls="nm"), Span(str(d["count"]), cls="count"),
                              cls=colour or None, title=f"{plural(n, 'change')} from Claude to review" if n else None)
            if lazy and depth >= 0:
                query = urlencode({"path": d["path"]})
                items.append(Li(Details(
                    summary, Ul(Li("Loading…", cls="muted small f")),
                    hx_get=f"{base()}/wikis/dir/{ctx['vault']}?{query}", hx_trigger="toggle once",
                    hx_target="find ul", hx_swap="innerHTML",
                )))
            else:
                items.append(Li(Details(summary, Ul(*dir_items(ctx, d, lazy, depth + 1)))))
        items.extend(file_item(ctx, f) for f in node["files"])
        here = node["path"]
        for c in ctx["review"]["changes"]:
            if c.kind != "deleted":
                continue
            parent = c.path.rsplit("/", 1)[0] if "/" in c.path else ""
            if parent == here:
                items.append(ghost_item(ctx, c))
            elif not here and ctx.get("root") is not None and stats.find_dir(ctx["root"], parent) is None:
                items.append(ghost_item(ctx, c, show_dir=True))  # its whole folder is gone
        if not items:
            items.append(Li("Empty folder", cls="muted small f"))
        return items

    def vault_tree(name: str, vault: Any) -> Any:
        root = stats.tree(vault)
        ctx = {**wiki_context(name), "root": root}
        lazy = root["size"] > LAZY_TREE_ENTRIES
        body = Ul(*dir_items(ctx, root, lazy))
        if len(in_scope()) == 1:
            return body
        return Ul(Li(Details(
            Summary(icon("vault"), Span(name, cls="nm"), Span(str(root["count"]), cls="count")), body, open=True,
        )))

    def graph_name() -> str:
        return external.graph_name if external is not None else "Graph"

    def graph_tab() -> str:
        """The graph's own tab's label, if the app gives it one; then Wikis is files only."""
        return external.graph_tab if external is not None else ""

    def views_switch(view: str) -> Any:
        """Files | Graph: links, so it works without JavaScript; the choice is kept in a cookie."""
        return Div(*(A(label, href=f"{base()}/wikis?view={name}", aria_current="page" if name == view else None)
                     for name, label in (("files", "Files"), ("graph", graph_name()))),
                   cls="wiki-views", role="group", aria_label="Show")

    @app.get("/wikis")
    def wikis(session, req: Request, done: str = "", redo: str = "", rv: str = "", view: str = "") -> Any:
        if graph_tab():
            if view == "graph":
                return RedirectResponse(f"{base()}/graph", status_code=303)
            view = "files"
        picked = view if view in WIKI_VIEWS else None
        view = picked or (req.cookies.get(WIKI_VIEW_COOKIE) if req.cookies.get(WIKI_VIEW_COOKIE) in WIKI_VIEWS
                          else "files")
        vaults = in_scope()
        states = {name: review_state(name) for name in vaults}
        top = (NotStr(ICONS), done_strip(done, session, rv, redo), review_bar(session, states, f"{base()}/wikis"))
        if view == "graph" and not graph_tab():
            response = shell(graph_name(), "Wikis", session, *top, graph_section(vaults), Div(id="modal"),
                             Script(src=asset("dash.js"), defer=True))
        else:
            trees = [vault_tree(name, vault) for name, vault in vaults.items()]
            total = sum(stats.tree(v)["count"] for v in vaults.values())
            search = Input(
                type="search", name="q", placeholder="Filter files…", aria_label="Filter files", autocomplete="off",
                hx_get=f"{base()}/wikis/search", hx_trigger="input changed delay:250ms, search",
                hx_target="#tree", hx_swap="innerHTML", cls="filter",
            )
            response = shell(
                "Wikis", "Wikis", session, *top,
                Section(
                    Div(H2("Wikis", Small(plural(total, "file"))), "" if graph_tab() else views_switch("files"),
                        search, cls="bar"),
                    Div(*trees, cls="tree", id="tree") if trees else empty(f"No {one} yet."),
                ),
                Div(id="modal"),
                Script(src=asset("dash.js"), defer=True),
            )
        if picked and not graph_tab():
            response.set_cookie(WIKI_VIEW_COOKIE, picked, max_age=365 * 24 * 3600, path=base(), samesite="lax",
                                httponly=True, secure=req.url.scheme == "https")
        return response

    @app.get("/graph")
    def graph_page(session) -> Any:
        """The graph as its own tab, when the app gives it one; otherwise Wikis' graph view."""
        label = graph_tab()
        if not label:
            return RedirectResponse(f"{base()}/wikis?view=graph", status_code=303)
        return shell(label, label, session, NotStr(ICONS), graph_section(in_scope()), Div(id="modal"),
                     Script(src=asset("dash.js"), defer=True))

    # -- the graph: a knowledge base's notes and wikilinks (graph.py), or an app's richer layer --

    def graph_urls(vault: str) -> dict[str, str]:
        at = f"{base()}/wikis/graph/{quote(vault, safe='')}"
        return {"graph": at, "panel": f"{at}/panel", "find": f"{at}/find"}

    def graph_section(vaults: dict[str, Any]) -> Any:
        tab = graph_tab()
        bar = [H2(tab)] if tab else [H2("Wikis"), views_switch("graph")]
        here = f"{base()}/graph" if tab else f"{base()}/wikis?view=graph"
        if len(vaults) != 1:
            choose = [Li(A(name, href=f"{base()}/focus?{query(vault=name, next=here)}"))
                      for name in vaults]
            return Section(Div(*bar, cls="bar"), P(
                f"The graph shows one {one} at a time. Pick one:" if choose else f"No {one} yet.", cls="muted"),
                Ul(*choose, cls="plain graph-choose") if choose else "")
        vault = next(iter(vaults))
        layer = external.graph(vault) if external is not None else None
        urls = graph_urls(vault)
        if layer is not None and layer.data:
            urls = {"graph": layer.data, "panel": layer.panel or urls["panel"], "find": layer.find or urls["find"]}
        find = Div(Input(type="search", id="graph-find", placeholder="Find in the graph…",
                         aria_label="Find in the graph", autocomplete="off", cls="filter"),
                   Ul(id="graph-picks", cls="graph-picks", hidden=True, aria_live="polite"), cls="graph-find")
        toggles = Div(
            Label(Input(type="checkbox", checked=True, data_layer_toggle="base"), "Your links"),
            Label(Input(type="checkbox", checked=True, data_layer_toggle="extra"), layer.label if layer else ""),
            id="graph-toggles", cls="graph-toggles", hidden=True,
        ) if layer is not None and layer.label else Div(id="graph-toggles", hidden=True)
        return Section(
            Link(rel="stylesheet", href=asset("graph.css")),
            Div(*bar, find, cls="bar"),
            Div(Div(Div(id="graph-summary", cls="graph-summary", aria_live="polite"),
                    Button("Back to the overview", type="button", data_reset="1", cls="link graph-reset"),
                    cls="graph-keyrow"),
                P(layer.note, cls="graph-note") if layer is not None and layer.note is not None else "",
                Div(Div(id="graph-key", cls="graph-key"), toggles, cls="graph-keyrow"),
                cls="graph-top"),
            Div(Div(Div(id="graph-canvas", cls="graph-canvas", role="img",
                        aria_label=f"The graph of {vault}. The list beside it has the same notes."),
                    P(id="graph-more", cls="graph-more"), cls="graph-stage"),
                Aside(Div(id="graph-panel-body"), id="graph-panel", cls="graph-panel", aria_label="Selected"),
                cls="graph-body"),
            Script(src=asset("graph.js"), defer=True),
            id="graph", cls="graph-tab" if tab else None, data_vault=vault, data_graph=urls["graph"], data_panel=urls["panel"], data_find=urls["find"],
            data_note=f"{base()}/wikis/note/{quote(vault, safe='')}?path=", data_layer=layer.label if layer else "",
            data_layer_key=layer.key if layer else "", data_layer_mark=layer.mark if layer else "",
            data_cyto=asset("vendor/cytoscape/cytoscape.min.js"),
            # the map's live physics: d3-force and what it needs, loaded in this order (each adds to `d3`)
            data_physics=" ".join(asset(f"vendor/{p}/{p}.min.js") for p in ("d3-dispatch", "d3-quadtree", "d3-timer", "d3-force")),
        )

    graphs: dict[str, tuple[float, NoteGraph]] = {}  # a vault's folder -> (when built, its graph)

    def note_graph(vault: str) -> NoteGraph | None:
        """The vault's graph, rebuilt at most every GRAPH_SECONDS: a panel opens without
        reading every note again. Keyed by folder, since two accounts' vaults can share a name."""
        if vault not in _vaults():
            return None
        with use_vault(vault):
            root, now = str(vault_root()), time.monotonic()
            for stale in [k for k, (at, _) in graphs.items() if now - at > GRAPH_SECONDS]:
                graphs.pop(stale, None)
            found = graphs.get(root)
            if found is None:
                found = graphs[root] = (now, NoteGraph(links.VaultIndex()))
            return found[1]

    @app.get("/wikis/graph/{vault}")
    def wiki_graph(vault: str, focus: str = "", near: str = "") -> Response:
        """The graph's JSON: the most connected notes, or ``focus`` and its neighbours."""
        found = note_graph(vault)
        if found is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(found.view(focus or None, near=_bounded(near, 30, 1, 60)))

    @app.get("/wikis/graph/{vault}/find")
    def wiki_graph_find(vault: str, q: str = "") -> Response:
        found = note_graph(vault)
        if found is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(found.find(q[:100]))

    @app.get("/wikis/graph/{vault}/panel")
    def wiki_graph_panel(vault: str, id: str = "") -> Any:  # noqa: A002 - the query's name
        """A note's panel: its links and backlinks, and Open note. Names are text, never HTML."""
        found = note_graph(vault)
        if found is None or id not in found.place:
            return Response("There's no such note in the graph.", status_code=404, media_type="text/plain")

        def items(paths: list[str]) -> Any:
            return Ul(*(Li(Button(found.node(p)["name"], type="button", data_focus=p, cls="link")) for p in paths),
                      cls="gp-list")

        out, into = found.out.get(id, []), found.into.get(id, [])
        node = found.node(id)
        folder = id.rsplit("/", 1)[0] if "/" in id else ""
        return HTMLResponse(to_xml(Div(
            Div(H3(node["name"]), Button("\u00d7", type="button", data_close="1", aria_label="Close", cls="gp-close"),
                cls="gp-head"),
            Div(Span("Note" + (f" \u00b7 {folder}" if folder else ""), cls="gp-kind"),
                A("Open note \u2192", href=note_url(vault, id), cls="go"), cls="gp-sub"),
            Div(Button("Show connections", type="button", data_expand=id, cls="link"), cls="gp-actions"),
            H4("Links to", Small(str(len(out)))) if out else "", items(out) if out else "",
            H4("Linked from", Small(str(len(into)))) if into else "", items(into) if into else "",
            P("No links to or from other notes yet.", cls="muted small") if not out and not into else "",
        )))

    @app.get("/wikis/dir/{vault}")
    def wiki_dir(session, vault: str, path: str = "") -> Any:
        found = _vaults().get(vault)
        node = stats.find_dir(stats.tree(found), path) if found else None
        if node is None:
            return Response(status_code=404)
        return tuple(dir_items(wiki_context(vault), node, lazy=True))

    @app.get("/wikis/search")
    def wiki_search(session, q: str = "") -> Any:
        vaults = in_scope()
        if not q.strip():
            return tuple(vault_tree(name, vault) for name, vault in vaults.items())
        results, total = [], 0
        for name, vault in vaults.items():
            found, n = stats.search_tree(stats.tree(vault), q)
            total += n
            ctx = wiki_context(name)
            if len(vaults) > 1 and found:
                results.append(Li(B(name), cls="small vault-label"))
            results.extend(file_item(ctx, f, show_dir=True) for f in found)
        if not total:
            return empty(f"No files match \u201c{q}\u201d.")
        shown = sum(1 for r in results if "f" in (r.attrs.get("class") or "").split())
        more = P(f"Showing {shown} of {total}.", cls="muted small") if total > shown else ""
        return Ul(*results, cls="results"), more

    # -- the note viewer: a note, rendered (render/), read-only ------------------------------

    def wiki_page(title: str, session, *content: Any, status: int = 200) -> Any:
        response = shell(title, "Wikis", session, Link(rel="stylesheet", href=asset("note.css")), *content)
        response.status_code = status
        return response

    def gone(session, heading: str, text: str, status: int = 404) -> Any:
        return wiki_page(heading, session, Section(
            Div(Div(A("Wikis", href=f"{base()}/wikis"), cls="crumbs"), cls="note-top"),
            Div(H1(heading, cls="note-title"), P(text, cls="muted"), cls="note-head"),
            cls="note-page"), status=status)

    def crumbs(vault: str, path: str) -> Any:
        parts: list[Any] = [A("Wikis", href=f"{base()}/wikis")]
        if len(_vaults()) > 1:
            parts += [Span("/", cls="sep"), Span(vault)]
        for folder in path.split("/")[:-1]:
            parts += [Span("/", cls="sep"), Span(folder)]
        return Div(*parts, cls="crumbs")

    def vault_context(vault: str, index: Any) -> Any:
        found = _vaults()[vault]
        return viewer.context(
            index, viewer.Files(stats.tree(found)), own_prefix=f"{base()}/",
            note_url=lambda p: note_url(vault, p), file_url=lambda p: file_url(vault, p),
            open_url=lambda n: open_url(vault, n), tag_url=lambda t: tag_url(vault, t),
        )

    @app.get("/wikis/note/{vault}")
    def wiki_note(req: Request, session, vault: str, path: str = "", done: str = "", redo: str = "", rv: str = "",
                  against: str = "", was: str = "") -> Any:
        """A note. With a change of Claude's waiting on it, it's also where that change is
        reviewed: Read (the note, changed blocks marked in the margin) or Changes (what
        changed, in place), and the review bar. With `against` (a save), it's compared with
        that save instead."""
        if vault not in _vaults():
            return gone(session, "Note not found", f"There's no such {one} here.")
        state = review_state(vault)
        save = find_save(vault, against) if against else None
        is_note = path.lower().endswith(".md")
        with use_vault(vault):
            located = viewer.locate(path) if is_note else None
        rel = located[0] if located else path
        pending = None if save is not None else state["by_path"].get(rel)
        toast = done_strip(done, session, rv or vault, redo, toast=True)
        if located is None:
            if pending is not None:
                return change_page(req, session, vault, pending, state, toast)
            if save is not None and is_note:
                return earlier_note_page(session, vault, rel, save, was, toast)
            return gone(session, "Note not found",
                        "It may have been moved or deleted. Notes change on every device, so try Wikis.")
        rel, target = located
        base_text: str | None = None
        blob: str | None = None
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return gone(session, "Note not found", "This note can't be read right now.")
        compared = False
        with use_vault(vault):
            if save is not None:
                base_text = review.text_at(save.commit, was or rel)
                compared = True
            elif pending is not None:
                diff = _safe(lambda: review.diff_of(pending), None)
                if diff is not None and not diff.binary and diff.after is not None:
                    base_text, text, compared = diff.before, diff.after, True
                    blob = _safe(lambda: review.blob_at_head(rel), None)
            index = links.VaultIndex()
            ctx = vault_context(vault, index)
            strict = viewer.strict_line_breaks()
            shown: marked.Views | None = None
            if compared:
                shown = marked.views(base_text, text, rel, ctx, strict_breaks=strict,
                                     undo_button=part_button if pending is not None and blob else None)
                note = shown.read
            else:
                note = render_note(text, rel, ctx, strict_breaks=strict)
            linked = viewer.backlinks(index, rel)
        github = gitstats.file_url(vault, rel)
        change = _safe(lambda: gitstats.last_changes(vault), {}).get(rel)
        meta: list[Any] = []
        if change:
            meta.append(Span(f"Changed {fmt.ago(change[0])}", title=fmt.when(change[0])))
            if change[1]:
                meta.append(Span("by Claude", cls="by-claude"))
        reads = stats.read_counts(log, time.time() - 30 * 86400).get((vault, rel))
        if reads:
            meta.append(Span(f"{plural(reads, 'read')} by Claude in 30 days"))
        actions = A(NotStr(GITHUB_MARK), "GitHub", href=github, cls="btn-gh", target="_blank", rel="noopener",
                    title="Open on GitHub") if github else ""
        extra = external.note_actions(vault, rel) if external is not None else None
        footer = external.note_footer(vault, rel) if external is not None else None
        history = A(icon("history"), "History", href=history_url(vault, rel), hx_get=history_url(vault, rel),
                    hx_target="#modal", hx_swap="innerHTML", cls="btn-hist") if state["on"] else ""
        view = "read" if req.cookies.get(VIEW_COOKIE) == "read" else "changes"
        article = dict(data_note="1", data_assets=f"{base()}/static/{assets.digest()}/",
                       data_open=f"{base()}/wikis/open/{quote(vault, safe='')}?{query(src=rel)}&name=")
        if shown is not None:
            switch = Div(Button("Read", type="button", data_view="read", aria_pressed=str(view == "read").lower(),
                                title="The note as it is (d)"),
                         Button("Changes", type="button", data_view="changes",
                                aria_pressed=str(view == "changes").lower(), title="What changed (d)"),
                         cls="view-switch", role="group", aria_label="Show")
            body: list[Any] = [
                Article(NotStr(shown.read.html), cls="note view-read", hidden=view != "read", **article),
                Article(NotStr(shown.changes.html), cls="note view-changes", hidden=view == "read", **article),
            ]
        else:
            switch = ""
            body = [Article(NotStr(note.html), cls="note", **article)]
        properties: Any = NotStr(note.properties) if note.properties else ""
        if note.properties and shown is not None and shown.properties_changed:
            properties = Div(properties, cls="props-chg", data_chg="edit", title="The properties changed")
        here = note_url(vault, rel)
        page = [
            Section(
                Div(crumbs(vault, rel), Div(extra or "", switch, history, actions, cls="note-actions"), cls="note-top"),
                Div(H1(note.title, cls="note-title"), Div(*meta, cls="note-meta") if meta else "", cls="note-head"),
                properties,
                P("This note is over 1 MB, so it's shown as plain text.", cls="muted small big-note")
                if note.plain else "",
                # note.js reads these: where its files are, and how a diagram opens a note by name.
                *body,
                Form(*hidden(session, path=rel, blob=blob, next=here), method="post", id="part-form", hidden=True,
                     action=f"{base()}/wikis/undo-part/{quote(vault, safe='')}") if blob else "",
                cls="note-page" + (" reviewing" if shown is not None else ""),
            ),
        ]
        if footer is not None:
            page.append(footer)
        if linked:
            items = [Li(A(p.rsplit("/", 1)[-1][:-3], href=note_url(vault, p)),
                        Span(p.rsplit("/", 1)[0], cls="dir") if "/" in p else "") for p in linked]
            page.append(Section(Div(H2("Linked from", Small(plural(len(linked), "note"))), Ul(*items),
                                    cls="linked")))
        if pending is not None:
            page.append(review_float(session, vault, pending, state, describe(pending, shown)))
        elif save is not None:
            page.append(compare_float(session, vault, rel, save, base_text is not None, was))
        page += [toast, NotStr(ICONS), Div(id="modal"), Script(src=asset("note.js"), defer=True),
                 Script(src=asset("dash.js"), defer=True)]
        return wiki_page(note.title, session, *page)

    def part_button(hunks: str) -> str:
        """Undo for one changed block, in the margin of the Changes view. It submits the
        page's hidden part-form (a form can't sit inside a paragraph)."""
        return (f'<button type="submit" form="part-form" name="hunks" value="{hunks}" class="blk-undo" '
                f'title="Undo this part" aria-label="Undo this part">↺</button>')

    def describe(change: review.Change, shown: marked.Views | None) -> str:
        """What changed, in a few words, when Claude didn't say."""
        if change.kind == "new":
            return "A new note"
        if change.kind == "deleted":
            return "Deleted this note"
        n = len(shown.hunks) if shown is not None else 0
        if change.kind == "moved" and not n:
            return "Moved it; the text is the same"
        return f"Changed it in {plural(n, 'place')}" if n else ""

    def change_page(req: Request, session, vault: str, change: review.Change, state: dict[str, Any],
                    toast: Any) -> Any:
        """The review page of a change that isn't a note to read: a deleted note (shown as
        it was), or another kind of file (an image, a PDF, a canvas)."""
        name, _ = short_name(change.path)

        def load() -> review.Diff:
            with use_vault(vault):
                return review.diff_of(change)

        diff = _safe(load, None)
        body: list[Any] = []
        if diff is None:
            body.append(P("This change can't be shown.", cls="muted"))
        elif change.kind == "deleted" and change.path.lower().endswith(".md") and diff.before is not None:
            with use_vault(vault):
                ctx = vault_context(vault, links.VaultIndex())
                old = render_note(diff.before, change.path, ctx, strict_breaks=viewer.strict_line_breaks())
            body += [P("Claude deleted this note. This is how it was. Keep lets it go; Undo brings it back on every "
                       "device.", cls="muted lead"),
                     Article(NotStr(old.html), cls="note deleted-note", data_note="1",
                             data_assets=f"{base()}/static/{assets.digest()}/",
                             data_open=f"{base()}/wikis/open/{quote(vault, safe='')}?{query(src=change.path)}&name=")]
        elif change.kind != "deleted" and viewer.INLINE_TYPES.get(change.path.rsplit(".", 1)[-1].lower(), "") \
                .startswith("image/"):
            body.append(Div(NotStr(f'<img src="{html_escape(file_url(vault, change.path))}" alt="" '
                                   f'class="changed-image">'), cls="changed-file"))
        else:
            body.append(diff_view(diff.before, diff.after, diff.binary))
        history = A(icon("history"), "History", href=history_url(vault, change.path),
                    hx_get=history_url(vault, change.path), hx_target="#modal", hx_swap="innerHTML", cls="btn-hist")
        return wiki_page(name, session, Section(
            Div(crumbs(vault, change.path), Div(history, cls="note-actions"), cls="note-top"),
            Div(H1(name, cls="note-title"), Div(Span(change.path), cls="note-meta"), cls="note-head"),
            *body, cls="note-page reviewing"),
            review_float(session, vault, change, state, describe(change, None)),
            toast, NotStr(ICONS), Div(id="modal"), Script(src=asset("note.js"), defer=True),
            Script(src=asset("dash.js"), defer=True))

    def earlier_note_page(session, vault: str, path: str, save: review.Save, was: str, toast: Any) -> Any:
        """A note that's gone now, as it was at a save."""
        def load() -> str | None:
            with use_vault(vault):
                return review.text_at(save.commit, was or path)

        text = _safe(load, None)
        if text is None:
            return gone(session, "Note not found", "It isn't in your knowledge base now, nor in that save.")
        with use_vault(vault):
            ctx = vault_context(vault, links.VaultIndex())
            note = render_note(text, path, ctx, strict_breaks=viewer.strict_line_breaks())
        return wiki_page(note.title, session, Section(
            Div(crumbs(vault, path), cls="note-top"),
            Div(H1(note.title, cls="note-title"), Div(Span("Not here now: this is how it was in the save"),
                                                     cls="note-meta"), cls="note-head"),
            Article(NotStr(note.html), cls="note deleted-note", data_note="1",
                    data_assets=f"{base()}/static/{assets.digest()}/",
                    data_open=f"{base()}/wikis/open/{quote(vault, safe='')}?{query(src=path)}&name="),
            cls="note-page reviewing"),
            compare_float(session, vault, path, save, True, was), toast, Script(src=asset("note.js"), defer=True),
            Script(src=asset("dash.js"), defer=True))

    @app.get("/wikis/file/{vault}")
    def wiki_file(session, vault: str, path: str = "") -> Any:
        """A file from the vault: an image is shown, anything else downloads."""
        if vault not in _vaults():
            return Response("Not found", status_code=404)
        with use_vault(vault):
            located = viewer.locate(path)
        if located is None:
            return Response("Not found", status_code=404)
        rel, target = located
        kind = viewer.INLINE_TYPES.get(rel.rsplit(".", 1)[-1].lower() if "." in rel else "")
        if kind:
            return FileResponse(target, media_type=kind, headers={
                "content-disposition": "inline",
                "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
            })
        return FileResponse(target, media_type="application/octet-stream", filename=target.name)

    @app.get("/wikis/open/{vault}")
    def wiki_open(session, vault: str, name: str = "", src: str = "") -> Any:
        """A link by name (from a diagram, or to a note that doesn't exist yet)."""
        if vault not in _vaults() or not name.strip():
            return gone(session, "Note not found", "There's no such note here.")
        with use_vault(vault):
            index = links.VaultIndex()
            found = index.resolve(name, from_note=src or None)
        if found:
            return RedirectResponse(note_url(vault, found), status_code=303)
        return gone(session, f"No note called “{name}” yet",
                    "Something links to it, but it doesn't exist. In Obsidian, clicking the link creates it.")

    @app.get("/wikis/tag/{vault}")
    def wiki_tag(session, vault: str, tag: str = "") -> Any:
        """The notes with a tag (nested tags included, as in Obsidian)."""
        tag = tag.strip().lstrip("#")
        if vault not in _vaults() or not tag:
            return gone(session, "Tag not found", "There's no such tag here.")
        with use_vault(vault):
            found = sorted(links.notes_with_tag(tag), key=str.casefold)
        items = [Li(A(p.rsplit("/", 1)[-1][:-3], href=note_url(vault, p)),
                    Span(p.rsplit("/", 1)[0], cls="dir") if "/" in p else "") for p in found]
        return wiki_page(f"#{tag}", session, Section(
            Div(crumbs(vault, ""), cls="note-top"),
            Div(H1(f"#{tag}", cls="note-title"), Div(Span(plural(len(found), "note")), cls="note-meta"),
                cls="note-head"),
            Div(Ul(*items), cls="linked tagged") if items else P("No notes have this tag.", cls="muted"),
            cls="note-page"))

    # -- review: an agent's changes waiting, Save State, undo, restore, history (review.py) ----------
    #
    # A change of Claude's is reviewed on the note's own page (wiki_note): the note as it is,
    # or what changed in it, and a bar at the bottom to step through every change waiting,
    # keep it or undo it. The tree colours what's waiting: new green, edited amber, deleted
    # red, moved blue. Save State keeps everything and makes a restore point; Saves lists
    # them, and each save compares with now and restores a note or everything.

    def history_url(vault: str, path: str) -> str:
        return f"{base()}/wikis/history/{quote(vault, safe='')}?{query(path=path)}"

    def version_url(vault: str, path: str, sha: str) -> str:
        return f"{base()}/wikis/version/{quote(vault, safe='')}?{query(path=path, sha=sha)}"

    def save_url(vault: str, tag: str) -> str:
        return f"{base()}/wikis/saves/{quote(vault, safe='')}?{query(tag=tag)}"

    def review_state(name: str) -> dict[str, Any]:
        """One vault's changes waiting for review: the list, by path, the agent's latest
        commit to each ("about"), and per folder (count, colour class: see folder_tints).
        Off ("on": False) for a vault without git sync."""
        def load() -> tuple[bool, list[review.Change], dict[str, review.About]]:
            with use_vault(name):
                if not review.available():
                    return False, [], {}
                found = review.changes()
                return True, found, review.about(found)

        on, found, about = _safe(load, (False, [], {}))
        return {"on": on, "changes": found, "by_path": {c.path: c for c in found}, "folders": folder_tints(found),
                "about": about}

    def review_queue() -> list[tuple[str, review.Change, review.About | None]]:
        """Every change waiting, in every knowledge base here: the newest first."""
        items: list[tuple[str, review.Change, review.About | None]] = []
        for name in in_scope():
            s = review_state(name)
            items += [(name, c, s["about"].get(c.path)) for c in s["changes"]]
        items.sort(key=lambda x: (-(x[2].ts if x[2] else 0.0), x[0], x[1].path.casefold()))
        return items

    def group_of(queue: list[tuple[str, review.Change, review.About | None]], vault: str,
                 path: str) -> list[review.Change]:
        """The changes Claude made together with this one (one conversation, most likely):
        in the same knowledge base, each within GROUP_GAP of the next."""
        groups: list[list[review.Change]] = []
        last: float | None = None
        for v, c, a in queue:
            if v != vault:
                continue
            if not groups or a is None or last is None or last - a.ts > GROUP_GAP:
                groups.append([])
            groups[-1].append(c)
            last = a.ts if a else None
        return next((g for g in groups if any(c.path == path for c in g)), [])

    def next_url(queue: list[tuple[str, review.Change, review.About | None]], at: int | None,
                 done: set[tuple[str, str]]) -> str:
        """Where to go once the changes in `done` are dealt with: the next one waiting after
        position `at`, else the one before, else Wikis."""
        start = -1 if at is None else at
        order = list(range(start + 1, len(queue))) + list(range(start - 1, -1, -1))
        for i in order:
            v, c, _ = queue[i]
            if (v, c.path) not in done:
                return note_url(v, c.path)
        return f"{base()}/wikis"

    def csrf_value(session) -> str:
        return (external.csrf() if external is not None else session.get("csrf")) or ""

    async def checked_form(request: Request, session) -> Any:
        """The posted form, or None when its CSRF token is wrong."""
        form = await request.form()
        token = csrf_value(session)
        if not token or not secrets.compare_digest(str(form.get("csrf", "")), token):
            return None
        return form

    def hidden(session, **values: str | None) -> list[Any]:
        return [Input(type="hidden", name="csrf", value=csrf_value(session)),
                *[Input(type="hidden", name=k, value=v) for k, v in values.items() if v is not None]]

    def record(session, vault: str, tool: str, path: str | None = None, sha: str | None = None,
               sync_status: str | None = None) -> None:
        """Note a review action in the activity log (kind "review"; no timing, no client)."""
        try:
            log.record(Event(ts=time.time(), tool=tool, kind="review", ok=True, vault=vault, path=path,
                             user=current_user(session), commit_sha=sha, sync=sync_status))
        except Exception:  # noqa: BLE001 - the log never blocks an action
            pass

    def back(form: Any, default: str, done: str, **extra: str) -> RedirectResponse:
        target = safe_next(str(form.get("next", "")), default)
        joiner = "&" if "?" in target else "?"
        params = urlencode({"done": done, **extra})
        return RedirectResponse(f"{target}{joiner}{params}", status_code=303)

    def failed(session, text: str, status: int = 409) -> Any:
        return wiki_page("That didn't work", session, Section(
            Div(Div(A("Wikis", href=f"{base()}/wikis"), cls="crumbs"), cls="note-top"),
            Div(H1("That didn't work", cls="note-title"), P(text, cls="muted"), cls="note-head"),
            cls="note-page"), status=status)

    def done_strip(code: str, session: Any = None, vault: str = "", redo: str = "", toast: bool = False) -> Any:
        """What an action did. After an undo, with a Redo button."""
        text = DONE.get(code)
        if not text:
            return ""
        again: Any = ""
        if redo and session is not None and vault in in_scope() and SHA_RE.match(redo):
            again = Form(*hidden(session, vault=vault, sha=redo), Button("Redo", cls="link"), method="post",
                         action=f"{base()}/wikis/redo", cls="inline")
        kind = "warn" if code in ("push", "gone") else "ok"
        return Div(Span(text), again, cls=f"strip {kind}" + (" toast" if toast else ""), role="status")

    def save_button(session, here: str) -> Any:
        """Save State, in one click: every change kept, and a restore point named by its time."""
        return Form(*hidden(session, next=here),
                    Button("Save State", cls="btn", title="Keep every change and make a restore point"),
                    method="post", action=f"{base()}/wikis/save", cls="inline")

    def latest_save(names: list[str]) -> review.Save | None:
        found: list[review.Save] = []
        for name in names:
            def load(name: str = name) -> list[review.Save]:
                with use_vault(name):
                    return review.saves()[:1]
            found += _safe(load, [])
        return max(found, key=lambda s: s.ts, default=None)

    def review_bar(session, states: dict[str, dict[str, Any]], here: str) -> Any:
        on = [name for name, s in states.items() if s["on"]]
        if not on:
            return ""
        saves_link = A("Saves", href=f"{base()}/wikis/saves", cls="btn")
        queue = review_queue()
        if queue:
            v, c, _ = queue[0]
            return Div(Span(B(plural(len(queue), "change")), " from Claude to review", cls="grow"),
                       A("Review →", href=note_url(v, c.path), cls="btn primary"), save_button(session, here),
                       saves_link, cls="review-bar pending")
        last = latest_save(on)
        text = "All changes reviewed" + (f" · saved {fmt.ago(last.ts)} ({last.name})" if last else "")
        return Div(Span(text, cls="grow muted"), save_button(session, here), saves_link, cls="review-bar")

    def keep_form(session, vault: str, items: list[review.Change], after: str, label: str,
                  form_id: str | None = None, primary: bool = True) -> Any:
        return Form(*hidden(session, vault=vault, next=after),
                    *[Input(type="hidden", name="path", value=p) for c in items for p in c.paths],
                    Button(label, cls="primary" if primary else "btn",
                           title="Keep: it's reviewed (y)" if form_id else "Keep all of these"),
                    method="post", action=f"{base()}/wikis/accept", cls="inline", id=form_id)

    def undo_form(session, vault: str, items: list[review.Change], after: str, label: str,
                  form_id: str | None = None) -> Any:
        if len(items) == 1:
            tip = {"new": "Delete this new note", "deleted": "Bring the note back",
                   "moved": "Move it back"}.get(items[0].kind, "Put the note back as it was")
            tip = f"{tip}, everywhere (u)"
        else:
            tip = "Put all of these back as they were, everywhere"
        return Form(*hidden(session, vault=vault, next=after),
                    *[Input(type="hidden", name="path", value=c.path) for c in items],
                    Button(label, cls="btn", title=tip),
                    method="post", action=f"{base()}/wikis/undo", cls="inline", id=form_id)

    def review_float(session, vault: str, change: review.Change, state: dict[str, Any], fallback: str) -> Any:
        """The bar at the bottom of a change's page: where it is among the changes waiting,
        what Claude did and said, and Undo / Keep (also for the changes made with it)."""
        queue = review_queue()
        at = next((i for i, (v, c, _) in enumerate(queue) if v == vault and c.path == change.path), None)
        about = state["about"].get(change.path)
        prev_item = queue[at - 1] if at else None
        next_item = queue[at + 1] if at is not None and at + 1 < len(queue) else None
        after = next_url(queue, at, {(vault, change.path)})

        def step(item: Any, sign: str, label: str, key: str) -> Any:
            if item is None:
                return Span(sign, cls="step off", aria_hidden="true")
            return A(sign, href=note_url(item[0], item[1].path), cls="step", id=key, aria_label=label,
                     title=f"{label} ({'k' if key == 'prev-change' else 'j'})")

        nav = Div(step(prev_item, "‹", "Previous change", "prev-change"),
                  Span(f"{at + 1} of {len(queue)}" if at is not None else "", cls="pos"),
                  step(next_item, "›", "Next change", "next-change"), cls="nav")
        words = {"new": "Added", "deleted": "Deleted", "moved": "Moved"}.get(change.kind, "Edited")
        said = about.summary if about and about.summary else ""
        info = Div(
            Div(Span(cls=f"dot {tint(change.kind)}"), B(f"{words} by Claude"),
                Span(f" from {change.old_path}", cls="muted") if change.old_path else "",
                Span(f" · {fmt.ago(about.ts)}", cls="muted", title=fmt.when(about.ts)) if about else "", cls="what"),
            Div(f"“{said}”" if said else fallback, cls="said" if said else "said muted") if said or fallback else "",
            cls="info")
        acts = Div(undo_form(session, vault, [change], after, "Undo", "undo-form"),
                   keep_form(session, vault, [change], after, "Keep", "keep-form"), cls="acts")
        group = group_of(queue, vault, change.path)
        together: Any = ""
        if len(group) > 1:
            done = {(vault, c.path) for c in group}
            after_all = next_url(queue, at, done)
            together = Div(Span(f"Changed together with {plural(len(group) - 1, 'other note')}", cls="grow"),
                           undo_form(session, vault, group, after_all, f"Undo all {len(group)}"),
                           keep_form(session, vault, group, after_all, f"Keep all {len(group)}", primary=False),
                           cls="together")
        return Div(Div(Div(nav, info, acts, cls="float-main"), together, cls="float-card"),
                   cls="review-float", role="region", aria_label="Review")

    def compare_float(session, vault: str, path: str, save: review.Save, existed: bool, was: str) -> Any:
        """The bar of a note compared with a save: restore the note as it was then."""
        restore = Form(*hidden(session, path=path, sha=save.commit, source=was or path, next=note_url(vault, path)),
                       Button("Restore this note", cls="primary", title="Put it back as it was in the save, "
                                                                        "everywhere"),
                       method="post", action=f"{base()}/wikis/restore-version/{quote(vault, safe='')}",
                       cls="inline") if existed else Span("It wasn't in the save.", cls="muted small")
        return Div(Div(Div(
            Div(Div(B("Compared with the save"), Span(f" “{save.name}”"), cls="what"),
                Div(f"Saved {fmt.when(save.ts)}", cls="said muted"), cls="info"),
            Div(A("Back to the save", href=save_url(vault, save.tag), cls="btn"), restore, cls="acts"),
            cls="float-main"), cls="float-card"), cls="review-float compare", role="region", aria_label="Compare")

    def short_name(path: str) -> tuple[str, str]:
        name = path.rsplit("/", 1)[-1]
        return (name[:-3] if name.lower().endswith(".md") else name), (path.rsplit("/", 1)[0] if "/" in path else "")

    @app.get("/wikis/changes")
    def changes_start(session) -> Any:
        """Start reviewing: the newest change waiting (the old Review page's address)."""
        queue = review_queue()
        if not queue:
            return RedirectResponse(f"{base()}/wikis?done=clear", status_code=303)
        v, c, _ = queue[0]
        return RedirectResponse(note_url(v, c.path), status_code=303)

    def pick_vault(name: str) -> str | None:
        return name if name in in_scope() else None

    @app.post("/wikis/accept")
    async def accept_post(request: Request, session) -> Any:
        form = await checked_form(request, session)
        if form is None:
            return Response("Invalid request", status_code=403)
        vault = pick_vault(str(form.get("vault", "")))
        if vault is None:
            return failed(session, f"There's no such {one} here.", 404)
        wanted = {str(p) for p in form.getlist("path")}
        try:
            with use_vault(vault):
                known = {p for c in review.changes() for p in c.paths}
                paths = [p for p in wanted if p in known]
                error = review.accept(paths) if paths else None
        except VaultError as exc:
            return failed(session, str(exc))
        for p in paths:
            record(session, vault, "accept_change", p)
        return back(form, f"{base()}/wikis", "push" if error else "accepted" if review_queue() else "reviewed")

    @app.post("/wikis/undo")
    async def undo_post(request: Request, session) -> Any:
        form = await checked_form(request, session)
        if form is None:
            return Response("Invalid request", status_code=403)
        vault = pick_vault(str(form.get("vault", "")))
        if vault is None:
            return failed(session, f"There's no such {one} here.", 404)
        wanted = list(dict.fromkeys(str(p) for p in form.getlist("path")))
        try:
            with use_vault(vault):
                waiting = {c.path: c for c in review.changes()}
                items = [waiting[p] for p in wanted if p in waiting]
                if not items:
                    return back(form, f"{base()}/wikis", "gone")
                status = review.undo(items)
                sha = sync.head() or ""
        except VaultError as exc:
            return failed(session, f"The undo didn't go through: {exc}")
        for c in items:
            record(session, vault, "undo_change", c.old_path or c.path, sha, status)
        return back(form, f"{base()}/wikis", "undone", redo=sha, rv=vault)

    @app.post("/wikis/undo-part/{vault}")
    async def undo_part_post(request: Request, session, vault: str) -> Any:
        form = await checked_form(request, session)
        if form is None:
            return Response("Invalid request", status_code=403)
        if pick_vault(vault) is None:
            return failed(session, f"There's no such {one} here.", 404)
        path, blob = str(form.get("path", "")), str(form.get("blob", ""))
        which = {int(n) for n in str(form.get("hunks", "")).split(",") if n.isdigit()}
        if not which:
            return back(form, note_url(vault, path), "gone")
        try:
            with use_vault(vault):
                status = review.undo_part(path, blob, which)
                sha = sync.head() or ""
        except VaultError as exc:
            return failed(session, f"The undo didn't go through: {exc}")
        record(session, vault, "undo_part", path, sha, status)
        return back(form, note_url(vault, path), "undone", redo=sha, rv=vault)

    @app.post("/wikis/redo")
    async def redo_post(request: Request, session) -> Any:
        form = await checked_form(request, session)
        if form is None:
            return Response("Invalid request", status_code=403)
        vault = pick_vault(str(form.get("vault", "")))
        if vault is None:
            return failed(session, f"There's no such {one} here.", 404)
        try:
            with use_vault(vault):
                status, paths = review.redo(str(form.get("sha", "")))
                sha = sync.head()
        except VaultError as exc:
            return failed(session, f"The redo didn't go through: {exc}")
        record(session, vault, "redo_change", paths[0] if paths else None, sha, status)
        target = note_url(vault, paths[0]) if paths else f"{base()}/wikis"
        return RedirectResponse(f"{target}{'&' if '?' in target else '?'}done=redone", status_code=303)

    @app.post("/wikis/save")
    async def save_post(request: Request, session) -> Any:
        form = await checked_form(request, session)
        if form is None:
            return Response("Invalid request", status_code=403)
        only = str(form.get("vault", ""))
        names = [only] if only in in_scope() else list(in_scope())
        name = " ".join(str(form.get("name", "")).split()) or f"Saved {fmt.when(time.time())}"
        pushed = True
        try:
            for vault in names:
                with use_vault(vault):
                    if not review.available():
                        continue
                    save, error = review.save_state(name)
                pushed = pushed and error is None
                record(session, vault, "save_state", None, save.commit)
        except VaultError as exc:
            return failed(session, str(exc))
        return back(form, f"{base()}/wikis", "saved" if pushed else "push")

    @app.get("/wikis/saves")
    def saves_page(session, done: str = "") -> Any:
        sections = []
        vaults = in_scope()
        for name in vaults:
            def load(name: str = name) -> tuple[bool, list[review.Save]]:
                with use_vault(name):
                    return (True, review.saves()) if review.available() else (False, [])

            on, found = _safe(load, (False, []))
            if not on:
                continue
            rows = []
            for s in found:
                def since(s: review.Save = s, name: str = name) -> int:
                    with use_vault(name):
                        return review.changed_since(s)

                n = _safe(since, 0)
                rows.append(Tr(Td(A(s.name, href=save_url(name, s.tag))),
                               Td(Span(fmt.short(s.ts), title=fmt.when(s.ts)), cls="when"),
                               Td(plural(n, "note") if n else "none", cls="num"),
                               Td(A("Open", href=save_url(name, s.tag)), cls="num")))
            table = Div(Table(Thead(Tr(Th("Save"), Th("When"), Th("Changed since", cls="num"), Th(""))),
                              Tbody(*rows)), cls="scroll") if rows else \
                empty("No saves yet. Save State makes one: every change kept, and a moment you can come back to.")
            title = H2("Saves", Small(name)) if len(vaults) > 1 else H2("Saves")
            named = Form(*hidden(session, next=f"{base()}/wikis/saves", vault=name),
                         Input(type="text", name="name", placeholder="Name it (optional)", maxlength="120",
                               aria_label="Name of the save", autocomplete="off"),
                         Button("Save State", cls="primary"), method="post", action=f"{base()}/wikis/save",
                         cls="save-named")
            sections.append(Section(Div(title, named, cls="bar"), table))
        if not sections:
            sections.append(Section(H2("Saves"), empty(f"Saves need git sync, and this {one} has no git remote.")))
        return shell("Saves", "Wikis", session, done_strip(done), *sections)

    def find_save(vault: str, tag: str) -> review.Save | None:
        def load() -> review.Save | None:
            with use_vault(vault):
                return review.find_save(tag)

        return _safe(load, None) if vault in in_scope() else None

    @app.get("/wikis/saves/{vault}")
    def save_page(session, vault: str, tag: str = "", done: str = "") -> Any:
        """One save: every note that's different now (compare each, restore each), and
        Restore everything."""
        save = find_save(vault, tag)
        if save is None:
            return gone(session, "Save not found", "It may have been removed.")

        def load() -> list[review.Change]:
            with use_vault(vault):
                return review.since(save)

        found = _safe(load, [])
        items = []
        words = {"new": "Added since", "deleted": "Deleted since", "moved": "Moved since"}
        for c in found:
            nm, folder = short_name(c.path)
            params = {"path": c.path, "against": save.tag, **({"was": c.old_path} if c.old_path else {})}
            compare = f"{base()}/wikis/note/{quote(vault, safe='')}?{query(**params)}"
            restore: Any = ""
            if c.kind in ("changed", "deleted"):
                restore = Form(*hidden(session, path=c.path, sha=save.commit, source=c.path,
                                       next=save_url(vault, save.tag)),
                               Button("Restore", cls="link", title="Put this note back as it was in the save"),
                               method="post", action=f"{base()}/wikis/restore-version/{quote(vault, safe='')}",
                               cls="inline")
            label = [icon("note" if c.path.lower().endswith(".md") else "file"), Span(nm, cls="nm")]
            if folder:
                label.append(Span(folder, cls="dir"))
            items.append(Li(A(*label, href=compare, cls="file", title=f"{c.path}: {words.get(c.kind, 'Edited since')}"
                                                                     " the save. Compare"),
                            Span(words.get(c.kind, "Edited since"), cls="meta small"),
                            restore, cls=f"f {tint(c.kind)}" + (" gone" if c.kind == "deleted" else "")))
        listing = Div(Ul(*items), cls="tree since") if items else \
            empty("Nothing has changed since this save.")
        restore_all = Form(*hidden(session, tag=save.tag), Button("Restore everything", cls="primary"),
                           method="post", action=f"{base()}/wikis/saves/{quote(vault, safe='')}/restore",
                           cls="inline") if items else ""
        return wiki_page(save.name, session, NotStr(ICONS), Section(
            Div(Div(A("Saves", href=f"{base()}/wikis/saves"), cls="crumbs"), cls="note-top"),
            done_strip(done),
            Div(H1(save.name, cls="note-title"), Div(Span(f"Saved {fmt.when(save.ts)}"), cls="note-meta"),
                cls="note-head"),
            Div(Span(B(plural(len(found), "note")), " different now" if found else "", cls="grow"), restore_all,
                cls="review-bar"),
            P("Restoring adds one new change, which your devices pull like any other. Nothing is lost: how things "
              "are right now is saved first, so you can come back to it.", cls="muted small lead") if found else "",
            listing, cls="note-page"))

    @app.get("/wikis/saves/{vault}/restore")
    def restore_confirm(session, vault: str, tag: str = "") -> Any:
        """The old confirmation page's address: the save's own page now."""
        return RedirectResponse(save_url(vault, tag), status_code=303)

    @app.post("/wikis/saves/{vault}/restore")
    async def restore_post(request: Request, session, vault: str) -> Any:
        form = await checked_form(request, session)
        if form is None:
            return Response("Invalid request", status_code=403)
        save = find_save(vault, str(form.get("tag", "")))
        if save is None:
            return failed(session, "That save can't be found.", 404)
        try:
            with use_vault(vault):
                status, _ = review.restore_save(save)
                sha = sync.head()
        except VaultError as exc:
            return failed(session, f"The restore didn't go through: {exc}")
        record(session, vault, "restore_save", None, sha, status)
        return RedirectResponse(f"{base()}/wikis/saves?done=restored", status_code=303)

    def history_items(session, vault: str, path: str, versions: list[review.Version], saves: list[review.Save],
                      skip: int, more: bool) -> list[Any]:
        items: list[Any] = []
        pending_saves = sorted(saves, key=lambda s: -s.ts)
        for n, v in enumerate(versions):
            while pending_saves and pending_saves[0].ts >= v.ts:
                s = pending_saves.pop(0)
                items.append(Li(Span("Saved", cls="save-word"), f" · {s.name} · ", Span(fmt.short(s.ts), cls="when"),
                                cls="h-save"))
            label, tip = who(v)
            status = f"Moved from {v.old_path}" if v.status == "R" else STATUS_WORDS.get(v.status, "Changed")
            counts = Span(Span(f"+{v.added}", cls="add"), " ", Span(f"−{v.removed}", cls="del"), cls="counts") \
                if v.added is not None and (v.added or v.removed) else ""
            target = f"d-{v.sha[:12]}"
            actions: list[Any] = [Button("Show changes", cls="link", hx_get=f"{base()}/wikis/history/"
                                         f"{quote(vault, safe='')}/diff?{query(path=v.path, sha=v.sha)}",
                                         hx_target=f"#{target}", hx_swap="innerHTML")]
            if v.new_blob:
                actions.append(A("View this version", href=version_url(vault, v.path, v.sha)))
                if n or skip:  # the newest is the note as it is
                    actions.append(Form(*hidden(session, path=path, sha=v.sha, source=v.path,
                                                next=note_url(vault, path)),
                                        Button("Restore this version", cls="link"), method="post",
                                        action=f"{base()}/wikis/restore-version/{quote(vault, safe='')}",
                                        cls="inline"))
            items.append(Li(
                Div(Span(label, cls="who ai" if v.agent else "who", title=tip),
                    Span(fmt.short(v.ts), title=fmt.when(v.ts), cls="when"), Span(status), counts,
                    Span("Not reviewed", cls="mark") if not v.reviewed else "", cls="h-head"),
                Div(*actions, cls="h-actions"), Div(id=target, cls="h-diff"), cls="h-item"))
        if more:
            url = f"{history_url(vault, path)}&{query(skip=str(skip + len(versions)))}"
            items.append(Li(Button("Older changes", cls="link", hx_get=url, hx_target="closest li",
                                   hx_swap="outerHTML"), cls="h-more"))
        return items

    @app.get("/wikis/history/{vault}")
    def history_window(req: Request, session, vault: str, path: str = "", skip: int = 0) -> Any:
        if vault not in in_scope() or not path:
            return gone(session, "Note not found", "There's no such note here.")
        skip = max(skip, 0)

        def load() -> tuple[list[review.Version], bool, list[review.Save]]:
            with use_vault(vault):
                versions, more = review.history(path, skip)
                return versions, more, review.saves()

        versions, more, saves = _safe(load, ([], False, []))
        items = history_items(session, vault, path, versions, saves, skip, more)
        if skip:
            return tuple(items)
        listing = Ul(*items, cls="history") if items else empty("No history yet: this note hasn't been committed.")
        if req.headers.get("hx-request"):
            return Dialog(
                Div(Div(H2("History"), Div(path, cls="path")),
                    Form(Button("Close", cls="btn", autofocus=True), method="dialog"), cls="modal-head"),
                Div(listing, cls="modal-body"),
                cls="modal", aria_label=f"History of {path}")
        return wiki_page(f"History · {path}", session, Section(
            Div(crumbs(vault, path), cls="note-top"),
            Div(H1("History", cls="note-title"), Div(Span(path), cls="note-meta"), cls="note-head"),
            listing, cls="note-page"))

    @app.get("/wikis/history/{vault}/diff")
    def history_diff(session, vault: str, path: str = "", sha: str = "") -> Any:
        if vault not in in_scope():
            return Response(status_code=404)

        def load() -> review.Diff | None:
            with use_vault(vault):
                return review.version_diff(sha, path)

        diff = _safe(load, None)
        if diff is None:
            return P("This change can't be shown.", cls="muted small")
        return diff_view(diff.before, diff.after, diff.binary)

    @app.get("/wikis/version/{vault}")
    def version_page(session, vault: str, path: str = "", sha: str = "") -> Any:
        if vault not in in_scope():
            return gone(session, "Note not found", f"There's no such {one} here.")

        def load() -> tuple[str | None, Any]:
            with use_vault(vault):
                return review.text_at(sha, path), review.version_of(sha)

        text, info = _safe(load, (None, None))
        if text is None or info is None:
            return gone(session, "Version not found", "That version of the note can't be found.")
        with use_vault(vault):
            index = links.VaultIndex()
            ctx = vault_context(vault, index)
            note = render_note(text, path, ctx, strict_breaks=viewer.strict_line_breaks())
        ts, author, agent = info
        banner = Div(
            Span(f"This is how the note was on {fmt.when(ts)}, after a change by {'Claude' if agent else 'you'}.",
                 cls="grow"),
            Form(*hidden(session, path=path, sha=sha, source=path, next=note_url(vault, path)),
                 Button("Restore this version", cls="primary"), method="post",
                 action=f"{base()}/wikis/restore-version/{quote(vault, safe='')}", cls="inline"),
            A("Back to the note", href=note_url(vault, path), cls="btn"),
            cls="review-bar note-review")
        return wiki_page(f"{note.title} (earlier version)", session, Section(
            Div(crumbs(vault, path), cls="note-top"), banner,
            Div(H1(note.title, cls="note-title"), cls="note-head"),
            NotStr(note.properties) if note.properties else "",
            Article(NotStr(note.html), cls="note", data_note="1", data_assets=f"{base()}/static/{assets.digest()}/",
                    data_open=f"{base()}/wikis/open/{quote(vault, safe='')}?{query(src=path)}&name="),
            cls="note-page"), Script(src=asset("note.js"), defer=True))

    @app.post("/wikis/restore-version/{vault}")
    async def restore_version_post(request: Request, session, vault: str) -> Any:
        form = await checked_form(request, session)
        if form is None:
            return Response("Invalid request", status_code=403)
        if vault not in in_scope():
            return failed(session, f"There's no such {one} here.", 404)
        path, sha = str(form.get("path", "")), str(form.get("sha", ""))
        source = str(form.get("source", "")) or path
        try:
            with use_vault(vault):
                status = review.restore_version(path, sha, source)
                head = sync.head()
        except VaultError as exc:
            return failed(session, f"The restore didn't go through: {exc}")
        record(session, vault, "restore_version", path, head, status)
        return back(form, note_url(vault, path), "version")

    @app.get("/static/{digest}/{name:path}")
    def static_file(digest: str, name: str) -> Any:
        """The viewer's script and stylesheet, KaTeX and Pele (assets.py). Any digest works:
        a page from before a deploy still gets today's files."""
        if name == assets.GENERATED:
            return Response(assets.note_css(), media_type=assets.content_type(name))
        path = assets.files().get(name)
        if path is None:
            return Response("Not found", status_code=404)
        return FileResponse(path, media_type=assets.content_type(name))

    def _list_details(summary: str, items: list[Any], total: int) -> Any:
        if not total:
            return P(summary, cls="small")
        more = P(f"Showing the first {len(items)}.", cls="muted small") if total > len(items) else ""
        return Details(Summary(summary, cls="small"), Ul(*items, cls="plain small"), more)

    @app.get("/health")
    async def health(session) -> Any:
        focus = scope()
        sync_rows = stats.sync_health(log, vault=focus)
        week = clock.start_of(clock.days(7)[0])
        client_rows = stats.clients(log, vault=focus)
        names: dict[str, str | None] = {}
        if client_names is not None:
            for row in client_rows:
                cid = row["client_id"]
                if cid not in names:
                    try:
                        names[cid] = await client_names(cid)
                    except Exception:  # noqa: BLE001 - a lookup failure only hides the name
                        names[cid] = None

        def sync_state(h: dict) -> Any:
            label = {"ok": ("ok", "In sync"), "warn": ("warn", f"{plural(h['ahead'], 'commit')} not pushed"),
                     "error": ("err", "Failing"), "local": ("warn", "No remote")}[h["state"]]
            return Span(label[1], cls=f"badge {label[0]}")

        sync_table = Div(Table(
            Thead(Tr(Th(cap(one)), Th("State"), Th("Last pull"), Th("Last push"), Th("Not pushed", cls="num"), Th("Not pulled", cls="num"))),
            Tbody(*[Tr(Td(h["vault"]), Td(sync_state(h)), Td(fmt.short(h["last_pull"]), cls="when"),
                       Td(fmt.short(h["last_push"]), cls="when"), Td(str(h["ahead"]), cls="num"),
                       Td(str(h["behind"]), cls="num")) for h in sync_rows]),
        ), cls="scroll")
        problems = []
        for h in sync_rows:
            for label, key in (("Pull", "pull_error"), ("Push", "push_error")):
                if h[key]:
                    problems.append(P(Span(f"{h['vault']} · {label}: ", cls="muted"), h[key], cls="err-text"))
        recent_errors = [e for h in sync_rows for e in h["recent_errors"]]
        recent_sync = Div(Table(
            Thead(Tr(Th("When"), Th("Tool"), Th("Note"), Th("Error"))),
            Tbody(*[Tr(Td(fmt.short(e["ts"]), cls="when"), Td(tool_name(e["tool"])),
                       Td(e["path"] or "—", cls="path"), Td((e["sync"] or "")[7:], cls="path small"))
                    for e in sorted(recent_errors, key=lambda e: -e["ts"])[:10]]),
        ), cls="scroll") if recent_errors else empty("No sync errors recorded.")

        clients_table = Div(Table(
            Thead(Tr(Th("Client"), Th("Signed in as"), Th("Calls", cls="num"), Th("First seen"), Th("Last seen"))),
            Tbody(*[Tr(Td(names.get(r["client_id"]) or _client_label(r["client_id"]),
                          Div(Code(r["client_id"][:24]), cls="muted")),
                       Td(r["user"] or "—"), Td(str(r["n"]), cls="num"),
                       Td(fmt.short(r["first_ts"]), cls="when"), Td(fmt.short(r["last_ts"]), cls="when"))
                    for r in client_rows]),
        ), cls="scroll") if client_rows else empty("No clients have called the server yet.")

        lat = stats.latency(log, week, vault=focus)
        latency_table = Div(Table(
            Thead(Tr(Th("Tool"), Th("Calls", cls="num"), Th("Median", cls="num"), Th("95th pct", cls="num"), Th("Slowest", cls="num"))),
            Tbody(*[Tr(Td(tool_name(r["tool"])), Td(str(r["count"]), cls="num"),
                       Td(f"{r['median']} ms", cls="num"), Td(f"{r['p95']} ms", cls="num"),
                       Td(f"{r['max']} ms", cls="num")) for r in lat]),
        ), cls="scroll") if lat else empty("No calls in the last 7 days.")

        rows = log.query("SELECT COUNT(*) AS n, MIN(ts) AS first FROM events")[0]
        retention = "forever" if settings.activity_days == 0 else plural(settings.activity_days, "day")
        sign_in = f"{brand} account" if external is not None else "GitHub" if github else "Password"
        info = [
            ("Version", __version__), ("Up since", f"{fmt.when(stats.STARTED_AT)} ({fmt.ago(stats.STARTED_AT)})"),
            ("Sign-in", sign_in),
            (cap(many), ", ".join(stats.vault_names()) or "none"),
            ("Activity log", f"{rows['n']:,} events since {fmt.when(rows['first'])}, {bytes_label(log.size_bytes())}, "
                             f"kept {retention}"),
            ("Time zone", zone().key), ("Pull interval", f"{settings.pull_interval:g} s"),
        ]
        return shell(
            "Health", "Health", session,
            Section(H2("Sync"), sync_table, *problems),
            Section(H2("Recent sync errors"), recent_sync),
            Section(H2("Clients", Small("seen in the activity log")), clients_table),
            Section(H2("Speed", Small("last 7 days")), latency_table),
            Section(H2("Server"), Table(Tbody(*[Tr(Th(k), Td(v)) for k, v in info]))),
        )

    return app


LAZY_TREE_ENTRIES = 1500  # above this, folders load their contents when opened

# What a review action's redirect says (?done=...).
VIEW_COOKIE = "kx_view"  # a changed note opens as Read or Changes: the last one chosen
WIKI_VIEW_COOKIE = "kx_wikis"  # Wikis opens as Files or Graph: the last one chosen
WIKI_VIEWS = ("files", "graph")
GRAPH_SECONDS = 20  # how long a vault's graph is reused before its notes are read again
GROUP_GAP = 600  # seconds: Claude's changes this close together came from one conversation, most likely
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

DONE = {
    "accepted": "Kept.",
    "reviewed": "All changes reviewed. Save State keeps this moment, to come back to.",
    "clear": "Nothing to review.",
    "saved": "Saved. Every change so far is kept, and you can come back to this moment from Saves.",
    "undone": "Undone. Your devices get it on their next sync.",
    "redone": "Redone. Claude's change is back, waiting for review.",
    "restored": "Restored. How things were just before is kept as a save, so you can go back.",
    "version": "That version is back, as a new change.",
    "gone": "That change isn't waiting any more.",
    "push": "Done, but it couldn't be sent to the remote yet. It goes with the next change.",
}

_ICON_PATHS = {
    "folder": '<path d="M3 7.5A1.5 1.5 0 0 1 4.5 6h4l2 2h9A1.5 1.5 0 0 1 21 9.5v8a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 17.5z"/>',
    "vault": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M8 4v16"/>',
    "note": '<path d="M14 3H7a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V7z"/><path d="M14 3v4h4M9 12h6M9 16h4"/>',
    "pdf": '<path d="M14 3H7a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V7z"/><path d="M14 3v4h4M9 15h6"/>',
    "image": '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m21 16-5-5-8 9"/>',
    "file": '<path d="M14 3H7a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V7z"/><path d="M14 3v4h4"/>',
    "history": '<path d="M3.5 12a8.5 8.5 0 1 0 2.6-6.1L3.5 8.5"/><path d="M3.5 4v4.5H8M12 7.5V12l3 2"/>',
}
# GitHub's mark (Octicons, MIT), in the current text colour.
GITHUB_MARK = (
    '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17'
    '.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01'
    ' 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15'
    '-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44'
    ' 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2'
    ' 0 .21.15.46.55.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>'
)
ICONS = ('<svg width="0" height="0" style="position:absolute" aria-hidden="true">'
         + "".join(f'<symbol id="i-{k}" viewBox="0 0 24 24">{v}</symbol>' for k, v in _ICON_PATHS.items())
         + "</svg>")


def icon(kind: str) -> Any:
    return NotStr(f'<svg class="ic {kind}" aria-hidden="true"><use href="#i-{kind}"/></svg>')


def _safe(fn: Callable[[], Any], default: Any) -> Any:
    try:
        return fn()
    except VaultError:
        return default


def Tag(text: str) -> Any:  # noqa: N802 - FT-style component
    return B(text)


def _client_label(client_id: str) -> str:
    if client_id == "static-token":
        return "Static token (Claude Code)"
    return "MCP client"


def _bounded(text: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(text)))
    except ValueError:
        return default


def _vaults() -> dict[str, Any]:
    try:
        return configured_vaults()
    except VaultError:
        return {}


def where(vault: Any) -> str:
    """Where a vault lives, for the switcher: the embedding app's label, else its remote."""
    if vault.label:
        return vault.label
    if not vault.remote:
        return "Local folder"
    found = re.match(r"^(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?$", vault.remote)
    return f"GitHub · {found.group(1)}" if found else "Git"
