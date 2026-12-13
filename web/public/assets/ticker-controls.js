/* Shared WCAG 2.2 SC 2.2.2 (Techniques G4, G186) pause/play control for
   Grug static HTML pages (index.html, Privacy.html, Terms.html).
   Dependency-free so Cloudflare Pages serves it directly alongside
   /grug-tokens.css and /a11y-focus.css. */
(function () {
  var STORAGE_KEY = "grug_tape_paused";
  var PAUSE_ICON =
    '<svg width="10" height="10" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">' +
    '<rect x="2" y="1.5" width="3" height="9"></rect>' +
    '<rect x="7" y="1.5" width="3" height="9"></rect>' +
    "</svg>";
  var PLAY_ICON =
    '<svg width="10" height="10" viewBox="0 0 12 12" fill="currentColor" aria-hidden="true">' +
    '<polygon points="2.5,1.5 10.5,6 2.5,10.5"></polygon>' +
    "</svg>";

  function readInitialPaused() {
    try {
      var saved = window.localStorage.getItem(STORAGE_KEY);
      if (saved === "1") return true;
      if (saved === "0") return false;
    } catch (_err) {
      /* Storage may be unavailable in private browsing modes. */
    }
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
  }

  function persistPaused(paused) {
    try {
      window.localStorage.setItem(STORAGE_KEY, paused ? "1" : "0");
    } catch (_err) {
      /* Ignore storage write failures in private browsing modes. */
    }
  }

  function syncTape(tape, btn, paused) {
    tape.classList.toggle("paused", paused);
    btn.setAttribute("aria-pressed", paused ? "true" : "false");
    btn.setAttribute(
      "aria-label",
      paused ? "Play scrolling ticker" : "Pause scrolling ticker"
    );
    btn.innerHTML =
      (paused ? PLAY_ICON : PAUSE_ICON) +
      '<span aria-hidden="true">' +
      (paused ? "Play" : "Pause") +
      "</span>";
  }

  function initTickerControls() {
    var tapes = document.querySelectorAll(".tape");
    if (!tapes.length) return;

    var paused = readInitialPaused();
    var pairs = [];

    for (var i = 0; i < tapes.length; i++) {
      var tape = tapes[i];
      var existing = tape.querySelector(".tape-toggle");
      if (existing) {
        syncTape(tape, existing, paused);
        pairs.push({ tape: tape, btn: existing });
        continue;
      }

      var controls = document.createElement("div");
      controls.className = "tape-controls";

      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tape-toggle";
      syncTape(tape, btn, paused);

      btn.addEventListener("click", function () {
        paused = !paused;
        persistPaused(paused);
        for (var j = 0; j < pairs.length; j++) {
          syncTape(pairs[j].tape, pairs[j].btn, paused);
        }
      });

      controls.appendChild(btn);
      tape.appendChild(controls);
      pairs.push({ tape: tape, btn: btn });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initTickerControls);
  } else {
    initTickerControls();
  }
})();
