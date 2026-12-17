/* The entity browser: a live text filter, kind pills, highlighted matches and a URL that
   remembers both.

   The whole list is already in the document — the server renders every entry, there is no
   pagination on this page — so narrowing it is a DOM pass over what is there rather than a
   request. That keeps typing instant, keeps the counts honest, and means the filter cannot
   disagree with what a reload would show.

   `data-search` holds the lowercased haystack for a card: name, keywords, kind, look, body and
   importance. Matching against it rather than against the rendered text means a query can hit
   a keyword or a `look` line the card is only showing a truncated slice of. */
(function () {
  const box = document.getElementById("entities");
  const search = document.getElementById("ent-search");
  const clearBtn = document.getElementById("ent-clear");
  const found = document.getElementById("ent-found");
  const groups = document.getElementById("entity-groups");
  const empty = document.getElementById("ent-empty");
  if (!box || !search || !groups) return;

  const cards = Array.from(groups.querySelectorAll(".entity-card"));
  const sections = Array.from(groups.querySelectorAll(".entity-group"));
  const pills = Array.from(box.querySelectorAll(".kind-filter .pill"));
  const total = cards.length;
  let kind = "";

  /* Put the query back into a name as <mark>, leaving the rest a text node. Built node by node
     rather than by string concatenation so a name holding `<` or `&` survives untouched. */
  function highlight(link, needle) {
    const raw = link.dataset.name || "";
    if (!needle) {
      link.textContent = raw;
      return;
    }
    const safe = needle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const pattern = new RegExp(safe, "gi");
    const frag = document.createDocumentFragment();
    let pos = 0;
    let hit;
    while ((hit = pattern.exec(raw)) !== null) {
      if (!hit[0]) {
        pattern.lastIndex += 1;
        continue;
      }
      if (hit.index > pos) frag.append(document.createTextNode(raw.slice(pos, hit.index)));
      const mark = document.createElement("mark");
      mark.textContent = hit[0];
      frag.append(mark);
      pos = hit.index + hit[0].length;
    }
    if (pos < raw.length) frag.append(document.createTextNode(raw.slice(pos)));
    link.replaceChildren(frag);
  }

  function apply() {
    const q = search.value.trim().toLowerCase();
    const narrowing = Boolean(q || kind);
    let shown = 0;

    for (const card of cards) {
      const hit = (!kind || card.dataset.kind === kind)
        && (!q || (card.dataset.search || "").includes(q));
      card.hidden = !hit;
      if (hit) shown += 1;
      const link = card.querySelector(".entity-name a");
      if (link) highlight(link, q);
    }

    /* A group keeps its heading only while it holds a visible card, so the page never shows a
       category that is empty under the current filter. */
    for (const section of sections) {
      section.hidden = !section.querySelector(".entity-card:not([hidden])");
    }

    clearBtn.hidden = !search.value;
    empty.hidden = !(narrowing && shown === 0);
    found.textContent = narrowing ? shown + " of " + total : "";

    const url = new URL(location.href);
    if (q) url.searchParams.set("q", search.value.trim());
    else url.searchParams.delete("q");
    if (kind) url.searchParams.set("kind", kind);
    else url.searchParams.delete("kind");
    /* The world route does not declare these, and does not need to: they are read here on load
       and ignored by the handler. Replacing rather than pushing keeps one history entry per
       filter change instead of one per keystroke. */
    history.replaceState(history.state, "", url);
  }

  function setKind(next) {
    kind = next;
    for (const pill of pills) {
      const on = pill.dataset.kind === next;
      pill.classList.toggle("on", on);
      pill.setAttribute("aria-pressed", String(on));
    }
    apply();
  }

  for (const pill of pills) {
    pill.addEventListener("click", () => setKind(pill.dataset.kind || ""));
  }

  search.addEventListener("input", apply);
  search.addEventListener("search", apply);

  clearBtn.addEventListener("click", () => {
    search.value = "";
    setKind("");
    search.focus();
  });

  document.addEventListener("keydown", (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)
      || document.activeElement.isContentEditable;
    if (e.key === "/" && !typing) {
      e.preventDefault();
      search.focus();
      search.select();
    } else if (e.key === "Escape" && (typing || search.value)) {
      if (!search.value && !kind) return;
      search.value = "";
      setKind("");
      search.blur();
    }
  });

  const params = new URL(location.href).searchParams;
  const was = params.get("kind") || "";
  if (was && pills.some((p) => p.dataset.kind === was)) kind = was;
  search.value = params.get("q") || "";
  for (const pill of pills) {
    const on = (pill.dataset.kind || "") === kind;
    pill.classList.toggle("on", on);
    pill.setAttribute("aria-pressed", String(on));
  }
  if (search.value || kind) apply();
})();
