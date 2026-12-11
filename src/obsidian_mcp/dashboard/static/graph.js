// The Wikis graph (graph.py): a vault's notes and links, or an embedding app's richer layer,
// drawn with Cytoscape.js (vendored, loaded only here). It stays small: the most connected
// first, then what the viewer searches for or clicks.
//
// - Names, labels and quotes are always text, never HTML: they come from notes. Panels are
//   HTML the server escaped.
// - Positions come from the server when it has them, so nothing moves on its own; notes
//   without one are laid out once, here, and then stay put.
// - Under 760px there's no full canvas: the focused node and up to 12 neighbours in a
//   circle, with the panel below.
// - Keys: Esc closes the panel, then clears the selection. The panel's list works without
//   the canvas.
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
  var canvas = document.getElementById("graph-canvas");
  var panel = document.getElementById("graph-panel");
  var body = document.getElementById("graph-panel-body");
  var summary = document.getElementById("graph-summary");
  var keyRow = document.getElementById("graph-key");
  var toggles = document.getElementById("graph-toggles");
  var more = document.getElementById("graph-more");
  var finder = document.getElementById("graph-find");
  var picks = document.getElementById("graph-picks");
  var phone = window.matchMedia("(max-width: 759px)");
  var memo = "kx-graph:" + (root.getAttribute("data-vault") || "");
  var cy = null, overview = null, colours = null, selected = null, tip = null;
  var hidden = { base: false, extra: false };
  var SIZE = { 1: 10, 2: 16, 3: 24 }; // drawn; the hit area is at least 24px
  var HIT = { 1: 24, 2: 26, 3: 34 };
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
        return as === "json" ? r.json() : r.text();
      });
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
      muted: v("--muted", "#6b6b76"), line: v("--line", "#e8e8e0"),
      series: v("--series", "") || v("--s0", "#5b3df5"), rose: v("--rose", "") || v("--err", "#b3263b"),
    };
  }

  function shapePath(kind, s) {
    var h = s / 2, c = 12; // drawn in a 24-unit box, centred
    if (kind === "project") return '<rect x="' + (c - h) + '" y="' + (c - h) + '" width="' + s + '" height="' + s + '" rx="' + (s / 4) + '"/>';
    if (kind === "organisation") return '<path d="M' + c + " " + (c - h) + "L" + (c + h) + " " + c + "L" + c + " " + (c + h) + "L" + (c - h) + " " + c + 'Z"/>';
    if (kind === "place") return '<path d="M' + c + " " + (c - h) + "L" + (c + h) + " " + (c + h * 0.8) + "L" + (c - h) + " " + (c + h * 0.8) + 'Z"/>';
    return '<circle cx="' + c + '" cy="' + c + '" r="' + h + '"/>';
  }

  var images = {};
  function image(kind, size, note, changed) {
    var k = [kind, size, note, changed, colours.paper, colours.ink, colours.series].join("|");
    if (images[k]) return images[k];
    var s = kind === "other" ? 7 : SIZE[size];
    var stroke = note ? colours.ink : colours.series;
    var dash = note ? "" : ' stroke-dasharray="2.5 2"';
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">' +
      '<g fill="' + (kind === "other" ? stroke : colours.paper) + '" stroke="' + stroke + '" stroke-width="1.5"' + dash + ">" +
      shapePath(kind, Math.min(s, 21)) + "</g>" +
      (changed ? '<circle cx="20" cy="4" r="3" fill="' + colours.series + '"/>' : "") + "</svg>";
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
  // Where a label sits: below its node, or above, right or left where below is taken.
  function side(ele) { return ele.data("side") || "b"; }
  function drawn(n) { return n.data("kind") === "other" ? 7 : SIZE[n.data("imp")]; }
  function gap(ele) { return (drawn(ele) - ele.data("hit")) / 2; } // from the hit area to the shape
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
  function first(n) { return n.hasClass("on") || n.hasClass("hover") || n.hasClass("lab") ? 2 : n.hasClass("near") ? 1 : 0; }
  function placeLabels() {
    if (!cy) return;
    var z = cy.zoom(), W = cy.width(), H = cy.height(), taken = [], named = [], next = {}, order = {}, k = 0;
    var shown = cy.nodes().filter(function (n) { return !n.hasClass("off"); });
    lastZoom = z;
    var bodies = {}; // each node as drawn
    shown.forEach(function (n) {
      var p = n.renderedPosition(), h = drawn(n) * z / 2 + 1;
      bodies[n.id()] = [p.x - h, p.y - h, p.x + h, p.y + h, n.id()];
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
      if (!forced && (n.hasClass("dim") || (n.data("imp") === 1 && z < 1.1 && !n.hasClass("near")))) return;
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
      cy.nodes().forEach(function (n) {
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
        "width": "data(hit)", "height": "data(hit)", "shape": "ellipse", "background-opacity": 0, "border-width": 0,
        "background-image": "data(img)", "background-fit": "none", "background-width": "24px", "background-height": "24px",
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
        "text-background-color": colours.paper, "text-background-opacity": 1, "text-background-padding": fixed(2),
        "text-background-shape": "roundrectangle", "overlay-opacity": 0, "underlay-color": colours.ink,
        "underlay-opacity": 0, "underlay-padding": 5, "underlay-shape": "ellipse",
        "z-index": "data(z)", // named nodes above the rest, the more important higher
      } },
      { selector: "node[ha]", style: { // a ring's labels point outwards (phones), long names on two lines
        "text-halign": "data(ha)", "text-valign": "data(va)", "text-wrap": "wrap",
        "text-max-width": function (ele) { return ele.data("ha") === "center" ? 150 : 84; },
        "text-justification": function (ele) { var h = ele.data("ha"); return h === "right" ? "left" : h === "left" ? "right" : "center"; },
        "text-margin-x": function (ele) { var h = ele.data("ha"); return (h === "right" ? 5 : h === "left" ? -5 : 0) / ele.cy().zoom(); },
        "text-margin-y": function (ele) { var v = ele.data("va"); return (v === "top" ? -3 : v === "bottom" ? 3 : 0) / ele.cy().zoom(); },
      } },
      { selector: "node.near", style: { "z-index": 1500 } }, // a chosen node's neighbours above the dimmed rest
      { selector: "node.hover, node.on", style: { "z-index": 2000 } },
      // The halo marks the chosen node. Not a bolder name: a weight drawn the first time can come out
      // blank while the font loads, and Cytoscape keeps the blank.
      { selector: "node.on", style: { "underlay-opacity": 0.16 } },
      { selector: "edge", style: {
        "width": 1, "line-color": colours.muted, "curve-style": "straight", "overlay-opacity": 0, "font-size": fixed(11),
        "font-family": "system-ui, sans-serif", "color": colours.ink, "text-background-color": colours.paper,
        "text-background-opacity": 1, "text-background-padding": fixed(2), "text-rotation": "autorotate",
      } },
      { selector: "edge.fact", style: { "width": 1.5, "line-color": colours.series } },
      { selector: "edge", style: { "opacity": 0.45 } }, // quiet until a node is hovered or chosen
      { selector: "edge.hover, edge.on, edge.near, edge.lit", style: { "opacity": 1 } },
      { selector: "edge.past", style: { "line-style": "dashed" } },
      { selector: "edge.disputed", style: { "line-color": colours.rose, "label": "!", "color": colours.rose } },
      { selector: "edge.fact.hover, edge.fact.on", style: { "label": "data(label)" } }, // the panel lists the rest
      { selector: "edge.disputed.hover, edge.disputed.on", style: { "label": "data(flag)" } },
      { selector: "edge.on", style: { "width": 2.5 } },
      { selector: ".dim", style: { "opacity": 0.14 } },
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
      hit: HIT[imp], img: image(kindOf(n), imp, !!n.note, recent(n, data)), disputed: n.disputed || 0,
      changed: recent(n, data) ? 1 : 0, raw: n,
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
    var placed = data.nodes.filter(function (n) { return typeof n.x === "number"; }).length;
    var laid = placed < data.nodes.length / 2 && data.nodes.length > 2 ? settle(data.nodes, data.edges) : null;
    data.nodes.forEach(function (n) {
      var el = nodeElement(n, data);
      var p = laid ? laid[n.id] : typeof n.x === "number" ? { x: n.x, y: n.y } : seeded(n.id);
      el.position = { x: p.x * s, y: p.y * s };
      els.push(el);
      have[n.id] = true;
    });
    data.edges.forEach(function (e) { if (have[e.from] && have[e.to]) els.push(edgeElement(e)); });
    if (cy) cy.destroy();
    cy = window.cytoscape({
      container: canvas, elements: els, style: styles(), layout: { name: "preset" },
      minZoom: 0.2, maxZoom: 3, boxSelectionEnabled: false, autoungrabify: true, selectionType: "single",
    });
    lastZoom = styledZoom = null;
    cy.fit(undefined, 24);
    wire();
    applyHidden();
    if (focus) select(focus, false);
  }

  function drawPhone(data, focus) { // the focus and its neighbours in a circle
    var els = [], have = {}, around = data.nodes.filter(function (n) { return n.id !== focus; }).slice(0, 12);
    var centre = data.nodes.filter(function (n) { return n.id === focus; })[0];
    if (!centre) { say("Nothing to show yet."); return; }
    var box = canvas.getBoundingClientRect(); // drawn at zoom 1: an oval inside the canvas, room left for names
    var rx = Math.max(50, box.width / 2 - 124), ry = Math.max(90, box.height / 2 - 58);
    [centre].concat(around).forEach(function (n, i) {
      var el = nodeElement(n, data);
      el.classes += " lab";
      el.data.hit = 30;
      var a = (i - 1) / Math.max(1, around.length) * Math.PI * 2 - Math.PI / 2;
      el.position = i === 0 ? { x: 0, y: 0 } : { x: Math.cos(a) * rx, y: Math.sin(a) * ry };
      if (i > 0) { // the label on the far side of the node from the centre
        var c = Math.cos(a), sn = Math.sin(a);
        el.data.ha = c > 0.2 ? "right" : c < -0.2 ? "left" : "center";
        el.data.va = el.data.ha !== "center" ? "center" : sn < 0 ? "top" : "bottom";
      }
      els.push(el);
      have[n.id] = true;
    });
    data.edges.forEach(function (e) {
      if (have[e.from] && have[e.to] && (e.from === focus || e.to === focus)) els.push(edgeElement(e));
    });
    if (cy) cy.destroy();
    cy = window.cytoscape({ container: canvas, elements: els, style: styles(), layout: { name: "preset" },
      userZoomingEnabled: false, userPanningEnabled: false, autoungrabify: true, boxSelectionEnabled: false });
    lastZoom = styledZoom = null;
    wire();
    cy.zoom(1);
    cy.center(cy.getElementById(focus));
    applyHidden();
    select(focus, false);
  }

  // -- selection, focus, expand -------------------------------------------------------------

  function clearMarks(keep) {
    if (!cy) return;
    cy.elements().removeClass("dim on near");
    if (!keep) placeLabels();
  }

  function highlight(node) {
    clearMarks(true);
    var hood = node.closedNeighborhood();
    cy.elements().not(hood).addClass("dim");
    hood.addClass("near");
    node.addClass("on");
    placeLabels();
  }

  function select(id, move) {
    var node = cy && cy.getElementById(id);
    if (!node || !node.length) return;
    selected = id;
    // Centred at once, then named: the names are placed where they'll be seen, and a name changed
    // mid-animation can come out blank (Cytoscape keeps the texture it drew while moving).
    if (move !== false) cy.center(node);
    highlight(node);
    try { localStorage.setItem(memo, id); } catch (e) { /* private browsing */ }
    openPanel(id);
  }

  function clearSelection() {
    selected = null;
    clearMarks();
  }

  function openPanel(id) {
    panel.classList.add("open");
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

  function edgePanel(edge) {
    var e = edge.data("raw"), from = cy.getElementById(e.from), to = cy.getElementById(e.to);
    selected = null;
    clearMarks(true);
    cy.elements().not(edge.union(edge.connectedNodes())).addClass("dim");
    edge.addClass("on");
    edge.connectedNodes().addClass("near");
    placeLabels();
    panel.classList.add("open");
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
    var head = el("div", "gp-head");
    head.appendChild(el("h3", "", "Most connected"));
    body.appendChild(head);
    var ul = el("ul", "plain gp-list");
    cy.nodes().sort(function (a, b) { return b.data("imp") - a.data("imp") || b.degree() - a.degree(); })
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
  }

  function kindLabel(kind) { return kind === "other" || kind === "note" ? "" : kind; }

  function focus(id) { // centre on a node, fetching it and its neighbours if they aren't drawn
    if (phone.matches) {
      get(withQuery(urls.graph, { focus: id, near: 12 }), "json").then(function (d) {
        if (d.nodes && d.nodes.length) drawPhone(d, id);
      }).catch(function () { say("This couldn't be loaded. Try again in a moment."); });
      return;
    }
    if (cy && cy.getElementById(id).length) { select(id); return; }
    expand(id, true);
  }

  function expand(id, andSelect) {
    get(withQuery(urls.graph, { focus: id, near: 30 }), "json").then(function (d) {
      if (!d.nodes || !d.nodes.length) return;
      var anchor = cy.getElementById(id), at = anchor.length ? anchor.position() : null, add = [];
      var s = scale();
      d.nodes.forEach(function (n, i) {
        if (cy.getElementById(n.id).length) return;
        var el2 = nodeElement(n, d);
        if (typeof n.x === "number") el2.position = { x: n.x * s, y: n.y * s };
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
      if (d.more) {
        more.textContent = "And " + d.more + " more connected to " + (cy.getElementById(id).data("name") || "it") + ".";
      }
      if (andSelect) select(id);
      else highlight(cy.getElementById(id));
    }).catch(function () { /* the panel says so if it fails too */ });
  }

  // -- layers and filters -------------------------------------------------------------------

  function applyHidden() {
    if (!cy) return;
    cy.elements().removeClass("off");
    if (hidden.base) cy.edges(".base").addClass("off");
    if (hidden.extra) {
      cy.elements(".extra").addClass("off");
      cy.nodes(".extra").connectedEdges().addClass("off");
    }
    placeLabels();
  }

  function filterBy(f) {
    if (!cy) return;
    clearMarks(true);
    var hit;
    if (f === "facts") hit = cy.edges(".fact");
    else if (f === "disputed") hit = cy.edges(".disputed").union(cy.nodes().filter(function (n) { return n.data("disputed") > 0; }));
    else if (f === "nonote") hit = cy.nodes(".extra");
    else if (f === "changed") hit = cy.nodes().filter(function (n) { return n.data("changed"); });
    else if (f.indexOf("kind:") === 0) {
      var kinds = f.slice(5).split(",");
      hit = cy.nodes().filter(function (n) { return kinds.indexOf(n.data("kind")) >= 0; });
    } else return;
    hit = hit.union(hit.connectedNodes ? hit.connectedNodes() : hit);
    cy.elements().not(hit).addClass("dim");
    hit.addClass("near");
    placeLabels();
  }

  function renderSummary(data) {
    summary.textContent = "";
    (data.summary || []).forEach(function (item, i) {
      if (i) summary.appendChild(document.createTextNode(" · "));
      var part = item.filter ? el("button", "link gs-item") : el("span", "gs-item");
      if (item.filter) { part.type = "button"; part.setAttribute("data-filter", item.filter); }
      part.appendChild(el("b", "", String(item.n)));
      part.appendChild(document.createTextNode(" " + item.label));
      summary.appendChild(part);
    });
    if (data.message && !(data.nodes || []).length) {
      summary.appendChild(el("span", "muted", data.message));
    }
  }

  // The key draws the same shapes and lines as the canvas, so no font has to have them.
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
      if (what === "line-past") shape.setAttribute("stroke-dasharray", "3 2");
    } else {
      var d = { project: "M3 3h10v10H3z", organisation: "M8 1.5 14.5 8 8 14.5 1.5 8z", place: "M8 2 14 13.5H2z" }[what];
      shape = document.createElementNS(SVG, d ? "path" : "circle");
      if (d) shape.setAttribute("d", d);
      else { shape.setAttribute("cx", 8); shape.setAttribute("cy", 8); shape.setAttribute("r", what === "other" ? 2.5 : 5.5); }
      if (what === "project") shape.setAttribute("rx", 2);
      shape.setAttribute("fill", what === "other" ? "var(--fg)" : "var(--card)");
      shape.setAttribute("stroke", what === "nonote" ? "var(--series, var(--s0))" : "var(--fg)");
      shape.setAttribute("stroke-width", "1.3");
      if (what === "nonote") shape.setAttribute("stroke-dasharray", "2.5 2");
    }
    svg.appendChild(shape);
    return svg;
  }

  function renderKey(data) {
    keyRow.textContent = "";
    var kinds = {}, types = {};
    data.nodes.forEach(function (n) { kinds[kindOf(n)] = true; if (!n.note) types.nonote = true; });
    data.edges.forEach(function (e) {
      types[e.type] = true;
      if (e.status === "past") types.past = true;
      if (e.status === "disputed") types.disputed = true;
    });
    var items = [];
    ["person", "project", "organisation", "place"].forEach(function (k) { if (kinds[k]) items.push([k, k]); });
    if (kinds.other && items.length) items.push(["other", "other"]);
    if (kinds.note && !items.length) items.push(["note", "note"]);
    items.push(["line-link", "your link"]);
    if (types.fact) items.push(["line-fact", layerKey]);
    if (types.past) items.push(["line-past", "past"]);
    if (types.disputed) items.push(["line-disputed", "disputed"]);
    if (types.nonote) items.push(["nonote", "no note yet"]);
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
    more.textContent = data.more > 0 ? "Showing the " + data.nodes.length + " most connected of " +
      data.total.toLocaleString() + ". Find others with the filter." : "";
  }

  // -- events -------------------------------------------------------------------------------

  function wire() {
    cy.on("tap", "node", function (evt) {
      if (phone.matches) { focus(evt.target.id()); return; }
      select(evt.target.id(), false);
    });
    cy.on("dbltap", "node", function (evt) { if (!phone.matches) expand(evt.target.id(), false); });
    cy.on("tap", "edge", function (evt) { edgePanel(evt.target); });
    cy.on("tap", function (evt) {
      if (evt.target === cy && !phone.matches) { clearSelection(); closePanel(); }
    });
    cy.on("mouseover", "node", function (evt) {
      evt.target.addClass("hover");
      evt.target.connectedEdges().addClass("lit");
      placeLabels();
      showTip(evt.target, evt.renderedPosition || evt.target.renderedPosition());
    });
    cy.on("mouseout", "node", function (evt) {
      evt.target.removeClass("hover");
      evt.target.connectedEdges().removeClass("lit");
      placeLabels();
      hideTip();
    });
    cy.on("mouseover", "edge", function (evt) { evt.target.addClass("hover"); });
    cy.on("mouseout", "edge", function (evt) { evt.target.removeClass("hover"); });
    var pending = false, settle = null;
    cy.on("viewport", function () {
      hideTip();
      // A pan moves every name alike; once it stops, names that now fit are placed, and those pushed
      // off the edge move in.
      if (settle) window.clearTimeout(settle);
      settle = window.setTimeout(function () { settle = null; placeLabels(); }, 150);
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
    var t = evt.target.closest ? evt.target.closest("[data-focus],[data-expand],[data-close],[data-filter],[data-reset],[data-layer-toggle]") : null;
    if (!t || !root.contains(t)) return;
    if (t.hasAttribute("data-focus")) { evt.preventDefault(); focus(t.getAttribute("data-focus")); hidePicks(); }
    else if (t.hasAttribute("data-expand")) { evt.preventDefault(); expand(t.getAttribute("data-expand"), false); }
    else if (t.hasAttribute("data-close")) { evt.preventDefault(); clearSelection(); closePanel(); }
    else if (t.hasAttribute("data-filter")) { evt.preventDefault(); filterBy(t.getAttribute("data-filter")); }
    else if (t.hasAttribute("data-reset")) { evt.preventDefault(); start(); }
  });

  if (toggles) {
    toggles.addEventListener("change", function (evt) {
      var box = evt.target;
      if (!box.hasAttribute("data-layer-toggle")) return;
      hidden[box.getAttribute("data-layer-toggle")] = !box.checked;
      applyHidden();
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
          (found || []).slice(0, 12).forEach(function (f) {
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
      renderSummary(data);
      if (!data.nodes || !data.nodes.length) {
        say(data.message || "Nothing to draw yet.");
        keyRow.textContent = "";
        return;
      }
      renderKey(data);
      renderMore(data);
      var last = null;
      try { last = localStorage.getItem(memo); } catch (e) { /* private browsing */ }
      if (phone.matches) {
        focus(last && data.nodes.some(function (n) { return n.id === last; }) ? last : data.nodes[0].id);
        return;
      }
      draw(data, null);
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
      cy.nodes().forEach(function (n) {
        var raw = n.data("raw");
        n.data("img", image(n.data("kind"), n.data("imp"), !!raw.note, !!n.data("changed")));
      });
    }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "class"] });
    var wasPhone = phone.matches;
    window.addEventListener("resize", function () {
      if (phone.matches !== wasPhone) { wasPhone = phone.matches; start(); }
    });
  }

  if (window.cytoscape) { boot(); return; }
  var s = document.createElement("script");
  s.src = urls.cyto;
  s.onload = boot;
  s.onerror = function () { say("The graph couldn't be loaded. Try again in a moment."); };
  document.head.appendChild(s);
})();
