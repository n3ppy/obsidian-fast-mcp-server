// The Wikis graph (graph.py): a vault's notes and links, or an embedding app's richer layer,
// drawn with Cytoscape.js (vendored, loaded only here). It stays small: the most connected
// first, then what the viewer searches for or clicks.
//
// - Names, labels and quotes are always text, never HTML: they come from notes. Panels are
//   HTML the server escaped.
// - Positions come from the server when it has them; notes without one are laid out once, here.
//   With d3-force loaded (vendored, ``data-physics``), the map then has live physics: links are
//   springs, names push apart, and each is pulled to its topic area. It opens settled; dragging a
//   name pulls its neighbours along. Never on its own for anyone who asks for less motion.
// - Every node is a plain circle, sized by importance: its kind is in the tooltip and the panel.
//   Lines run to the circle's edge.
// - Zooming in shows more, like a telescope: with an app that places every name on its map
//   (``sky``), less important names come in where you zoom, never more than the screen holds.
//   Circles keep about their size on screen as you zoom in, so the space between them opens and
//   the names coming in fit there.
// - Phones get the same map, with fewer names at first since the screen holds fewer: pinch to
//   zoom, a tap takes the nearest name, and the panel is a sheet over the foot of the screen.
// - Keys: Esc closes the panel, then clears the selection. The panel's list works without
//   the canvas.
// - Quiet by default: a few names per area are labelled, the rest as you hover, click or zoom in,
//   each on a halo of the page's colour, never a box. Nodes that carry an area (an app's topic
//   areas) are drawn on a soft disc with the area's name, and lines between areas as plainly as
//   any. A click centres the node and zooms in on its neighbours, never out.
(function () {
  "use strict";

  var root = document.getElementById("graph");
  if (!root) return;
  var urls = {
    graph: root.getAttribute("data-graph"), panel: root.getAttribute("data-panel"),
    find: root.getAttribute("data-find"), note: root.getAttribute("data-note"), cyto: root.getAttribute("data-cyto"),
  };
  var layerName = root.getAttribute("data-layer") || "";
  var layerKey = root.getAttribute("data-layer-key") || "fact"; // the key's word for the app's lines
  var markWord = root.getAttribute("data-layer-mark") || ""; // the key's word for the nodes the app rings
  var canvas = document.getElementById("graph-canvas");
  var panel = document.getElementById("graph-panel");
  var body = document.getElementById("graph-panel-body");
  var summary = document.getElementById("graph-summary");
  var keyRow = document.getElementById("graph-key");
  var toggles = document.getElementById("graph-toggles");
  var more = document.getElementById("graph-more");
  var finder = document.getElementById("graph-find");
  var picks = document.getElementById("graph-picks");
  var phone = window.matchMedia("(max-width: 759px), (max-height: 500px) and (pointer: coarse)"); // and phones on their side
  var cy = null, overview = null, colours = null, selected = null, tip = null;
  var hidden = { base: false, extra: false };
  var SIZE = { 1: 10, 2: 16, 3: 22 }; // the circle drawn; the hit area is at least 24px
  var HIT = { 1: 24, 2: 26, 3: 34 };
  // Zoomed in past the whole map, circles and lines are drawn smaller (shrink, in the map's units),
  // so they keep about their size on screen while the space between them grows.
  var shrink = 1, fitZoom = 0, KEEP = 1;
  var coarse = window.matchMedia("(pointer: coarse)"); // a finger: a tap takes the nearest name
  var KIND = { person: "person", project: "project", organisation: "organisation", place: "place", note: "note" };

  // -- fetching ---------------------------------------------------------------------------

  function withQuery(url, params) {
    var u = new URL(url, window.location.href);
    Object.keys(params).forEach(function (k) {
      if (params[k] !== null && params[k] !== undefined && params[k] !== "") u.searchParams.set(k, params[k]);
    });
    return u.toString();
  }

  function get(url, as) {
    return fetch(url, { credentials: "same-origin", headers: { accept: as === "json" ? "application/json" : "text/html" } })
      .then(function (r) {
        if (!r.ok) throw new Error(String(r.status));
        return as === "json" ? r.json().then(now) : r.text();
      });
  }
  // The map shows what's true now: a link that has ended is left off it (the panel's "Changed" keeps it).
  function now(d) {
    if (d && Array.isArray(d.edges)) d.edges = d.edges.filter(function (e) { return e.status !== "past"; });
    return d;
  }

  function say(text) {
    canvas.textContent = "";
    var p = document.createElement("p");
    p.className = "muted graph-empty";
    p.textContent = text;
    canvas.appendChild(p);
  }

  // -- colours, from the page's own tokens --------------------------------------------------

  function tokens() {
    var cs = getComputedStyle(document.documentElement);
    function v(name, fallback) { return (cs.getPropertyValue(name) || "").trim() || fallback; }
    return {
      paper: v("--paper", "") || v("--card", "#ffffff"), ink: v("--ink", "") || v("--fg", "#0e0e10"),
      muted: v("--muted", "#6b6b76"), line: v("--line", "#e8e8e0"), soft: v("--soft", "#f3f3ee"),
      series: v("--series", "") || v("--s0", "#5b3df5"), rose: v("--rose", "") || v("--err", "#b3263b"),
    };
  }

  // A plain dot, SIZE across. With a note it's solid, in the ink's colour; with none yet it's a ring
  // in the app's colour, hollow (the page's colour inside, so a line to its centre stops at it).
  var images = {};
  function image(size, note) {
    var k = [size, note, colours.paper, colours.ink, colours.series].join("|");
    if (images[k]) return images[k];
    var r = (SIZE[size] - 1.5) / 2;
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">' +
      (note ? '<circle cx="12" cy="12" r="' + (SIZE[size] / 2) + '" fill="' + colours.ink + '" fill-opacity="0.82"/>'
        : '<circle cx="12" cy="12" r="' + r + '" fill="' + colours.paper + '" stroke="' + colours.series +
          '" stroke-width="1.6"/>') + "</svg>";
    images[k] = "data:image/svg+xml;utf8," + encodeURIComponent(svg);
    return images[k];
  }

  // Labels stay the same size on screen at any zoom, and never overlap each other or cover a
  // node: the hovered and selected node first, then its neighbours, then by size and links, each
  // placed only where it fits. Small nodes join in once zoomed in, so more names appear the
  // closer you look.
  // Each node carries its label, the label's side and its drawing order as data (lab, side, z),
  // changed only when they change: Cytoscape redraws an element whose data changed, where a
  // label moved by a style function alone can keep a stale, blank texture.
  var measure = null, widths = {}, lastZoom = null, styledZoom = null;
  function fixed(px) { return function (ele) { return px / ele.cy().zoom(); }; }
  function shrunk(v) { return function () { return v * shrink; }; }
  function thin(v) { return function (ele) { return Math.max(v * shrink, v * 0.8 / ele.cy().zoom()); }; } // a line
  function shrinkAt(z) { return fitZoom && z > fitZoom ? Math.pow(fitZoom / z, KEEP) : 1; }
  // Where a label sits: below its node, or above, right or left where below is taken.
  function side(ele) { return ele.data("side") || "b"; }
  function size(n) { return SIZE[n.data("imp")]; } // at any zoom: what the physics keeps apart
  function drawn(n) { return size(n) * shrink; } // as drawn at this zoom
  function hitSize(ele) { // shrinks with the circle, but never under 24px on screen once zoomed in
    var hit = ele.data("hit");
    return Math.max(hit * shrink, Math.min(hit, 24 / ele.cy().zoom()));
  }
  function gap(ele) { return (drawn(ele) - hitSize(ele)) / 2; } // from the hit area to the shape
  function labelBox(p, h, w, s) { // on screen: p the node's centre, h its drawn half-size, w the label's width
    if (s === "b") return [p.x - w / 2, p.y + h - 2, p.x + w / 2, p.y + h + 20];
    if (s === "t") return [p.x - w / 2, p.y - h - 20, p.x + w / 2, p.y - h + 2];
    if (s === "r") return [p.x + h, p.y - 11, p.x + h + 4 + w, p.y + 11];
    return [p.x - h - 4 - w, p.y - 11, p.x - h, p.y + 11];
  }
  function textWidth(name) {
    if (widths[name] === undefined) {
      if (!measure) {
        measure = document.createElement("canvas").getContext("2d");
        measure.font = "12px system-ui, sans-serif";
      }
      widths[name] = measure.measureText(name).width;
    }
    return widths[name];
  }
  function first(n) {
    return n.hasClass("on") || n.hasClass("hover") || n.hasClass("lab") ? 2 : n.hasClass("near") || n.hasClass("hnear") ? 1 : 0;
  }
  // Names shown without asking: an area's few most important (hub), the rest once zoomed in.
  function quiet(n, z) {
    return !n.hasClass("near") && !n.hasClass("hnear") && !n.data("hub") && z < (n.data("imp") === 1 ? 2 : 1.5);
  }
  function things() { return cy.nodes().not(".hull"); }
  function placeLabels() {
    if (!cy) return;
    var z = cy.zoom(), W = cy.width(), H = cy.height(), taken = [], named = [], next = {}, order = {}, k = 0;
    var shown = things().filter(function (n) { return !n.hasClass("off"); });
    lastZoom = z;
    shrink = shrinkAt(z);
    var bodies = {}; // each node as drawn
    shown.forEach(function (n) {
      var p = n.renderedPosition(), h = drawn(n) * z / 2 + 1;
      bodies[n.id()] = [p.x - h, p.y - h, p.x + h, p.y + h, n.id()];
    });
    cy.nodes(".hull").not(".off").forEach(function (a) { // each area's name, above its disc, is taken first
      var p = a.renderedPosition(), top = p.y - a.data("w") * z / 2, w = textWidth(a.data("name").toUpperCase()) / 2 + 4;
      taken.push([p.x - w, top - 18, p.x + w, top + 2]);
    });
    var all = shown.filter(function (n) { return !n.hasClass("dim"); }) // a faded node is no obstacle
      .map(function (n) { return bodies[n.id()]; });
    function hits(r, boxes, own) { // own: a node whose body its own label may touch
      for (var i = 0; i < boxes.length; i++) {
        var t = boxes[i];
        if ((own === undefined || t[4] !== own) && r[0] < t[2] && r[2] > t[0] && r[1] < t[3] && r[3] > t[1]) return true;
      }
      return false;
    }
    shown.sort(function (a, b) {
      return first(b) - first(a) || b.data("imp") - a.data("imp") || b.degree() - a.degree();
    }).forEach(function (n) {
      var forced = first(n) === 2;
      if (!forced && (n.hasClass("dim") || quiet(n, z))) return;
      if (!forced && hits(bodies[n.id()], taken)) return; // under a more important name: left unnamed
      var p = n.renderedPosition(), w = textWidth(n.data("name")) + 8, h = drawn(n) * z / 2;
      var sides = ["b", "t", "r", "l"], at = null;
      function fits(r, obstacles) {
        return r[0] >= 2 && r[1] >= 2 && r[2] <= W - 2 && r[3] <= H - 2 && !hits(r, taken) && !hits(r, obstacles, n.id());
      }
      for (var i = 0; i < sides.length && !at; i++) {
        var r = labelBox(p, h, w, sides[i]);
        if (fits(r, all)) at = [sides[i], r];
      }
      // The largest may cover a node not named yet, which is less important, drawn above it.
      if (!at && (forced || n.data("imp") === 3)) {
        for (var j = 0; j < sides.length && !at; j++) {
          var r2 = labelBox(p, h, w, sides[j]);
          if (fits(r2, named)) at = [sides[j], r2];
        }
      }
      if (!at && forced) at = ["b", labelBox(p, h, w, "b")];
      if (!at) return;
      taken.push(at[1]);
      named.push(bodies[n.id()]);
      next[n.id()] = at[0];
      order[n.id()] = 1000 - k++; // the more important, the higher: a name is never under a later node
    });
    cy.batch(function () {
      things().forEach(function (n) {
        var at = next[n.id()], lab = at ? n.data("name") : "", zi = order[n.id()] || 0;
        if (n.data("lab") !== lab || n.data("side") !== (at || "b") || n.data("z") !== zi) {
          n.data({ lab: lab, side: at || "b", z: zi });
        }
      });
    });
    if (z !== styledZoom) { styledZoom = z; cy.style().update(); } // the sizes that follow the zoom
  }

  function styles() {
    return [
      { selector: "node", style: {
        "width": hitSize, "height": hitSize, "shape": "ellipse", "background-opacity": 0, "border-width": 0,
        "background-image": "data(img)", "background-fit": "none", "background-width": shrunk(24), "background-height": shrunk(24),
        "background-clip": "none", "bounds-expansion": 4, "label": "data(lab)", "font-size": fixed(12), "color": colours.ink,
        "font-family": "system-ui, sans-serif",
        "text-valign": function (ele) { var s = side(ele); return s === "b" ? "bottom" : s === "t" ? "top" : "center"; },
        "text-halign": function (ele) { var s = side(ele); return s === "r" ? "right" : s === "l" ? "left" : "center"; },
        "text-margin-y": function (ele) {
          var s = side(ele), m = gap(ele) + 2 / ele.cy().zoom();
          return s === "b" ? m : s === "t" ? -m : 0;
        },
        "text-margin-x": function (ele) {
          var s = side(ele), m = gap(ele) + 4 / ele.cy().zoom();
          return s === "r" ? m : s === "l" ? -m : 0;
        },
        // A halo of the page's colour behind each name, not a box: the name reads over lines and
        // nodes without hiding them.
        "text-outline-color": colours.paper, "text-outline-width": fixed(3), "text-outline-opacity": 0.9,
        "overlay-opacity": 0, "underlay-color": colours.ink,
        "underlay-opacity": 0, "underlay-padding": shrunk(5), "underlay-shape": "ellipse",
        // areas' discs under the lines, the lines under the nodes; named nodes above the rest, the
        // more important higher
        "z-index-compare": "manual", "z-index": function (ele) { return (ele.data("z") || 0) + 2; },
      } },
      { selector: "node.near", style: { "z-index": 1500 } }, // a chosen node's neighbours above the dimmed rest
      { selector: "node.hover, node.on", style: { "z-index": 2000 } },
      // The halo marks the chosen node. Not a bolder name: a weight drawn the first time can come out
      // blank while the font loads, and Cytoscape keeps the blank.
      { selector: "node.on", style: { "underlay-opacity": 0.16 } },
      // A node the app marks (``mark``, e.g. what Claude recalled): a ring of the app's colour.
      { selector: "node[mark > 0]", style: { "underlay-color": colours.series, "underlay-opacity": 0.3,
        "underlay-padding": shrunk(7) } },
      { selector: "edge", style: {
        // to each node's centre, under its circle: the line meets the circle, not the larger hit area
        "source-endpoint": "inside-to-node", "target-endpoint": "inside-to-node",
        "width": thin(1), "line-color": colours.muted, "curve-style": "straight", "overlay-opacity": 0, "font-size": fixed(11),
        "font-family": "system-ui, sans-serif", "color": colours.ink, "text-outline-color": colours.paper,
        "text-outline-width": fixed(3), "text-outline-opacity": 0.9, "text-rotation": "autorotate",
        "z-index-compare": "manual", "z-index": 1,
      } },
      { selector: "edge.fact", style: { "width": thin(1.5), "line-color": colours.series } },
      { selector: "edge", style: { "opacity": 0.45 } }, // quiet until a node is hovered or chosen
      { selector: "edge.fact", style: { "opacity": 0.3 } },
      { selector: "edge.link", style: { "opacity": 0.18 } }, // your links quieter than what the app learned
      { selector: "edge.far", style: { "opacity": 0.06 } }, // zoomed in, to a name off screen
      { selector: "edge.hover, edge.on, edge.near, edge.lit", style: { "opacity": 1 } },
      { selector: "edge.disputed", style: { "line-color": colours.rose, "label": "!", "color": colours.rose } },
      { selector: "edge.fact.hover, edge.fact.on", style: { "label": "data(label)" } }, // the panel lists the rest
      { selector: "edge.disputed.hover, edge.disputed.on", style: { "label": "data(flag)" } },
      { selector: "edge.on", style: { "width": thin(2.5) } },
      { selector: "node.hull", style: { // an area: a soft disc under its nodes, its name inside the top
        "shape": "ellipse", "width": "data(w)", "height": "data(w)", "background-color": colours.soft,
        "background-opacity": 1, "background-image": "none", "border-width": 1, "border-color": colours.line,
        "label": "data(name)", "text-valign": "top", "text-halign": "center", "text-margin-x": 0,
        "text-margin-y": fixed(-4), "text-transform": "uppercase", "font-size": fixed(11), "color": colours.muted,
        "text-outline-width": 0, "z-index-compare": "manual", "z-index": 0, "events": "no",
      } },
      { selector: ".dim", style: { "opacity": 0.14 } },
      { selector: "edge.far.dim", style: { "opacity": 0.04 } },
      { selector: "edge.faint", style: { "opacity": 0.03 } },
      { selector: ".off", style: { "display": "none" } },
    ];
  }

  // -- elements -----------------------------------------------------------------------------

  function kindOf(n) { return KIND[n.kind] || "other"; }

  function recent(n, data) {
    return !!(n.changed && data.recent && n.changed >= data.recent);
  }

  function nodeElement(n, data) {
    var imp = n.importance || 1;
    return { group: "nodes", data: {
      id: n.id, name: n.name, lab: "", side: "b", z: 0, kind: kindOf(n), note: n.note || "", imp: imp, facts: n.facts || 0,
      hit: HIT[imp], img: image(imp, !!n.note), disputed: n.disputed || 0,
      changed: recent(n, data) ? 1 : 0, mark: n.mark || 0, raw: n,
    }, classes: n.note ? "base" : "extra" };
  }

  function edgeId(e) { return [e.type, e.from, e.to, e.label || "", e.status || "", e.since || ""].join("\u0001"); }

  function edgeElement(e) {
    var fact = e.type === "fact";
    var label = e.label || "";
    return { group: "edges", data: {
      id: edgeId(e), source: e.from, target: e.to, label: label, flag: "! " + label, raw: e,
    }, classes: (fact ? "fact extra " : "link base ") + (e.status === "past" ? "past " : "") +
      (e.status === "disputed" ? "disputed" : "") };
  }

  function scale() {
    var r = canvas.getBoundingClientRect();
    return Math.max(220, Math.min(r.width, r.height || r.width) * 0.46);
  }

  function seeded(id) { // a stable spot on a ring, for a node with no position yet
    var h = 2166136261;
    for (var i = 0; i < id.length; i++) { h ^= id.charCodeAt(i); h = Math.imul(h, 16777619); }
    var a = ((h >>> 0) % 3600) / 3600 * Math.PI * 2, r = 0.55 + (((h >>> 12) % 1000) / 1000) * 0.45;
    return { x: Math.cos(a) * r, y: Math.sin(a) * r };
  }

  // A force-directed layout for a graph that comes without positions (Fruchterman and Reingold:
  // repulsion k²/d between every pair, a light pull d²/k along links, each step at most a
  // temperature that cools to nothing), with a pull to the centre so lone notes stay near. From
  // the same start every time, so the same notes make the same map. Positions about [-1, 1].
  var GRAVITY = 4, PULL = 0.25, STEP = 0.02, STEPS = 120;
  function settle(nodes, edges) {
    var n = nodes.length, x = new Float64Array(n), y = new Float64Array(n), at = {}, i, j;
    nodes.forEach(function (node, i2) {
      var p = typeof node.x === "number" ? { x: node.x, y: node.y } : seeded(node.id);
      x[i2] = p.x; y[i2] = p.y; at[node.id] = i2;
    });
    var src = [], dst = [];
    edges.forEach(function (e) {
      var a = at[e.from], b = at[e.to];
      if (a !== undefined && b !== undefined && a !== b) { src.push(a); dst.push(b); }
    });
    var k = 2 / Math.sqrt(n), k2 = k * k, t = 0.2, cool = t / (STEPS + 1);
    var fx = new Float64Array(n), fy = new Float64Array(n);
    for (var step = 0; step < STEPS; step++) {
      fx.fill(0); fy.fill(0);
      for (i = 0; i < n; i++) {
        for (j = i + 1; j < n; j++) {
          var dx = x[i] - x[j], dy = y[i] - y[j], d2 = dx * dx + dy * dy;
          var f = k2 / (d2 < 1e-4 ? 1e-4 : d2);
          fx[i] += dx * f; fy[i] += dy * f; fx[j] -= dx * f; fy[j] -= dy * f;
        }
      }
      for (var e = 0; e < src.length; e++) {
        var a = src[e], b = dst[e], ex = x[a] - x[b], ey = y[a] - y[b];
        var g = PULL * Math.sqrt(ex * ex + ey * ey) / k;
        fx[a] -= ex * g; fy[a] -= ey * g; fx[b] += ex * g; fy[b] += ey * g;
      }
      for (i = 0; i < n; i++) {
        fx[i] -= GRAVITY * x[i]; fy[i] -= GRAVITY * y[i];
        var len = Math.sqrt(fx[i] * fx[i] + fy[i] * fy[i]) || 1e-9, go = Math.min(t / len, STEP);
        x[i] += fx[i] * go; y[i] += fy[i] * go;
      }
      t -= cool;
    }
    var out = {};
    nodes.forEach(function (node, i2) { out[node.id] = { x: x[i2], y: y[i2] }; });
    return out;
  }

  function draw(data, focus) {
    var s = scale(), els = [], have = {};
    drawScale = s;
    forgetZoom();
    fitZoom = 0;
    // With a sky to zoom into, as many as the screen holds; the rest come in as it's zoomed.
    var nodes = data.sky > data.nodes.length ? data.nodes.slice(0, budget()) : data.nodes;
    var placed = nodes.filter(function (n) { return typeof n.x === "number"; }).length;
    var laid = placed < nodes.length / 2 && nodes.length > 2 ? settle(nodes, data.edges) : null;
    nodes.forEach(function (n) {
      var el = nodeElement(n, data);
      var p = laid ? laid[n.id] : typeof n.x === "number" ? { x: n.x, y: n.y } : seeded(n.id);
      el.position = { x: p.x * s, y: p.y * s };
      els.push(el);
      have[n.id] = true;
      base[n.id] = true;
    });
    data.edges.forEach(function (e) { if (have[e.from] && have[e.to]) els.push(edgeElement(e)); });
    markHubs(els);
    els = areaDiscs(els).concat(els); // drawn first, so under the rest
    stopPhysics();
    if (cy) cy.destroy();
    cy = window.cytoscape({
      container: canvas, elements: els, style: styles(), layout: { name: "preset" },
      minZoom: 0.2, maxZoom: 3, boxSelectionEnabled: false, autoungrabify: !physical() || coarse.matches,
      selectionType: "single",
    });
    lastZoom = styledZoom = null;
    wire();
    wirePhysics();
    applyHidden();
    startPhysics(true);
    cy.fit(undefined, 24);
    fitZoom = cy.zoom();
    placeLabels();
    if (focus) select(focus, false);
    askSky(data);
  }

  // The names labelled before anything is hovered, clicked or zoomed: in each area its two most
  // important, four of those in none; with no areas at all, the ten most important.
  function markHubs(els) {
    var nodes = els.filter(function (e) { return e.group === "nodes"; }), groups = {}, any = false;
    nodes.forEach(function (e) {
      var a = e.data.raw.area || "";
      if (a) any = true;
      (groups[a] = groups[a] || []).push(e);
      if (e.data.mark) e.data.hub = 1; // a marked node is named too
    });
    Object.keys(groups).forEach(function (a) {
      groups[a].sort(function (x, y) { return y.data.imp - x.data.imp || y.data.facts - x.data.facts; })
        .slice(0, !any ? 10 : a ? 2 : 4).forEach(function (e) { e.data.hub = 1; });
    });
  }

  // A soft disc under each area with three or more nodes drawn, its name inside the top: around
  // its centre, out to all but its farthest few.
  function disc(ps) {
    var cx = 0, cy0 = 0;
    ps.forEach(function (p) { cx += p.x; cy0 += p.y; });
    cx /= ps.length; cy0 /= ps.length;
    var ds = ps.map(function (p) { return Math.sqrt((p.x - cx) * (p.x - cx) + (p.y - cy0) * (p.y - cy0)); })
      .sort(function (x, y) { return x - y; });
    return { x: cx, y: cy0, w: 2 * (ds[Math.min(ds.length - 1, Math.floor(ds.length * 0.9))] + 30) };
  }

  function areaDiscs(els) {
    var groups = {}, out = [];
    els.forEach(function (e) {
      var a = e.group === "nodes" && e.data.raw && e.data.raw.area;
      if (a) (groups[a] = groups[a] || []).push(e.position);
    });
    Object.keys(groups).sort().forEach(function (a) {
      var ps = groups[a];
      if (ps.length < 3) return;
      out.push(discElement(a, disc(ps)));
    });
    return out;
  }

  function discElement(a, d) {
    return { group: "nodes", data: { id: "area\u0001" + a, name: a, w: d.w, z: 0, raw: {}, kind: "hull", imp: 1, hit: 0,
      img: "none", lab: "", side: "b" }, classes: "hull", position: { x: d.x, y: d.y }, selectable: false, grabbable: false };
  }

  // Each area's disc around its names shown, as they move or as the zoom brings more in: an area
  // with under three names shown has none, and one the zoom fills gets one.
  function refreshDiscs() {
    if (!cy) return;
    var groups = {};
    things().forEach(function (n) {
      var a = (n.data("raw") || {}).area;
      if (a && !n.hasClass("off")) (groups[a] = groups[a] || []).push(n.position());
    });
    cy.batch(function () {
      Object.keys(groups).forEach(function (a) {
        if (groups[a].length >= 3 && !cy.getElementById("area\u0001" + a).length) cy.add(discElement(a, disc(groups[a])));
      });
      cy.nodes(".hull").forEach(function (h) {
        var ps = groups[h.data("name")];
        if (!ps || ps.length < 3) { h.addClass("off"); return; }
        var d = disc(ps);
        h.removeClass("off");
        h.position({ x: d.x, y: d.y });
        if (Math.abs(h.data("w") - d.w) > 0.5) h.data("w", d.w);
      });
    });
  }

  // -- physics ------------------------------------------------------------------------------------
  // Live forces, with d3-force (vendored; without it the map is drawn still). Links are springs,
  // lighter between two areas; names push each other apart and never overlap; each is pulled to its
  // area's centre. The areas keep the directions the server's layout gave them round the map, drawn
  // in as close as the names shown let them, so no two lie on each other. The forces run before the
  // map is shown, so it opens settled, then finish live for a moment. Dragging a name pulls its
  // neighbours along and lets them settle when it's let go; adding names, or hiding a layer, lets
  // the rest settle again. For anyone who asks for less motion, nothing moves on its own.
  // In the map's units, where a node is SIZE across: room is the least gap between two circles, spread
  // an area's radius per square root of its names, gap between two areas' discs.
  var FORCE = { room: 7, charge: -30, reach: 200, link: 30, across: 0.02, pull: 0.2, spread: 15, gap: 100 };
  var sim = null, simNodes = [], simAt = {}, dragged = null, labelled = 0, squeeze = 1, centres = {};
  var physicsUrls = (root.getAttribute("data-physics") || "").split(/\s+/).filter(Boolean);
  function physical() { return !!(window.d3 && window.d3.forceSimulation); }
  function stopPhysics() {
    if (sim) sim.stop();
    sim = null; simNodes = []; simAt = {}; dragged = null;
  }
  function home(o) { return centres[o.area] || o; } // a name in an area with no centre stays where it is
  // A name as the physics has it: as big as it's drawn at the zoom that brought it in, or as on the
  // whole map.
  function particle(n) {
    var p = n.position(), k = zoomed[n.id()] || 1;
    return { id: n.id(), x: p.x, y: p.y, area: (n.data("raw") || {}).area || "", r: size(n) / 2 * k,
      pad: FORCE.room / 2 * k, ele: n };
  }

  // The springs between the names simulated: weaker for well-linked names, and between two areas.
  function springs() {
    var degree = {}, links = [];
    cy.edges().forEach(function (e) {
      var a = simAt[e.data("source")], b = simAt[e.data("target")];
      if (!a || !b || a === b || e.hasClass("off")) return;
      degree[a.id] = (degree[a.id] || 0) + 1;
      degree[b.id] = (degree[b.id] || 0) + 1;
      links.push({ source: a, target: b, across: a.area !== b.area });
    });
    links.forEach(function (l) {
      l.strength = (l.across ? FORCE.across : 1) / Math.min(degree[l.source.id], degree[l.target.id]);
    });
    return links;
  }

  // The names drawn and shown, simulated from where they are, without starting the forces: for
  // names the zoom added or took away. Those already simulated keep their speed.
  function resim() {
    if (!sim) return;
    var next = [], at = {};
    things().forEach(function (n) {
      if (n.hasClass("off")) return;
      var o = simAt[n.id()] || particle(n);
      o.ele = n;
      next.push(o);
      at[o.id] = o;
    });
    simNodes = next;
    simAt = at;
    sim.nodes(simNodes);
    sim.force("link").links(springs());
  }

  // Each area's centre: its names' middle, and the middle for names in no area; then all of them
  // moved in or out together, until the two closest areas are just clear of each other.
  function areaCentres(nodes) {
    var sum = {}, out = {}, f = 0, keys, i, j;
    nodes.forEach(function (o) {
      var c = sum[o.area] || (sum[o.area] = { x: 0, y: 0, n: 0 });
      c.x += o.x; c.y += o.y; c.n++;
    });
    keys = Object.keys(sum);
    keys.forEach(function (a) {
      var c = sum[a];
      out[a] = { x: a ? c.x / c.n : 0, y: a ? c.y / c.n : 0, r: FORCE.spread * Math.sqrt(c.n) };
    });
    for (i = 0; i < keys.length; i++) {
      for (j = i + 1; j < keys.length; j++) {
        var a = out[keys[i]], b = out[keys[j]], d = Math.sqrt((a.x - b.x) * (a.x - b.x) + (a.y - b.y) * (a.y - b.y));
        if (d > 1e-6) f = Math.max(f, (a.r + b.r + FORCE.gap) / d);
      }
    }
    if (!f) f = 1;
    keys.forEach(function (a) { out[a].x *= f; out[a].y *= f; });
    return { at: out, f: f };
  }

  // fresh: a map just drawn, at the server's positions: drawn in to fit, settled before it's shown.
  // Otherwise names were added or hidden: the rest settle again, from where they are.
  function startPhysics(fresh) {
    stopPhysics();
    if (!cy || !physical()) return;
    var d3 = window.d3;
    simNodes = things().filter(function (n) { return !n.hasClass("off"); }).map(function (n) {
      var o = particle(n);
      simAt[o.id] = o;
      return o;
    });
    if (!simNodes.length) return;
    var found = areaCentres(simNodes);
    centres = found.at;
    if (fresh) { // the server's map as a whole, drawn in (or out) to the names shown
      squeeze = found.f;
      simNodes.forEach(function (o) { o.x *= found.f; o.y *= found.f; });
    }
    sim = d3.forceSimulation(simNodes).stop()
      .force("link", d3.forceLink(springs()).distance(function (l) { return FORCE.link + l.source.r + l.target.r; })
        .strength(function (l) { return l.strength; }))
      .force("charge", d3.forceManyBody().strength(FORCE.charge).distanceMax(FORCE.reach))
      .force("collide", d3.forceCollide(function (o) { return o.r + o.pad; }).iterations(2))
      .force("x", d3.forceX(function (o) { return home(o).x; }).strength(FORCE.pull))
      .force("y", d3.forceY(function (o) { return home(o).y; }).strength(FORCE.pull))
      .on("tick", function () { paint(false); })
      .on("end", function () { paint(true); placeAgain(); });
    if (fresh || still.matches) { // settled out of sight (tick() draws nothing), then shown
      sim.alpha(fresh ? 1 : 0.4);
      var until = still.matches ? sim.alphaMin() : 0.04;
      while (sim.alpha() > until) sim.tick();
      paint(true);
      if (!still.matches) sim.restart(); // the last of it, live
      else placeAgain();
    } else {
      sim.alpha(0.4).restart();
    }
  }

  // The nodes where the forces have them, and the areas' discs around them; names placed again
  // a few times a second while they move, and when they stop.
  function paint(done) {
    if (!cy || !simNodes.length) return;
    cy.batch(function () {
      simNodes.forEach(function (o) { if (o !== dragged) o.ele.position({ x: o.x, y: o.y }); });
    });
    refreshDiscs();
    var now = Date.now();
    if (done || now - labelled > 300) { labelled = now; placeLabels(); }
  }

  // Dragging a name: it follows the pointer, its neighbours follow it, and when it's let go the
  // forces take it back among them. Without physics, or with less motion asked for, only it moves.
  function wirePhysics() {
    cy.on("drag", "node", function (evt) {
      var o = sim && !still.matches && simAt[evt.target.id()];
      if (!o) return;
      var p = evt.target.position();
      o.fx = p.x; o.fy = p.y;
      if (dragged !== o) { dragged = o; hideTip(); sim.alphaTarget(0.3).restart(); }
    });
    cy.on("free", "node", function (evt) {
      var o = sim && simAt[evt.target.id()];
      if (!o || dragged !== o) return;
      o.fx = o.fy = null;
      dragged = null;
      sim.alphaTarget(0);
    });
  }

  // -- the sky: more names as the map is zoomed in ------------------------------------------------
  // The default view draws the most important names. An app that places every name on its map says
  // how many (``sky``), and the rest come after: each where the server put it, moved as the physics
  // moved the drawn names nearest it in its area. Each follows the drawn name nearest it while the
  // map moves, is placed again when it comes to rest, and is nudged clear of the rest when drawn.
  // Zoomed in, the most important names in view are drawn, never more on screen than it holds with
  // those always there: like a telescope, less important names come in where you look and go as you zoom
  // out. The default view's names stay, and so do those asked for (a search, "Show connections", a
  // click). A name comes in where it belongs, and nothing else moves.
  var sky = null, base = {}, kept = {}, zoomed = {}, drawScale = 1; // zoomed: each name's shrink when it came in

  // How many names the map holds on screen: 150 on a laptop's, fewer on a phone's.
  function budget() {
    var r = canvas.getBoundingClientRect();
    return Math.round(Math.max(60, Math.min(150, r.width * r.height / 1800)));
  }

  function forgetZoom() { // a new map: only the default view's names, nothing marked, and the sky to place again
    marked = null;
    base = {};
    kept = {};
    zoomed = {};
    if (sky) sky.placed = false;
  }
  function placeAgain() { if (sky && sky.placed) placeSky(); } // the map came to rest

  function askSky(data) {
    if (!(data.sky > data.nodes.length)) return;
    var ready = sky ? Promise.resolve(sky) : get(withQuery(urls.graph, { sky: 1 }), "json").then(function (d) {
      if (!d.nodes || !d.nodes.length) return null;
      sky = { order: [], at: {}, around: {}, total: d.total || d.nodes.length, placed: false };
      d.nodes.forEach(function (n, i) { sky.order.push(n.id); sky.at[n.id] = { n: n, rank: i, x: 0, y: 0 }; });
      (d.edges || []).forEach(function (e) {
        (sky.around[e.from] = sky.around[e.from] || []).push(e);
        (sky.around[e.to] = sky.around[e.to] || []).push(e);
      });
      return sky;
    });
    ready.then(function (got) { if (got && cy) placeSky(); })
      .catch(function () { /* drawn without: the filter still finds the rest */ });
  }

  function nearest(pool, x, y, k) { // the k in pool nearest (x, y), nearest first
    var best = [];
    pool.forEach(function (r) {
      var dx = r.qx - x, dy = r.qy - y, d2 = dx * dx + dy * dy;
      if (best.length === k && d2 >= best[k - 1].d2) return;
      best.push({ r: r, d2: d2 });
      best.sort(function (a, b) { return a.d2 - b.d2; });
      if (best.length > k) best.pop();
    });
    return best;
  }

  function placeSky() {
    if (!cy || !sky) return;
    var f = drawScale * squeeze, refs = [], byArea = {};
    things().forEach(function (n) { // each name shown: where the server put it, and how far the physics moved it
      var raw = n.data("raw") || {};
      if (typeof raw.x !== "number" || n.hasClass("off")) return;
      var p = n.position(), r = { id: n.id(), qx: raw.x * f, qy: raw.y * f, area: raw.area || "" };
      r.dx = p.x - r.qx;
      r.dy = p.y - r.qy;
      refs.push(r);
      (byArea[r.area] = byArea[r.area] || []).push(r);
    });
    if (!refs.length) return;
    sky.order.forEach(function (id) {
      var o = sky.at[id], n = o.n;
      o.anchor = null;
      if (cy.getElementById(id).length) return; // drawn: where the physics has it
      var qx = n.x * f, qy = n.y * f, near = nearest(byArea[n.area || ""] || refs, qx, qy, 3), wx = 0, wy = 0, ws = 0;
      near.forEach(function (b) { var w = 1 / (b.d2 + 1); wx += b.r.dx * w; wy += b.r.dy * w; ws += w; });
      o.x = qx + (ws ? wx / ws : 0);
      o.y = qy + (ws ? wy / ws : 0);
      if (near.length) o.anchor = near[0].r.id;
      anchorNow(o);
    });
    sky.placed = true;
    if (!lod()) renderMore(overview);
  }

  // Names about to be drawn, apart from each other and from the names in view, each as near its
  // spot as it can be; those drawn stay where they are. All k times their size: 1 for names that
  // stay at every zoom, the zoom's shrink for those it brings in, which fit where it opened space.
  function nudge(spots, k) {
    var d3 = window.d3, ext = cy.extent(), m = 60, bodies = [];
    things().forEach(function (n) {
      var p = n.position();
      if (n.hasClass("off") || p.x < ext.x1 - m || p.x > ext.x2 + m || p.y < ext.y1 - m || p.y > ext.y2 + m) return;
      bodies.push({ x: p.x, y: p.y, fx: p.x, fy: p.y, tx: p.x, ty: p.y, r: size(n) / 2 * k });
    });
    var loose = spots.map(function (s) { return { x: s.x, y: s.y, tx: s.x, ty: s.y, r: s.r * k, s: s }; });
    var spread = d3.forceSimulation(bodies.concat(loose)).stop().alphaDecay(0.15)
      .force("collide", d3.forceCollide(function (b) { return b.r + FORCE.room / 2 * k; }).iterations(2))
      .force("x", d3.forceX(function (b) { return b.tx; }).strength(0.3))
      .force("y", d3.forceY(function (b) { return b.ty; }).strength(0.3));
    for (var i = 0; i < 30; i++) spread.tick();
    loose.forEach(function (b) { b.s.x = b.x; b.s.y = b.y; });
  }

  // A name not drawn follows the drawn name it was placed by, if that one is dragged.
  function anchorNow(o) {
    var a = o.anchor ? cy.getElementById(o.anchor) : null;
    if (a && a.length) { var p = a.position(); o.ax = p.x; o.ay = p.y; } else o.anchor = null;
  }
  function where(o) {
    var a = o.anchor ? cy.getElementById(o.anchor) : null;
    if (!a || !a.length) return { x: o.x, y: o.y };
    var p = a.position();
    return { x: o.x + p.x - o.ax, y: o.y + p.y - o.ay };
  }

  // Names from the sky drawn, with their lines to names already drawn; faded in, unless less motion
  // is asked for or something is chosen (it would fade in bright, then dim).
  function addFromSky(ids, k) {
    var els = [], lines = {}, have = {};
    ids.forEach(function (id) { have[id] = true; });
    function there(id) { return have[id] || cy.getElementById(id).length > 0; }
    var spots = ids.map(function (id) {
      var o = sky.at[id], at = where(o);
      return { x: at.x, y: at.y, r: SIZE[o.n.importance || 1] / 2 };
    });
    if (physical()) nudge(spots, k);
    ids.forEach(function (id, i) {
      var o = sky.at[id], el = nodeElement(o.n, overview);
      el.position = { x: spots[i].x, y: spots[i].y };
      els.push(el);
      (sky.around[id] || []).forEach(function (e) {
        var k = edgeId(e);
        if (!lines[k] && there(e.from) && there(e.to) && !cy.getElementById(k).length) lines[k] = edgeElement(e);
      });
    });
    var fresh = cy.add(els.concat(Object.keys(lines).map(function (k) { return lines[k]; })));
    if (still.matches || marked) return;
    fresh.nodes().forEach(function (n) {
      n.style("opacity", 0);
      n.animate({ style: { opacity: 1 }, duration: 320, complete: function () { n.removeStyle("opacity"); } });
    });
  }

  function drawnChanged() { // names added or taken away: hidden as their layer is, simulated, in their discs
    markHidden();
    resim();
    refreshDiscs();
  }

  function bring(ids) { // names drawn to stay: a search, "Show connections", a click
    var add = [];
    ids.forEach(function (id) {
      var here = cy.getElementById(id).length > 0;
      if (!here && !sky.at[id]) return;
      kept[id] = true;
      delete zoomed[id];
      if (!here) add.push(id);
    });
    if (add.length) addFromSky(add, 1);
    drawnChanged();
    renderMore(overview);
  }

  // The names the zoom shows: in view (and a little beyond), the chosen name's neighbours first, then
  // the most important, until the screen holds what it can (budget) with those always drawn. True if it changed
  // what's drawn (and placed the names).
  function lod() {
    if (!cy || !sky || !sky.placed) return false;
    var ext = cy.extent(), mx = ext.w * 0.05, my = ext.h * 0.05;
    function inView(p) { return p.x > ext.x1 - mx && p.x < ext.x2 + mx && p.y > ext.y1 - my && p.y < ext.y2 + my; }
    var room = budget(), k = shrinkAt(cy.zoom()), want = {}, first = {}, i;
    things().forEach(function (n) {
      if ((base[n.id()] || kept[n.id()]) && !n.hasClass("off") && inView(n.position())) room--;
    });
    var chosen = selected && cy.getElementById(selected).hasClass("on") ? selected : null;
    ((chosen && sky.around[chosen]) || []).forEach(function (e) { first[e.from === chosen ? e.to : e.from] = 1; });
    var order = Object.keys(first).length ? sky.order.filter(function (id) { return first[id]; })
      .concat(sky.order.filter(function (id) { return !first[id]; })) : sky.order;
    for (i = 0; i < order.length && room > 0; i++) {
      var id = order[i], o = sky.at[id];
      if (base[id] || kept[id] || (hidden.extra && !o.n.note)) continue;
      var node = zoomed[id] ? cy.getElementById(id) : null;
      if (!inView(node && node.length ? node.position() : where(o))) continue;
      want[id] = true;
      room--;
    }
    var gone = cy.collection(), add = [];
    Object.keys(zoomed).forEach(function (id) {
      if (want[id]) return;
      var node = cy.getElementById(id), o = sky.at[id];
      if (node.length) { // remembered where it is now, for when it comes back
        var p = node.position();
        o.x = p.x;
        o.y = p.y;
        anchorNow(o);
        gone = gone.union(node);
      }
      delete zoomed[id];
    });
    Object.keys(want).forEach(function (id) { if (!zoomed[id]) { zoomed[id] = k; add.push(id); } });
    if (!gone.length && !add.length) return false;
    if (gone.length) cy.remove(gone);
    if (add.length) addFromSky(add, k);
    drawnChanged();
    if (marked) marked();
    else placeLabels();
    renderMore(overview);
    return true;
  }

  // -- selection, focus, expand -------------------------------------------------------------

  // What's marked (a chosen node, a line or a tile's filter), as a way to mark it again: names the
  // zoom brings in are dimmed or lit as the rest are.
  var marked = null;
  function clearMarks(keep) {
    marked = null;
    pressed(null);
    if (!cy) return;
    cy.elements().removeClass("dim on near faint");
    if (!keep) placeLabels();
  }

  function highlight(node) {
    clearMarks(true);
    var hood = node.closedNeighborhood(), id = node.id();
    cy.elements().not(hood).addClass("dim");
    hood.addClass("near");
    node.addClass("on");
    marked = function () { var again = cy.getElementById(id); if (again.length) highlight(again); };
    placeLabels();
  }

  function select(id, move) {
    var node = cy && cy.getElementById(id);
    if (!node || !node.length) return;
    if (zoomed[id]) { // shown by the zoom, now chosen: it stays, and the physics gives it its room
      kept[id] = true;
      delete zoomed[id];
      if (simAt[id]) { simAt[id].r = size(node) / 2; simAt[id].pad = FORCE.room / 2; }
    }
    selected = id;
    sideOut(true); // the side panel out first, so the name is centred in the map left of it
    if (move !== false) inSight(); // a phone's map scrolled up first, so there's room above the sheet
    // Centred at once, then named: the names are placed where they'll be seen, and a name changed
    // mid-animation can come out blank (Cytoscape keeps the texture it drew while moving).
    if (move === "zoom") zoomTo(node);
    else if (move !== false) centreOn(node);
    highlight(node);
    openPanel(id);
  }

  // A click centres the node and zooms in until its neighbours fill the view, at most to 1.6 and
  // never out; at once for anyone who asks for less motion. Names are placed when it lands.
  var moving = false, still = window.matchMedia("(prefers-reduced-motion: reduce)");
  function zoomTo(node) {
    var bb = node.closedNeighborhood().nodes().boundingBox(), band = clear(), W = band.right - band.left, H = band.bottom - band.top;
    var z = Math.min(cy.maxZoom(), Math.max(cy.zoom(),
      Math.min(1.6, W / (bb.w + Math.min(240, W * 0.4)), H / (bb.h + Math.min(160, H * 0.4)))));
    var p = node.position(), pan = { x: (band.left + band.right) / 2 - p.x * z, y: (band.top + band.bottom) / 2 - p.y * z };
    cy.stop();
    if (still.matches) { cy.viewport({ zoom: z, pan: pan }); return; }
    moving = true;
    cy.animate({ zoom: z, pan: pan }, { duration: 380, easing: "ease-in-out-cubic",
      complete: function () { moving = false; viewChanged(); } });
  }

  function centreOn(node) { // in the part of the map in sight
    var band = clear(), p = node.renderedPosition();
    cy.panBy({ x: (band.left + band.right) / 2 - p.x, y: (band.top + band.bottom) / 2 - p.y });
  }

  // The part of the map in sight on a phone: under the page's sticky header, if any, and above the
  // sheet as it peeks, top to bottom in the canvas.
  function clear() {
    var H = cy.height(), W = cy.width();
    if (!phone.matches) { // on a laptop, left of the side panel when it's out
      var cut = sideOpen() ? Math.min(W * 0.5, panel.getBoundingClientRect().width + 14) : 0;
      return { top: 0, bottom: H, left: 0, right: W - cut };
    }
    var r = canvas.getBoundingClientRect(), edge = window.innerHeight - Math.min(300, window.innerHeight * 0.42);
    var top = Math.max(0, under() - r.top), bottom = Math.min(H, edge - r.top);
    return bottom - top < 120 ? { top: 0, bottom: H, left: 0, right: W } : { top: top, bottom: bottom, left: 0, right: W };
  }
  function under() { // the foot of a header that stays at the top of the screen
    var head = document.querySelector("body > header");
    return head && /sticky|fixed/.test(window.getComputedStyle(head).position) ? Math.max(0, head.getBoundingClientRect().bottom) : 0;
  }

  // On a phone, the map at the top of the screen, so a chosen name is seen on it, above the sheet.
  function inSight() {
    if (!phone.matches) return;
    var r = canvas.getBoundingClientRect(), top = under();
    if (r.top < top - 8 || r.top > top + window.innerHeight * 0.25) window.scrollBy(0, r.top - top - 8);
  }

  // A finger's tap: the name drawn nearest it, if one is within reach. A mouse takes only what it's on.
  function closest(at) {
    if (!coarse.matches || !at) return null;
    var best = null, reach = 22 * 22;
    things().forEach(function (n) {
      if (n.hasClass("off")) return;
      var p = n.renderedPosition(), dx = p.x - at.x, dy = p.y - at.y, d2 = dx * dx + dy * dy;
      if (d2 < reach) { reach = d2; best = n; }
    });
    return best;
  }

  function clearSelection() {
    selected = null;
    clearMarks();
    quietFar();
  }

  function openPanel(id) {
    panel.classList.add("open");
    sideOut(true);
    showing = true;
    sheet("peek");
    body.setAttribute("aria-busy", "true");
    get(withQuery(urls.panel, { id: id }), "html").then(function (html) {
      if (selected !== id) return;
      body.innerHTML = html; // escaped by the server
      body.removeAttribute("aria-busy");
    }).catch(function () {
      body.textContent = "This couldn't be loaded. Try again in a moment.";
      body.removeAttribute("aria-busy");
    });
  }

  function closePanel() {
    panel.classList.remove("open");
    sideOut(false);
    body.textContent = "";
    listing();
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  function day(iso) {
    if (!iso) return "";
    var d = new Date(iso + "T00:00:00");
    return isNaN(d) ? iso : d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  }

  function markLine(edge) {
    var id = edge.id();
    clearMarks(true);
    cy.elements().not(edge.union(edge.connectedNodes())).addClass("dim");
    edge.addClass("on");
    edge.connectedNodes().addClass("near");
    marked = function () { var again = cy.getElementById(id); if (again.length) markLine(again); };
    placeLabels();
  }

  function edgePanel(edge) {
    var e = edge.data("raw"), from = cy.getElementById(e.from), to = cy.getElementById(e.to);
    selected = null;
    markLine(edge);
    panel.classList.add("open");
    sideOut(true);
    showing = true;
    sheet("peek");
    body.textContent = "";
    var head = el("div", "gp-head");
    var h = el("h3", "", e.type === "fact" ?
      from.data("name") + " → " + e.label + " → " + to.data("name") :
      from.data("name") + " → " + to.data("name"));
    head.appendChild(h);
    head.appendChild(closeButton());
    body.appendChild(head);
    if (e.type === "fact") {
      var when = e.status === "past" ? day(e.since) + " – " + day(e.until) :
        e.status === "disputed" ? "Disputed: notes disagree" : (e.since ? "Since " + day(e.since) : "");
      if (when) body.appendChild(el("p", "muted small", when));
      if (e.source) {
        var a = el("a", "go", e.source + " →");
        a.href = urls.note + encodeURIComponent(e.source + ".md");
        body.appendChild(a);
      }
    } else {
      body.appendChild(el("p", "muted small", e.count > 1 ? "Linked " + e.count + " times." : "Linked once."));
    }
    [from, to].forEach(function (n) {
      var b = el("button", "link gp-focus", "Open " + n.data("name"));
      b.type = "button";
      b.setAttribute("data-focus", n.id());
      body.appendChild(b);
    });
  }

  function closeButton() {
    var b = el("button", "gp-close", "\u00d7");
    b.type = "button";
    b.setAttribute("data-close", "1");
    b.setAttribute("aria-label", "Close");
    return b;
  }

  function listing() { // with nothing selected: the nodes by importance, usable by keyboard
    body.textContent = "";
    if (!cy) return;
    var head = el("div", "gp-head"), hide = el("button", "gp-close", "\u00d7");
    head.appendChild(el("h3", "", "Most connected"));
    hide.type = "button";
    hide.setAttribute("aria-label", "Hide the panel");
    hide.setAttribute("data-side", "0");
    head.appendChild(hide);
    body.appendChild(head);
    var ul = el("ul", "plain gp-list");
    things().sort(function (a, b) { return b.data("imp") - a.data("imp") || b.degree() - a.degree(); })
      .slice(0, 40).forEach(function (n) {
        var li = el("li"), b = el("button", "link", n.data("name"));
        b.type = "button";
        b.setAttribute("data-focus", n.id());
        li.appendChild(b);
        li.appendChild(el("span", "muted small", " " + kindLabel(n.data("kind"))));
        ul.appendChild(li);
      });
    body.appendChild(ul);
    panel.classList.add("open");
    showing = false;
    sheet("bar");
  }

  function kindLabel(kind) { return kind === "other" || kind === "note" ? "" : kind; }

  // -- the phone's sheet ------------------------------------------------------------------------
  // On phones the panel is a sheet over the foot of the screen: a bar (the most connected) when
  // nothing is chosen, a peek at what's chosen, or all of it. The handle switches, as does a swipe on
  // it or a tap on a peek's text. On a laptop the panel sits beside the map and none of this shows.
  var handle = el("button", "gp-handle"), showing = false, swiped = false, swipeFrom = null;
  handle.type = "button";
  panel.insertBefore(handle, body);
  var overviewButton = el("button", "graph-home", "Overview"); // the way back to the whole map, on it
  overviewButton.type = "button";
  overviewButton.setAttribute("data-reset", "1");
  canvas.parentNode.appendChild(overviewButton);

  // -- the side panel (laptops) ----------------------------------------------------------------
  // On a laptop the map takes the full width, and the panel slides out over its right side: when a
  // name or a line is chosen, or with the "Details" button. Its × puts it away.
  var sideButton = el("button", "graph-side", "Details");
  sideButton.type = "button";
  sideButton.setAttribute("data-side", "1");
  sideButton.setAttribute("aria-controls", "graph-panel");
  canvas.parentNode.appendChild(sideButton);
  var bodyBox = panel.parentNode;
  function sideOpen() { return bodyBox.classList.contains("side"); }
  function sideOut(open) {
    bodyBox.classList.toggle("side", !!open);
    sideButton.setAttribute("aria-expanded", open ? "true" : "false");
  }
  sideOut(false);
  function sheet(state) {
    panel.setAttribute("data-sheet", state);
    handle.setAttribute("aria-expanded", state === "full" ? "true" : "false");
    handle.setAttribute("aria-label", state === "full" ? "Show less" : "Show more");
    if (state !== "full") panel.scrollTop = 0;
  }
  function smaller() { sheet(showing ? "peek" : "bar"); }
  handle.addEventListener("click", function () {
    if (swiped) { swiped = false; return; } // a swipe already did it
    if (panel.getAttribute("data-sheet") === "full") smaller();
    else sheet("full");
  });
  handle.addEventListener("pointerdown", function (evt) {
    swiped = false;
    swipeFrom = evt.clientY;
    try { handle.setPointerCapture(evt.pointerId); } catch (e) { /* released already */ }
  });
  handle.addEventListener("pointercancel", function () { swipeFrom = null; });
  handle.addEventListener("pointerup", function (evt) {
    if (swipeFrom === null) return;
    var dy = evt.clientY - swipeFrom, now = panel.getAttribute("data-sheet");
    swipeFrom = null;
    if (Math.abs(dy) < 24) return; // a tap: the click does it
    swiped = true;
    if (dy < 0) sheet("full");
    else if (now === "full") smaller();
    else if (now === "peek") { clearSelection(); closePanel(); }
  });
  panel.addEventListener("click", function (evt) { // a peek's text opens all of it
    if (!phone.matches || panel.getAttribute("data-sheet") !== "peek") return;
    if (evt.target.closest("a, button, summary, input, label")) return;
    sheet("full");
  });

  function focus(id) { // centre on a node, fetching it and its neighbours if they aren't drawn
    inSight(); // at once, while the names are fetched
    if (cy && cy.getElementById(id).length) { select(id); return; }
    if (sky && sky.placed && sky.at[id]) { bring([id]); select(id, "zoom"); return; }
    expand(id, true);
  }

  function expand(id, andSelect) {
    if (sky && sky.placed && sky.at[id] && sky.order.length >= sky.total) { // every name is in the sky
      var rank = {};
      (sky.around[id] || []).forEach(function (e) { var o = e.from === id ? e.to : e.from; if (sky.at[o]) rank[o] = sky.at[o].rank; });
      var around = Object.keys(rank).sort(function (a, b) { return rank[a] - rank[b]; });
      bring([id].concat(around.slice(0, 30)));
      if (around.length > 30) more.textContent = "And " + (around.length - 30) + " more connected to " + sky.at[id].n.name + ".";
      if (andSelect) select(id);
      else highlight(cy.getElementById(id));
      return;
    }
    get(withQuery(urls.graph, { focus: id, near: 30 }), "json").then(function (d) {
      if (!d.nodes || !d.nodes.length) return;
      var anchor = cy.getElementById(id), at = anchor.length ? anchor.position() : null, add = [];
      var s = scale();
      d.nodes.forEach(function (n, i) {
        kept[n.id] = true; // asked for: the zoom leaves it
        delete zoomed[n.id];
        if (cy.getElementById(n.id).length) return;
        var el2 = nodeElement(n, d);
        if (sky && sky.placed && sky.at[n.id]) el2.position = where(sky.at[n.id]);
        else if (typeof n.x === "number") el2.position = { x: n.x * s * squeeze, y: n.y * s * squeeze };
        else if (at) {
          var a = i / Math.max(1, d.nodes.length) * Math.PI * 2;
          el2.position = { x: at.x + Math.cos(a) * 90, y: at.y + Math.sin(a) * 90 };
        } else el2.position = { x: seeded(n.id).x * s, y: seeded(n.id).y * s };
        add.push(el2);
      });
      d.edges.forEach(function (e) {
        if (!cy.getElementById(edgeId(e)).length) add.push(edgeElement(e));
      });
      cy.add(add);
      applyHidden();
      renderMore(overview);
      if (d.more) {
        more.textContent = "And " + d.more + " more connected to " + (cy.getElementById(id).data("name") || "it") + ".";
      }
      if (andSelect) select(id);
      else highlight(cy.getElementById(id));
    }).catch(function () { /* the panel says so if it fails too */ });
  }

  // -- layers and filters -------------------------------------------------------------------

  function markHidden() {
    cy.elements().not(".hull").removeClass("off"); // each area's disc is shown or hidden by refreshDiscs
    if (hidden.base) cy.edges(".base").addClass("off");
    if (hidden.extra) {
      cy.elements(".extra").addClass("off");
      cy.nodes(".extra").connectedEdges().addClass("off");
    }
  }

  function applyHidden() {
    if (!cy) return;
    markHidden();
    placeLabels();
    if (sim) startPhysics(false); // what's left settles again, without what's hidden
  }

  // A filter's names that only the sky has are drawn first (at most 60), so all of them light up.
  function bringFiltered(f) {
    if (!sky || !sky.placed || !/^(nodes|edges):/.test(f)) return;
    var field = f.slice(6), ids = {};
    if (f.charAt(0) === "n") sky.order.forEach(function (id) { if (sky.at[id].n[field]) ids[id] = 1; });
    else Object.keys(sky.around).forEach(function (id) {
      sky.around[id].forEach(function (e) { if (e[field]) { ids[e.from] = 1; ids[e.to] = 1; } });
    });
    var add = sky.order.filter(function (id) { return ids[id] && !cy.getElementById(id).length; });
    if (add.length) bring(add.slice(0, 60));
  }

  function filterBy(f) {
    if (!cy) return;
    clearMarks(true);
    bringFiltered(f);
    var hit;
    if (f === "facts") hit = cy.edges(".fact");
    else if (f === "disputed") hit = cy.edges(".disputed").union(cy.nodes().filter(function (n) { return n.data("disputed") > 0; }));
    else if (f === "nonote") hit = cy.nodes(".extra");
    else if (f === "changed") hit = cy.nodes().filter(function (n) { return n.data("changed"); });
    else if (f.indexOf("kind:") === 0) {
      var kinds = f.slice(5).split(",");
      hit = cy.nodes().filter(function (n) { return kinds.indexOf(n.data("kind")) >= 0; });
    } else if (f.indexOf("nodes:") === 0 || f.indexOf("edges:") === 0) { // the app's own flags, by name
      var field = f.slice(6), pick = function (x) { return !!(x.data("raw") || {})[field]; };
      hit = f.charAt(0) === "n" ? things().filter(pick) : cy.edges().filter(pick);
    } else return;
    hit = hit.union(hit.connectedNodes ? hit.connectedNodes() : hit);
    cy.elements().not(hit).addClass("dim");
    cy.edges().not(hit).addClass("faint"); // hundreds of dimmed lines still read as a knot: all but gone
    hit.addClass("near");
    marked = function () { filterBy(f); };
    pressed(f);
    placeLabels();
  }

  function pressed(f) { // the tile whose filter is on, if any
    summary.querySelectorAll("[data-filter]").forEach(function (b) {
      b.setAttribute("aria-pressed", b.getAttribute("data-filter") === f ? "true" : "false");
    });
  }

  // The counts: a line ("412 notes · 3 orphans"), or on the graph's own tab a row of tiles, each
  // a heading, the figure and a line under it. A count with a filter is a button that applies it.
  var tiles = root.classList.contains("graph-tab");
  function renderSummary(data) {
    summary.textContent = "";
    summary.classList.toggle("tiles", tiles && (data.summary || []).length > 0);
    (data.summary || []).forEach(function (item, i) {
      var part = item.filter ? el("button", (tiles ? "tile" : "link") + " gs-item") : el("span", (tiles ? "tile " : "") + "gs-item");
      if (item.filter) { part.type = "button"; part.setAttribute("data-filter", item.filter); part.setAttribute("aria-pressed", "false"); }
      if (tiles) {
        part.appendChild(el("span", "n", typeof item.n === "number" ? item.n.toLocaleString() : String(item.n)));
        part.appendChild(el("span", "l", item.head || item.label));
        if (item.head || item.detail) part.appendChild(el("span", "d", item.detail || item.label));
      } else {
        if (i) summary.appendChild(document.createTextNode(" · "));
        part.appendChild(el("b", "", String(item.n)));
        part.appendChild(document.createTextNode(" " + item.label));
      }
      summary.appendChild(part);
    });
    if (data.message && !(data.nodes || []).length) {
      summary.appendChild(el("span", "muted", data.message));
    }
  }

  // The key draws the same circles and lines as the canvas, so no font has to have them. Kinds have
  // no key: every node is a circle, and its kind is in the tooltip and the panel.
  var SVG = "http://www.w3.org/2000/svg";
  function keyIcon(what) {
    var svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("width", "14");
    svg.setAttribute("height", "14");
    svg.setAttribute("aria-hidden", "true");
    var shape, line = what.indexOf("line") === 0;
    if (line) {
      shape = document.createElementNS(SVG, "line");
      [["x1", 1], ["y1", 8], ["x2", 15], ["y2", 8]].forEach(function (a) { shape.setAttribute(a[0], a[1]); });
      shape.setAttribute("stroke", what === "line-link" ? "var(--muted)" : what === "line-disputed" ?
        "var(--rose, var(--err))" : "var(--series, var(--s0))");
      shape.setAttribute("stroke-width", what === "line-link" ? "1.2" : "1.8");
    } else {
      shape = document.createElementNS(SVG, "circle");
      shape.setAttribute("cx", 8); shape.setAttribute("cy", 8); shape.setAttribute("r", 5.5);
      shape.setAttribute("fill", what === "note" ? "var(--fg)" : what === "mark" ? "none" : "var(--card)");
      if (what === "note") { shape.setAttribute("fill-opacity", ".82"); shape.setAttribute("r", 5); }
      else {
        shape.setAttribute("stroke", "var(--series, var(--s0))");
        shape.setAttribute("stroke-width", what === "mark" ? "2.6" : "1.5");
        if (what === "mark") shape.setAttribute("stroke-opacity", ".45");
      }
    }
    svg.appendChild(shape);
    return svg;
  }

  function renderKey(data) {
    keyRow.textContent = "";
    var types = {};
    data.nodes.forEach(function (n) { if (!n.note) types.nonote = true; });
    data.edges.forEach(function (e) {
      types[e.type] = true;
      if (e.status === "disputed") types.disputed = true;
    });
    var items = [["line-link", "your link"]];
    if (types.fact) items.push(["line-fact", layerKey]);
    if (types.disputed) items.push(["line-disputed", "disputed"]);
    if (types.nonote) { items.push(["note", "has a note"]); items.push(["nonote", "no note yet"]); }
    if (markWord && data.nodes.some(function (n) { return n.mark; })) items.push(["mark", markWord]);
    items.forEach(function (it, i) {
      if (i) keyRow.appendChild(document.createTextNode(" \u00b7 "));
      var span = el("span", "k k-" + it[0]);
      span.appendChild(keyIcon(it[0]));
      span.appendChild(document.createTextNode(" " + it[1]));
      keyRow.appendChild(span);
    });
    toggles.hidden = !(layerName && (types.fact || types.nonote));
  }

  function renderMore(data) {
    if (!data || !(data.more > 0)) { more.textContent = ""; return; }
    var total = data.total.toLocaleString(), top = Object.keys(base).length || data.nodes.length,
      extra = Object.keys(zoomed).length > 0 || Object.keys(kept).some(function (id) { return !base[id]; });
    if (cy && sky && sky.placed && extra) more.textContent = "Showing " + things().not(".off").length + " of " + total +
      ". Zoom in to see more.";
    else if (cy && sky && sky.placed) more.textContent = "Showing the " + top + " most connected of " + total +
      ". Zoom in to see more, or find others with the filter.";
    else more.textContent = "Showing the " + top + " most connected of " + total + ". Find others with the filter.";
  }

  // -- events -------------------------------------------------------------------------------

  function viewChanged() { // the zoom's names, then everyone's labels
    if (!lod()) placeLabels();
    quietFar();
  }

  // Zoomed in past the whole map, a line to a name off screen is faint, and the way back to the
  // whole map shows.
  function quietFar() {
    if (!cy) return;
    var ext = cy.extent(), m = Math.max(ext.w, ext.h) * 0.1, close = cy.zoom() > fitZoom * 1.15;
    function out(n) { var p = n.position(); return p.x < ext.x1 - m || p.x > ext.x2 + m || p.y < ext.y1 - m || p.y > ext.y2 + m; }
    cy.batch(function () {
      cy.edges().forEach(function (e) {
        var far = close && (out(e.source()) || out(e.target()));
        if (far !== e.hasClass("far")) e.toggleClass("far", far);
      });
    });
    canvas.parentNode.classList.toggle("moved", close || selected !== null);
  }

  function wire() {
    cy.on("tap", "node", function (evt) { select((closest(evt.renderedPosition) || evt.target).id(), "zoom"); });
    cy.on("dbltap", "node", function (evt) { if (!coarse.matches) expand(evt.target.id(), false); });
    cy.on("tap", "edge", function (evt) {
      var near = closest(evt.renderedPosition); // a finger on a line beside a name means the name
      if (near) select(near.id(), "zoom");
      else edgePanel(evt.target);
    });
    cy.on("tap", function (evt) {
      if (evt.target !== cy) return;
      var near = closest(evt.renderedPosition);
      if (near) { select(near.id(), "zoom"); return; }
      clearSelection();
      closePanel();
    });
    cy.on("mouseover", "node", function (evt) {
      evt.target.addClass("hover");
      evt.target.neighborhood("node").addClass("hnear");
      evt.target.connectedEdges().addClass("lit");
      placeLabels();
      showTip(evt.target, evt.renderedPosition || evt.target.renderedPosition());
    });
    cy.on("mouseout", "node", function (evt) {
      evt.target.removeClass("hover");
      evt.target.neighborhood("node").removeClass("hnear");
      evt.target.connectedEdges().removeClass("lit");
      placeLabels();
      hideTip();
    });
    cy.on("mouseover", "edge", function (evt) { evt.target.addClass("hover"); });
    cy.on("mouseout", "edge", function (evt) { evt.target.removeClass("hover"); });
    var pending = false, settle = null;
    cy.on("viewport", function () {
      hideTip();
      if (moving) return; // a click's zoom: named once it lands
      // A pan moves every name alike; once it stops, names that now fit are placed, and those pushed
      // off the edge move in.
      if (settle) window.clearTimeout(settle);
      settle = window.setTimeout(function () { settle = null; viewChanged(); }, 150);
      if (pending || cy.zoom() === lastZoom) return;
      pending = true;
      window.requestAnimationFrame(function () { pending = false; placeLabels(); });
    });
  }

  function showTip(node, at) {
    if (phone.matches) return;
    if (!tip) { tip = el("div", "graph-tip"); tip.setAttribute("role", "tooltip"); canvas.parentNode.appendChild(tip); }
    var kind = kindLabel(node.data("kind"));
    var facts = node.data("facts");
    tip.textContent = node.data("name") + (kind ? " · " + kind : "") +
      (facts ? " · " + facts + (facts === 1 ? " fact" : " facts") : "");
    tip.style.left = Math.round(at.x + 14) + "px";
    tip.style.top = Math.round(at.y + 10) + "px";
    tip.hidden = false;
  }

  function hideTip() { if (tip) tip.hidden = true; }

  document.addEventListener("click", function (evt) {
    var t = evt.target.closest ? evt.target.closest("[data-focus],[data-expand],[data-close],[data-filter],[data-reset],[data-layer-toggle],[data-side]") : null;
    if (!t || !root.contains(t)) return;
    if (t.hasAttribute("data-focus")) { evt.preventDefault(); focus(t.getAttribute("data-focus")); hidePicks(); }
    else if (t.hasAttribute("data-expand")) {
      evt.preventDefault();
      expand(t.getAttribute("data-expand"), false);
      if (phone.matches) smaller(); // the map, to see them
    }
    else if (t.hasAttribute("data-close")) { evt.preventDefault(); clearSelection(); closePanel(); }
    else if (t.hasAttribute("data-side")) { evt.preventDefault(); sideOut(t.getAttribute("data-side") === "1"); }
    else if (t.hasAttribute("data-filter")) { // a second press shows everything again
      evt.preventDefault();
      if (t.getAttribute("aria-pressed") === "true") clearMarks();
      else filterBy(t.getAttribute("data-filter"));
    }
    else if (t.hasAttribute("data-reset")) { evt.preventDefault(); start(); }
  });

  if (toggles) {
    toggles.addEventListener("change", function (evt) {
      var box = evt.target;
      if (!box.hasAttribute("data-layer-toggle")) return;
      hidden[box.getAttribute("data-layer-toggle")] = !box.checked;
      applyHidden();
      lod();
    });
  }

  document.addEventListener("keydown", function (evt) {
    if (evt.key !== "Escape") return;
    if (picks && !picks.hidden) { hidePicks(); return; }
    if (panel.classList.contains("open") && selected) { closePanel(); return; }
    clearSelection();
  });

  // -- the filter box: find a node ------------------------------------------------------------

  var timer = null, asked = 0;
  function hidePicks() { if (picks) { picks.hidden = true; picks.textContent = ""; } }

  if (finder) {
    finder.addEventListener("input", function () {
      clearTimeout(timer);
      var q = finder.value.trim();
      if (!q) { hidePicks(); return; }
      timer = setTimeout(function () {
        var mine = ++asked;
        get(withQuery(urls.find, { q: q }), "json").then(function (found) {
          if (mine !== asked) return;
          picks.textContent = "";
          // Name matches, then any the server groups under a heading of its own ("Close in meaning").
          var section = "";
          (found || []).slice(0, 20).forEach(function (f) {
            if ((f.section || "") !== section) {
              section = f.section || "";
              if (section) picks.appendChild(el("li", "graph-picks-head muted small", section));
            }
            var li = el("li"), b = el("button", "link", f.name);
            b.type = "button";
            b.setAttribute("data-focus", f.id);
            li.appendChild(b);
            if (f.kind && f.kind !== "other" && f.kind !== "note") li.appendChild(el("span", "muted small", " " + f.kind));
            picks.appendChild(li);
          });
          if (!picks.children.length) picks.appendChild(el("li", "muted small", "Nothing by that name."));
          picks.hidden = false;
        }).catch(hidePicks);
      }, 200);
    });
    finder.addEventListener("keydown", function (evt) {
      if (evt.key === "Enter") {
        evt.preventDefault();
        var first = picks && picks.querySelector("[data-focus]");
        if (first) { focus(first.getAttribute("data-focus")); hidePicks(); }
      }
    });
  }

  // -- start ------------------------------------------------------------------------------------

  function start() {
    more.textContent = "";
    get(urls.graph, "json").then(function (data) {
      overview = data;
      forgetZoom();
      renderSummary(data);
      if (!data.nodes || !data.nodes.length) {
        say(data.message || "Nothing to draw yet.");
        keyRow.textContent = "";
        return;
      }
      renderKey(data);
      draw(data, null);
      renderMore(data);
      listing();
    }).catch(function () { say("The graph couldn't be loaded. Try again in a moment."); });
  }

  function boot() {
    colours = tokens();
    start();
    new MutationObserver(function () { // the theme switch: recolour in place
      colours = tokens();
      images = {};
      if (!cy) return;
      cy.style(styles());
      things().forEach(function (n) {
        var raw = n.data("raw");
        n.data("img", image(n.data("imp"), !!raw.note, !!n.data("changed")));
      });
    }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "class"] });
    var wasPhone = phone.matches;
    window.addEventListener("resize", function () {
      if (phone.matches !== wasPhone) { wasPhone = phone.matches; start(); }
    });
  }

  // Cytoscape.js, then the physics in order (each adds to the one global d3), run in the order
  // added; then the map. Without the physics it's drawn still; without Cytoscape.js, not at all.
  var need = (window.cytoscape ? [] : [urls.cyto])
    .concat(window.d3 && window.d3.forceSimulation ? [] : physicsUrls);
  var left = need.length;
  function loaded() {
    if (--left > 0) return;
    if (window.cytoscape) boot();
    else say("The graph couldn't be loaded. Try again in a moment.");
  }
  if (!left) { left = 1; loaded(); }
  need.forEach(function (url) {
    var script = document.createElement("script");
    script.src = url;
    script.async = false;
    script.onload = script.onerror = loaded;
    document.head.appendChild(script);
  });
})();
