/* In-universe social media client script.

   Two jobs only: poll /social/state while a generation (or image) job is running and reload
   when it lands, and send the like button without a full page reload. Everything else is
   plain forms and server-rendered pages. */

(function () {
  "use strict";

  var cfg = window.SOCIAL || {};

  /* ---------- like buttons ---------- */

  document.addEventListener("click", function (ev) {
    var btn = ev.target.closest(".sx-like, .ig-like");
    if (!btn || !btn.dataset.likeUrl) return;
    if (btn.dataset.busy) return;
    btn.dataset.busy = "1";
    fetch(btn.dataset.likeUrl, {
      method: "POST",
      headers: { Accept: "application/json" },
      body: new FormData(),
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.ok) return;
        btn.classList.add("on");
        var span = btn.querySelector("span");
        if (span && d.short) span.textContent = d.short;
      })
      .catch(function () { /* leave the button as it was */ })
      .finally(function () { delete btn.dataset.busy; });
  });

  /* ---------- job polling ---------- */

  var jobId = cfg.jobId || 0;
  var mediaJob = cfg.mediaJob || 0;
  if (!jobId && !mediaJob) return;

  var stageEl = document.getElementById("soc-stage");
  var which = jobId ? jobId : mediaJob;
  var stopped = false;

  function poll() {
    if (stopped) return;
    fetch(
      "/worlds/" + cfg.worldId + "/timelines/" + cfg.timelineId + "/social/state?job=" + which,
      { headers: { Accept: "application/json" }, cache: "no-store" }
    )
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) { setTimeout(poll, 2000); return; }
        if (stageEl && d.stage) stageEl.textContent = d.stage;
        if (d.status === "running") { setTimeout(poll, 1300); return; }
        location.reload();
      })
      .catch(function () { setTimeout(poll, 2500); });
  }
  setTimeout(poll, 900);
})();
