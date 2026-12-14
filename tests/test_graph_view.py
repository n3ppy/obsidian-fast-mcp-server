"""The Wikis graph (dashboard/graph.py, static/graph.js): its URL and remembered choice, the
notes and wikilinks it draws, an embedding app's layer, and names that are text, never HTML.

Requests go through an embedding app's dashboard (test_workspaces.Embed), so each viewer
only ever sees the graph of their own knowledge base."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

pytest.importorskip("fasthtml", reason="the dashboard extra is not installed")

import httpx2  # noqa: E402
from test_workspaces import BASE_URL, Embed, git, hosted_dashboard, make_workspace, run  # noqa: E402

from obsidian_mcp.dashboard import GraphLayer, assets  # noqa: E402
from obsidian_mcp.dashboard.graph import NoteGraph, left_out  # noqa: E402

HOSTILE = '"Quotes" & <img src=x onerror=alert(1)>'  # a real file name: notes can be called anything


def make_remote(tmp: Path, name: str, files: dict[str, str]) -> Path:
    remote = tmp / "remotes" / f"{name}.git"
    remote.parent.mkdir(parents=True, exist_ok=True)
    git("init", "--bare", "-b", "main", str(remote), cwd=tmp)
    work = tmp / "seeds" / name
    git("clone", str(remote), str(work), cwd=tmp)
    git("config", "user.email", "t@t", cwd=work)
    git("config", "user.name", "phone", cwd=work)
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text, encoding="utf-8")
    git("add", "-A", cwd=work)
    git("commit", "-m", "vault backup", cwd=work)
    git("push", "-u", "origin", "main", cwd=work)
    return remote


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    operator = tmp_path / "operator-vault"
    operator.mkdir()
    (operator / "Operator.md").write_text("operator secrets [[Tern]]\n", encoding="utf-8")
    monkeypatch.setenv("OBSIDIAN_VAULT", str(operator))
    monkeypatch.delenv("OBSIDIAN_VAULT_REMOTE", raising=False)
    monkeypatch.delenv("OBSIDIAN_EXTRA_VAULTS", raising=False)
    monkeypatch.setenv("OBSIDIAN_PULL_INTERVAL", "0")
    alice = make_remote(tmp_path, "alice", {
        "People/Ben Ito.md": "# Ben\nWorks on [[Tern]] with [[Ana Ruiz]], and on [[Redgum]] (no note yet).\n",
        "Tern.md": f"Lead: [[Ben Ito]]. See [[{HOSTILE}]] and [[Tern]] itself.\n",
        "Ana Ruiz.md": "On [[Tern]]. Also [[Tern|the project]].\n",
        f"{HOSTILE}.md": "Linked from Tern. <script>alert(1)</script>\n",
        "Daily/2026-12-01.md": "[[Tern]] [[Ben Ito]] [[Ana Ruiz]]\n",
        "Templates/Meeting.md": "[[Tern]]\n",
        "Lonely.md": "nothing links here\n",
    })
    bob = make_remote(tmp_path, "bob", {"Bob.md": "# Bob\n[[Plan]]\n", "Plan.md": "Bob's plan\n"})
    spaces = {"alice": make_workspace(tmp_path, "alice", alice), "bob": make_workspace(tmp_path, "bob", bob)}
    return {"tmp": tmp_path, "spaces": spaces}


async def browse(world: dict[str, Any], steps: list[tuple[str, str]], **hooks: Any) -> list[httpx2.Response]:
    """GETs in one browser (cookies kept), each as the viewer named beside it."""
    server = hosted_dashboard(world, **hooks)
    app = server.http_app(path="/mcp", stateless_http=True)
    out = []
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=Embed(app, world["spaces"]))
        async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as web:
            for path, who in steps:
                out.append(await web.get(path, headers={"x-test-user": who}))
    return out


def test_left_out_daily_notes_templates_and_attachments() -> None:
    assert left_out("Daily/2026-12-01.md") and left_out("2026-12.md") and left_out("Meetings/2026-03-02 Tern sync.md")
    assert left_out("Notes 2026-08-08.md") and left_out("Meetings/Tern sync 2026-03-02.md")
    assert not left_out("2026-plans/Tern.md") and not left_out("Q3 2026-07 review.md")
    assert left_out("Templates/Meeting.md") and left_out("_templates/Day.md") and left_out("Files/plan.pdf")
    assert not left_out("People/Ben Ito.md") and not left_out("Projects/2026 plans.md")


def test_the_graph_draws_notes_and_wikilinks_for_its_own_viewer(world) -> None:
    alice, panel, near, bob, nothing = run(browse(world, [
        ("/dash/wikis/graph/notes", "alice"),
        ("/dash/wikis/graph/notes/panel?id=Tern.md", "alice"),
        ("/dash/wikis/graph/notes?focus=Tern.md&near=1", "alice"),
        ("/dash/wikis/graph/notes", "bob"),
        ("/dash/wikis/graph/elsewhere", "alice"),
    ]))
    assert alice.status_code == 200 and alice.headers["content-type"].startswith("application/json")
    data = alice.json()
    ids = [n["id"] for n in data["nodes"]]
    assert set(ids) == {"Tern.md", "People/Ben Ito.md", "Ana Ruiz.md", f"{HOSTILE}.md", "Lonely.md"}
    assert ids[0] == "Tern.md"  # the most connected first
    assert {n["importance"] for n in data["nodes"]} <= {1, 2, 3}
    pairs = {(e["from"], e["to"]): e["count"] for e in data["edges"]}
    # a link to itself, to a note that doesn't exist, and from a daily note or template are left out
    assert pairs == {("People/Ben Ito.md", "Tern.md"): 1, ("People/Ben Ito.md", "Ana Ruiz.md"): 1,
                     ("Tern.md", "People/Ben Ito.md"): 1, ("Tern.md", f"{HOSTILE}.md"): 1,
                     ("Ana Ruiz.md", "Tern.md"): 2}
    assert data["total"] == 5 and data["more"] == 0 and data["summary"][0] == {"n": 5, "label": "notes"}

    assert panel.status_code == 200 and "Open note" in panel.text and 'data-focus="People/Ben Ito.md"' in panel.text
    assert "Links to" in panel.text and "Linked from" in panel.text

    focused = near.json()
    assert focused["nodes"][0]["id"] == "Tern.md" and len(focused["nodes"]) == 2 and focused["more"] == 2

    assert {n["id"] for n in bob.json()["nodes"]} == {"Bob.md", "Plan.md"}  # his own, not Alice's or the operator's
    assert nothing.status_code == 404


def test_names_and_quotes_are_text_in_the_graph_view(world) -> None:
    """A note's name can hold HTML and quotes. The panel escapes it; the JSON carries it as
    data, which graph.js only ever writes as text."""
    hostile_panel, tern_panel, found, data = run(browse(world, [
        ("/dash/wikis/graph/notes/panel?id=" + quote(f"{HOSTILE}.md"), "alice"),
        ("/dash/wikis/graph/notes/panel?id=Tern.md", "alice"),
        ("/dash/wikis/graph/notes/find?q=quotes", "alice"),
        ("/dash/wikis/graph/notes", "alice"),
    ]))
    for page in (hostile_panel, tern_panel):
        assert page.status_code == 200
        assert "<img" not in page.text and "&lt;img src=x onerror=alert(1)&gt;" in page.text
        assert "<script>" not in page.text
    assert [f["name"] for f in found.json()] == [HOSTILE]
    assert HOSTILE in {n["name"] for n in data.json()["nodes"]}
    script = (assets.STATIC / "graph.js").read_text(encoding="utf-8")
    assert "innerHTML" not in script.replace("body.innerHTML = html; // escaped by the server", "")
    assert "prefers-reduced-motion: reduce" in script  # a click's zoom is instant for those who ask


def test_the_graph_view_has_its_own_url_and_is_remembered(world) -> None:
    physics = ("d3-dispatch", "d3-quadtree", "d3-timer", "d3-force")
    graph, again, files, odd, cyto, *d3 = run(browse(world, [
        ("/dash/wikis?view=graph", "alice"),
        ("/dash/wikis", "alice"),
        ("/dash/wikis?view=files", "alice"),
        ("/dash/wikis?view=%3Cscript%3E", "alice"),
        ("/dash/static/" + assets.digest() + "/vendor/cytoscape/cytoscape.min.js", "alice"),
        *(("/dash/static/" + assets.digest() + f"/vendor/{p}/{p}.min.js", "alice") for p in physics),
    ]))
    assert graph.status_code == 200 and 'id="graph"' in graph.text and "graph.js" in graph.text
    assert 'data-graph="/dash/wikis/graph/notes"' in graph.text
    assert "vendor/cytoscape/cytoscape.min.js" in graph.text
    listed = graph.text.split('data-physics="', 1)[1].split('"', 1)[0].split()  # in the order they must load
    assert [u.rsplit("/", 1)[1] for u in listed] == [f"{p}.min.js" for p in physics]
    assert 'href="/dash/wikis?view=graph" aria-current="page"' in graph.text
    assert "kx_wikis=graph" in graph.headers["set-cookie"] and "Path=/dash" in graph.headers["set-cookie"]
    assert 'id="graph"' in again.text and "set-cookie" not in again.headers  # remembered, not reset
    assert 'id="tree"' in files.text and "graph.js" not in files.text and "cytoscape" not in files.text
    assert "kx_wikis=files" in files.headers["set-cookie"]
    assert odd.status_code == 200 and 'id="tree"' in odd.text and "set-cookie" not in odd.headers
    assert "<script>" not in odd.text.split("</head>", 1)[1].replace('<script src="', "").split("<script")[0]
    assert cyto.status_code == 200 and cyto.headers["content-type"].startswith("text/javascript")
    assert b"eval(" not in cyto.content
    for got in d3:  # the map's physics, served here like Cytoscape.js, with no eval either
        assert got.status_code == 200 and got.headers["content-type"].startswith("text/javascript")
        assert b"eval(" not in got.content and b"new Function" not in got.content


def test_with_several_knowledge_bases_the_graph_asks_for_one(world) -> None:
    from test_workspaces import Vault, sync, use_vault, use_workspace

    from obsidian_mcp.workspace import Workspace

    work = make_remote(world["tmp"], "alice-work", {"Plan.md": "# Plan\n"})
    extra = Vault("work", world["tmp"] / "accounts" / "alice" / "work", str(work))
    with use_workspace(Workspace(vaults={"work": extra})), use_vault("work"):
        sync.ensure_clone()
        sync.pull()
    world["spaces"]["alice"].vaults["work"] = extra
    (page,) = run(browse(world, [("/dash/wikis?view=graph", "alice")]))
    assert page.status_code == 200 and 'id="graph"' not in page.text
    assert "one knowledge base at a time" in page.text
    assert "/dash/focus?vault=notes" in page.text and "/dash/focus?vault=work" in page.text


def test_an_embedding_app_adds_its_layer_and_panel_to_the_graph(world) -> None:
    from fasthtml.common import A, Span

    def layer(vault: str) -> GraphLayer:
        return GraphLayer(data=f"/app/graph?kb={vault}", panel="/app/entity", find="/app/find",
                          label="What Acme learned", key="Acme", note=Span("Counts from ", A("Acme", href="/k")))

    (page,) = run(browse(world, [("/dash/wikis?view=graph", "alice")], graph=layer))
    assert 'data-graph="/app/graph?kb=notes"' in page.text and 'data-panel="/app/entity"' in page.text
    assert 'data-find="/app/find"' in page.text and 'data-layer="What Acme learned"' in page.text
    assert 'data-layer-key="Acme"' in page.text
    assert "Your links" in page.text and "What Acme learned</label>" in page.text
    assert 'class="graph-note"' in page.text and 'href="/k"' in page.text

    (named,) = run(browse(world, [("/dash/wikis?view=graph", "alice")], graph=layer, graph_name="Memory"))
    assert 'href="/dash/wikis?view=graph" aria-current="page">Memory</a>' in named.text
    assert "<title>Memory" in named.text and ">Graph</a>" not in named.text

    (free,) = run(browse(world, [("/dash/wikis?view=graph", "alice")],
                         graph=lambda vault: GraphLayer(note="Acme Pro adds what your notes say.")))
    assert 'data-graph="/dash/wikis/graph/notes"' in free.text and "Acme Pro adds what your notes say." in free.text
    toggles = re.search(r'<div[^>]*id="graph-toggles"[^>]*>', free.text)
    assert toggles and "hidden" in toggles.group(0) and "Your links" not in free.text


def test_an_embedding_app_can_give_the_graph_its_own_tab(world) -> None:
    def layer(vault: str) -> GraphLayer:
        return GraphLayer(data=f"/app/graph?kb={vault}", label="What Acme learned", mark="used by Acme")

    tabs = {"tabs": lambda: (("Memory", "/graph"),), "graph": layer, "graph_tab": "Memory"}
    page, wikis, moved, theirs = run(browse(world, [("/dash/graph", "alice"), ("/dash/wikis", "alice"),
                                                    ("/dash/wikis?view=graph", "alice"), ("/dash/graph", "bob")],
                                            **tabs))
    assert page.status_code == 200 and 'class="graph-tab"' in page.text
    assert 'data-graph="/app/graph?kb=notes"' in page.text and 'data-layer-mark="used by Acme"' in page.text
    assert '<a href="/dash/graph" class="on">Memory</a>' in page.text and "<title>Memory" in page.text
    assert wikis.status_code == 200 and 'id="tree"' in wikis.text and "view=graph" not in wikis.text  # files only
    assert moved.status_code == 303 and moved.headers["location"] == "/dash/graph"
    assert theirs.status_code == 200 and "Ben Ito" not in theirs.text and "Tern" not in theirs.text  # their own
    (plain,) = run(browse(world, [("/dash/graph", "alice")]))  # no tab: the graph is Wikis' view
    assert plain.status_code == 303 and plain.headers["location"] == "/dash/wikis?view=graph"
    script = (assets.STATIC / "graph.js").read_text(encoding="utf-8")
    assert 'classList.contains("graph-tab")' in script  # the counts drawn as tiles there
    assert 'f.indexOf("nodes:") === 0' in script and 'node[mark > 0]' in script  # the app's flags and rings
    # an app that places every name says how many (``sky``), and the zoom draws from ``?sky=1``
    assert "data.sky > data.nodes.length" in script and "withQuery(urls.graph, { sky: 1 })" in script
    # phones draw the same map as fewer names, with the panel as a sheet, and a tile's names come from the sky
    css = (assets.STATIC / "graph.css").read_text(encoding="utf-8")
    assert "drawPhone" not in script and "nodes.slice(0, budget())" in script and "bringFiltered(f)" in script
    assert 'panel.setAttribute("data-sheet", state)' in script and '.graph-panel[data-sheet="full"]' in css
    # on a laptop the map is full width and the panel slides out over it; the map shows what's true now
    assert 'sideOut(true)' in script and ".graph-body:not(.side) .graph-panel" in css
    assert 'e.status !== "past"' in script and '"line-dashed"' not in script and "edge.past" not in script


def test_note_graph_keeps_to_the_most_connected_and_finds_by_name() -> None:
    from obsidian_mcp.links import Link, ParsedNote

    class Index:
        def __init__(self, n: int) -> None:
            self.notes = {f"N{i}.md": ParsedNote(f"N{i}.md") for i in range(n)}
            for i in range(1, n):  # a star: everything links to N0
                self.notes[f"N{i}.md"].links.append(Link("N0", 1, False, "N0.md"))

    g = NoteGraph(Index(200))
    view = g.view(limit=150)
    assert len(view["nodes"]) == 150 and view["more"] == 50 and view["nodes"][0]["id"] == "N0.md"
    assert view["nodes"][0]["importance"] == 3 and view["nodes"][-1]["importance"] == 1
    assert all(e["from"] in {n["id"] for n in view["nodes"]} for e in view["edges"])
    assert [f["id"] for f in g.find("n1", limit=3)] == ["N1.md", "N10.md", "N100.md"]
    assert g.find("   ") == [] and g.view("missing.md")["nodes"] == []
