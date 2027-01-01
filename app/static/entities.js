/* The entity browser: a live text filter, kind pills, highlighted matches and a URL that
   remembers both.

   The whole list is already in the document — the server renders every entry, there is no
   pagination — so narrowing it is a DOM pass over what is there rather than a request. That
   keeps typing instant, keeps the counts honest, and means the filter cannot disagree with
   what a reload would show.

   `data-search` holds the lowercased haystack for a card: name, keywords, kind, look, body
   and importance. Matching against it rather than against the rendered text means a query
   can hit a keyword or a `look` line the card is only showing a truncated slice of.

   The same markup is used on the world page and in the TVA archive — including the overlay
   sheet, which arrives as a fetched fragment — so every root marked `data-entity-browser`
   gets its own filter state and the browser binds itself to fragments as they load. */
(function () {
  "use strict";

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

  function init(root) {
    if (!root || root.dataset.entityBrowserReady === "1") return;
    const search = root.querySelector(".entity-search");
    const groups = root.querySelector(".entity-groups");
    if (!search || !groups) return;
    root.dataset.entityBrowserReady = "1";

    const clearBtn = root.querySelector(".ent-clear");
    const found = root.querySelector(".ent-found");
    const empty = root.querySelector(".ent-empty");
    const cards = Array.from(groups.querySelectorAll(".entity-card"));
    const sections = Array.from(groups.querySelectorAll(".entity-group"));
    const pills = Array.from(root.querySelectorAll(".kind-filter .pill"));
    const total = cards.length;
    const inSheet = Boolean(root.closest(".sheet"));
    let kind = "";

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

      if (clearBtn) clearBtn.hidden = !search.value;
      if (empty) empty.hidden = !(narrowing && shown === 0);
      if (found) found.textContent = narrowing ? shown + " of " + total : "";

      /* The pages do not declare these params, and do not need to: they are read here on load
         and ignored by the handler. Replacing rather than pushing keeps one history entry per
         filter change instead of one per keystroke. The overlay sheet is a view over another
         page, so it keeps its own URL alone. */
      if (!inSheet) {
        const url = new URL(location.href);
        if (q) url.searchParams.set("q", search.value.trim());
        else url.searchParams.delete("q");
        if (kind) url.searchParams.set("kind", kind);
        else url.searchParams.delete("kind");
        history.replaceState(history.state, "", url);
      }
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

    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        search.value = "";
        setKind("");
        search.focus();
      });
    }

    root._entityBrowser = {
      hasFilter: () => Boolean(search.value.trim() || kind),
      reset: () => {
        search.value = "";
        setKind("");
      },
      focus: () => {
        search.focus();
        search.select();
      },
    };

    const params = new URL(location.href).searchParams;
    const was = params.get("kind") || "";
    if (was && pills.some((p) => p.dataset.kind === was)) kind = was;
    search.value = params.get("q") || "";
    for (const pill of pills) {
      const on = (pill.dataset.kind || "") === kind;
      pill.classList.toggle("on", on);
      pill.setAttribute("aria-pressed", String(on));
    }
    if (search.value || kind) {
      /* On the TVA pages the browser lives inside a closed register. Arriving with a query
         opens it so the result is actually on screen. */
      const holder = root.closest("details");
      if (holder && !holder.open) holder.open = true;
      apply();
    }
  }

  function visibleRoot() {
    for (const root of document.querySelectorAll("[data-entity-browser]")) {
      if (root.getClientRects().length > 0) return root;
    }
    return null;
  }

  document.addEventListener("keydown", (e) => {
    const active = document.activeElement;
    const typing = Boolean(active)
      && (/^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName) || active.isContentEditable);
    const root = typing
      ? (active.closest ? active.closest("[data-entity-browser]") : null)
      : visibleRoot();
    if (!root || !root._entityBrowser) return;
    if (e.key === "/" && !typing) {
      e.preventDefault();
      root._entityBrowser.focus();
    } else if (e.key === "Escape" && root._entityBrowser.hasFilter()) {
      e.preventDefault();
      root._entityBrowser.reset();
      if (document.activeElement && document.activeElement.blur) {
        document.activeElement.blur();
      }
    }
  });

  function initAll(scope) {
    const host = scope && scope.querySelectorAll ? scope : document;
    if (host.matches && host.matches("[data-entity-browser]")) init(host);
    host.querySelectorAll("[data-entity-browser]").forEach(init);
  }

  /* The overlay sheet swaps its contents in; bind what arrived with it. */
  document.addEventListener("arc:loaded", (e) => initAll(e.detail || document));
  initAll(document);
})();
