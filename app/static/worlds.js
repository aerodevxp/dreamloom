/* Overlay sheet for picking one of a world's timelines.

   The card links still point at the standalone page, so no-JS, middle-click and ctrl-click all
   get the real thing — this only intercepts a plain click. The fragment is fetched into the
   sheet, the URL is pushed so the state is shareable and the back button closes the sheet
   instead of leaving the site, and focus moves into the sheet until it is dismissed.

   Any failure falls back to a plain navigation, so a broken fetch can never strand you on a
   list with a dead card. */
(function () {
  const scrim = document.getElementById("scrim");
  const sheet = document.getElementById("sheet");
  if (!scrim || !sheet) return;

  let token = 0;
  let hideTimer = 0;
  let lastFocus = null;

  const isOpen = () => !sheet.hidden;

  function focusFirst() {
    const close = sheet.querySelector("[data-sheet-close]");
    if (close) close.focus();
  }

  /* Ensure the sheet always has a close button, whether the content came from the
     placeholder or from the server. The click handler at the bottom of this module
     already listens for [data-sheet-close], so the button just needs to exist. */
  function ensureClose() {
    if (sheet.querySelector("[data-sheet-close]")) return;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "sheet-close";
    btn.dataset.sheetClose = "";
    btn.setAttribute("aria-label", "Close");
    btn.textContent = "✕";
    sheet.append(btn);
  }

  function show() {
    clearTimeout(hideTimer);
    if (isOpen()) return;
    lastFocus = document.activeElement;
    scrim.hidden = false;
    sheet.hidden = false;
    document.body.classList.add("sheet-open");
    /* Next frame: the transition has to start from the off-screen state, not the applied one. */
    requestAnimationFrame(() => {
      scrim.classList.add("open");
      sheet.classList.add("open");
    });
    focusFirst();
  }

  function hide() {
    if (!isOpen()) return;
    sheet.classList.remove("open");
    scrim.classList.remove("open");
    document.body.classList.remove("sheet-open");
    if (lastFocus && document.contains(lastFocus)) lastFocus.focus();
    hideTimer = setTimeout(() => {
      scrim.hidden = true;
      sheet.hidden = true;
      sheet.replaceChildren();
    }, 300);
  }

  function placeholder() {
    sheet.innerHTML =
      '<div class="sheet-head"><h2 id="sheet-title">Opening…</h2></div>' +
      '<div class="sheet-body"><div class="bar"><div class="bar-fill pulse"></div></div></div>';
    ensureClose();
  }

  async function load(id, href, push) {
    const mine = ++token;
    if (push) history.pushState({ sheet: id }, "", href);
    placeholder();
    show();
    try {
      const r = await fetch("/worlds/" + id + "/timelines-panel", { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const html = await r.text();
      if (mine !== token) return;
      sheet.innerHTML = html;
      ensureClose();
      focusFirst();
      /* The Temporal Archive fragment binds its own behaviour when it lands. */
      document.dispatchEvent(new CustomEvent("arc:loaded", { detail: sheet }));
    } catch (err) {
      if (mine !== token) return;
      console.warn("[dreamloom] timeline sheet failed, falling back to the page", err);
      location.assign(href);
    }
  }

  function close() {
    if (!isOpen()) return;
    /* Only unwind our own history entry; a direct visit has none to pop. */
    if (history.state && history.state.sheet) history.back();
    else hide();
  }

  document.addEventListener("click", (e) => {
    const trigger = e.target.closest("[data-sheet]");
    if (trigger) {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      load(trigger.dataset.sheet, trigger.href, true);
      return;
    }
    if (e.target.closest("[data-sheet-close]") || e.target === scrim) close();
  });

  addEventListener("popstate", (e) => {
    if (e.state && e.state.sheet) {
      load(String(e.state.sheet), "/worlds/" + e.state.sheet + "/timelines", false);
    } else {
      hide();
    }
  });

  addEventListener("keydown", (e) => {
    if (!isOpen()) return;
    if (e.key === "Escape") {
      e.preventDefault();
      close();
      return;
    }
    if (e.key !== "Tab") return;
    /* Minimal trap: the sheet is modal, so Tab wraps inside it. */
    const stops = sheet.querySelectorAll(
      'a[href], button:not([disabled]), input, select, textarea, [tabindex]:not([tabindex="-1"])'
    );
    if (!stops.length) return;
    const first = stops[0];
    const last = stops[stops.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  });

  /* `/?open=<id>` arrives from the standalone page's "overlay" link. */
  const wanted = new URLSearchParams(location.search).get("open");
  if (wanted) load(wanted, "/worlds/" + wanted + "/timelines", true);
})();
