/* The Characters room: a live filter over the cast cards.

   Everything is already in the document, so narrowing is a DOM pass over what is there.
   Matching runs against `data-search` (name, keywords, aliases, look, personality, voice)
   rather than the rendered text, so a query can hit a keyword the card only shows part of.
   The same pass keeps the count honest and the empty note in step with it.
*/
(function () {
  "use strict";

  var search = document.querySelector(".ch-search");
  var list = document.getElementById("ch-list");
  var found = document.querySelector(".ch-found");
  var empty = document.querySelector(".ch-empty[hidden], p.ch-empty");
  if (!search || !list) return;

  var heldSection = document.querySelector(".ch-held");
  var heldCards = heldSection
    ? Array.prototype.slice.call(heldSection.querySelectorAll(".ch-held-card"))
    : [];
  var cards = Array.prototype.slice.call(list.querySelectorAll(".ch-card"));
  var all = cards.concat(heldCards);
  var total = all.length;

  function apply() {
    var needle = (search.value || "").trim().toLowerCase();
    var shown = 0;
    var heldShown = 0;
    all.forEach(function (card) {
      var hay = card.dataset.search || "";
      var hit = !needle || hay.indexOf(needle) !== -1;
      card.hidden = !hit;
      if (!hit) return;
      shown += 1;
      if (card.classList.contains("ch-held-card")) heldShown += 1;
    });
    /* The probation section only makes sense while at least one of its cards is showing. */
    if (heldSection) heldSection.hidden = needle && !heldShown;
    if (found) {
      found.textContent = needle
        ? shown + " of " + total + " character" + (total === 1 ? "" : "s")
        : "";
    }
    if (empty && empty.tagName === "P") empty.hidden = shown !== 0;
  }

  var timer = 0;
  search.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(apply, 60);
  });

  /* `/` jumps to the box, Esc clears it — the same courtesy the entry browser gives. */
  document.addEventListener("keydown", function (ev) {
    var tag = (ev.target && ev.target.tagName) || "";
    var typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
    if (ev.key === "/" && !typing) {
      ev.preventDefault();
      search.focus();
      search.select();
    } else if (ev.key === "Escape" && document.activeElement === search && search.value) {
      search.value = "";
      apply();
    }
  });

  /* A hash from an autosaved field lands on a card inside a hidden/details area — make sure
     that card is visible and scrolled to when the page comes back from a save. */
  function revealHash() {
    var id = (location.hash || "").replace(/^#/, "");
    if (!id) return;
    var card = document.getElementById(id);
    if (!card) return;
    card.scrollIntoView({ block: "start", behavior: "auto" });
  }
  window.addEventListener("hashchange", revealHash);
  revealHash();

  apply();
})();
