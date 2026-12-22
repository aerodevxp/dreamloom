/* Toasts. Transient feedback that floats above the page instead of being
   rendered somewhere the user may not be looking — the whole reason a save
   confirmation at the top of a long form goes unseen.

   One container, created lazily on first use, stacked bottom-center like a
   phone. A toast leaves on its own after a few seconds, but a pointer or
   focus on it pauses the clock, because snatching a message away from
   someone who is reading it is worse than leaving it a moment long.

   Success and error differ by color and by an icon glyph, not by position,
   so the eye learns one place to look. */
(function () {
  let host = null;

  function ensureHost() {
    if (host) return host;
    host = document.createElement("div");
    host.className = "toast-host";
    host.setAttribute("role", "status");
    host.setAttribute("aria-live", "polite");
    document.body.append(host);
    return host;
  }

  function toast(message, kind) {
    const box = ensureHost();
    const el = document.createElement("div");
    el.className = "toast " + (kind === "error" ? "toast-error" : "toast-ok");
    el.textContent = (kind === "error" ? "✕ " : "✓ ") + message;
    box.append(el);

    let gone = false;
    let timer = 0;
    const dismiss = () => {
      if (gone) return;
      gone = true;
      clearTimeout(timer);
      el.classList.add("toast-out");
      el.addEventListener("transitionend", () => el.remove(), { once: true });
      /* transitionend can be skipped if the tab is hidden — remove anyway. */
      setTimeout(() => el.remove(), 500);
    };
    const arm = () => {
      clearTimeout(timer);
      timer = setTimeout(dismiss, kind === "error" ? 6000 : 2500);
    };
    el.addEventListener("pointerenter", () => clearTimeout(timer));
    el.addEventListener("pointerleave", arm);
    el.addEventListener("focusin", () => clearTimeout(timer));
    el.addEventListener("focusout", arm);
    arm();
  }

  window.toast = toast;
})();
