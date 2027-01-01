/* Click-to-translate veil for the reading view — live while a reply streams.

   Translations stay hidden until a block is clicked: a speech bubble, an action aside, or a
   whole narration paragraph. The block is translated as one piece rather than sentence by
   sentence: each sentence is asked for on its own, because the local model merges and
   sometimes drops lines when handed several at once, and the answers are joined back into one
   block translation. The translation settles on a frosted pane over the block — the original
   stays underneath, blurred by the glass, so the swap reads as a veil rather than words
   replaced.

   The translated words live in `data-tr` and are painted by ::after, so they never enter
   textContent: the beat player, text effects and copy keep reading the original prose.
   Clicking the pane (or the block again) lifts the veil and puts the original back.

   Detection and translation run server-side against the local NLLB model, cached in the
   account database. `scan` only warms the cache as a paragraph lands; nothing is drawn
   until a click. */
(function () {
  "use strict";
  if (typeof window === "undefined" || !window.TRANSLATE_READY) return;

  var cache = Object.create(null);
  var pending = Object.create(null);
  /* Block text -> the joined translation currently shown over it. Kept apart from `cache`,
     which holds one entry per sentence. */
  var blocks = Object.create(null);
  /* Block text -> true while its veil is down, so a stage swap at the end of a turn lowers
     the same veil back over the fresh markup instead of dropping it. */
  var shown = Object.create(null);
  /* Block text -> true when the reader lifted the veil. A stage swap must not lower it
     again, so `restore` skips anything in here. */
  var off = Object.create(null);
  /* Block text -> the language code found for it, or "" when the reader already reads it.
     Keeps `scan` from asking the server about the same block twice. */
  var detected = Object.create(null);
  var PROSE = ".msg-body, .bp-line";
  /* Only our own pane is dropped when a block's words are read back: the type effects split
     real prose into spans, so those must stay. */
  var SKIP = ".tr-pane, script, style, textarea";
  var WORD = /[A-Za-z\u00C0-\u024F\u0400-\u04FF\u0590-\u05FF\u0600-\u06FF\u3040-\u30FF\uAC00-\uD7AF\u4E00-\u9FFF]/;
  var EDGE_QUOTES = /^[\s\u201C\u201D"\u00AB\u00BB]+|[\s\u201C\u201D"\u00AB\u00BB]+$/g;
  /* Sentence boundaries: Latin punctuation needs a following space or the end, CJK punctuation
     is a boundary on its own, newlines end too. */
  var BOUND = /(?:[.!?\u2026]+["'\u201D\u2019\u00BB)\]]*(?=\s|$))|(?:[\u3002\uFF01\uFF1F]+["'\u201D\u2019\u00BB)\]]*)|(?:\n+)/g;

  function proseRoot(node) {
    var el = node && (node.nodeType === 1 ? node : node.parentElement);
    if (!el || !el.closest) return null;
    var root = el.closest(PROSE);
    if (!root) return null;
    if (root.closest(".beat[data-kind='state']")) return null;
    return root;
  }

  function hostsIn(scope) {
    var out = [];
    if (!scope) return out;
    if (scope.nodeType === 1 && scope.matches && scope.matches(PROSE)) out.push(scope);
    if (scope.querySelectorAll) {
      var found = scope.querySelectorAll(PROSE);
      for (var i = 0; i < found.length; i++) out.push(found[i]);
    }
    return out.filter(function (host) {
      return !(host.closest && host.closest(".beat[data-kind='state']"));
    });
  }

  /* A block's words, minus our own panes, whitespace folded. `drop` removes the structural
     parts of a mixed body when only the bare narration is wanted. */
  function cleanText(el, drop) {
    var clone = el.cloneNode(true);
    if (clone.querySelectorAll) {
      var selector = drop ? SKIP + ", " + drop : SKIP;
      Array.prototype.slice.call(clone.querySelectorAll(selector)).forEach(function (n) {
        n.remove();
      });
    }
    return String(clone.textContent || "").replace(/\s+/g, " ").trim();
  }

  /* A click lands on one of three units: a speech bubble, an action aside, or a whole
     narration paragraph. A beat that mixes bubbles with asides has no narration of its own
     to translate, so a click in the gap between them belongs to nobody. */
  function unitOf(node) {
    var el = node && (node.nodeType === 1 ? node : node.parentElement);
    if (!el || !el.closest) return null;
    var host = el.closest(PROSE);
    if (!host) return null;
    if (host.closest(".beat[data-kind='state']")) return null;
    var q = el.closest(".q");
    if (q && host.contains(q)) return q;
    var act = el.closest(".act");
    if (act && host.contains(act)) return act;
    if (host.querySelector(".q, .act")) return null;
    return host;
  }

  function unitText(unit) {
    if (!unit) return "";
    var bare = !!(unit.matches && unit.matches(PROSE));
    var text = cleanText(unit, bare ? ".q, .act" : "");
    if (unit.classList && unit.classList.contains("q")) text = text.replace(EDGE_QUOTES, "");
    return text;
  }

  function unitsIn(scope) {
    var out = [];
    hostsIn(scope).forEach(function (host) {
      var parts = host.querySelectorAll(".q, .act");
      if (parts.length) {
        Array.prototype.slice.call(parts).forEach(function (part) { out.push(part); });
      } else {
        out.push(host);
      }
    });
    return out;
  }

  /* Split a block into its sentences. */
  function sentencesOf(text) {
    var out = [], start = 0, m;
    BOUND.lastIndex = 0;
    while ((m = BOUND.exec(text))) {
      var end = m.index + m[0].length;
      var piece = text.slice(start, end).trim();
      if (piece) out.push(piece);
      start = end;
    }
    var tail = text.slice(start).trim();
    if (tail) out.push(tail);
    return out.length ? out : [String(text || "").trim()];
  }

  /* A bubble keeps its curling quote marks around the translated line; narration and asides
     are shown as they come back. */
  function framed(unit, text) {
    var out = String(text || "").trim();
    if (unit.classList && unit.classList.contains("q")) {
      return "\u201C" + out.replace(EDGE_QUOTES, "") + "\u201D";
    }
    return out;
  }

  function paneOf(unit) {
    for (var n = unit.firstElementChild; n; n = n.nextElementSibling) {
      if (n.classList && n.classList.contains("tr-pane")) return n;
    }
    return null;
  }

  function underOf(unit) {
    for (var n = unit.firstElementChild; n; n = n.nextElementSibling) {
      if (n.classList && n.classList.contains("tr-under")) return n;
    }
    return null;
  }

  /* Lower the veil: wrap the block's own content in `.tr-under` (blurred and dimmed, still in
     the DOM untouched) and hang a `.tr-pane` in the same grid cell so the block grows to fit
     the translation when the translation is longer than the original. */
  function openPane(unit, text, data) {
    var existing = paneOf(unit);
    if (existing) return existing;
    var doc = unit.ownerDocument || document;
    var under = doc.createElement("span");
    under.className = "tr-under";
    while (unit.firstChild) under.appendChild(unit.firstChild);
    var pane = doc.createElement("span");
    pane.className = "tr-pane";
    pane.setAttribute("role", "button");
    pane.setAttribute("tabindex", "0");
    pane.title = "Click to lift the veil";
    pane.dataset.source = text;
    /* The words live in the attribute and are painted by ::after, so the pane never enters
       textContent — the beat player, text effects and copy keep reading the original prose. */
    pane.dataset.tr = framed(unit, data.text);
    if (data.lang) pane.dataset.lang = data.lang;
    unit.appendChild(under);
    unit.appendChild(pane);
    unit.classList.add("tr-unit", "tr-hot");
    shown[text] = true;
    delete off[text];
    requestAnimationFrame(function () { if (pane.isConnected) pane.classList.add("on"); });
    return pane;
  }

  function closePane(pane) {
    if (!pane) return;
    var src = pane.dataset.source;
    var unit = pane.parentElement;
    pane.remove();
    if (unit) {
      var under = underOf(unit);
      if (under) {
        while (under.firstChild) unit.insertBefore(under.firstChild, under);
        under.remove();
      }
      unit.classList.remove("tr-unit");
    }
    if (src) { delete shown[src]; off[src] = true; }
  }

  function lookup(text, done) {
    if (text in cache) { done(cache[text]); return; }
    if (pending[text]) { pending[text].push(done); return; }
    pending[text] = [done];
    var settle = function (data) {
      var callbacks = pending[text] || [];
      delete pending[text];
      if (data && data.ok) cache[text] = data;
      for (var i = 0; i < callbacks.length; i++) callbacks[i](data || { ok: false });
    };
    fetch("/translate", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ text: text })
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { settle(d); })
      .catch(function () { settle({ ok: false }); });
  }

  /* Translate one whole block: every sentence on its own, then joined back into a single
     translation. Handing several sentences to the local model at once merges them and
     sometimes drops the tail, which is why a multi-sentence bubble used to come back as one
     translated line. Sentences the reader already reads are kept as written; if the whole
     block is in a language they read the answer is `same` and no veil is lowered. */
  function translateBlock(text, done) {
    var parts = sentencesOf(text);
    if (parts.length < 2) { lookup(text, done); return; }
    if (parts.length > 24) parts = parts.slice(0, 24);
    var out = new Array(parts.length);
    var same = new Array(parts.length);
    var left = parts.length;
    var ok = 0;
    parts.forEach(function (piece, index) {
      lookup(piece, function (data) {
        left--;
        if (data && data.ok) {
          ok++;
          if (data.same) { out[index] = piece; same[index] = true; }
          else if (data.text) { out[index] = data.text; same[index] = false; }
          else { out[index] = piece; same[index] = true; }
        } else {
          out[index] = piece; same[index] = true;
        }
        if (left) return;
        if (!ok) { done({ ok: false }); return; }
        done({ ok: true, text: out.join(" "), same: same.every(Boolean), lang: "" });
      });
    });
  }

  function toggleUnit(unit) {
    var pane = paneOf(unit);
    if (pane) { closePane(pane); return; }
    var text = unitText(unit);
    if (!text || text.length < 2 || !WORD.test(text)) return;
    /* An explicit click always wins over an earlier lift. */
    delete off[text];
    translateBlock(text, function (data) {
      if (!data || !data.ok || data.same || !data.text) return;
      if (!unit.isConnected) return;
      blocks[text] = data;
      openPane(unit, text, data);
    });
  }

  /* Warm the cache for a paragraph that has just landed — nothing is drawn.

     One batch call names the language of every block in the paragraph; each block in a
     language the reader does not list is translated in the background, one request per
     sentence, and kept in the client cache so the first click on it is instant even while the
     reply is streaming. Blocks in a language the reader reads are left alone. Pass
     `warm === false` for a detect-only pass (the transcript already on screen at load) so
     nothing is translated until clicked. */
  function scan(scope, warm) {
    if (!scope) return;
    var units = unitsIn(scope);
    var ask = [], seen = Object.create(null);
    units.forEach(function (unit) {
      var text = unitText(unit);
      if (!text || text.length < 2 || !WORD.test(text)) return;
      if (seen[text]) return;
      seen[text] = true;
      if (text in detected) {
        if (detected[text]) unit.classList.add("tr-hot");
        return;
      }
      if (blocks[text] || cache[text]) {
        unit.classList.add("tr-hot");
        return;
      }
      ask.push(text);
    });
    if (!ask.length) return;

    fetch("/translate/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ texts: ask })
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.ok || !Array.isArray(d.langs)) return;
        var hot = Object.create(null);
        for (var i = 0; i < ask.length; i++) {
          var lang = d.langs[i] || "";
          detected[ask[i]] = lang;
          if (!lang) continue;
          hot[ask[i]] = true;
          /* Warm only: each sentence keeps its result in `cache` for the eventual click. */
          if (warm !== false) {
            sentencesOf(ask[i]).forEach(function (piece) { lookup(piece, function () {}); });
          }
        }
        units.forEach(function (unit) {
          if (hot[unitText(unit)]) unit.classList.add("tr-hot");
        });
      })
      .catch(function () {});
  }

  /* Re-open the veils that were down before the stage swapped in.

     The finished turn replaces the whole stage with the server's own markup. Without this
     the panes a reader had opened — including ones started while the reply was still
     streaming — would vanish at the moment the stream closes. Every translation involved is
     already cached client-side, so this costs nothing. Blocks not in `shown` stay click-only. */
  function restore(root) {
    if (!root) return;
    unitsIn(root).forEach(function (unit) {
      var text = unitText(unit);
      if (!text) return;
      if (detected[text] || blocks[text] || cache[text]) unit.classList.add("tr-hot");
      if (off[text] || !shown[text]) return;
      var data = blocks[text] || cache[text];
      if (!data || !data.ok || data.same || !data.text) return;
      openPane(unit, text, data);
    });
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (!(target instanceof Element)) return;
    /* The pane is its own click target: lifting the veil puts the block back on its own. */
    var pane = target.closest(".tr-pane");
    if (pane) {
      closePane(pane);
      event.preventDefault();
      return;
    }
    if (target.closest("a, button, summary, input, textarea, select")) return;
    var unit = unitOf(target);
    if (!unit) return;
    var selection = window.getSelection && window.getSelection();
    if (selection && selection.toString().trim()) return;
    toggleUnit(unit);
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Enter" && event.key !== " ") return;
    var target = event.target;
    if (!(target instanceof Element)) return;
    var pane = target.closest(".tr-pane");
    if (!pane) return;
    event.preventDefault();
    closePane(pane);
  });

  window.TranslateOverlay = { scan: scan, restore: restore };
  /* Mark what is already on screen as clickable (detect only — nothing is translated until a
     block is actually clicked), and let the live stream warm its own paragraphs as they land. */
  scan(document.body, false);
})();
