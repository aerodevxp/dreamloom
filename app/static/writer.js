/* The Writer's editor client.

   One document, one textarea, and a Continue button that streams a continuation over
   server-sent events. Inline mode splices the text straight into the page (the server returns
   the merged body, with the pre-continuation body kept as Undo); Suggest mode holds it as a
   pending block until Accepted or Discarded. Autosave posts the fields on a short debounce,
   and Continue posts them alongside the request so a change made a second earlier (mode, voice,
   prose) applies to this very continuation instead of the next autosave round trip. */
(function () {
  "use strict";

  var cfg = window.WRITER || {};
  var form = document.getElementById("wr-form");
  var bodyEl = document.getElementById("wr-body");
  if (!form || !bodyEl || !cfg.entryId) return;

  var world = cfg.worldId;
  var entryId = cfg.entryId;
  var base = "/worlds/" + world + "/writer/" + entryId;

  var btnContinue = document.getElementById("wr-continue");
  var btnUndo = document.getElementById("wr-undo");
  var chkAuto = document.getElementById("wr-auto");
  var statusEl = document.getElementById("wr-status");
  var titleInput = document.getElementById("wr-title");
  var entitySel = document.getElementById("wr-entity");
  var kindSel = document.getElementById("wr-kind");
  var modeSel = document.getElementById("wr-mode");
  var paragraphsSel = document.getElementById("wr-paragraphs");
  var styleInput = document.getElementById("wr-style");
  var titleDisplay = document.getElementById("wr-title-display");
  var byline = document.getElementById("wr-byline");
  var modeHint = document.getElementById("wr-mode-hint");

  var pendingBox = document.getElementById("wr-pending");
  var pendingText = document.getElementById("wr-pending-text");
  var pendingStored = document.getElementById("wr-pending-stored");
  var btnAccept = document.getElementById("wr-accept");
  var btnDiscard = document.getElementById("wr-discard");
  var btnShowPending = document.getElementById("wr-show-pending");

  var paper = bodyEl.parentNode;
  var streamBox = null;
  var running = false;
  var saveTimer = 0;
  var saveBusy = false;
  var saveAgain = false;

  var HINTS = {
    inline: "Inline — the AI's words land straight in your page, with Undo beside them.",
    suggest: "Suggest — the AI's words wait below the page until you Accept or Discard them.",
  };

  /* ---------- small helpers ---------- */

  function setStatus(text, bad) {
    if (!statusEl) return;
    statusEl.textContent = text || "";
    statusEl.classList.toggle("bad", !!bad);
  }

  function mode() {
    return modeSel ? modeSel.value : (cfg.mode || "inline");
  }

  function fields() {
    var data = new FormData();
    data.set("title", titleInput ? titleInput.value : "");
    data.set("body", bodyEl.value);
    data.set("kind", kindSel ? kindSel.value : "journal");
    data.set("mode", modeSel ? modeSel.value : "inline");
    data.set("paragraphs", paragraphsSel ? paragraphsSel.value : "2");
    data.set("style", styleInput ? styleInput.value : "");
    data.set("entity_id", entitySel ? entitySel.value : "");
    return data;
  }

  /* The heading and byline follow the fields; the document keeps no hidden copies of them.
     writer.js builds its FormData straight from the visible controls, so there is exactly
     one value per field on every save — inline, suggested or autosaved. */
  function syncMirrors() {
    if (titleDisplay && titleInput) {
      titleDisplay.textContent = titleInput.value.trim() || "Untitled entry";
    }
    if (byline) {
      var name = "";
      if (entitySel && entitySel.selectedIndex >= 0) {
        var opt = entitySel.options[entitySel.selectedIndex];
        name = opt && opt.value ? opt.textContent : "";
      }
      var kindLabel = kindSel && kindSel.selectedIndex >= 0
        ? kindSel.options[kindSel.selectedIndex].textContent : "";
      byline.textContent = (name ? ("as " + name) : "in your own voice") +
        (kindLabel ? (" · " + kindLabel) : "");
    }
    if (modeHint && HINTS[mode()]) modeHint.textContent = HINTS[mode()];
  }

  function setUndo(enabled) {
    if (btnUndo) btnUndo.disabled = !enabled;
  }

  /* ---------- autosave ---------- */

  function noteSave(text, bad) {
    if (!statusEl) return;
    statusEl.textContent = text || "";
    statusEl.classList.toggle("bad", !!bad);
  }

  async function saveNow() {
    if (saveBusy) { saveAgain = true; return; }
    saveBusy = true;
    noteSave("Saving…");
    try {
      var r = await fetch(base + "/save", {
        method: "POST",
        body: fields(),
        headers: { Accept: "application/json" },
        redirect: "follow",
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
      noteSave("Saved.");
    } catch (err) {
      noteSave("Not saved — " + err.message, true);
    } finally {
      saveBusy = false;
      if (saveAgain) { saveAgain = false; saveNow(); }
    }
  }

  function queueSave(delay) {
    syncMirrors();
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveNow, delay == null ? 900 : delay);
  }

  /* ---------- the SSE loop ----------
     fetch + ReadableStream rather than EventSource: the request is a POST carrying the
     document's current fields, which EventSource cannot do. */

  function readStream(resp, onEvent) {
    var reader = resp.body.getReader();
    var decoder = new TextDecoder();
    var buffer = "";

    function pump() {
      return reader.read().then(function (chunk) {
        if (chunk.done) {
          if (buffer.trim()) parseFrames(buffer, onEvent);
          return;
        }
        buffer += decoder.decode(chunk.value, { stream: true });
        var idx = buffer.indexOf("\n\n");
        while (idx >= 0) {
          parseFrames(buffer.slice(0, idx), onEvent);
          buffer = buffer.slice(idx + 2);
          idx = buffer.indexOf("\n\n");
        }
        return pump();
      });
    }
    return pump();
  }

  function parseFrames(frame, onEvent) {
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

  /* ---------- streaming display ---------- */

  function ensureStreamBox() {
    if (streamBox) return streamBox;
    streamBox = document.createElement("div");
    streamBox.className = "wr-stream";
    streamBox.hidden = true;
    paper.insertBefore(streamBox, pendingBox || null);
    return streamBox;
  }

  function showStream() {
    var box = ensureStreamBox();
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

  /* ---------- pending suggestion (Suggest mode) ---------- */

  function showPending(text) {
    if (!pendingBox || !pendingText) return;
    pendingText.textContent = text || "";
    pendingBox.hidden = !(text || "").trim();
    if (pendingStored) pendingStored.hidden = true;
  }

  function hidePending() {
    if (pendingBox) pendingBox.hidden = true;
    if (pendingText) pendingText.textContent = "";
  }

  /* ---------- continue ---------- */

  async function continueOnce() {
    if (running) return;
    running = true;
    if (btnContinue) btnContinue.disabled = true;
    setStatus("Reading the page…");
    hidePending();

    var produced = "";
    var currentMode = mode();
    /* In Suggest mode the text streams into the pending box, so opening the inline stream
       box here only left an empty highlighted strip above it while the suggestion drafted. */
    var stream = currentMode === "suggest" ? null : showStream();

    try {
      var resp = await fetch(base + "/continue", {
        method: "POST",
        body: fields(),
        headers: { Accept: "text/event-stream" },
      });
      if (!resp.ok || !resp.body) throw new Error("HTTP " + resp.status);

      var failed = null;
      var donePayload = null;

      await readStream(resp, function (event, payload) {
        if (event === "delta") {
          produced += payload.text || "";
          if (currentMode === "suggest") {
            showPending(produced);
          } else {
            stream.textContent = produced;
            setStatus("Writing…");
          }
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

      if (donePayload.mode === "suggest" || currentMode === "suggest") {
        showPending(donePayload.pending || donePayload.text || produced);
        setStatus("Suggestion ready.");
        return true;
      }

      if (typeof donePayload.body === "string") bodyEl.value = donePayload.body;
      setUndo(true);
      setStatus("Continued.");
      return true;
    } catch (err) {
      hideStream();
      setStatus(err.message || "Continuation failed.", true);
      return false;
    } finally {
      running = false;
      if (btnContinue) btnContinue.disabled = false;
    }
  }

  async function continueLoop() {
    while (true) {
      var ok = await continueOnce();
      if (!ok || !chkAuto || !chkAuto.checked) break;
      await new Promise(function (resolve) { setTimeout(resolve, 250); });
    }
  }

  /* ---------- accept / discard / undo ---------- */

  async function act(url, okText, failText) {
    setStatus("Saving…");
    try {
      var r = await fetch(url, { method: "POST", headers: { Accept: "application/json" } });
      var payload = await r.json().catch(function () { return {}; });
      if (!r.ok || !payload.ok) throw new Error(payload.error || ("HTTP " + r.status));
      if (typeof payload.body === "string") bodyEl.value = payload.body;
      setStatus(okText);
      return payload;
    } catch (err) {
      setStatus(failText + " " + (err.message || ""), true);
      return null;
    }
  }

  /* ---------- wiring ---------- */

  if (btnContinue) {
    btnContinue.addEventListener("click", function () { continueLoop(); });
  }

  [bodyEl].forEach(function (node) {
    node.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) {
        ev.preventDefault();
        continueLoop();
      }
    });
    node.addEventListener("input", function () { queueSave(); });
  });

  [titleInput, styleInput].forEach(function (node) {
    if (!node) return;
    node.addEventListener("input", function () { queueSave(); });
  });
  [entitySel, kindSel, modeSel, paragraphsSel].forEach(function (node) {
    if (!node) return;
    node.addEventListener("change", function () { queueSave(100); });
  });

  if (btnUndo) {
    btnUndo.addEventListener("click", function () {
      act(base + "/undo", "Undone.", "Nothing to undo —").then(function (payload) {
        if (payload) setUndo(false);
      });
    });
  }

  if (btnAccept) {
    btnAccept.addEventListener("click", function () {
      act(base + "/accept", "Kept.", "Could not accept —").then(function (payload) {
        if (payload) {
          hidePending();
          setUndo(true);
        }
      });
    });
  }

  if (btnDiscard) {
    btnDiscard.addEventListener("click", function () {
      act(base + "/discard", "Discarded.", "Could not discard —").then(function () {
        hidePending();
      });
    });
  }

  if (btnShowPending) {
    btnShowPending.addEventListener("click", function () {
      showPending(cfg.pending || "");
    });
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && pendingBox && !pendingBox.hidden && running) {
      ev.preventDefault();
      hidePending();
    }
  });

  /* ---------- boot ---------- */

  syncMirrors();
  if (cfg.pending) {
    showPending(cfg.pending);
  }
  setUndo(!!cfg.hasUndo);
  window.addEventListener("pagehide", function () {
    if (saveTimer) {
      clearTimeout(saveTimer);
      fetch(base + "/save", {
        method: "POST", body: fields(), keepalive: true, redirect: "follow",
      }).catch(function () {});
    }
  });
})();
