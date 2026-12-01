// The dashboard's review pages. A note's history arrives over htmx as a <dialog>: this opens
// it as a modal window (Esc, the Close button and a click outside close it). On the Review
// page, j and k move between changes, a accepts and u undoes.
(function () {
  "use strict";

  document.addEventListener("htmx:afterSwap", function (event) {
    var dialog = event.target.querySelector && event.target.querySelector("dialog.modal");
    if (dialog && !dialog.open) dialog.showModal();
  });

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (target instanceof HTMLDialogElement && target.classList.contains("modal")) target.close();
  });

  document.addEventListener("keydown", function (event) {
    if (!document.querySelector(".review") || event.metaKey || event.ctrlKey || event.altKey) return;
    var el = document.activeElement;
    if (el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName))) return;
    if (document.querySelector("dialog.modal[open]")) return;
    var links = Array.prototype.slice.call(document.querySelectorAll("a.change"));
    var at = links.findIndex(function (a) { return a.classList.contains("on"); });
    var go = function (i) { if (links[i]) window.location.href = links[i].href; };
    var submit = function (id) { var f = document.getElementById(id); if (f) f.requestSubmit(); };
    if (event.key === "j") go(at + 1);
    else if (event.key === "k") go(at - 1);
    else if (event.key === "a") submit("accept-form");
    else if (event.key === "u") submit("undo-form");
    else return;
    event.preventDefault();
  });
})();
