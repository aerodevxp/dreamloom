/* Auto-save. A form marked `data-autosave` posts itself in the background instead of
   navigating: text fields on a short debounce after typing stops, radios, checkboxes and
   selects the moment they change, and Enter saves without a reload.

   Nothing has to be re-rendered here. Every one of these routes answers with a 303 back to the
   page it came from, so a save is a plain fetch whose body is thrown away and the page stays
   exactly as it is — no scroll jump, no caret lost mid-sentence, no drawer snapping shut.

   A save in flight is not doubled: the form is flagged busy and a request that arrives while
   one is running re-fires once it settles. A `pagehide` flush keeps the save alive through
   unload with a `keepalive` fetch rather than `sendBeacon`: a beacon cannot answer this app's
   Basic Auth 401 challenge, so on a protected install its body was silently dropped and the
   save lost. A keepalive fetch carries the credentials like any other request and survives
   unload just the same.

   Nothing is claimed until the server agrees. A field reports "Saving…" then "Saved.", and a
   failure says so and re-arms the form rather than pretending. */
(function () {
  const forms = Array.from(document.querySelectorAll("form[data-autosave]"));
  if (!forms.length) return;

  const DELAY = 800;
  const dirty = new Set();

  function note(form, text, bad, toastOk) {
    let el = form.querySelector(".save-note");
    if (!el) {
      el = document.createElement("p");
      el.className = "save-note muted tiny";
      el.setAttribute("role", "status");
      el.setAttribute("aria-live", "polite");
      form.append(el);
    }
    el.textContent = text;
    el.classList.toggle("bad", !!bad);
    /* The inline note sits at the form's foot, off screen on a long page, so
       outcomes toast — they must be seen. Failures always toast. Successes
       toast only when the save was explicit (button click or Enter): a toast
       per debounced auto-save is noise, but the save button needs to confirm
       itself because the page does not reload. The bare "…" typing marker
       stays off the toast path entirely. */
    if (bad && typeof window.toast === "function") {
      window.toast(text, "error");
    } else if (toastOk && typeof window.toast === "function") {
      window.toast(text, "ok");
    }
  }

  async function save(form, explicit) {
    if (form.dataset.busy) {
      form.dataset.again = explicit ? "1" : form.dataset.again;
      return;
    }
    form.dataset.busy = "1";
    delete form.dataset.again;
    dirty.delete(form);
    note(form, "Saving…");
    try {
      const r = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { Accept: "application/json" },
        redirect: "follow",
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
      note(form, "Saved.", false, explicit);
      /* A form may mirror its value into the page — the scene title does, so the heading
         follows the field instead of waiting for a reload. */
      const mirror = form.dataset.mirror;
      if (mirror) {
        const target = document.querySelector(mirror);
        const source = form.querySelector('[name="title"]');
        if (target && source) target.textContent = source.value;
      }
    } catch (err) {
      note(form, "Not saved — " + err.message, true);
      dirty.add(form);
    } finally {
      delete form.dataset.busy;
      if (form.dataset.again) {
        const again = form.dataset.again === "1";
        delete form.dataset.again;
        save(form, again);
      }
    }
  }

  for (const form of forms) {
    let timer = 0;
    const flush = (explicit) => {
      clearTimeout(timer);
      timer = 0;
      save(form, explicit);
    };

    form.addEventListener("input", () => {
      dirty.add(form);
      note(form, "…");
      clearTimeout(timer);
      timer = setTimeout(() => flush(false), DELAY);
    });

    /* A control with no second state to type into saves as soon as it is chosen; the debounce
       would only add a wait to something that is already finished. */
    form.addEventListener("change", (e) => {
      if (e.target.matches('input[type="radio"], input[type="checkbox"], select')) flush(false);
    });

    /* A submit button with its own `formaction` (e.g. the settings page's "Test text" button)
       targets a different endpoint than the autosave route. Let the browser submit it natively
       so the test actually runs instead of being swallowed by a save to the form's own action. */
    form.addEventListener("submit", (e) => {
      const submitter = e.submitter;
      if (submitter && submitter.hasAttribute && submitter.hasAttribute("formaction")) {
        return;
      }
      e.preventDefault();
      flush(true);
    });

    /* Enter in a text field is the same intent as the button beside it, without the reload the
       native submit would cost. A textarea keeps its own newlines. Enter on a button with its
       own `formaction` is left alone so it submits to that endpoint, not the autosave one. */
    form.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.target.tagName !== "TEXTAREA") {
        if (e.target.tagName === "BUTTON" && e.target.hasAttribute("formaction")) {
          return;
        }
        e.preventDefault();
        flush(true);
      }
    });
  }

  addEventListener("pagehide", () => {
    for (const form of dirty) {
      /* keepalive, not sendBeacon: a beacon cannot answer Basic Auth's 401 challenge,
         so on this app every page-close save would be dropped. A keepalive fetch
         carries the session credentials like any other request and survives unload
         just the same. */
      fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { Accept: "application/json" },
        redirect: "follow",
        keepalive: true,
      }).catch(() => {});
    }
  });
})();
