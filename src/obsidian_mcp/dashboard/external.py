"""Dashboard sign-in handled by an app that embeds the server (a hosted service).

The embedding app signs people in, picks their workspace for each request (see
``obsidian_mcp.workspace``) and tells the dashboard who is looking through the
callables below. They take no arguments: the app sets what they read (context
variables) before the dashboard sees the request. The dashboard then shows no login
of its own and trusts these answers completely.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


def _none() -> None:
    return None


def _no_items() -> tuple[tuple[str, str], ...]:
    return ()


def _nothing(vault: str, path: str) -> Any:
    return None


def _no_layer(vault: str) -> None:
    return None


@dataclass(frozen=True)
class GraphLayer:
    """What an embedding app adds to the Wikis graph of one vault. Every URL is the app's own
    and must answer only for that vault's owner. With ``data``, the app's graph replaces the
    core's notes-and-links graph: the same JSON (``graph.py``), plus edges of type ``fact``
    and nodes without a note, which the second toggle (``label``) shows and hides. ``panel``
    answers ``?id=`` with the selected node's panel (HTML, escaped by the app), and ``find``
    answers ``?q=`` with the filter's picks (JSON: ``[{"id", "name", "kind"}]``). ``key`` names
    the ``fact`` lines in the graph's key, e.g. the app's name ("fact" if empty). ``note`` is a
    line under the counts (FT), shown with or without data, e.g. what a paid plan adds. ``mark``
    names, in the key, the nodes the app rings (those whose ``mark`` is above 0)."""

    data: str = ""
    panel: str = ""
    find: str = ""
    label: str = ""
    key: str = ""
    note: Any = None
    mark: str = ""


@dataclass(frozen=True)
class ExternalAuth:
    user: Callable[[], str | None]  # label of the person signed in, or None
    login_url: str  # where signed-out visitors are sent
    logout_url: str  # POST target of the "Sign out" button
    csrf: Callable[[], str | None] = _none  # value the sign-out form must carry
    brand: str = "Vault dashboard"  # name in the header and page titles
    nav: tuple[tuple[str, str], ...] = ()  # extra header links: (label, href)
    banner: Callable[[], Any] | None = None  # shown at the top of the Overview, or None
    masthead: Any = None  # shown instead of the brand name at the top left (a logo, a link home)
    menu: Callable[[], tuple[tuple[Any, ...], ...]] = _no_items  # the account menu's pages: (label, href[, badge])
    # The vault switcher's own links, below the vaults: (label, href), e.g. "New knowledge
    # base". With any, the switcher shows even for a single vault.
    vault_links: Callable[[], tuple[tuple[str, str], ...]] = _no_items
    vault_words: tuple[str, str] = ("vault", "vaults")  # the app's word for a vault, on every page
    # The app's own tabs, before Health: (label, path inside the dashboard), e.g. ("Memory", "/memory").
    # The app serves those pages itself, with ``ui.page(..., tabs=...)``.
    tabs: Callable[[], tuple[tuple[str, str], ...]] = _no_items
    # On a note's page: buttons beside its GitHub link, and a section under it. Each gets the
    # vault's name and the note's path, and returns FT components or None.
    note_actions: Callable[[str, str], Any] = _nothing
    note_footer: Callable[[str, str], Any] = _nothing
    # The Wikis graph of a vault (by name): the app's layer and panel, or None for the core's own.
    graph: Callable[[str], GraphLayer | None] = _no_layer
    graph_name: str = "Graph"  # what the app calls the graph: Wikis' Files | Graph switch and the page's title
    # The graph as its own tab instead of a view of Wikis: the tab's label, which the app lists in
    # ``tabs`` with the path "/graph". Wikis then lists files only, and the graph's counts are
    # drawn as tiles, the figures the app most wants seen (``summary`` items' ``head``, ``detail``).
    graph_tab: str = ""
