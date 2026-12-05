# obsidian-fast-mcp-server

An MCP (Model Context Protocol) server that turns an Obsidian vault into a "second brain"
Claude can read and write — from Claude Code on your computer, and from claude.ai and
the Claude iPhone/iPad/Android apps through a self-hosted server.

> **Credit:** this is a fork of [Axel687/mcp_obsiCC_IOS](https://github.com/Axel687/mcp_obsiCC_IOS)
> by axel687 (MIT). The design (Git-synced vault, OAuth for the Claude apps, conflict
> handling, multi-vault support) and most of the code are his. This fork trims it down to
> the vault itself; see [Changes from upstream](#changes-from-upstream).

## Features

- **Notes** — list, read, create, overwrite, append, insert under a specific heading,
  search (substring or regex), delete.
- **Graph of the vault** — overview, tags (frontmatter and inline, nested tags),
  backlinks, outgoing links with resolution, unresolved links, orphan notes.
- **Git sync** — the vault is a Git repo shared with Obsidian Git on your devices; the
  server pulls before working and commits + pushes after every write.
- **PDFs** — extract text from any PDF inside the vault, with optional page ranges.
- **Dashboard** (optional) — a web page showing what Claude read and changed, sync
  health and vault stats, and every note rendered for reading, as in Obsidian.

Every path is resolved relative to the vault root and checked so it cannot escape it.

## Two ways to run it

| | `stdio` (default) | `http` |
| --- | --- | --- |
| Where it runs | Launched by Claude Code on your machine | On its own, e.g. Docker on a VPS |
| Who can use it | Claude Code on that machine | claude.ai, desktop & **mobile apps**, Claude Code anywhere |
| Authentication | None needed (nothing is exposed) | **Mandatory**: OAuth with a password page, plus an optional static token |

The mobile apps can only use remote servers, and connectors are added from claude.ai on
the web — they then show up automatically in the apps.

```
 iPhone / iPad / PC                        GitHub (private)              VPS
┌──────────────────┐   push / pull   ┌──────────────────┐  pull/push  ┌────────────────────┐
│ Obsidian + Git   │ ◀─────────────▶ │   vault repo     │ ◀─────────▶ │ obsidian-mcp (http)│
└──────────────────┘                 └──────────────────┘             │ behind Caddy/HTTPS │
                                                                      └─────────▲──────────┘
 Claude app (iOS) / claude.ai / Claude Code  ── MCP over HTTPS + OAuth ───────────┘
```

## Remote deployment (VPS)

Prerequisites: a VPS with Docker, a domain or subdomain whose DNS points at it, ports
80 and 443 open (see [Network and firewall](#network-and-firewall)).

1. **Vault repo.** Create a private GitHub repo for the vault and push your vault to it
   (see "Obsidian side" below).
2. **Git token.** Create a fine-grained GitHub token restricted to that repo, permission
   *Contents: read and write*.
3. **Configure.**
   ```bash
   git clone https://github.com/n3ppy/obsidian-fast-mcp-server.git && cd obsidian-fast-mcp-server
   cp .env.example .env
   nano .env   # domain, public IP, password, vault repo URL, git token
   ```
4. **Start.**
   ```bash
   docker compose up -d --build
   docker compose logs -f obsidian-mcp   # should show "cloned ..." then "serving MCP on ..."
   ```
   Caddy fetches the HTTPS certificate automatically. `https://<domain>/healthz` answers `ok`.
5. **Connect Claude.** On claude.ai (Safari works): *Settings → Connectors → Add custom
   connector*, URL `https://<domain>/mcp`. A page from your server asks for the password;
   after that the connector is available on every device, including the mobile apps.
6. **Claude Code (optional).** Either the same OAuth flow, or with the static token:
   ```bash
   claude mcp add --transport http obsidian https://<domain>/mcp \
     --header "Authorization: Bearer <OBSIDIAN_MCP_TOKEN>"
   ```

Update later with `git pull && docker compose up -d --build`. OAuth tokens are kept in
the `state` volume, so Claude doesn't need to reconnect after a redeploy.

To put another app on the same domain (some paths go to it, the rest to the MCP
server), drop a `*.caddy` file with `handle` blocks into `caddy.d/` and reload Caddy;
`caddy.d/README.md` has an example.

### Network and firewall

The Claude apps reach a connector from Anthropic's servers, not from your phone, so the
server needs a public HTTPS address. A VPN-only address (Tailscale, WireGuard) is not
enough.

1. **DNS.** Add an `A` record for a subdomain (e.g. `obsidian.example.com`) pointing at
   the server's public IPv4 address. A TTL of 600 is fine. On Cloudflare, set the record
   to "DNS only". Put the name in `MCP_DOMAIN`.
2. **Bind address.** Put the same public IP in `MCP_BIND_IP`. Caddy then listens on that
   address only, and the MCP container is not published on the host at all.
3. **Firewall.** Use your provider's cloud firewall (Hetzner, DigitalOcean, AWS security
   group) rather than `ufw`: ports published by Docker bypass `ufw`. Allow these inbound
   rules from any IPv4 and IPv6 address and leave outbound open:

   | Protocol | Port | Why |
   | --- | --- | --- |
   | TCP | 80 | Certificate issue and renewal, redirect to HTTPS |
   | TCP | 443 | The MCP endpoint |
   | TCP | 22 | SSH. Restrict it to your own IP, or leave it out if you reach the server over a VPN |
   | UDP | 41641 | Only if the server runs Tailscale (direct connections) |

   On Hetzner: Cloud Console → your project → *Firewalls* → *Create Firewall*, add the
   rules, then select the server under *Apply to*.
4. **Check.** After `docker compose up -d --build`:
   ```bash
   curl https://<domain>/healthz                           # ok
   curl -o /dev/null -w '%{http_code}\n' -X POST https://<domain>/mcp   # 401: auth is required
   nc -vz -w 5 <server-ip> 22                              # from outside: times out if SSH is closed
   ```
   If the certificate is not issued, `docker compose logs caddy` says why; the usual
   causes are a DNS record that has not propagated or port 80 being closed.

### How authentication works

There are two login methods, chosen with `OBSIDIAN_MCP_AUTH`.

**Password (default).** You set one password; nothing else to create.

- claude.ai discovers the server's OAuth endpoints, registers itself, and opens
  `/authorize`. The server shows a password page; on success it hands Claude a one-time
  code exchanged for an access token (1 hour) and a refresh token (30 days, rotated on
  every use).
- After 5 wrong passwords in 15 minutes, the login is locked for 15 minutes.
- At most 50 clients stay registered. When the limit is reached, only clients without a
  live refresh token are dropped, so a flood of registrations cannot log you out.
- Tokens are stored hashed (SHA-256) in `/data/state/oauth.json`. Deleting that file
  logs every client out.

**GitHub (`OBSIDIAN_MCP_AUTH=github`).** "Sign in with GitHub" instead of a password,
so access to your notes gets your GitHub account's two-factor authentication, and
there is no password to guess.

1. Create a GitHub OAuth App: GitHub → *Settings → Developer settings → OAuth Apps →
   New OAuth App*. Homepage URL: your server's URL. Authorization callback URL:
   `https://<domain>/auth/callback`. Generate a client secret.
2. In `.env`: `OBSIDIAN_MCP_AUTH=github`, `OBSIDIAN_MCP_GITHUB_CLIENT_ID`,
   `OBSIDIAN_MCP_GITHUB_CLIENT_SECRET`, and `OBSIDIAN_MCP_ALLOWED_USERS` with your GitHub
   username. Recommended: `OBSIDIAN_MCP_JWT_KEY` (`openssl rand -hex 32`); without it the
   signing key is derived from the client secret, so rotating the secret logs everyone out.
3. Connect Claude as usual. You'll see a consent page from your server, then GitHub's
   sign-in.

How it is protected:

- **The allowlist is mandatory.** Without it any GitHub account could sign in, so the
  server refuses to start when `OBSIDIAN_MCP_ALLOWED_USERS` is empty.
- It is checked **at sign-in** (an account outside it gets no token, and nothing is
  stored for it) and **on every request** (removing a name, or revoking the app on
  GitHub, cuts access within 5 minutes).
- The server asks GitHub only for `read:user`: your identity, no access to repos or email.
- Logins are matched case-insensitively. If you rename your GitHub account, update the list,
  since someone else could later claim the old name.
- OAuth state (registered clients, encrypted GitHub tokens) is kept in
  `/data/state/fastmcp`, so a redeploy doesn't log Claude out.
- Each request is checked against GitHub's API, with results cached for 5 minutes. If
  GitHub is down, requests fail until it is back.

**Both methods:**

- Only redirects to claude.ai/claude.com, to chatgpt.com (ChatGPT developer mode) and
  to loopback addresses (Claude Code) are accepted (`OBSIDIAN_MCP_ALLOWED_REDIRECTS` to change).
- `OBSIDIAN_MCP_TOKEN` adds an optional fixed bearer token for Claude Code. It never
  expires, so leave it unset unless you need it.
- The Git token reaches git through a credential helper reading the environment: it is
  never written into `.git/config` or the remote URL.

## Dashboard

An optional web page at `https://<your domain>/dash` showing what Claude has done in the
vault. Turn it on with `OBSIDIAN_MCP_DASHBOARD=true` (and set `OBSIDIAN_MCP_TIMEZONE`,
e.g. `Australia/Perth`, so days and times are yours).

- **Overview:** a sync status line (green, amber when commits wait to be pushed, red when
  a pull or push fails), today's reads, changes, device commits and errors, 30-day charts,
  recent activity (refreshed every 30 s), and errors of the week.
- **Activity:** every tool call, filterable by period, kind, tool, path and errors, with
  a link to each change's commit and the files it touched.
- **Insights:** most-read and most-changed files (7, 30 or 90 days), vault size and
  growth, and link health (orphans, broken links, untagged notes).
- **Wikis:** the vault as a file tree like Obsidian's, with a filter box. Each file shows
  Claude's reads, whether Claude made the last change, and when. A note opens in the
  dashboard, rendered (below); when the vault is on GitHub, a GitHub mark at the right of
  each file (on hover) opens it there.
- **Health:** sync per vault, recent sync errors, connected clients, tool speed, server info.

### Reviewing Claude's changes

Claude's changes land straight away (committed, pushed, on your devices at their next
sync), and the dashboard keeps track of which ones you've looked at.

- **Colours on Wikis.** A note Claude changed is highlighted until you keep it: green for
  new, yellow for edited (or moved), red and struck through for deleted. So is every
  folder above it: green when everything changed inside is new, red when it's all
  deleted, yellow otherwise. **Review →** opens the newest.
- **The note is the review page.** It opens in **Changes**: the note as it reads,
  with added words tinted, removed words as a small ⌫ (tap to read them; a short swap
  shows as `old → new`) and removed paragraphs folded. **Read** shows the clean note,
  with a bar in the margin beside each change. The switch (or `d`) is remembered.
- **The bar at the bottom** steps through every change waiting (`‹ 2 of 7 ›`, keys `j`
  and `k`), says what Claude did and why (its `summary`, when it gave one), and has
  **Undo** (`u`) and **Keep** (`y`); either moves on to the next change. Changes Claude
  made together (within ten minutes) can be kept or undone all at once.
- **Undo one part.** The ↺ beside a changed paragraph undoes just that part; the rest
  stays waiting. After any undo, **Redo** puts Claude's version back.
- **Your own edits** (from Obsidian on any device) never need keeping, and editing a
  note Claude changed keeps that change: you've seen it.
- **Save State** keeps everything in one click and makes a restore point (named on
  **Saves**, if you like). A save's page lists every note that's different now: compare
  one with how it was, **Restore** it, or **Restore everything** (how things are is saved
  first, so a restore can be undone too).
- **History**: the clock beside a file (or the History button on a note) opens every
  change to it, following moves: who made it (Claude or you), when, the diff, the note
  as it was, and **Restore this version**.

It's all git. A branch, `kintex/state`, holds the version of each note you've kept; saves
are tags (`kintex/save/<time>`). Both are pushed with the notes and only ever move forward
(no force-push, no deleted branches), and the vault's own branch is never rewritten: every
undo, redo and restore is a new commit. Commits made by the server's tools
(`obsidian-mcp: ...`) are Claude's, and their body is Claude's `summary`; any other commit
is yours. Review needs Git sync. `OBSIDIAN_REVIEW_PREFIX` changes the `kintex` namespace.

With several vaults (`OBSIDIAN_EXTRA_VAULTS`), a switcher next to the title picks one,
and every tab then counts that vault alone; "All vaults" (the default) counts them
together and says which vault each row is from, and Insights adds their sizes up, with a
row each. The choice is a cookie limited to `/dash`.

It's light by default; the sun/moon switch in the header turns on dark mode and remembers
it (a `theme` cookie). No JavaScript is needed for the charts or the switches.

### Reading a note

`/dash/wikis/note/<vault>?path=Folder/Note.md` shows a note read-only (you still edit in
Obsidian), rendered on the server by `render/`: CommonMark exactly (markdown-it-py) plus
Obsidian's own syntax.

- `[[links]]` (with `#Heading`, `#^block` and `|alias`) resolve the way backlinks do;
  missing notes are dimmed. Tags open a page of the notes that have them, and a
  "Linked from" list ends the page.
- `![[embeds]]`: images with `|300` sizes, and notes, sections and blocks shown inline (three
  deep at most, never in a loop).
- Callouts (all types and aliases, nesting, folding), `==highlights==`, `%%comments%%`
  (never shown), tasks with custom states, footnotes, tables, properties as a small header,
  and the vault's "Strict line breaks" setting (from `.obsidian/app.json`).
- Code coloured by Pygments; math typeset by KaTeX and `mermaid` diagrams drawn by Pele
  (Obsidian's own renderer since 1.15), in the browser, loaded only on notes that need them.
  Plugin blocks such as `dataview` are shown, never run.
- Safe with any note: nh3 keeps only listed HTML, the page's Content-Security-Policy allows
  scripts only from the server itself (pinned copies, `dashboard/static/vendor/`), remote
  images become links (no tracking pixels), and files are served only from inside the vault,
  never from dot folders. Images show inline; other files download.
- Notes over 1 MB are shown as plain text, and code blocks over 200 KB aren't coloured.

Obsidian's 181-note help vault renders without an error, in 7 ms a note typically (35 ms at
the 95th percentile) on one core.

Sign-in uses the server's login method. With GitHub login it reuses the same OAuth App
and allowlist (GitHub returns to the App's `/auth/callback`; the server sends dashboard sign-ins on
to `/dash`, so nothing changes in the App). With password login it uses the same password, sharing the
lockout. A dashboard session is a signed cookie limited to `/dash` for 7 days; it never
grants MCP access, and the allowlist is checked again on every page.

Where the numbers come from:

- **The activity log**, a small SQLite file (`/data/state/activity.db`): one row per tool
  call with the tool, the note path, the result, the time taken and the commit made.
  Never note contents, search queries or the text written. Kept 90 days
  (`OBSIDIAN_MCP_ACTIVITY_DAYS`). It runs even with the dashboard off.
- **Git history:** commits starting with `obsidian-mcp:` are Claude's, the rest came from
  your devices. These reach back before the log existed.
- **The vault on disk**, for sizes and link health.

Only Claude's reads are counted: Obsidian reads files locally, so the server never sees
your own reading.

## Obsidian side (iPhone, iPad, PC)

1. Install the community plugin **Git** (by Vinzent) in Obsidian on each device.
2. Authenticate with your GitHub username and a token for the vault repo (on mobile the
   plugin uses its own HTTPS implementation, no SSH).
3. Suggested settings: *Pull on startup* on, *Auto pull interval* 2 min,
   *Commit-and-sync interval* 5 min.
4. First device: push the existing vault. Other devices: *Git: Clone an existing remote
   repo*.

### Keeping conflicts rare

- The server pulls before tool calls (at most every `OBSIDIAN_PULL_INTERVAL` seconds)
  and pushes after each write; a rejected push is rebased and retried.
- If a rebase hits a real conflict (same lines edited on both sides), the server aborts
  the rebase so it stays usable, keeps its commit locally and reports `sync_error`.
  Resolve on a device, push, and the next write or `sync_vault` goes through.
- Best habit: let Claude write to an inbox note or append to sections
  (`append_note`, `insert_under_heading`) rather than rewriting notes you're editing.

## Local mode (Claude Code, stdio)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .
```

Claude Code MCP config (see `config.example.json`):

```json
{
  "mcpServers": {
    "obsidian": {
      "command": "python",
      "args": ["-m", "obsidian_mcp"],
      "env": { "OBSIDIAN_VAULT": "/absolute/path/to/your/Vault" }
    }
  }
}
```

Add `OBSIDIAN_VAULT_REMOTE` (and `OBSIDIAN_GIT_TOKEN` if needed) to use the same Git sync
locally, e.g. from a cloud sandbox.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `OBSIDIAN_VAULT` | *(required)* | Absolute path to the vault (cloned there if Git sync is on) |
| `OBSIDIAN_MCP_TRANSPORT` | `stdio` | `stdio` or `http` |
| `OBSIDIAN_MCP_PUBLIC_URL` | — | HTTP mode: public base URL, e.g. `https://mcp.example.com` |
| `OBSIDIAN_MCP_AUTH` | `password` | HTTP mode: login method, `password` or `github` |
| `OBSIDIAN_MCP_PASSWORD` | — | Password login: the password (12+ characters) |
| `OBSIDIAN_MCP_GITHUB_CLIENT_ID` / `_SECRET` | — | GitHub login: from your GitHub OAuth App |
| `OBSIDIAN_MCP_ALLOWED_USERS` | — | GitHub login: comma-separated GitHub usernames allowed in (required) |
| `OBSIDIAN_MCP_JWT_KEY` | *(derived)* | GitHub login: key signing the tokens issued to Claude (32+ characters) |
| `OBSIDIAN_MCP_TOKEN` | *(unset)* | HTTP mode: optional static bearer token (32+ characters) |
| `OBSIDIAN_MCP_HOST` / `OBSIDIAN_MCP_PORT` | `0.0.0.0` / `8000` | HTTP listen address |
| `OBSIDIAN_MCP_STATE_DIR` | `~/.local/state/obsidian-mcp` | Where OAuth clients and tokens are stored |
| `OBSIDIAN_MCP_ALLOWED_REDIRECTS` | claude.ai, claude.com, chatgpt.com, loopback | Comma-separated OAuth redirect allowlist |
| `OBSIDIAN_VAULT_REMOTE` | *(unset)* | Git URL of the vault repo — enables sync |
| `OBSIDIAN_VAULT_NAME` | `principal` | Name of the main vault (used by `vault`, see below) |
| `OBSIDIAN_EXTRA_VAULTS` | *(unset)* | More vaults: `name=repo;name2=repo2` (a local path instead of a URL means no sync) |
| `OBSIDIAN_VAULTS_DIR` | `vaults` next to `OBSIDIAN_VAULT` | Where extra vaults are cloned (`/data/vaults` in Docker) |
| `OBSIDIAN_GIT_TOKEN` | *(unset)* | Token for HTTPS git auth (e.g. GitHub fine-grained PAT), shared by every vault |
| `OBSIDIAN_PULL_INTERVAL` | `30` | Min seconds between automatic pulls; `0` = every call, negative = never |
| `OBSIDIAN_AUTO_PUSH` | `true` | Commit + push after every write |
| `OBSIDIAN_GIT_NAME` / `OBSIDIAN_GIT_EMAIL` | `Obsidian MCP` / `obsidian-mcp@local` | Commit identity |
| `OBSIDIAN_MCP_DASHBOARD` | `false` | Serve the dashboard at `/dash` (needs the `dashboard` extra, included in the Docker image) |
| `OBSIDIAN_MCP_TIMEZONE` | `UTC` | Dashboard: time zone for days and times |
| `OBSIDIAN_MCP_ACTIVITY_DAYS` | `90` | Days of activity log kept; `0` = forever, `-1` = no log |
| `OBSIDIAN_MCP_DASHBOARD_SECRET` | *(random, kept in the state dir)* | Dashboard: key signing the session cookie (32+ characters) |
| `OBSIDIAN_REVIEW_PREFIX` | `kintex` | Review: namespace of the review branch (`<prefix>/state`) and save tags (`<prefix>/save/...`) |

## Several vaults

Set `OBSIDIAN_EXTRA_VAULTS` to serve more vaults from the same server, each with its own
Git repo, clone and sync. Every vault tool then takes an optional `vault` argument:

- `list_vaults()` lists them (main one first, note count, whether a `CLAUDE.md` /
  `AGENTS.md` is present). The server instructions tell the AI to ask the user which
  vault to use at the start of a conversation and to pass it to every call.
- Reads without `vault` use the main vault.
- Changes (`write_note`, `append_note`, `insert_under_heading`, `delete_note`) are refused without an explicit `vault` when there is more than one,
  so nothing lands in a vault the user did not pick.
- `sync_vault()` without `vault` syncs them all.

MCP has no session the server could remember the choice in (the protocol is stateless),
so the choice lives in the conversation: the AI repeats `vault` on each call.

## Embedding (one server, many users)

Everything above is the self-hosted mode: one owner, vaults from the environment. An
app can also embed the server to serve many people, each with their own vaults. Build
it with `build_server` and three hooks:

```python
from obsidian_mcp.dashboard import ExternalAuth
from obsidian_mcp.server import build_server
from obsidian_mcp.vault import Vault
from obsidian_mcp.workspace import Workspace

def workspace_for(token):  # the caller's verified access token
    account = accounts.find(token.subject)  # your own lookup
    if account is None:
        return None  # an empty workspace: no vaults, nothing logged
    vault = Vault("notes", account.dir / "vault", account.repo_url, main=True,
                  credentials=account.git_token)  # called before each pull/push
    return Workspace(vaults={"notes": vault}, log=account.activity_log,
                     timezone=account.timezone, label=account.email)

server = build_server(settings, auth=your_auth_provider, workspaces=workspace_for,
                      dashboard_auth=ExternalAuth(...))  # optional, see dashboard/external.py
```

Each MCP request then runs inside the caller's workspace: tools only see its vaults (a
caller the app doesn't know gets none, never the environment's), activity goes to its
own log, and git work on different vaults doesn't wait on one lock. A vault's
`credentials` function gives git a token per vault (for example a short-lived GitHub App
token), so the operator's `OBSIDIAN_GIT_TOKEN` never reaches another user's repository.
With `dashboard_auth`, the dashboard trusts the app's sign-in and shows the workspace
the app chose for the request. A vault's `label` says where it lives in the dashboard's
vault switcher, `ExternalAuth.vault_links` adds the app's own links to it, and
`ExternalAuth.vault_words` is the app's word for a vault, used on every page. `tests/test_workspaces.py` shows the whole setup.

## Tools

All vault tools below also accept `vault` (see above).

| Tool | What it does |
| --- | --- |
| `list_vaults()` | The configured vaults, main one first. |
| `vault_overview()` | Note count, folders, top tags, most linked notes, orphans, unresolved links. |
| `list_notes(subdir?)` | List every `.md` file in the vault (or under a subdir). |
| `read_note(path)` | Return a note's full markdown content. |
| `search_notes(query, regex=false, max_results=200)` | Search note bodies. |
| `list_tags(prefix?)` | Tags with their note counts; `prefix` narrows to a tag and its nested tags. |
| `notes_with_tag(tag, include_nested=true)` | Notes carrying a tag. |
| `get_backlinks(path)` | Notes linking to this one, with the line of each link. |
| `get_links(path)` | Outgoing links, resolved to paths; lists links to missing notes. |
| `find_orphans(include_without_outgoing=false)` | Notes nothing links to. |
| `write_note(path, content, overwrite=false, summary?)` | Create (or overwrite) a note. |
| `append_note(path, content, summary?)` | Append text to a note, creating it if needed. |
| `insert_under_heading(path, heading, content, create_if_missing=true, summary?)` | Insert text at the end of a section. |
| `delete_note(path, summary?)` | Delete a note (committed, so recoverable from Git history). |
| `read_pdf(path, page_start?, page_end?, joined=true)` | Extract PDF text. |
| `sync_vault(action="both")` | Manually pull/push/both (every vault unless `vault` is given). No-op if Git sync is off. |

Links follow Obsidian's rules: `[[Note]]`, `[[Note#Heading]]`, `[[Note|alias]]`, embeds
`![[...]]` and markdown links to `.md` files; a bare name resolves to the note in the same
folder first, then the shortest path. Tags and links inside code are ignored.

## Development

```bash
pip install -e ".[dashboard]" pytest
pytest
```

Python 3.11 or newer. `tests/test_http.py` starts a real server and walks through the
OAuth flow claude.ai uses, against a local Git remote standing in for GitHub.
`tests/test_github_auth.py` covers the GitHub login's allowlist with a fake GitHub, and
`tests/test_tools_unchanged.py` fails if a tool's definition changes by accident, and
`tests/test_dashboard.py` covers the activity log, dashboard sign-in and pages.
`tests/test_workspaces.py` covers embedding: users can't see each other's vaults.
`tests/test_review.py` and `tests/test_dashboard_review.py` cover review, Save State, undo
(of a note, a part, several), redo, restore and history against a remote that refuses
force-pushes, as hosted git does; `tests/test_marked.py` covers how a change is shown in a note.
`tests/test_render.py` covers the note renderer: every feature, the limits and the attack
lines in `tests/render/fixture.md`, compared with `tests/render/fixture.html` (rebuild it
after a deliberate change with `RENDER_GOLDEN=1 pytest tests/test_render.py`, and read the
diff). `tests/test_viewer.py` covers the viewer's pages, files and path checks.

## Layout

```
src/obsidian_mcp/
  server.py      entrypoint: FastMCP server, login method, transport
  tools/         the MCP tools (notes, graph, attachments, vaults) and how they run
  notes.py       note operations on disk
  links.py       tags, wikilinks, backlinks, orphans
  pdf.py         PDF text extraction
  sync.py        Git clone / pull / commit / push, with conflict handling
  vault.py       vault selection and path safety
  auth.py        password login: OAuth provider and the password page
  github_auth.py GitHub login: FastMCP's GitHub provider plus the allowlist
  config.py      environment settings
  activity.py    activity log: one row per tool call (SQLite)
  gitstats.py    read-only views of the vault's git history
  review.py      which changes you've reviewed (kintex/state), Save State, undo, redo, restore, history
  textdiff.py    a note's line diff in hunks, and putting some of them back
  workspace.py   embedding: one workspace (vaults, log, time zone) per caller
  dashboard/     the /dash web app (FastHTML): sign-in, pages, stats, SVG charts, the note
                 viewer (viewer.py), a note with its changes shown in place (marked.py) and its
                 static files (static/: note.js, note.css, dash.js, KaTeX, Pele)
  render/        notes as web pages: Obsidian Flavored Markdown to safe HTML
```

## Changes from upstream

Forked from [Axel687/mcp_obsiCC_IOS](https://github.com/Axel687/mcp_obsiCC_IOS) at
`fe0622c` (2026-11-09). Since then:

- Removed the tools unrelated to the vault: X/Twitter (`read_x_*`, `search_x`),
  YouTube (`youtube_transcript`, `youtube_search_videos`), `ecosystem_status` and
  `generate_graph`, with their dependencies (twscrape, youtube-transcript-api,
  requests, matplotlib).
- Split `server.py` into a `tools/` package. The tools Claude sees are unchanged.
- Translated the login page to English.
- Replaced the VPS deploy workflow with a test-only CI on `main` and `dev`, and removed
  the shared Caddy sites setup.
- Client registration no longer evicts a client that is logged in.
- Docker Compose publishes Caddy on one address (`MCP_BIND_IP`) and sets memory limits.
- Moved from the MCP SDK's `MCPServer` to [FastMCP](https://gofastmcp.com) 4, and added
  "Sign in with GitHub" as an alternative to the password. Requires Python 3.11.
- Added an activity log and an optional web dashboard (`/dash`), which renders notes for
  reading.
- Can be embedded by an app serving many users (workspaces, per-vault git credentials
  and locks), and handles a first push to an empty repository.
- The dashboard has a vault switcher: with several vaults, each tab can show one of them.
- Review of Claude's changes in the dashboard, kept in git: changes coloured in the tree
  and shown in place on the note, keep or undo (a whole note, one part, or everything
  changed together), redo, Save State, restore, and each note's history. The changing
  tools take an optional `summary`, shown when the change is reviewed.

## License

MIT. See [LICENSE](LICENSE). Original work © axel687.
