/* Background job progress strip.

   Avatar and comic-panel generation run after a reply has already landed, so without a
   line on screen the work is invisible. This polls the world's running jobs and shows
   each one's stage ("Drawing Mira — attempt 1 of 3…") in a small strip. */
(function () {
  "use strict";
  var el = document.getElementById("bg-jobs");
  var wid = (document.body.getAttribute("data-world") || "").trim();
  if (!el || !wid) return;

  function render(jobs) {
    if (!jobs.length) {
      el.hidden = true;
      el.replaceChildren();
      return;
    }
    el.hidden = false;
    el.replaceChildren();
    jobs.forEach(function (j) {
      var line = document.createElement("span");
      line.className = "bg-job";
      line.textContent = j.stage || (j.kind === "intro" ? "Writing the scene context…" : "Working…");
      el.append(line);
    });
  }

  function poll() {
    fetch("/worlds/" + wid + "/jobs/running", { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d && d.jobs) render(d.jobs); })
      .catch(function () {})
      .then(function () { setTimeout(poll, 2500); });
  }
  poll();
})();
