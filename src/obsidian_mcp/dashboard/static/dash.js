// The dashboard's review, in the browser. Everything works without it (forms post, links
// go); this makes it quicker:
//
// - A note's history arrives over htmx as a <dialog>: opened as a modal window (Esc, the
//   Close button and a click outside close it).
// - A changed note's Read / Changes switch (and the d key), remembered in a cookie.
// - In Changes, a tap on a removed-words mark shows the words.
// - Keys on a change's page: j and k go to the next and previous change (in the note, then
//   the next note), y keeps, u undoes.
// - Ticks at the window's right edge show where a long note's changes are.
// - After an undo of one part, the page comes back where it was.
(function () {
  "use strict";

  document.addEventListener("htmx:afterSwap", function (event) {
    var dialog = event.target.querySelector && event.target.querySelector("dialog.modal");
    if (dialog && !dialog.open) dialog.showModal();
  });

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (target instanceof HTMLDialogElement && target.classList.contains("modal")) target.close();
    var del = target.closest && target.closest("article.view-changes del.w:not(.sw)");
    if (del) del.classList.toggle("open");
  });

  // -- Read / Changes ---------------------------------------------------------------------
  var views = {
    read: document.querySelector("article.view-read"),
    changes: document.querySelector("article.view-changes"),
  };
  function shown() {
    return views.changes && !views.changes.hidden ? views.changes : views.read && !views.read.hidden ? views.read :
      document.querySelector("article.note");
  }
  function show(name) {
    if (!views.read || !views.changes) return;
    var y = window.scrollY;
    views.read.hidden = name !== "read";
    views.changes.hidden = name === "read";
    document.querySelectorAll(".view-switch button").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.getAttribute("data-view") === name));
    });
    document.cookie = "kx_view=" + name + "; path=/; max-age=31536000; samesite=lax";
    window.scrollTo(0, y);
    minimap();
  }
  document.querySelectorAll(".view-switch button").forEach(function (b) {
    b.addEventListener("click", function () { show(b.getAttribute("data-view")); });
  });

  // -- where the changes are ---------------------------------------------------------------
  function blocks() {
    var note = shown();
    if (!note) return [];
    var all = Array.prototype.slice.call(note.querySelectorAll("[data-chg], details.gone, .gone-tick"));
    return all.filter(function (el) {  // the outermost only: a list item and its paragraph are one change
      return !all.some(function (other) { return other !== el && other.contains(el); });
    });
  }
  function minimap() {
    var old = document.querySelector(".minimap");
    if (old) old.remove();
    var found = blocks();
    var height = document.documentElement.scrollHeight;
    if (!found.length || height <= window.innerHeight * 1.5) return;
    var bar = document.createElement("div");
    bar.className = "minimap";
    bar.setAttribute("aria-hidden", "true");
    found.forEach(function (el) {
      var box = el.getBoundingClientRect();
      var tick = document.createElement("a");
      tick.href = "#";
      tick.tabIndex = -1;
      tick.className = el.classList.contains("gone") || el.classList.contains("gone-tick") ? "del" :
        el.getAttribute("data-chg") === "add" ? "add" : "";
      tick.style.top = ((box.top + window.scrollY) / height * 100).toFixed(2) + "%";
      tick.style.height = Math.max(box.height / height * 100, 0.4).toFixed(2) + "%";
      tick.addEventListener("click", function (e) { e.preventDefault(); el.scrollIntoView({ block: "center" }); });
      bar.appendChild(tick);
    });
    document.body.appendChild(bar);
  }
  window.addEventListener("load", minimap);
  window.addEventListener("resize", function () { clearTimeout(minimap.t); minimap.t = setTimeout(minimap, 200); });

  function step(forward) {
    var found = blocks();
    var line = 90;  // below the header
    var at = forward
      ? found.find(function (el) { return el.getBoundingClientRect().top > line + 4; })
      : found.slice().reverse().find(function (el) { return el.getBoundingClientRect().top < line - 4; });
    if (at) {
      at.scrollIntoView({ block: "center" });
      return;
    }
    var link = document.getElementById(forward ? "next-change" : "prev-change");
    if (link) window.location.href = link.href;
  }

  document.addEventListener("keydown", function (event) {
    if (!document.querySelector(".review-float") || event.metaKey || event.ctrlKey || event.altKey) return;
    var el = document.activeElement;
    if (el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName))) return;
    if (document.querySelector("dialog.modal[open]")) return;
    var submit = function (id) { var f = document.getElementById(id); if (f) f.requestSubmit(); };
    if (event.key === "j") step(true);
    else if (event.key === "k") step(false);
    else if (event.key === "y") submit("keep-form");
    else if (event.key === "u") submit("undo-form");
    else if (event.key === "d" && views.read && views.changes) show(views.read.hidden ? "read" : "changes");
    else return;
    event.preventDefault();
  });

  // -- back where you were, after undoing one part ------------------------------------------
  var here = location.pathname + "?" + new URLSearchParams(location.search).get("path");
  document.addEventListener("submit", function (event) {
    if (event.target.id === "part-form") {
      sessionStorage.setItem("kx-scroll", JSON.stringify({ at: here, y: window.scrollY }));
    }
  });
  try {
    var saved = JSON.parse(sessionStorage.getItem("kx-scroll") || "null");
    sessionStorage.removeItem("kx-scroll");
    if (saved && saved.at === here) window.scrollTo(0, saved.y);
  } catch (e) { /* nothing saved */ }

  // -- what an action did fades away ---------------------------------------------------------
  var toast = document.querySelector(".strip.toast");
  if (toast) {
    var fade = function () { if (!toast.matches(":hover") && !toast.contains(document.activeElement)) toast.classList.add("fade"); };
    setTimeout(fade, 7000);
    toast.addEventListener("mouseleave", function () { setTimeout(fade, 2000); });
  }
})();
