/* The world builder's client script.

   A builder turn runs in the background because it makes tool calls (search, read, edit) before
   it answers, which can take a while. This polls `/build/state` for the queued job and reloads
   the page once it is done, so the stored reply appears without the writer pressing anything.
   It also wires the "New conversation" button, which posts to /build/clear. */
(function () {
  "use strict";

  var cfg = window.BUILD || {};
  var form = document.getElementById("bd-form");
  var input = document.getElementById("bd-input");
  var send = document.getElementById("bd-send");
  var clearBtn = document.getElementById("bd-clear");
  var clearForm = document.getElementById("bd-clear-form");
  var stageEl = document.getElementById("bd-stage");

  /* Submit: disable the button while the request is in flight so a double click cannot queue
     two turns for the same message. */
  if (form) {
    form.addEventListener("submit", function (ev) {
      if (input && !input.value.trim()) {
        ev.preventDefault();
        input.focus();
        return;
      }
      if (send) send.disabled = true;
    });
  }

  /* Enter sends, Shift+Enter newline — the usual chat-box rule. A plain textarea would insert a
     newline on Enter and need the button pressed every time. */
  if (input && form) {
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        if (!input.value.trim()) return;
        send.disabled = true;
        form.submit();
      }
    });
  }

  if (clearBtn && clearForm) {
    clearBtn.addEventListener("click", function () {
      if (!confirm("Start a new conversation? The entries the builder wrote are kept — only this chat is cleared.")) return;
      clearForm.submit();
    });
  }

  /* Poll the queued turn until it finishes, then reload to show the reply. */
  if (!cfg.pending || !cfg.jobId) return;

  var stopped = false;
  function poll() {
    if (stopped) return;
    fetch("/worlds/" + cfg.worldId + "/build/state?job=" + cfg.jobId, {
      headers: { Accept: "application/json" },
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) { setTimeout(poll, 1500); return; }
        if (stageEl && d.stage) stageEl.textContent = d.stage;
        if (d.status === "running") {
          setTimeout(poll, 1200);
          return;
        }
        /* done or error: reload so the stored row (or the error banner) renders server-side. */
        location.reload();
      })
      .catch(function () { setTimeout(poll, 2500); });
  }
  setTimeout(poll, 800);
})();
