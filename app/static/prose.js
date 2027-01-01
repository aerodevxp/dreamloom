/* Prose mode client.

   One textarea holding the whole scene as a document, a Continue button that streams a
   continuation over server-sent events, and an autosave that posts the document back on a
   short debounce. Continue posts the current document along with the request, so an edit
   made a second before pressing Continue applies to this very continuation instead of
   waiting on the next autosave round trip.

   Streaming: rather than injecting text into the textarea mid-stream (which fights the
   caret and the native undo stack), the arrival is shown in a stream box below the page and
   spliced into the textarea once the continuation lands. */
(function () {
  "use strict";

  var cfg = window.PROSE || {};
  var bodyEl = document.getElementById("pr-body");
  if (!bodyEl || !cfg.sceneId) return;

  var base = "/worlds/" + cfg.worldId + "/timelines/" + cfg.timelineId +
             "/scenes/" + cfg.sceneId;

  var btnContinue = document.getElementById("pr-continue");
  var btnStop = document.getElementById("pr-stop");
  var btnUndo = document.getElementById("pr-undo");
  var statusEl = document.getElementById("pr-status");

  var running = false;
  var saveTimer = 0;
  var saveBusy = false;
  var saveAgain = false;
  var lastBefore = null;
  var abortctl = null;
  var streamBox = null;

  /* ---------- helpers ---------- */

  function setStatus(text, bad) {
    if (!statusEl) return;
    statusEl.textContent = text || "";
    statusEl.classList.toggle("bad", !!bad);
  }

  function setUndo(enabled) {
    if (btnUndo) btnUndo.disabled = !enabled;
  }

  function ensureStream() {
    if (streamBox) return streamBox;
    streamBox = document.createElement("div");
    streamBox.className = "pr-stream";
    streamBox.hidden = true;
    var paper = bodyEl.parentNode;
    paper.appendChild(streamBox);
    return streamBox;
  }

  function showStream() {
    var box = ensureStream();
    box.textContent = "";
    box.hidden = false;
    return box;
  }

  function hideStream() {
    if (streamBox) {
      streamBox.hidden = true;
      streamBox.textContent = "";
    }
  }

  /* ---------- save ---------- */

  function fields() {
    var data = new FormData();
    data.set("prose", bodyEl.value);
    return data;
  }

  async function saveNow() {
    if (saveBusy) { saveAgain = true; return; }
    saveBusy = true;
    try {
      var r = await fetch(base + "/prose", {
        method: "POST",
        body: fields(),
        headers: { Accept: "application/json" },
        redirect: "follow",
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
    } catch (err) {
      setStatus("Not saved — " + err.message, true);
    } finally {
      saveBusy = false;
      if (saveAgain) { saveAgain = false; saveNow(); }
    }
  }

  function queueSave(delay) {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveNow, delay == null ? 900 : delay);
  }

  /* Hidden author notes (`<!-- ... -->`) are stripped server-side before anything is stored,
     but a raw delta can arrive mid-comment. Removing them here keeps a note from flashing on
     screen in the stream preview while it is being written; an unclosed comment (still
     arriving) hides to the end of the preview. */
  function plainPreview(text) {
    var out = String(text || "");
    var open = out.indexOf("<!--");
    while (open >= 0) {
      var close = out.indexOf("-->", open + 4);
      if (close < 0) { out = out.slice(0, open); break; }
      out = out.slice(0, open) + out.slice(close + 3);
      open = out.indexOf("<!--");
    }
    return out;
  }

  /* ---------- SSE loop ----------
     fetch + ReadableStream rather than EventSource: the request is a POST carrying the
     document's current prose, which EventSource cannot do. */

  function readStream(resp, onEvent) {
    var reader = resp.body.getReader();
    var decoder = new TextDecoder();
    var buffer = "";

    function parseFrames(frame) {
      var event = "message";
      var dataLines = [];
      frame.split("\n").forEach(function (line) {
        if (line.indexOf("event:") === 0) event = line.slice(6).trim();
        else if (line.indexOf("data:") === 0) dataLines.push(line.slice(5).trim());
      });
      if (!dataLines.length) return;
      var payload;
      try { payload = JSON.parse(dataLines.join("\n")); }
      catch (e) { payload = { text: dataLines.join("\n") }; }
      onEvent(event, payload);
    }

    function pump() {
      return reader.read().then(function (chunk) {
        if (chunk.done) {
          if (buffer.trim()) parseFrames(buffer);
          return;
        }
        buffer += decoder.decode(chunk.value, { stream: true });
        var idx = buffer.indexOf("\n\n");
        while (idx >= 0) {
          parseFrames(buffer.slice(0, idx));
          buffer = buffer.slice(idx + 2);
          idx = buffer.indexOf("\n\n");
        }
        return pump();
      });
    }
    return pump();
  }

  /* ---------- continue ---------- */

  async function continueOnce() {
    if (running) return false;
    running = true;
    if (btnContinue) btnContinue.disabled = true;
    if (btnStop) btnStop.hidden = false;
    setStatus("Reading the page…");

    lastBefore = bodyEl.value;
    setUndo(false);
    var produced = "";
    var stream = showStream();

    try {
      abortctl = (typeof AbortController !== "undefined") ? new AbortController() : null;
      var resp = await fetch(base + "/prose/continue", {
        method: "POST",
        body: fields(),
        headers: { Accept: "text/event-stream" },
        signal: abortctl ? abortctl.signal : undefined,
      });
      if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);

      var failed = null;
      var donePayload = null;

      await readStream(resp, function (event, payload) {
        if (event === "delta") {
          produced += payload.text || "";
          stream.textContent = plainPreview(produced);
          setStatus("Writing…");
        } else if (event === "done") {
          donePayload = payload;
        } else if (event === "error") {
          failed = payload.message || "Continuation failed.";
        }
      });

      if (failed) throw new Error(failed);
      hideStream();
      if (!donePayload) {
        setStatus("The stream ended without a reply.", true);
        return false;
      }
      if (typeof donePayload.prose === "string") {
        bodyEl.value = donePayload.prose;
      } else if (produced) {
        bodyEl.value = bodyEl.value.replace(/\s*$/, "") + "\n\n" + plainPreview(produced);
      }
      setUndo(true);
      setStatus("Continued.");
      bodyEl.scrollTop = bodyEl.scrollHeight;
      return true;
    } catch (err) {
      hideStream();
      if (err && err.name === "AbortError") {
        setStatus("Stopped.");
        if (produced) {
          bodyEl.value = bodyEl.value.replace(/\s*$/, "") + "\n\n" + plainPreview(produced);
          setUndo(true);
          queueSave(200);
        }
        return false;
      }
      setStatus(err.message || "Continuation failed.", true);
      return false;
    } finally {
      running = false;
      abortctl = null;
      if (btnContinue) btnContinue.disabled = false;
      if (btnStop) btnStop.hidden = true;
    }
  }

  function stop() {
    if (abortctl) {
      try { abortctl.abort(); } catch (e) {}
    }
  }

  /* ---------- undo ---------- */

  function undo() {
    if (lastBefore === null) return;
    bodyEl.value = lastBefore;
    lastBefore = null;
    setUndo(false);
    setStatus("Undone.");
    queueSave(200);
  }

  /* ---------- wiring ---------- */

  if (btnContinue) {
    btnContinue.addEventListener("click", function () { continueOnce(); });
  }
  if (btnStop) {
    btnStop.addEventListener("click", stop);
  }
  if (btnUndo) {
    btnUndo.addEventListener("click", undo);
  }

  bodyEl.addEventListener("input", function () { queueSave(); });

  document.addEventListener("keydown", function (ev) {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
      ev.preventDefault();
      if (btnContinue && !btnContinue.disabled) continueOnce();
    }
  });

  /* Save on the way out so a typed line is never lost to a fast close. Sent as form data so
     the route reads it the same way it reads the autosave post. */
  window.addEventListener("pagehide", function () {
    if (!navigator.sendBeacon) return;
    try {
      var data = new FormData();
      data.set("prose", bodyEl.value);
      navigator.sendBeacon(base + "/prose", data);
    } catch (e) { /* best effort */ }
  });
})();
