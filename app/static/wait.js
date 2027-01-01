/* Job wait clock.

   Every "Generating…" screen can say how long it has been running and, when there is history
   for that kind of job, how long the recent runs usually took. One module drives all of them:
   any element carrying `data-wait-job="<id>"` is filled in and kept ticking, so a new wait
   screen only has to add the attribute.

   The estimate is the server's median over the most recent finished runs of the same kind
   (db.job_eta). Elapsed seconds come from the server too: `job.created` is written by SQLite's
   `datetime('now')` in UTC, and a browser clock in another timezone would make a fresh job
   look hours old. Between polls the local clock carries the count forward so the number ticks
   once a second instead of once every poll. */
(function () {
  "use strict";

  var POLL = 3000;
  var TICK = 500;
  var jobs = {}; /* jobId -> { els, base, at, eta, status, timer } */

  function fmt(secs) {
    secs = Math.max(0, Math.round(secs));
    if (secs < 60) return secs + "s";
    var m = Math.floor(secs / 60), s = secs % 60;
    if (m < 60) return m + "m " + (s < 10 ? "0" : "") + s + "s";
    return Math.floor(m / 60) + "h " + (m % 60) + "m";
  }

  function label(job) {
    var elapsed = job.base + (performance.now() - job.at) / 1000;
    var bits = [fmt(elapsed) + " elapsed"];
    if (job.eta > 0) {
      bits.push(elapsed > job.eta * 1.6 + 8 ? "running long" : "usually ~" + fmt(job.eta));
    }
    return bits.join(" · ");
  }

  function write(el, text) {
    /* Only when it changed. Writing the same string replaces the text node, which the
       MutationObserver below reads as "new element" and would re-enter refresh() forever. */
    if (el.textContent !== text) el.textContent = text;
  }

  function paint() {
    Object.keys(jobs).forEach(function (id) {
      var job = jobs[id];
      var text = label(job);
      job.els = job.els.filter(function (el) {
        if (!el.isConnected) return false;
        /* An element whose data-wait-job was cleared (the chip hid again, the turn landed) is
           no longer watching this job; drop it so the interval can close once the job does. */
        if ((el.dataset.waitJob || "").trim() !== id) return false;
        write(el, text);
        return true;
      });
      if (!job.els.length && job.status && job.status !== "running") clearInterval(job.timer);
    });
  }

  function poll(id) {
    var job = jobs[id];
    if (!job) return;
    fetch("/jobs/" + id + "/status", { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        job.base = Number(d.elapsed || 0);
        job.at = performance.now();
        job.eta = Number(d.eta || 0);
        job.status = d.status || "";
        paint();
      })
      .catch(function () { /* the ticker keeps counting through a restart */ });
  }

  function attach(el) {
    var id = (el.dataset.waitJob || "").trim();
    if (!id) return;
    var job = jobs[id];
    if (!job) {
      job = jobs[id] = { els: [], base: 0, at: performance.now(), eta: 0, status: "", timer: 0 };
      job.timer = setInterval(function () { poll(id); }, POLL);
      poll(id);
    }
    if (job.els.indexOf(el) === -1) job.els.push(el);
    write(el, label(job));
  }

  function refresh() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-wait-job]"), attach);
  }

  setInterval(paint, TICK);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", refresh);
  else refresh();

  /* Wait screens add their clock span as they render, and the beat player reuses one chip
     across turns by rewriting its data-wait-job, so rescan on both. */
  var t = 0;
  new MutationObserver(function () {
    clearTimeout(t);
    t = setTimeout(refresh, 120);
  }).observe(document.body, {
    childList: true, subtree: true, attributes: true,
    attributeFilter: ["data-wait-job"]
  });

  window.JobClock = { refresh: refresh };
})();
