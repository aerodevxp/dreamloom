/* Word- and sentence-level effects inside a beat.

   The class-level fx vocabulary (shout, whisper, thought) is decided per run, so a reply where
   one sentence is shouted and the rest is calm got the same treatment throughout. This walks
   the text inside a beat and decorates only the piece that earns it: a run of capitals gets a
   letter-by-letter slam, a sentence that ends in an exclamation gets a brief glow, and a
   parenthesised aside reads as a whisper.

   It works on text nodes, never on markup, so it cannot break an <em> or a tag; it only ever
   wraps runs of text in new spans. Both the transcript (.msg-body) and the type stage
   (.bp-line) are decorated, so a line reads the same in either view. There is no server state
   and no model call — the effect is a pure function of the text, so old beats and live ones
   agree. Already-decorated spans are skipped, so running it again is a no-op. */
(function () {
  "use strict";

  /* A shouting WORD is two or more capitals (apostrophes and hyphens allowed inside), and a
     shouting RUN is one or more of those, optionally followed by ! or ?. The lookahead keeps
     it from clipping the tail off a mixed-case word. */
  var CAPS_WORD = "[A-Z][A-Z0-9'\u2019\\-]+";
  var RUN = CAPS_WORD + "(?:[ \\t]+" + CAPS_WORD + ")*[!?]{0,2}(?![A-Za-z])";
  var INNER = new RegExp("(\\([^()]{2,60}\\))|(\\b" + RUN + ")", "g");
  var FULL_RUN = new RegExp("^\\s*" + CAPS_WORD + "(?:[ \\t]+" + CAPS_WORD + ")*[!?]{0,2}\\s*$");
  /* Sentence end: the punctuation stays with the sentence it closes. Lookbehind is already
     used elsewhere in this codebase, so it is a safe dependency here. */
  var SENTENCE_SPLIT = /(?<=[.!?\u2026])[ \t]+/;
  var LOUD_SPLIT_CHARS = 48;   /* longer runs stay whole so the DOM does not balloon */

  function capsCount(text) {
    return String(text || "").replace(/[^A-Z]/g, "").length;
  }

  /* The inside of one sentence, as {kind, text} pieces: whisper for a parenthesised aside,
     shout for a capitals run, text for everything else. */
  function innerSegments(text) {
    var out = [];
    var last = 0;
    var m;
    INNER.lastIndex = 0;
    while ((m = INNER.exec(text))) {
      if (m.index > last) out.push({ kind: "text", text: text.slice(last, m.index) });
      var found = m[0];
      if (m[1]) {
        out.push({ kind: "whisper", text: found });
      } else if (capsCount(found) >= 2) {
        out.push({ kind: "shout", text: found });
      } else {
        out.push({ kind: "text", text: found });
      }
      last = m.index + found.length;
      if (!found.length) INNER.lastIndex++;
    }
    if (last < text.length) out.push({ kind: "text", text: text.slice(last) });
    return out;
  }

  /* Pure segmentation of a text node: a list of segments, one per sentence, each carrying what
     to wrap. Kept free of DOM so it can be tested on its own. */
  function segment(text) {
    var out = [];
    var chunks = String(text || "").split(SENTENCE_SPLIT);
    for (var i = 0; i < chunks.length; i++) {
      var chunk = chunks[i];
      if (!chunk) continue;
      if (i) out.push({ kind: "text", text: " " });
      var trimmed = chunk.trim();
      if (!trimmed) { out.push({ kind: "text", text: chunk }); continue; }
      var parts = innerSegments(chunk);
      var fullShout = FULL_RUN.test(trimmed) && capsCount(trimmed) >= 2;
      /* A sentence that ends in ! gets a glow, unless it is entirely a shout already. */
      var bang = /![\u201D"\u2019'\])]*$/.test(trimmed) && !fullShout;
      if (bang) {
        out.push({ kind: "sentence", parts: parts });
      } else {
        for (var j = 0; j < parts.length; j++) out.push(parts[j]);
      }
    }
    return out;
  }

  function loudNode(text) {
    var span = document.createElement("span");
    span.className = "tf-shout";
    if (!text || text.length > LOUD_SPLIT_CHARS) {
      span.textContent = text || "";
      return span;
    }
    var pieces = String(text).split(/(\s+)/);
    for (var i = 0; i < pieces.length; i++) {
      var piece = pieces[i];
      if (!piece) continue;
      if (/^\s+$/.test(piece)) { span.append(document.createTextNode(piece)); continue; }
      var word = document.createElement("span");
      word.className = "tf-word";
      Array.from(piece).forEach(function (ch, idx) {
        var letter = document.createElement("span");
        letter.className = "tf-l";
        letter.textContent = ch;
        letter.style.setProperty("--i", String(idx));
        word.append(letter);
      });
      span.append(word);
    }
    return span;
  }

  function build(segments) {
    var frag = document.createDocumentFragment();
    (segments || []).forEach(function (seg) {
      if (!seg) return;
      if (seg.kind === "sentence") {
        var wrap = document.createElement("span");
        wrap.className = "tf-bang";
        wrap.append(build(seg.parts));
        frag.append(wrap);
      } else if (seg.kind === "shout") {
        frag.append(loudNode(seg.text));
      } else if (seg.kind === "whisper") {
        var wh = document.createElement("span");
        wh.className = "tf-whisper";
        wh.textContent = seg.text || "";
        frag.append(wh);
      } else {
        frag.append(document.createTextNode(seg.text || ""));
      }
    });
    return frag;
  }

  /* Never re-enter a run we already decorated, and never touch the beat player's own spans
     (its shout letters, the cue glyph, the DOES stamp) or anything that is not prose. */
  var SKIP = ".tf-shout, .tf-whisper, .tf-bang, .bp-letter, .bp-word, .bp-loud, .bp-cue, .bp-tag, "
    + "script, style, textarea";

  function decorate(scope) {
    var host = scope && scope.querySelectorAll ? scope : document;
    var roots = [];
    if (host.matches && host.matches(".msg-body, .bp-line")) roots.push(host);
    var found = host.querySelectorAll(".msg-body, .bp-line");
    for (var i = 0; i < found.length; i++) roots.push(found[i]);
    roots.forEach(function (root) {
      var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
      var nodes = [];
      while (walker.nextNode()) nodes.push(walker.currentNode);
      nodes.forEach(function (node) {
        var value = node.nodeValue || "";
        if (!value.trim()) return;
        /* Cheap gate: only text that could possibly earn a mark is walked in detail. */
        if (!/[A-Z]{2}|!|\(/.test(value)) return;
        var parent = node.parentElement;
        if (parent && parent.closest && parent.closest(SKIP)) return;
        var segments = segment(value);
        if (!segments.length) return;
        if (segments.length === 1 && segments[0].kind === "text" && segments[0].text === value) {
          return;
        }
        node.replaceWith(build(segments));
      });
    });
  }

  window.TextFx = { decorate: decorate, segment: segment };

  /* Node (tests) has no document; everything below is browser-only. */
  if (typeof document === "undefined") return;

  var queued = 0;
  function schedule() {
    if (queued) return;
    queued = setTimeout(function () {
      queued = 0;
      decorate(document);
    }, 60);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { decorate(document); });
  } else {
    decorate(document);
  }
  if ("MutationObserver" in window) {
    new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true });
  }
})();
