# Vendored browser files

Pinned copies, served by the dashboard itself (`/dash/static/...`), so the note viewer
loads nothing from other sites. `note.js` loads them only on a note that needs them, and
`graph.js` loads Cytoscape.js only on the Wikis page's Graph view.

| Folder | Package | Version | Licence | Files kept |
| --- | --- | --- | --- | --- |
| `katex/` | [KaTeX](https://katex.org) | 0.19.1 | MIT (`katex/LICENSE`) | `dist/katex.min.js`, `dist/katex.min.css`, `dist/contrib/mhchem.min.js`, the 20 `dist/fonts/*.woff2` |
| `pele/` | [Pele](https://pele.run), Obsidian's diagram renderer | 1.13.0 | MIT (`pele/LICENSE`) | `dist/pele.global.js` |
| `cytoscape/` | [Cytoscape.js](https://js.cytoscape.org), the graph | 3.35.0 | MIT (`cytoscape/LICENSE`) | `dist/cytoscape.min.js` |

KaTeX and Pele came from the npm registry on 2026-11-23, Cytoscape.js on 2026-12-11, each
checked against the registry's integrity hash:

| Tarball | SHA-256 |
| --- | --- |
| `https://registry.npmjs.org/katex/-/katex-0.19.1.tgz` | `24da5a599eb2fcede2e270b99a6ff48bca816beecc95feeb84e8cccbd1bb34fd` |
| `https://registry.npmjs.org/pele/-/pele-1.13.0.tgz` | `00f879d86c5a6ece897ef70e18fd228a9952bba338a0cb1293b373900d7414bd` |
| `https://registry.npmjs.org/cytoscape/-/cytoscape-3.35.0.tgz` | `058a81a7534777ea68dc737e9b77bd5b701e00acd9bee246245a576eeeac32e6` |

Only the woff2 fonts are kept: every browser the dashboard supports reads them, and
`katex.min.css` lists them first.

To update one: download the new tarball, check its integrity hash against
`https://registry.npmjs.org/<package>/<version>`, copy the same files over, and change
the version and hash here. KaTeX releases before 0.18.2 had security advisories; keep a
current one. Cytoscape.js must stay free of `eval` and `new Function`: the dashboard's
script policy doesn't allow them (`grep -c "eval(" cytoscape/cytoscape.min.js` is 0).
