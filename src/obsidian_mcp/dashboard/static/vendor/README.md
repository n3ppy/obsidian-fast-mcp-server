# Vendored browser files

Pinned copies, served by the dashboard itself (`/dash/static/...`), so the note viewer
loads nothing from other sites. `note.js` loads them only on a note that needs them, and
`graph.js` loads Cytoscape.js and d3-force (the map's live physics) only on the Wikis page's
Graph view.

| Folder | Package | Version | Licence | Files kept |
| --- | --- | --- | --- | --- |
| `katex/` | [KaTeX](https://katex.org) | 0.19.1 | MIT (`katex/LICENSE`) | `dist/katex.min.js`, `dist/katex.min.css`, `dist/contrib/mhchem.min.js`, the 20 `dist/fonts/*.woff2` |
| `pele/` | [Pele](https://pele.run), Obsidian's diagram renderer | 1.13.0 | MIT (`pele/LICENSE`) | `dist/pele.global.js` |
| `cytoscape/` | [Cytoscape.js](https://js.cytoscape.org), the graph | 3.35.0 | MIT (`cytoscape/LICENSE`) | `dist/cytoscape.min.js` |
| `d3-force/` | [d3-force](https://d3js.org/d3-force), the graph's physics | 3.0.0 | ISC (`d3-force/LICENSE`) | `dist/d3-force.min.js` |
| `d3-dispatch/`, `d3-quadtree/`, `d3-timer/` | what d3-force needs | 3.0.1 each | ISC (each folder's `LICENSE`) | `dist/<package>.min.js` |

KaTeX and Pele came from the npm registry on 2026-11-23, Cytoscape.js on 2026-12-11, d3-force
and its three packages on 2026-12-14, each checked against the registry's integrity hash:

| Tarball | SHA-256 |
| --- | --- |
| `https://registry.npmjs.org/katex/-/katex-0.19.1.tgz` | `24da5a599eb2fcede2e270b99a6ff48bca816beecc95feeb84e8cccbd1bb34fd` |
| `https://registry.npmjs.org/pele/-/pele-1.13.0.tgz` | `00f879d86c5a6ece897ef70e18fd228a9952bba338a0cb1293b373900d7414bd` |
| `https://registry.npmjs.org/cytoscape/-/cytoscape-3.35.0.tgz` | `058a81a7534777ea68dc737e9b77bd5b701e00acd9bee246245a576eeeac32e6` |
| `https://registry.npmjs.org/d3-force/-/d3-force-3.0.0.tgz` | `deacfa7ecb466f88717fe1863347dd65e5a5422d9f8c893d771cb2a7f987fa15` |
| `https://registry.npmjs.org/d3-dispatch/-/d3-dispatch-3.0.1.tgz` | `3d1a0b5c003e0e9608ad57f6ca21a0c8368031fcbe5f5317fe4e50b3f797ea23` |
| `https://registry.npmjs.org/d3-quadtree/-/d3-quadtree-3.0.1.tgz` | `d4145e9cecca8a6077e1099de96375ec9923b0de0df4004bd98aafa17c2d557f` |
| `https://registry.npmjs.org/d3-timer/-/d3-timer-3.0.1.tgz` | `05cdf901e1876a7f24f4c365a879252752e22e3cc52b131ca616639f07e8ed05` |

Only the woff2 fonts are kept: every browser the dashboard supports reads them, and
`katex.min.css` lists them first.

To update one: download the new tarball, check its integrity hash against
`https://registry.npmjs.org/<package>/<version>`, copy the same files over, and change
the version and hash here. KaTeX releases before 0.18.2 had security advisories; keep a
current one. Cytoscape.js must stay free of `eval` and `new Function`: the dashboard's
script policy doesn't allow them (`grep -c "eval(" cytoscape/cytoscape.min.js` is 0); so must
the d3 files (0 each on 2026-12-14). `graph.js` loads the d3 files in the order d3-dispatch,
d3-quadtree, d3-timer, d3-force (`data-physics`): each adds to the one global `d3`.
