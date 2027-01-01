/* Type Stage — full-screen statement view for a settled reply.

   A reply is performed one statement at a time, each as its own full-screen typographic page:
   the speaking character rides along as a square presence card that stages itself per beat
   (slide, slam, loom, fade) with a looping idle motion and pointer parallax, while anime FX
   pop above it. The stage is built from the markup already on the page, so stored replies and
   freshly streamed ones work the same and the stored message itself is never rewritten.

   Nothing here touches the server except to send a turn the reader writes at the end of a
   script: that goes over the same post route the dock uses, the job is polled, and the new
   reply's beats are appended and performed without leaving the stage. Going back only moves a
   cursor — the beat list is never truncated. */
(function () {
  "use strict";

  var DEFAULT_ACCENT = "#7c5cd6";
  var WASH_BASE = [13, 12, 22]; /* #0d0c16 */

  /* Anime FX vocabulary — one-shot marks that pop off the presence card. */
  var FX_SVG = {
    anger: '<svg viewBox="0 0 40 40" aria-hidden="true"><g fill="none" stroke="#ff5252" stroke-width="4" stroke-linecap="round"><path d="M20 15c-6-5-11-1-8 6"/><path d="M20 15c6-5 11-1 8 6"/><path d="M20 25c-6 5-11 1-8-6"/><path d="M20 25c6 5 11 1 8-6"/></g></svg>',
    shock: '<svg viewBox="0 0 48 40" aria-hidden="true"><text x="24" y="34" text-anchor="middle" font-family="Bangers, Impact, sans-serif" font-size="34" fill="#ffd400" stroke="#0b0a14" stroke-width="2" paint-order="stroke">!!</text></svg>',
    sweat: '<svg viewBox="0 0 30 40" aria-hidden="true"><path d="M15 4c6 10 10 15 10 21a10 10 0 0 1-20 0c0-6 4-11 10-21z" fill="#7fd4ff" stroke="#0b0a14" stroke-width="2.5" stroke-linejoin="round"/></svg>',
    smug: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2l2.7 6.7L21.8 11l-7.1 2.3L12 21l-2.7-7.7L2.2 11l7.1-2.3z" fill="#ffd400" stroke="#0b0a14" stroke-width="1.6" stroke-linejoin="round"/></svg>',
    gloom: '<svg viewBox="0 0 44 40" aria-hidden="true"><g stroke="#8f86ad" stroke-width="3" stroke-linecap="round"><path d="M8 4v26"/><path d="M18 8v26"/><path d="M28 2v28"/><path d="M38 8v24"/></g></svg>'
  };
  var FX_COUNT = { smug: 2 };

  /* ------------------------------------------------------------------ audio */

  /* Two small WebAudio voices, both silent unless a setting says otherwise: per-word blips
     for speech, and a low filtered-noise bed under the whole stage. Nothing is loaded from
     disk - the blip is an oscillator and the bed is a noise buffer built once - so there is
     no missing-asset case and nothing to preload. */
  var audioCtx = null;
  function ac() {
    if (!audioCtx) {
      var C = window.AudioContext || window.webkitAudioContext;
      if (!C) return null;
      try { audioCtx = new C(); } catch (e) { return null; }
    }
    return audioCtx;
  }
  function hashName(name) {
    var total = 5381, key = (name || "").trim().toLowerCase();
    for (var i = 0; i < key.length; i++) {
      total = ((total * 33 + key.charCodeAt(i)) & 0xFFFFFFFF) >>> 0;
    }
    return total;
  }
  function voiceBlips(beat) {
    if (!beat || !window.BEAT_VOICE_BLIPS) return;
    if (beat.type === "chapter" || beat.type === "pause" || beat.type === "panel") return;
    var ctx = ac();
    if (!ctx) return;
    if (ctx.state === "suspended") { try { ctx.resume(); } catch (e) {} }
    var words = plain(beat.text || "").split(/\s+/).filter(Boolean);
    var n = Math.min(words.length, 16);
    if (!n) return;
    var base = 170 + (hashName(beat.owner || "narrator") % 22) * 10;
    var t0 = ctx.currentTime + 0.02;
    for (var i = 0; i < n; i++) {
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.type = "triangle";
      osc.frequency.value = base * (i % 3 === 1 ? 1.07 : 1);
      var at = t0 + i * 0.062;
      gain.gain.setValueAtTime(0.0001, at);
      gain.gain.linearRampToValueAtTime(0.05, at + 0.008);
      gain.gain.exponentialRampToValueAtTime(0.0005, at + 0.055);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(at);
      osc.stop(at + 0.07);
    }
  }

  var ambNodes = null;
  function ambientOn() {
    if (ambNodes) return;
    var ctx = ac();
    if (!ctx) return;
    if (ctx.state === "suspended") { try { ctx.resume(); } catch (e) {} }
    var len = Math.floor(ctx.sampleRate * 4);
    var buf = ctx.createBuffer(1, len, ctx.sampleRate);
    var data = buf.getChannelData(0), last = 0;
    for (var i = 0; i < len; i++) {
      var white = Math.random() * 2 - 1;
      last = (last + 0.02 * white) / 1.02;
      data[i] = last * 2.4;
    }
    var src = ctx.createBufferSource();
    src.buffer = buf;
    src.loop = true;
    var lp = ctx.createBiquadFilter();
    lp.type = "lowpass";
    lp.frequency.value = 300;
    var gain = ctx.createGain();
    gain.gain.value = 0.045;
    src.connect(lp);
    lp.connect(gain);
    gain.connect(ctx.destination);
    src.start();
    ambNodes = { src: src, gain: gain };
  }
  function ambientOff() {
    if (!ambNodes) return;
    try { ambNodes.src.stop(); } catch (e) {}
    ambNodes = null;
  }
  function ambientToggle() { if (ambNodes) ambientOff(); else ambientOn(); }

  /* Opening card for the scene. It is not a line of the story; it is the card that says which
     story this is, so the stage starts on "ARC — … / SCENE NN — title" instead of dropping the
     reader into a mid-sentence quotation. */
  function chapterBeat() {
    var stage = document.querySelector(".stage");
    if (!stage) return null;
    var title = stage.dataset.sceneTitle || "";
    if (!title) return null;
    var sub = [stage.dataset.when || "", stage.dataset.where || ""].filter(Boolean).join(" · ");
    return finalizeBeat({
      type: "chapter",
      text: title,
      html: escapeHtml(title),
      sub: sub,
      arc: stage.dataset.arc || "",
      owner: "", src: "", accent: "", tag: "", msgId: "chapter"
    });
  }

  /* DOM refs, built once. */
  var root = null, camera = null, statementsEl = null, cardEl = null, cardTilt = null,
      cardMotion = null, cardFrame = null, cardTag = null, fxLayer = null,
      badgeEl = null, badgeFace = null, badgeName = null,
      countEl = null, backBtn = null, closeBtn = null, dotsEl = null,
      endPanel = null, voiceRow = null, inputBack = null, sayBox = null, sayBtn = null,
      genChip = null, genText = null, genEta = null, washA = null, washB = null, redEl = null,
      playBtn = null;

  var beats = [], index = -1;
  /* The arcade panel inside the stage - quiz first, then the games. */
  var arcade = null;
  var castList = [];
  var activeAccent = DEFAULT_ACCENT;
  var lastWashKey = "";
  var washOn = "a";
  var statementEl = null, statementTimer = 0, renderToken = 0;
  var busy = false, genPoll = 0, lastFocus = null;

  /* ------------------------------------------------------------------ helpers */

  function escapeHtml(s) {
    var amp = String.fromCharCode(38);
    return (s || "").replace(/[&<>]/g, function (c) {
      if (c === "&") return amp + "amp;";
      if (c === "<") return amp + "lt;";
      return amp + "gt;";
    });
  }

  function plain(s) {
    return (s || "").replace(/<[^>]*>/g, "");
  }

  function cleanName(raw) {
    return (raw || "").replace(/[\u{1F319}\s]+/gu, " ").trim();
  }

  function nameFromSrc(src) {
    var m = /[?&]name=([^&]+)/.exec(src || "");
    if (!m) return "";
    try { return decodeURIComponent(m[1]); } catch (e) { return ""; }
  }

  function avatarUrl(name) {
    var img = document.querySelector(".msg .cast-face img.avatar") ||
              document.querySelector(".cast-pin-face img.avatar");
    var src = img ? (img.getAttribute("src") || "") : "";
    var m = /^(.*\/avatars\/\d+)\?/.exec(src);
    return m ? m[1] + "?name=" + encodeURIComponent(name) : "";
  }

  function parseColor(value) {
    var s = (value || "").trim();
    var m = /^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/i.exec(s);
    if (m) return [Math.round(+m[1]), Math.round(+m[2]), Math.round(+m[3])];
    m = /^#([0-9a-f]{6})$/i.exec(s);
    if (m) {
      var n = parseInt(m[1], 16);
      return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
    }
    m = /^#([0-9a-f]{3})$/i.exec(s);
    if (m) {
      var h = m[1];
      return [parseInt(h[0] + h[0], 16), parseInt(h[1] + h[1], 16), parseInt(h[2] + h[2], 16)];
    }
    return null;
  }

  /* A dim character tone from the accent: 26% accent over the near-black base. */
  function washFrom(accent) {
    var rgb = parseColor(accent) || parseColor(DEFAULT_ACCENT);
    var out = rgb.map(function (c, i) {
      return Math.round(c * 0.26 + WASH_BASE[i] * 0.74);
    });
    return "rgb(" + out.join(", ") + ")";
  }

  function setWash(accent) {
    var grad = "radial-gradient(circle at 50% 45%, " + washFrom(accent) + " 0%, var(--bp-deep) 72%)";
    var next = washOn === "a" ? washB : washA;
    var prev = washOn === "a" ? washA : washB;
    next.style.background = grad;
    next.style.opacity = "1";
    prev.style.opacity = "0";
    washOn = washOn === "a" ? "b" : "a";
  }

  /* ---------------------------------------------------------- beat splitting */

  /* One run inside a message body: the pair of quote marks a bubble already writes is
     stripped here, because a statement is its own quotation. */
  function partContent(node) {
    var html = (node.innerHTML || "").trim();
    var text = (node.textContent || "").trim();
    if (node.classList && node.classList.contains("q")) {
      var strip = function (s) {
        return s.replace(/^\s*[\u201C\"\u00AB]\s*/, "").replace(/\s*[\u201D\"\u00BB]\s*$/, "");
      };
      html = strip(html);
      text = strip(text);
    }
    return { html: html, text: text, tagged: /<[a-z!/]/i.test(html) };
  }

  function classifySpeech(text) {
    var t = (text || "").trim();
    if (!t) return "pause";
    if (/^[\u2026.\s\u2014\u2013-]+$/.test(t)) return "pause";
    if (/^\(.*\)$/.test(t)) return "whisper";
    var letters = t.replace(/[^A-Za-z]/g, "");
    var caps = t.replace(/[^A-Z]/g, "");
    if (letters.length >= 4 && caps.length / letters.length >= 0.75) return "shout";
    if (/[!]{2,}/.test(t)) return "shout";
    if (t.length <= 26 && /(\u2026|\.\.\.)\s*$/.test(t)) return "whisper";
    return "speech";
  }

  function classifyNarration(text) {
    var t = (text || "").trim();
    if (!t) return "action";
    if (/^[\u2026.\s\u2014\u2013-]+$/.test(t)) return "pause";
    if (t.length <= 95 &&
        /\b(thinks?|wonders?|recalls?|remembers?|hopes?|realises|realizes|decides?)\b/i.test(t)) {
      return "thought";
    }
    return "action";
  }

  /* A long quote is broken on its em-dashes so no statement grows past a few lines. */
  function splitLong(text) {
    if (!text || text.length <= 160) return [text];
    var bits = text.split(/(?<=\u2014)\s*/).filter(Boolean);
    if (bits.length < 2) return [text];
    var out = [], buf = "";
    for (var i = 0; i < bits.length; i++) {
      buf = buf ? buf + " " + bits[i] : bits[i];
      if (buf.length >= 60) { out.push(buf.trim()); buf = ""; }
    }
    if (buf.trim()) out.push(buf.trim());
    return out.length ? out : [text];
  }


  /* ---- screen-fit splitting ----
     The stage is one statement per screen. A line taller than the viewport at the current
     type size does not fit its own page, so it is cut at word boundaries into as many pages
     as it needs, each measured against the real rendered height with a margin so it never
     touches the screen edge. Only spoken/thought statements are split: the pinned action
     caption is not a dialogue balloon. */
  var FIT_MARGIN = 0.07;   /* 7% top and bottom breathing room */
  /* Narration (`action`) is splittable too: a paragraph taller than the stage would otherwise
     run off the page. Narration prefers a cut between whole sentences - see fitBeat. */
  var SPLIT_TYPES = { speech: 1, shout: 1, whisper: 1, thought: 1, action: 1 };
  var HTML_TOKEN = /<[^>]+>|\s+|[^\s<]+/g;
  var VOID_TAGS = { br: 1, hr: 1, img: 1, input: 1, meta: 1, link: 1, area: 1, base: 1,
    col: 1, embed: 1, source: 1, track: 1, wbr: 1 };

  function htmlTokens(html) {
    var out = [], m;
    HTML_TOKEN.lastIndex = 0;
    while ((m = HTML_TOKEN.exec(html || ""))) {
      var t = m[0];
      if (t.charAt(0) === "<") out.push({ tag: t });
      else if (/^\s+$/.test(t)) out.push({ space: t });
      else out.push({ word: t });
    }
    return out;
  }

  function countHtmlWords(html) {
    var tokens = htmlTokens(html), n = 0;
    for (var i = 0; i < tokens.length; i++) if (tokens[i].word) n++;
    return n;
  }

  /* Word counts at which a sentence ends in already-split html, so narration can be cut
     between sentences instead of mid-clause. A word carrying terminal punctuation followed by
     a space closes a sentence; tags around it change nothing. */
  function sentenceWordCuts(html) {
    var tokens = htmlTokens(html);
    var words = 0, cuts = [], buf = "";
    for (var i = 0; i < tokens.length; i++) {
      var tk = tokens[i];
      if (tk.word) {
        words++;
        buf = tk.word;
      } else if (tk.space) {
        if (buf && /[.!?\u2026][\u201D\u2019"')\]]*$/.test(buf)) cuts.push(words);
        buf = "";
      }
    }
    return cuts;
  }

  function tagInfo(tag) {
    var m = /^<\s*(\/?)\s*([a-zA-Z][\w-]*)/.exec(tag || "");
    if (!m) return null;
    return { close: m[1] === "/", name: m[2].toLowerCase(), self: /\/\s*>$/.test(tag) };
  }

  /* Cut html at a word boundary, keeping every tag balanced on both sides. The tag stack is
     closed at the end of the head and reopened at the start of the tail, so emphasis that
     straddles the cut keeps its weight on both pages. */
  function splitHtmlAtWord(html, words) {
    var tokens = htmlTokens(html);
    var head = [], stack = [], count = 0, i = 0;
    for (; i < tokens.length; i++) {
      var tk = tokens[i];
      if (tk.word) {
        if (count >= words) break;
        count++;
        head.push(tk.word);
      } else if (tk.space) {
        if (count >= words) break;
        head.push(tk.space);
      } else {
        head.push(tk.tag);
        var info = tagInfo(tk.tag);
        if (info && !info.self && !VOID_TAGS[info.name]) {
          if (info.close) {
            for (var st = stack.length - 1; st >= 0; st--) {
              if (stack[st].name === info.name) { stack.splice(st, 1); break; }
            }
          } else {
            stack.push({ name: info.name, open: tk.tag });
          }
        }
      }
    }
    var headHtml = head.join("");
    for (var k = stack.length - 1; k >= 0; k--) headHtml += "</" + stack[k].name + ">";

    var j = i;
    while (j < tokens.length && tokens[j].space) j++;
    var rest = [];
    for (; j < tokens.length; j++) rest.push(tokens[j].tag || tokens[j].word || tokens[j].space);
    var reopen = "";
    for (var r = 0; r < stack.length; r++) reopen += stack[r].open;
    var tailHtml = (reopen + rest.join("")).trim();
    return { head: headHtml, tail: tailHtml };
  }

  var measureHost = null;
  function measureHostEl() {
    if (!root) return null;
    if (measureHost && measureHost.parentNode === root) return measureHost;
    measureHost = document.createElement("div");
    measureHost.className = "bp-measure";
    measureHost.setAttribute("aria-hidden", "true");
    measureHost.style.cssText =
      "position:absolute;inset:0;visibility:hidden;pointer-events:none;z-index:0;overflow:hidden;";
    root.append(measureHost);
    return measureHost;
  }

  /* Height of one statement as the stage will actually render it, at the current viewport
     and type size. The type is set on the root for the duration so the card gutter and the
     card-less full width resolve exactly as the finished page does. */
  function measureStatement(beat, accent) {
    if (!root) return 0;
    var host = measureHostEl();
    if (!host) return 0;
    var prevType = root.getAttribute("data-type");
    var hadNoCard = root.classList.contains("no-card");
    var el = null;
    try {
      root.setAttribute("data-type", beat.type || "");
      root.classList.toggle("no-card", !beat.owner);
      el = renderStatement(beat, accent);
      if (!el) return 0;
      el.style.visibility = "hidden";
      el.style.animation = "none";
      host.append(el);
      var rect = el.getBoundingClientRect();
      return rect && rect.height ? rect.height : (el.offsetHeight || 0);
    } finally {
      if (el && el.parentNode) el.remove();
      if (prevType == null) root.removeAttribute("data-type");
      else root.setAttribute("data-type", prevType);
      root.classList.toggle("no-card", hadNoCard);
    }
  }

  function screenLimit() {
    return Math.max(140, Math.round(window.innerHeight * (1 - 2 * FIT_MARGIN)));
  }

  function withHtml(beat, html) {
    var clone = {};
    for (var k in beat) {
      if (Object.prototype.hasOwnProperty.call(beat, k)) clone[k] = beat[k];
    }
    clone.html = html;
    clone.text = plain(html).replace(/\s+/g, " ").trim();
    return finalizeBeat(clone);
  }

  /* One beat in, one or more out. A statement that already fits is returned untouched; a
     long one is trimmed to the largest word prefix that still fits, and the rest becomes the
     next beat, until every page is under the limit. */
  function fitBeat(beat) {
    if (!beat || beat.type === "pause") return [beat];
    if (!SPLIT_TYPES[beat.type]) return [beat];
    var flat = (beat.text || "").replace(/\s+/g, " ").trim();
    if (flat.length <= 60) return [beat];
    var limit = screenLimit();
    var accent = beat.accent || DEFAULT_ACCENT;
    if (measureStatement(beat, accent) <= limit) return [beat];

    var rest = beat.html || escapeHtml(beat.text || "");
    if (countHtmlWords(rest) <= 1) return [beat];

    var out = [], guard = 0;
    while (rest && guard++ < 300) {
      var probe = withHtml(beat, rest);
      if (measureStatement(probe, probe.accent || accent) <= limit) { out.push(probe); break; }
      var words = countHtmlWords(rest);
      if (words <= 1) { out.push(probe); break; }

      /* Narration is cut between whole sentences wherever it can be: the longest run of
         complete sentences that still fits is preferred, and only a single sentence too tall
         for the screen falls back to a word-boundary cut. */
      var narration = (beat.type === "action" || beat.type === "thought");
      var best = 0;
      if (narration) {
        var cuts = sentenceWordCuts(rest);
        var slo = 0, shi = cuts.length - 1;
        while (slo <= shi) {
          var smid = (slo + shi) >> 1;
          var shead = splitHtmlAtWord(rest, cuts[smid]).head;
          var scand = withHtml(beat, shead);
          if (measureStatement(scand, scand.accent || accent) <= limit) { best = cuts[smid]; slo = smid + 1; }
          else shi = smid - 1;
        }
        /* A one-word sentence at the top of a paragraph should not become a page of its
           own: only snap to a sentence end when it is a real part of the page it splits. */
        if (best && best < Math.max(4, Math.floor(words * 0.35))) best = 0;
      }
      if (!best) {
        var lo = 1, hi = words - 1;
        while (lo <= hi) {
          var mid = (lo + hi) >> 1;
          var head = splitHtmlAtWord(rest, mid).head;
          var cand = withHtml(beat, head);
          if (measureStatement(cand, cand.accent || accent) <= limit) { best = mid; lo = mid + 1; }
          else hi = mid - 1;
        }
      }
      if (!best) best = 1;
      var parts = splitHtmlAtWord(rest, best);
      if (!parts.head || !parts.tail || countHtmlWords(parts.tail) <= 0) {
        out.push(probe);
        break;
      }
      out.push(withHtml(beat, parts.head));
      rest = parts.tail;
    }
    return out.length ? out : [beat];
  }

  /* The whole list, re-chunked for the current screen. `cast` and the starting message are
     carried over; the start cursor is re-found by message id because splitting moves indices. */
  function fitList(list) {
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var parts = fitBeat(list[i]);
      for (var j = 0; j < parts.length; j++) out.push(parts[j]);
    }
    out.cast = list.cast;
    var startAt = list.startIndex || 0;
    var startBeat = list[startAt];
    var start = 0;
    if (startBeat && startBeat.msgId) {
      for (var k = 0; k < out.length; k++) {
        if (out[k].msgId === startBeat.msgId) { start = k; break; }
      }
    }
    out.startIndex = start;
    return out;
  }

  /* Volume inside a line: caps and <strong> get heavier, <em> goes quiet. Only text nodes
     are touched, so markup is never mangled. */
  function volumise(html) {
    if (!html) return "";
    var box = document.createElement("div");
    box.innerHTML = html;
    box.querySelectorAll("strong, b").forEach(function (el) { el.classList.add("bp-emph"); });
    box.querySelectorAll("em, i").forEach(function (el) { el.classList.add("bp-quiet"); });
    var walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT, null);
    var nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(function (node) {
      var value = node.nodeValue || "";
      if (!/[A-Z]{2,}/.test(value)) return;
      var frag = document.createDocumentFragment();
      var last = 0;
      value.replace(/[A-Z][A-Z0-9'\u2019-]{1,}[!?]*/g, function (m, at) {
        if (at > last) frag.append(document.createTextNode(value.slice(last, at)));
        var span = document.createElement("span");
        span.className = "bp-loud";
        span.textContent = m;
        frag.append(span);
        last = at + m.length;
        return m;
      });
      if (last < value.length) frag.append(document.createTextNode(value.slice(last)));
      node.replaceWith(frag);
    });
    return box.innerHTML;
  }

  function actionTag(owner) {
    if (!owner) return "MEANWHILE";
    var first = owner.split(/\s+/)[0];
    return (first || owner).toUpperCase() + " DOES";
  }

  function fxForBeat(b) {
    var t = plain(b.text || "");
    if (b.type === "shout") return "anger";
    if (b.type === "whisper") return "gloom";
    if (b.type === "speech") {
      if (/^(ha|heh|hmph|hm|pff|hehe)\b/i.test(t) || /\b(see\?|smug|easy|obviously)\b/i.test(t)) {
        return "smug";
      }
      if (/!/.test(t) || /[A-Z]{2,}/.test(t)) return "shock";
      if (/(\u2026|\.\.\.)\s*$/.test(t)) return "sweat";
    }
    return "";
  }

  function motionForBeat(b) {
    if (b.type === "shout") return "tremble";
    if (b.type === "whisper") return "sink";
    if (b.type === "thought") return "breathe";
    if (b.type === "action") return "breathe";
    if (b.type === "pause") return "breathe";
    if (b.fx === "smug") return "smug";
    if (b.fx === "shock") return "recoil";
    if (b.fx === "sweat") return "nod";
    return "breathe";
  }

  function finalizeBeat(b) {
    b.who = (b.owner || "").toLowerCase();
    b.fx = fxForBeat(b);
    b.motion = motionForBeat(b);
    /* An action beat's motion follows its cue, so the presence card reacts the way the
       glyph says — the same bucket that picked the emoji picks the animation. */
    if (b.type === "action") {
      b.cueMotion = (window.ActionCue && window.ActionCue.motion)
        ? window.ActionCue.motion(b.text || "") : "";
      if (b.cueMotion) b.motion = b.cueMotion;
    }
    return b;
  }

  /* ------------------------------------------------------- message → beats */

  function castIndex(msg) {
    var faces = Array.prototype.slice.call(
      msg.querySelectorAll(":scope > .msg-cast .cast-face")
    );
    var names = [], list = [], byName = {};
    faces.forEach(function (faceEl) {
      var who = faceEl.querySelector(".who");
      var name = cleanName(who ? who.textContent : "");
      if (!name) return;
      var img = faceEl.querySelector("img.avatar");
      var src = img ? (img.getAttribute("src") || "") : "";
      var accent = (faceEl.style.getPropertyValue("--who") || "").trim();
      names.push(name);
      list.push({ name: name, src: src, accent: accent });
      byName[name.toLowerCase()] = { name: name, src: src, accent: accent };
    });
    return { names: names, list: list, byName: byName, solo: names.length === 1 ? names[0] : "" };
  }

  /* A reply's comic panel, read off the inline <figure class="msg-panel"> the server renders.
     It becomes a beat of its own — a full-bleed picture page — so the stage shows the scene
     the prose just drew instead of only its words. */
  function panelBeat(m) {
    var img = m.querySelector(".msg-panel img");
    if (!img) return null;
    var src = img.getAttribute("src") || "";
    if (!src) return null;
    return finalizeBeat({
      type: "panel",
      text: img.getAttribute("alt") || "Panel",
      html: "",
      src: src,
      owner: "",
      accent: "",
      msgId: m.dataset.mid || ""
    });
  }

  function collectBeats(msg) {
    var cast = castIndex(msg);
    var out = [];
    var beatEls = Array.prototype.slice.call(msg.querySelectorAll(".beat"));

    beatEls.forEach(function (el) {
      var kind = el.dataset.kind || "";
      if (kind === "state") return;

      var headWho = el.querySelector(".beat-head .who");
      var plateName = headWho ? cleanName(headWho.textContent) : "";
      var portraitEl = el.querySelector(".beat-portrait");
      var asChar = el.classList.contains("as-char");
      /* Back-to-back paragraphs from one speaker share a single portrait, so a repeat beat
         carries no <img>; `data-owner` is what still says whose beat it is. */
      var dataOwner = el.dataset.owner || "";
      var owner = dataOwner || plateName
        || nameFromSrc(portraitEl ? portraitEl.getAttribute("src") : "")
        || (asChar ? cast.solo : "");
      var castEntry = owner ? (cast.byName[owner.toLowerCase()] || null) : null;
      var src = portraitEl ? (portraitEl.getAttribute("src") || "") : "";
      if (!src && owner) src = castEntry ? castEntry.src : avatarUrl(owner);
      var accent = (el.style.getPropertyValue("--who") || "").trim()
        || (castEntry ? castEntry.accent : "");

      var body = el.querySelector(".msg-body");
      if (!body) return;

      /* Inline markup (em, strong, span) belongs to the narration around it. Splitting on
         every element used to make a lone italic phrase its own beat - a paragraph could
         end "...opened by" and the next page read only "somebody else". Only q/act are
         structural; everything else accumulates into one run. */
      var runs = [], pending = [];
      function flushNarration() {
        if (!pending.length) return;
        var html = pending.join("").trim();
        pending = [];
        if (!html) return;
        var txt = plain(html).replace(/\s+/g, " ").trim();
        if (txt) runs.push({ role: "narration", html: html, text: txt });
      }
      Array.prototype.slice.call(body.childNodes).forEach(function (node) {
        if (node.nodeType === 3) {
          var raw = node.nodeValue || "";
          if (raw.trim()) pending.push(escapeHtml(raw));
          else if (pending.length) pending.push(" ");
          return;
        }
        if (node.nodeType !== 1) return;
        var cls = node.getAttribute("class") || "";
        /* A translation caption hung under a bubble is an overlay, not prose: its words live in
           data-tr and it has no text of its own, so it must never be read as a beat. */
        if (/(^|\s)tr-cap(\s|$)/.test(cls)) return;
        if (/(^|\s)q(\s|$)/.test(cls)) {
          flushNarration();
          var q = partContent(node);
          runs.push({ role: "speech", html: q.html, text: q.text, tagged: q.tagged });
        } else if (/(^|\s)act(\s|$)/.test(cls)) {
          flushNarration();
          var a = partContent(node);
          runs.push({ role: "action", html: a.html, text: a.text, tagged: a.tagged });
        } else {
          pending.push(node.outerHTML || escapeHtml(node.textContent || ""));
        }
      });
      flushNarration();

      runs.forEach(function (run) {
        var type;
        if (run.role === "speech") type = classifySpeech(run.text);
        else if (run.role === "action") type = "action";
        else type = classifyNarration(run.text);

        var chunks = (type === "speech" && !run.tagged) ? splitLong(run.text) : [run.text];
        chunks.forEach(function (chunk) {
          /* A snip that is only whitespace, or an unquoted run shorter than five characters,
             is not a beat: it is dropped before it is counted, so the dots and the counter
             never include it. A quoted line is kept however short. */
          var bare = (chunk || "").replace(/\s+/g, " ").trim();
          if (!bare) return;
          if (run.role !== "speech" && bare.length < 5) return;

          var html = (chunks.length === 1 && (run.tagged || type !== "speech"))
            ? volumise(run.html)
            : volumise(escapeHtml(chunk));

          var runOwner = (run.role === "narration" && !asChar) ? "" : owner;
          out.push(finalizeBeat({
            type: type,
            text: chunk,
            html: html,
            owner: runOwner,
            src: runOwner ? src : "",
            accent: runOwner ? accent : "",
            tag: type === "action" ? actionTag(runOwner) : "",
            msgId: msg.dataset.mid || ""
          }));
        });
      });
    });

    /* A trailing run of nothing but pauses is dropped. */
    while (out.length > 1 && out[out.length - 1].type === "pause") out.pop();

    out.cast = cast.list;
    return out;
  }

  /* A player's own turn when they are acting as a character. What they typed is the only
     honest source: anything between asterisks and outside quotes is the character's own
     doing, and everything else is a line they said. A guide turn has nobody in it and is
     skipped entirely. */
  var QUOTE_SPAN = /"[^"\n]*"|\u201C[^\u201D\n]*\u201D|\u00AB[^\u00BB\n]*\u00BB/g;
  var ACTION_SPAN = /\*\*?([^*]+?)\*\*?/g;

  function userRaw(msg) {
    var ta = msg.querySelector('.msg-tools textarea[name="content"]');
    if (ta) return ta.value || "";
    var bits = [];
    Array.prototype.slice.call(msg.querySelectorAll(".beat .msg-body")).forEach(function (b) {
      bits.push(b.textContent || "");
    });
    return bits.join("\n");
  }

  function parseUserBeats(msg) {
    var name = cleanName(msg.dataset.fb || "");
    var raw = userRaw(msg).replace(/\r\n/g, "\n").trim();
    if (!name || !raw) return [];

    var src = "";
    var pImg = msg.querySelector(".beat .beat-portrait");
    if (pImg) src = pImg.getAttribute("src") || "";
    if (!src) src = avatarUrl(name);

    var accent = "";
    var tinted = msg.querySelector(".beat[style*='--who'], .cast-face[style*='--who']");
    if (tinted) accent = (tinted.style.getPropertyValue("--who") || "").trim();

    var out = [];

    /* Only quoted words are spoken aloud. The player's unquoted prose is what their character
       does, thinks or notices — never dialogue in their mouth, and never anybody else's. */
    function push(role, text) {
      var t = (text || "").replace(/\s+/g, " ").trim();
      if (!t) return;
      if (role === "speech") t = t.replace(/\*/g, " ").replace(/\s+/g, " ").trim();
      if (!t) return;
      if (role === "action" && t.length < 5) return;

      var type;
      if (role === "speech") type = classifySpeech(t);
      else if (role === "action") type = "action";
      else type = classifyNarration(t);
      out.push(finalizeBeat({
        type: type,
        text: t,
        html: escapeHtml(t),
        owner: name,
        src: src,
        accent: accent,
        tag: type === "action" ? actionTag(name) : "",
        msgId: msg.dataset.mid || ""
      }));
    }

    function splitAster(text) {
      var pos = 0, m;
      ACTION_SPAN.lastIndex = 0;
      while ((m = ACTION_SPAN.exec(text))) {
        if (m.index > pos) push("narration", text.slice(pos, m.index));
        push("action", m[1]);
        pos = m.index + m[0].length;
      }
      if (pos < text.length) push("narration", text.slice(pos));
    }

    raw.split(/\n+/).forEach(function (line) {
      line = line.trim();
      if (!line) return;
      var pos = 0, m;
      QUOTE_SPAN.lastIndex = 0;
      while ((m = QUOTE_SPAN.exec(line))) {
        if (m.index > pos) splitAster(line.slice(pos, m.index));
        push("speech", m[0].slice(1, -1));
        pos = m.index + m[0].length;
      }
      if (pos < line.length) splitAster(line.slice(pos));
    });
    return out;
  }

  /* A reply plus the player's own character turn in front of it, when there was one. A guide
     turn is left out: the guide is the narrator and its input is not a performance beat. */
  function collectSequence(msg) {
    var reply = collectBeats(msg);
    var cast = (reply.cast || []).slice();
    var userBeats = [];

    var p = msg.previousElementSibling;
    while (p && p.classList && p.classList.contains("msg") && p.classList.contains("user")) {
      var fb = cleanName(p.dataset.fb || "");
      if (p.classList.contains("guide") || !fb) break;
      var ub = parseUserBeats(p);
      if (!ub.length) break;
      var known = false;
      cast.forEach(function (c) { if (c.name.toLowerCase() === fb.toLowerCase()) known = true; });
      if (!known) cast.push({ name: fb, src: ub[0].src || "", accent: ub[0].accent || "" });
      userBeats = ub.concat(userBeats);
      p = p.previousElementSibling;
    }

    var seq = userBeats.concat(reply);
    seq.cast = cast;
    return seq;
  }

  /* The whole scene, oldest first: every character turn the player typed plus every reply, so
     the stage can open on the newest message and still step back through the history. A guide
     turn has no beat in it — it is a direction, not a line — and is skipped. The first beat of
     the last message that carries any becomes the start cursor. */
  function collectScene() {
    var out = [];
    var cast = [];
    var seen = {};
    var lastMid = "";
    var msgs = Array.prototype.slice.call(document.querySelectorAll(".stage .msg"));

    msgs.forEach(function (m) {
      if (m.id === "live") return;
      if (!m.dataset.mid) return;
      var beats = [];
      var isUser = m.classList.contains("user");

      if (isUser) {
        if (m.classList.contains("guide")) return;
        var fb = cleanName(m.dataset.fb || "");
        if (!fb) return;
        beats = parseUserBeats(m);
        if (beats.length && !seen[fb.toLowerCase()]) {
          seen[fb.toLowerCase()] = true;
          cast.push({
            name: fb,
            src: beats[0].src || avatarUrl(fb),
            accent: beats[0].accent || "",
            present: true
          });
        }
      } else if (m.classList.contains("assistant")) {
        if (!m.querySelector(".msg-body")) return;
        beats = collectBeats(m);
        var pb = panelBeat(m);
        /* unshift in place — concat would drop the `cast` property collectBeats hangs on it. */
        if (pb) beats.unshift(pb);
        (beats.cast || []).forEach(function (p) {
          var low = p.name.toLowerCase();
          if (seen[low]) return;
          seen[low] = true;
          cast.push({ name: p.name, src: p.src || avatarUrl(p.name), accent: p.accent || "", present: true });
        });
      } else {
        return;
      }

      if (beats.length) {
        out = out.concat(beats);
        lastMid = m.dataset.mid || "";
      }
    });

    out.cast = cast;

    var card = chapterBeat();
    if (card) out.unshift(card);

    var start = 0;
    if (lastMid) {
      for (var i = 0; i < out.length; i++) {
        if (out[i].msgId === lastMid) { start = i; break; }
      }
    }
    out.startIndex = start;
    return out;
  }

  /* ------------------------------------------------------------------- stage */

  function ensureRoot() {
    if (root) return;
    root = document.createElement("div");
    root.className = "bp";
    root.id = "bp";
    root.hidden = true;
    root.tabIndex = -1;
    root.setAttribute("role", "dialog");
    root.setAttribute("aria-modal", "true");
    root.setAttribute("aria-label", "Type stage");
    root.innerHTML = [
      '<div class="bp-wash a"></div>',
      '<div class="bp-wash b"></div>',
      '<div class="bp-halftone" aria-hidden="true"></div>',
      '<div class="bp-red" aria-hidden="true"></div>',
      '<div class="bp-camera">',
      '  <div class="bp-statements"></div>',
      '  <div class="bp-card" hidden>',
      '    <span class="bp-card-aura" aria-hidden="true"></span>',
      '    <div class="bp-card-tilt">',
      '      <div class="bp-card-motion motion-breathe">',
      '        <div class="bp-card-frame"></div>',
      '        <span class="bp-card-tag"></span>',
      '      </div>',
      '    </div>',
      '  </div>',
      '  <div class="bp-fx-layer" aria-hidden="true"></div>',
      '</div>',
      '<div class="bp-badge" hidden>',
      '  <span class="bp-badge-face"></span>',
      '  <span class="bp-badge-name"></span>',
      '</div>',
      '<div class="bp-hud">',
      '  <span class="bp-count" id="bp-count"></span>',
      '  <button type="button" class="bp-hud-btn" id="bp-play" title="Games and quiz" aria-label="Games and quiz">🎮</button>',
      '  <button type="button" class="bp-hud-btn" id="bp-back" title="Back one beat" aria-label="Back one beat">\u25C0</button>',
      '  <button type="button" class="bp-hud-btn" id="bp-close" title="Close" aria-label="Close">\u2715</button>',
      '</div>',
      '<div class="bp-dots" aria-hidden="true"></div>',
      '<div class="bp-foot">',
      '  <div class="bp-end" id="bp-end" hidden>',
      '    <div class="bp-voice" id="bp-voice"></div>',
      '    <div class="bp-input-row">',
      '      <button type="button" class="bp-input-btn" id="bp-input-back" title="Back one beat" aria-label="Back one beat">\u25C0</button>',
      '      <input id="bp-box" class="bp-box" type="text" autocomplete="off" placeholder="Say something \u2014 or leave empty to continue\u2026" aria-label="Say something, or leave empty to continue">',
      '      <button type="button" class="bp-send" id="bp-send">SEND \u25B6</button>',
      '    </div>',
      '  </div>',
      '</div>',
      '<div class="bp-genchip" id="bp-genchip" hidden><span class="bp-star" aria-hidden="true">\u2726</span><span class="bp-gen-text"></span><span class="bp-gen-eta" data-wait-job=""></span></div>'
    ].join("\n");
    document.body.append(root);

    camera = root.querySelector(".bp-camera");
    statementsEl = root.querySelector(".bp-statements");
    cardEl = root.querySelector(".bp-card");
    cardTilt = root.querySelector(".bp-card-tilt");
    cardMotion = root.querySelector(".bp-card-motion");
    cardFrame = root.querySelector(".bp-card-frame");
    cardTag = root.querySelector(".bp-card-tag");
    fxLayer = root.querySelector(".bp-fx-layer");
    badgeEl = root.querySelector(".bp-badge");
    badgeFace = root.querySelector(".bp-badge-face");
    badgeName = root.querySelector(".bp-badge-name");
    countEl = root.querySelector("#bp-count");
    backBtn = root.querySelector("#bp-back");
    closeBtn = root.querySelector("#bp-close");
    playBtn = root.querySelector("#bp-play");
    dotsEl = root.querySelector(".bp-dots");
    endPanel = root.querySelector("#bp-end");
    voiceRow = root.querySelector("#bp-voice");
    inputBack = root.querySelector("#bp-input-back");
    sayBox = root.querySelector("#bp-box");
    sayBtn = root.querySelector("#bp-send");
    genChip = root.querySelector("#bp-genchip");
    genText = root.querySelector(".bp-gen-text");
    genEta = root.querySelector(".bp-gen-eta");
    washA = root.querySelector(".bp-wash.a");
    washB = root.querySelector(".bp-wash.b");
    redEl = root.querySelector(".bp-red");

    washA.style.background = "radial-gradient(circle at 50% 45%, " + washFrom(DEFAULT_ACCENT) + " 0%, var(--bp-deep) 72%)";

    backBtn.addEventListener("click", function (ev) { ev.stopPropagation(); back(); });
    closeBtn.addEventListener("click", function (ev) { ev.stopPropagation(); close(); });
    if (playBtn) playBtn.addEventListener("click", function (ev) { ev.stopPropagation(); openArcade(); });
    inputBack.addEventListener("click", function (ev) { ev.stopPropagation(); back(); });
    sayBtn.addEventListener("click", function (ev) { ev.stopPropagation(); sendTurn(); });
    sayBox.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter") return;
      ev.preventDefault();
      sendTurn();
    });
    sayBox.addEventListener("input", updateSendLabel);
    sayBox.addEventListener("change", updateSendLabel);
    sayBox.addEventListener("blur", function () {
      if (!refitPending) return;
      refitPending = false;
      clearTimeout(refitTimer);
      refitTimer = setTimeout(refitStage, 220);
    });

    root.addEventListener("click", function (ev) {
      var t = ev.target;
      if (t && t.closest && t.closest("button, input, textarea, select, .bp-hud, .bp-foot, .bp-badge, .bp-genchip")) return;
      /* The line itself is click-to-translate (`.bp-line` plus the frosted pane laid over it).
         A click there belongs to the translation overlay, not to paging, so only the stage
         backdrop or the chrome advances the beat. */
      if (t && t.closest && t.closest(".bp-line, .tr-pane, .tr-unit, .tr-under, .tr-src, .tr-cap")) return;
      next();
    });

    camera.addEventListener("animationend", function () {
      if (camera) camera.classList.remove("shake");
    });

    document.addEventListener("keydown", function (ev) {
      if (!root || root.hidden) return;
      var t = ev.target;
      /* A key the translation overlay already handled (Enter/Space on a focused pane) must not
         also page the beat forward. */
      if (ev.defaultPrevented) return;
      if (t && t.closest && t.closest(".tr-pane, .tr-unit")) return;
      var typing = !!(t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName || "")));
      if (ev.key === "Escape") {
        ev.preventDefault();
        if (arcade) { closeArcade(); return; }
        close();
        return;
      }
      if (arcade && arcade.contains(t)) return;
      if (typing) return;
      if (ev.key === "m" || ev.key === "M") {
        ev.preventDefault();
        ambientToggle();
        return;
      }
      var onButton = !!(t && t.closest && t.closest("#bp button"));
      if (onButton && (ev.key === " " || ev.code === "Space" || ev.key === "Enter")) return;
      if (ev.key === "a" || ev.key === "A") {
        ev.preventDefault();
        autoPlay = !autoPlay;
        root.classList.toggle("bp-auto", autoPlay);
        if (autoPlay) scheduleAuto();
        else clearTimeout(autoTimer);
        return;
      }
      if (ev.key === " " || ev.code === "Space" || ev.key === "ArrowRight") {
        ev.preventDefault();
        next();
        return;
      }
      if (ev.key === "Backspace" || ev.key === "ArrowLeft") {
        ev.preventDefault();
        back();
      }
    });

    /* Pointer parallax: the card tilts toward the cursor for depth. Touch is ignored. */
    root.addEventListener("pointermove", function (ev) {
      if (ev.pointerType && ev.pointerType !== "mouse") return;
      if (!cardTilt || cardEl.hidden) return;
      var dx = (ev.clientX - window.innerWidth / 2) / (window.innerWidth / 2);
      var dy = (ev.clientY - window.innerHeight / 2) / (window.innerHeight / 2);
      dx = Math.max(-1, Math.min(1, dx));
      dy = Math.max(-1, Math.min(1, dy));
      cardTilt.style.setProperty("--ty", (dx * 7).toFixed(2) + "deg");
      cardTilt.style.setProperty("--tx", (-dy * 7).toFixed(2) + "deg");
    });
    root.addEventListener("pointerleave", resetTilt);
  }

  function resetTilt() {
    if (!cardTilt) return;
    cardTilt.style.setProperty("--tx", "0deg");
    cardTilt.style.setProperty("--ty", "0deg");
  }

  /* ------------------------------------------------------------- cast & faces */

  function gatherCast(msgCast) {
    var out = [], byLow = {};
    function add(person, present) {
      if (!person || !person.name) return null;
      var low = person.name.toLowerCase();
      if (byLow[low]) {
        var e = byLow[low];
        if (present) e.present = true;
        if (!e.src && person.src) e.src = person.src;
        if (!e.accent && person.accent) e.accent = person.accent;
        return e;
      }
      var fresh = {
        name: person.name,
        src: person.src || avatarUrl(person.name),
        accent: person.accent || "",
        present: !!present
      };
      byLow[low] = fresh;
      out.push(fresh);
      return fresh;
    }
    (msgCast || []).forEach(function (p) { add(p, true); });
    Array.prototype.slice.call(document.querySelectorAll(".dock .pov-pop .chip[data-name]"))
      .forEach(function (chip) {
        var name = (chip.dataset.name || "").trim();
        if (!name) return;
        add({ name: name, accent: (chip.style.getPropertyValue("--who") || "").trim() }, false);
      });
    return out;
  }

  /* Order the cast by how often each name appears in the latest message. The beat player has
     no server-side mention table - it reads the rendered last message off the DOM - so it
     mirrors the dock's recommendation: most-mentioned first, everyone else after in their
     original order. A name is matched whole and by its own long-enough words, so "Marilyn"
     counts even when the cast says "Marilyn NiceSight". */
  /* Aliases for a cast member, from the server's lowercased alias -> canonical map. */
  function aliasBitsFor(name) {
    var map = window.CAST_ALIASES || {};
    var low = (name || '').trim().toLowerCase();
    var out = [];
    Object.keys(map).forEach(function (alias) {
      if (!alias) return;
      if ((map[alias] || '').trim().toLowerCase() === low) out.push(alias);
    });
    return out;
  }

  /* How far back the recommendation looks. Counting only the single last page missed everyone
     who spoke a page or two earlier, so the recommended order flickered between characters
     mid-exchange; the last fifteen beats is roughly the last exchange and stays put while the
     reader steps through it. */
  var RECENT_BEATS = 15;

  /* The text of the last RECENT_BEATS beats, lowercased. Falls back to the last message in the
     transcript when the fitted beat list has not been built yet. */
  function recentBeatText() {
    var parts = [];
    var from = Math.max(0, beats.length - RECENT_BEATS);
    for (var i = from; i < beats.length; i++) {
      var b = beats[i];
      if (!b) continue;
      if (b.type === "chapter" || b.type === "panel" || b.type === "pause") continue;
      if (b.text) parts.push(b.text);
    }
    if (parts.length) return parts.join(" ").toLowerCase();
    var msgs = Array.prototype.slice.call(document.querySelectorAll(".stage .msg"));
    for (var j = msgs.length - 1; j >= 0; j--) {
      if (msgs[j].id === "live") continue;
      if (msgs[j].querySelector(".msg-body")) {
        return (msgs[j].textContent || "").toLowerCase();
      }
    }
    return "";
  }

  function lastNameCounts() {
    var text = recentBeatText();
    if (!text) return {};
    var counts = {};
    castList.forEach(function (person) {
      var name = (person.name || "").toLowerCase().trim();
      if (!name) return;
      var bits = [name].concat(name.split(/[^a-z0-9]+/).filter(function (w) { return w.length >= 3; }));
      /* A nickname or alias counts as the same person: a message that only says "Mom" or
         "Indica" still recommends whoever owns that alias. */
      bits = bits.concat(aliasBitsFor(person.name));
      var seen = {};
      bits = bits.filter(function (b) {
        if (!b || seen[b]) return false;
        seen[b] = 1;
        return true;
      });
      var re = new RegExp("(?<!\\w)(?:" + bits.map(function (b) {
        return b.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      }).join("|") + ")(?!\\w)", "g");
      var m = text.match(re);
      counts[person.name] = m ? m.length : 0;
    });
    return counts;
  }

  function sortCastByMentions() {
    if (castList.length < 2) return;
    var counts = lastNameCounts();
    castList.sort(function (a, b) {
      return (counts[b.name] || 0) - (counts[a.name] || 0);
    });
  }

  function personFor(name) {
    var low = (name || "").toLowerCase();
    var i;
    for (i = 0; i < castList.length; i++) {
      if (castList[i].name.toLowerCase() === low) return castList[i];
    }
    for (i = 0; i < beats.length; i++) {
      if ((beats[i].owner || "").toLowerCase() === low && beats[i].src) {
        return { name: name, src: beats[i].src, accent: beats[i].accent || "" };
      }
    }
    return { name: name, src: avatarUrl(name), accent: "" };
  }

  /* A photo when there is one, otherwise a monogram tile in the same frame. The key keeps a
     same-speaker beat from reloading the image every statement. */
  function setFace(host, person, monoClass) {
    if (!host || !person) return;
    var key = (person.name || "") + "|" + (person.src || "");
    if (host.dataset.faceKey === key) return;
    host.dataset.faceKey = key;
    host.replaceChildren();

    var initial = ((cleanName(person.name || "?") || "?")[0] || "?").toUpperCase();
    var mono = document.createElement("span");
    mono.className = monoClass;
    mono.textContent = initial;

    if (person.src) {
      var img = document.createElement("img");
      img.alt = "";
      img.decoding = "async";
      img.src = person.src;
      img.addEventListener("error", function () { img.replaceWith(mono); });
      host.append(img);
    } else {
      host.append(mono);
    }
  }

  function setBadge(person, accent) {
    if (!person) { badgeEl.hidden = true; return; }
    badgeEl.hidden = false;
    badgeEl.style.setProperty("--who", accent);
    setFace(badgeFace, person, "bp-badge-mono");
    badgeName.textContent = (person.name || "").toUpperCase();
  }

  /* ------------------------------------------------------------------ voices */

  /* Who the next line will be stored as, read off the dock's own impersonation chips so the
     stage and the dock can never disagree about who is speaking. */
  function activeVoice() {
    var chip = document.querySelector(".pov-pop .chip.on");
    if (chip && chip.dataset) {
      if (chip.dataset.mode === "narrator") return { mode: "narrator", name: "" };
      if (chip.dataset.name) return { mode: "character", name: chip.dataset.name };
    }
    return { mode: "narrator", name: "" };
  }

  function updateSendLabel() {
    if (!sayBtn) return;
    var text = (sayBox && sayBox.value || "").trim();
    sayBtn.textContent = text ? "SEND \u25B6" : "CONTINUE \u25B6";
  }

  function updateVoiceChips(mode, name) {
    var v = (mode !== undefined) ? { mode: mode, name: name || "" } : activeVoice();
    if (voiceRow) {
      Array.prototype.slice.call(voiceRow.querySelectorAll(".bp-vchip")).forEach(function (chip) {
        var on;
        if (chip.dataset.mode === "narrator") on = v.mode !== "character";
        else on = v.mode === "character" && (chip.dataset.name || "").toLowerCase() === v.name.toLowerCase();
        chip.classList.toggle("on", on);
        chip.setAttribute("aria-pressed", on ? "true" : "false");
      });
    }
    if (sayBox) {
      sayBox.placeholder = (v.mode === "character" && v.name)
        ? "Say something as " + v.name + " \u2014 or leave empty to continue\u2026"
        : "Guide the story \u2014 or leave empty to continue\u2026";
    }
  }

  function buildVoiceChips() {
    if (!voiceRow) return;
    voiceRow.replaceChildren();

    var label = document.createElement("span");
    label.className = "bp-voice-label";
    label.textContent = "VOICE";
    voiceRow.append(label);

    /* Guide leads the row: it is the default voice and the one that steers the whole scene,
       so it sits ahead of the cast rather than hiding at the far end of the scroll. */
    var guide = document.createElement("button");
    guide.type = "button";
    guide.className = "bp-vchip bp-vchip-guide";
    guide.dataset.mode = "narrator";
    guide.textContent = "Guide";
    guide.addEventListener("click", function (ev) {
      ev.stopPropagation();
      switchVoice("narrator", "");
    });
    voiceRow.append(guide);

    var counts = lastNameCounts();
    castList.forEach(function (person) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "bp-vchip" + ((counts[person.name] || 0) ? " bp-vchip-rec" : "");
      btn.dataset.name = person.name;
      btn.textContent = person.name;
      if (counts[person.name]) {
        btn.title = "Mentioned " + counts[person.name] + " time" + (counts[person.name] === 1 ? "" : "s") + " in the last message";
      }
      if (person.accent) btn.style.setProperty("--who", person.accent);
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        switchVoice("character", person.name);
      });
      voiceRow.append(btn);
    });

    updateVoiceChips();
  }

  /* Switching voice from the stage is the same post the dock's impersonation menu makes, so
     the scene row changes underneath and the next line is stored with the right speaker. The
     dock's own submit handler picks it up and updates both menus. */
  function switchVoice(mode, name) {
    var found = null;
    Array.prototype.slice.call(document.querySelectorAll(".pov-pop form")).forEach(function (f) {
      if (found) return;
      var m = f.querySelector('input[name="mode"]');
      if (!m) return;
      if (mode === "narrator") {
        if (m.value === "narrator") found = f;
        return;
      }
      var p = f.querySelector('input[name="player"]');
      if (p && (p.value || "").toLowerCase() === (name || "").toLowerCase()) found = f;
    });
    updateVoiceChips(mode, mode === "narrator" ? "" : name);
    if (!found) return;
    if (found.requestSubmit) found.requestSubmit();
    else found.submit();
  }

  /* ----------------------------------------------------------------- painting */

  function enterFor(type) {
    if (type === "speech") return "slide";
    if (type === "shout") return "slam";
    if (type === "whisper") return "loom";
    return "fade";
  }

  function paintWash(owner, accent) {
    var key = owner + "|" + accent;
    if (key === lastWashKey) return;
    lastWashKey = key;
    setWash(accent);
  }

  function paintCard(beat, person, accent) {
    cardEl.hidden = false;
    cardEl.style.setProperty("--who", accent);
    setFace(cardFrame, person, "bp-card-mono");
    cardTag.textContent = (person.name || "").toUpperCase();
    cardEl.dataset.type = beat.type;
    cardMotion.className = "bp-card-motion motion-" + (beat.motion || "breathe");

    cardEl.dataset.enter = enterFor(beat.type);
    cardEl.style.animation = "none";
    void cardEl.offsetWidth;
    cardEl.style.animation = "";
  }

  function letterSpans(text) {
    var frag = document.createDocumentFragment();
    var words = (text || "").split(/\s+/).filter(Boolean);
    var n = 0;
    words.forEach(function (word, wi) {
      if (wi) frag.append(document.createTextNode(" "));
      var w = document.createElement("span");
      w.className = "bp-word";
      Array.from(word).forEach(function (ch) {
        var s = document.createElement("span");
        s.className = "bp-letter";
        s.textContent = ch;
        s.style.setProperty("--i", String(n++));
        w.append(s);
      });
      frag.append(w);
    });
    return frag;
  }

  function renderStatement(beat, accent) {
    if (beat.type === "panel") {
      var pEl = document.createElement("div");
      pEl.className = "bp-statement";
      pEl.dataset.type = "panel";
      var frame = document.createElement("div");
      frame.className = "bp-panel";
      var img = document.createElement("img");
      img.src = beat.src || "";
      img.alt = beat.text || "Comic panel";
      img.decoding = "async";
      frame.append(img);
      pEl.append(frame);
      return pEl;
    }
    if (beat.type === "chapter") {
      var cardEl2 = document.createElement("div");
      cardEl2.className = "bp-statement";
      cardEl2.dataset.type = "chapter";
      var arcEl = document.createElement("div");
      arcEl.className = "bp-chapter-arc";
      arcEl.textContent = beat.arc || "";
      var titleEl = document.createElement("div");
      titleEl.className = "bp-chapter-title";
      titleEl.textContent = beat.text || "";
      var subEl = document.createElement("div");
      subEl.className = "bp-chapter-sub";
      subEl.textContent = beat.sub || "";
      cardEl2.append(arcEl, titleEl, subEl);
      return cardEl2;
    }
    if (beat.type === "pause") return null;
    var el = document.createElement("div");
    el.className = "bp-statement";
    el.dataset.type = beat.type;
    /* Narration with nobody on it is the "MEANWHILE" caption: it is not a character's action
       pinned under a portrait, so it is set in the middle of the screen instead of the foot. */
    if (beat.type === "action" && !beat.owner) el.classList.add("is-mid");
    el.style.setProperty("--who", accent || DEFAULT_ACCENT);

    var line = document.createElement("div");
    line.className = "bp-line";

    /* An action beat leads with a cue glyph so the kind of thing happening reads before
       the words do. Dialogue needs none: the quote already says it is speech. */
    if (beat.type === "action") {
      var cue = document.createElement("span");
      cue.className = "bp-cue";
      cue.setAttribute("aria-hidden", "true");
      cue.textContent = (window.ActionCue && window.ActionCue.glyph)
        ? window.ActionCue.glyph(beat.text || "") : "\u25B8";
      line.append(cue);
      var cueMotion = (window.ActionCue && window.ActionCue.motion)
        ? window.ActionCue.motion(beat.text || "") : "";
      if (cueMotion) el.dataset.cueMotion = cueMotion;
      if (beat.tag) {
        var chip = document.createElement("span");
        chip.className = "bp-tag";
        chip.textContent = beat.tag;
        line.append(chip);
      }
    }
    if (beat.type === "shout") {
      line.append(letterSpans(plain(beat.text)));
    } else {
      line.insertAdjacentHTML("beforeend", beat.html || escapeHtml(beat.text || ""));
    }
    el.append(line);

    if (beat.type === "speech") {
      var keel = document.createElement("span");
      keel.className = "bp-keel";
      keel.setAttribute("aria-hidden", "true");
      el.append(keel);
    }
    if (beat.type === "thought") {
      var dots = document.createElement("span");
      dots.className = "bp-cloud-dots";
      dots.setAttribute("aria-hidden", "true");
      dots.append(document.createElement("i"), document.createElement("i"), document.createElement("i"));
      el.append(dots);
    }
    return el;
  }

  function paintStatement(beat, accent) {
    clearTimeout(statementTimer);
    renderToken++;
    var token = renderToken;

    if (beat.type === "pause") {
      if (statementEl) {
        var leaving = statementEl;
        statementEl = null;
        leaving.classList.add("out");
        statementTimer = setTimeout(function () { leaving.remove(); }, 200);
      }
      return;
    }

    function show() {
      if (token !== renderToken) return;
      if (statementEl) { statementEl.remove(); statementEl = null; }
      var el = renderStatement(beat, accent);
      if (!el) return;
      /* Word- and sentence-level effects land on the finished page, so the slam of a caps run
         and the flash of a shouted sentence play as the page arrives. */
      if (window.TextFx && typeof window.TextFx.decorate === "function") {
        try { window.TextFx.decorate(el); } catch (e) {}
      }
      statementEl = el;
      statementsEl.append(el);
    }

    if (statementEl) {
      statementEl.classList.add("out");
      statementTimer = setTimeout(show, 180);
    } else {
      show();
    }
  }

  function clearFx() {
    if (fxLayer) fxLayer.replaceChildren();
  }

  function paintFx(beat) {
    clearFx();
    if (!beat.fx || beat.fx === "none" || !FX_SVG[beat.fx]) return;

    var rect = (!cardEl.hidden && cardEl.getBoundingClientRect) ? cardEl.getBoundingClientRect() : null;
    var cx = rect && rect.width ? rect.left + rect.width * 0.62 : window.innerWidth * 0.5;
    var cy = rect && rect.height ? rect.top + rect.height * 0.12 : window.innerHeight * 0.28;

    var count = FX_COUNT[beat.fx] || 1;
    for (var i = 0; i < count; i++) {
      var item = document.createElement("span");
      item.className = "bp-fxitem";
      item.dataset.fx = beat.fx;
      item.innerHTML = FX_SVG[beat.fx];
      item.style.left = Math.round(cx - 34 + i * 44) + "px";
      item.style.top = Math.round(cy - 30 + i * 18) + "px";
      item.style.animationDelay = (i * 0.12) + "s";
      item.addEventListener("animationend", function () { this.remove(); });
      fxLayer.append(item);
    }
  }

  function paintRed(on) {
    if (redEl) redEl.classList.toggle("on", !!on);
  }

  function shakeCamera() {
    if (!camera) return;
    camera.classList.remove("shake");
    void camera.offsetWidth;
    camera.classList.add("shake");
  }

  function paintBeat(beat) {
    if (!beat) return;

    if (beat.type === "pause") {
      if (cardMotion) cardMotion.className = "bp-card-motion motion-breathe";
      paintStatement(beat, activeAccent);
      clearFx();
      paintRed(false);
      return;
    }

    root.dataset.type = beat.type;
    voiceBlips(beat);

    var person = beat.owner ? personFor(beat.owner) : null;
    /* Whether a presence card is on screen decides whether the statement leaves a gutter
       for it; narration with nobody in it has no card to wrap around. */
    root.classList.toggle("no-card", !person);
    if (person) {
      var accent = person.accent || beat.accent || activeAccent || DEFAULT_ACCENT;
      activeAccent = accent;
      root.style.setProperty("--who", accent);
      setBadge(person, accent);
      paintWash(beat.owner, accent);
      paintCard(beat, person, accent);
      paintStatement(beat, accent);
    } else {
      if (cardEl) cardEl.hidden = true;
      if (badgeEl) badgeEl.hidden = true;
      setWash(DEFAULT_ACCENT);
      lastWashKey = "narrator";
      paintStatement(beat, activeAccent || DEFAULT_ACCENT);
    }

    paintFx(beat);
    if (beat.type === "shout") {
      paintRed(true);
      shakeCamera();
    } else {
      paintRed(false);
    }
  }

  /* ------------------------------------------------------------- dots & controls */

  function buildDots() {
    if (!dotsEl) return;
    dotsEl.replaceChildren();
    for (var i = 0; i < beats.length; i++) dotsEl.append(document.createElement("i"));
  }

  function paintDots() {
    if (!dotsEl) return;
    Array.prototype.slice.call(dotsEl.children).forEach(function (el, i) {
      el.classList.toggle("on", i === index);
    });
  }

  function setControls() {
    var atFinal = beats.length > 0 && index >= beats.length - 1;
    if (endPanel) endPanel.hidden = !atFinal;
    if (root) root.classList.toggle("has-end", atFinal);
    if (backBtn) backBtn.disabled = index <= 0;
    if (inputBack) inputBack.disabled = index <= 0;

    if (atFinal) {
      updateVoiceChips();
      updateSendLabel();
      if (sayBtn) sayBtn.style.background = activeAccent || "";
      if (!busy && window.matchMedia && window.matchMedia("(hover: hover)").matches) {
        try { if (document.activeElement !== sayBox) sayBox.focus(); } catch (e) {}
      }
    }
  }

  function setBusy(flag) {
    busy = !!flag;
    if (sayBox) sayBox.disabled = busy;
    if (sayBtn) sayBtn.disabled = busy;
  }

  function showGen(text, bad) {
    if (!genChip) return;
    genChip.hidden = !text;
    genChip.classList.toggle("bad", !!bad);
    if (genText) genText.textContent = text || "";
    /* The elapsed/eta readout is owned by wait.js, which follows `data-wait-job`. Clearing the
       attribute when the chip hides or turns into an error stops the clock and lets wait.js
       drop this span from its polling set. */
    if (genEta && (!text || bad)) genEta.dataset.waitJob = "";
  }

  /* -------------------------------------------------------------- navigation */

  /* Auto-perform: `a` toggles it and the stage advances on its own at a reading pace, slow
     enough to follow and fast enough to feel like a scene playing rather than pages turned.
     The dwell scales with the beat's length and is capped; hovering the controls holds it. */
  var autoPlay = false, autoTimer = 0, autoHeld = false;
  function scheduleAuto() {
    clearTimeout(autoTimer);
    if (!autoPlay || autoHeld) return;
    if (!beats.length || index >= beats.length - 1) return;
    var words = ((beats[index] && beats[index].text) || "").split(/\s+/).filter(Boolean).length;
    var ms = Math.max(1200, Math.min(9000, words * 230));
    autoTimer = setTimeout(function () {
      if (autoPlay && !autoHeld) next();
    }, ms);
  }

  function go(i) {
    if (!beats.length) return;
    if (i < 0) i = 0;
    if (i >= beats.length) i = beats.length - 1;
    index = i;

    paintBeat(beats[i]);
    paintDots();
    if (countEl) countEl.textContent = "PAGE " + (i + 1) + " / " + beats.length;
    setControls();
    scheduleAuto();
  }

  function next() {
    if (!beats.length) return;
    if (index >= beats.length - 1) return;   /* final beat: the end panel takes over */
    go(index + 1);
  }

  function back() {
    if (!beats.length || index <= 0) return;
    go(index - 1);
  }

  function resetStage() {
    clearTimeout(statementTimer);
    clearTimeout(autoTimer);
    renderToken++;
    if (statementEl) { statementEl.remove(); statementEl = null; }
    clearFx();
    if (cardEl) { cardEl.hidden = true; cardEl.style.animation = ""; }
    if (badgeEl) badgeEl.hidden = true;
    if (cardFrame) cardFrame.dataset.faceKey = "";
    if (badgeFace) badgeFace.dataset.faceKey = "";
    resetTilt();
    paintRed(false);
    if (camera) camera.classList.remove("shake");
    activeAccent = DEFAULT_ACCENT;
    lastWashKey = "";
    root.style.setProperty("--who", DEFAULT_ACCENT);
    root.dataset.type = "";
    root.classList.remove("has-end");
    if (endPanel) endPanel.hidden = true;
    if (sayBox) sayBox.value = "";
  }

  function begin(list, startAt) {
    beats = list || [];
    index = -1;
    resetStage();
    buildDots();
    sortCastByMentions();
    buildVoiceChips();
    if (!beats.length) {
      if (countEl) countEl.textContent = "PAGE 0 / 0";
      return;
    }
    var start = typeof startAt === "number" ? startAt : 0;
    if (start < 0) start = 0;
    if (start >= beats.length) start = beats.length - 1;
    go(start);
  }

  /* -------------------------------------------------------- in-stage turn */

  function waitJob(id) {
    clearTimeout(genPoll);
    var tries = 0;
    /* Hand the job id to the shared wait clock so the chip shows elapsed time and the usual
       duration for a chat turn, not just a static "GENERATING…". */
    if (genEta) {
      genEta.dataset.waitJob = String(id);
      if (window.JobClock && window.JobClock.refresh) window.JobClock.refresh();
    }
    function tick() {
      fetch("/jobs/" + id + "/status", { cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (d.status === "done" || d.status === "cancelled") { landTurn(); return; }
          if (d.status === "error") {
            setBusy(false);
            showGen("GENERATION FAILED: " + (d.message || "unknown error"), true);
            return;
          }
          tries++;
          if (tries > 900) {
            setBusy(false);
            showGen("STILL WORKING — OPEN THE SCENE PAGE TO KEEP WATCHING", true);
            return;
          }
          genPoll = setTimeout(tick, 900);
        })
        .catch(function () {
          tries++;
          genPoll = setTimeout(tick, 1500);
        });
    }
    tick();
  }

  /* Pull the finished turn in without a navigation: swap the transcript subtree for the server's
     markup, then append only the new beats and resume playback at the first of them — the
     beats already delivered stay in the script. */
  function landTurn() {
    clearTimeout(genPoll);
    fetch(location.pathname, { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var fresh = doc.querySelector(".stage");
        var here = document.querySelector(".stage");
        if (fresh && here) here.replaceWith(fresh);

        setBusy(false);
        showGen("");
        if (sayBox) sayBox.value = "";
        autoCloseArcade();

        var list = Array.prototype.slice.call(document.querySelectorAll(".msg.assistant"));
        var newest = null;
        list.forEach(function (m) {
          if (m.id !== "live" && m.querySelector(".msg-body")) newest = m;
        });
        if (!newest) return;
        var freshBeats = collectSequence(newest);
        if (!freshBeats.length) return;
        appendBeats(fitList(freshBeats), newest);
      })
      .catch(function (err) {
        setBusy(false);
        showGen("COULD NOT LOAD THE REPLY — " + err.message, true);
      });
  }

  function appendBeats(list, msg) {
    var have = {};
    beats.forEach(function (b) { if (b.msgId) have[b.msgId] = true; });
    var add = (list || []).filter(function (b) { return !b.msgId || !have[b.msgId]; });
    if (!add.length) return;
    var from = beats.length;

    (list.cast || []).forEach(function (p) {
      var low = p.name.toLowerCase(), found = null;
      castList.forEach(function (c) { if (c.name.toLowerCase() === low) found = c; });
      if (found) {
        found.present = true;
        if (!found.src && p.src) found.src = p.src;
        if (!found.accent && p.accent) found.accent = p.accent;
      } else {
        castList.push({ name: p.name, src: p.src, accent: p.accent, present: true });
      }
    });
    add.forEach(function (b) {
      if (!b.owner) return;
      var low = b.owner.toLowerCase(), found = false;
      castList.forEach(function (c) { if (c.name.toLowerCase() === low) { c.present = true; found = true; } });
      if (!found) castList.push({ name: b.owner, src: b.src, accent: b.accent, present: true });
    });

    beats = beats.concat(add);
    buildDots();
    sortCastByMentions();
    buildVoiceChips();
    go(from);
  }

  function sendTurn() {
    if (busy) return;
    /* An empty box is not a no-op: SEND with nothing typed asks the scene to carry on by
       itself. The server only stores a user turn when there is text, and starts the job
       either way. */
    var text = (sayBox.value || "").trim();
    var composer = document.getElementById("composer");
    var action = composer ? (composer.getAttribute("action") || "") : "";
    if (!action) {
      showGen("COULD NOT SEND — NO SCENE ROUTE", true);
      return;
    }
    setBusy(true);
    if (sayBox) sayBox.value = "";
    updateSendLabel();
    showGen("GENERATING\u2026");
    ensureArcade();

    var fd = new FormData();
    fd.append("content", text);
    fd.append("action", "send");

    fetch(action, {
      method: "POST",
      body: fd,
      redirect: "follow",
      cache: "no-store"
    }).then(function (r) {
      var m = /[?&]job=(\d+)/.exec(r.url || "");
      if (m) waitJob(Number(m[1]));
      else landTurn();
    }).catch(function (err) {
      setBusy(false);
      showGen("COULD NOT SEND — " + err.message, true);
    });
  }

  /* ------------------------------------------------------------------- open */

  function open() {
    var raw = collectScene();
    if (!raw.length) return false;
    ensureRoot();
    lastFocus = document.activeElement;
    root.hidden = false;
    document.body.classList.add("bp-open-body");
    if (window.BEAT_AMBIENT) ambientOn();
    /* Fit after the stage is on screen: the split is measured against the real rendered
       height at the current viewport and type size, which only exists once root is visible. */
    var list = fitList(raw);
    castList = gatherCast(list.cast);
    setBusy(false);
    showGen("");
    begin(list, list.startIndex || 0);
    try { root.focus(); } catch (e) {}
    return true;
  }

  /* Stream-then-perform handoff. Called when a turn lands: with auto-open off this does
     nothing, and with it on the stage opens at the reply that just finished streaming and
     plays it, so the chat is the arrival and the stage is the performance. */
  function perform(msgId) {
    if (!window.BEAT_AUTO_OPEN) return false;
    if (root && !root.hidden) return false;
    var raw = collectScene();
    if (!raw.length) return false;
    ensureRoot();
    lastFocus = document.activeElement;
    root.hidden = false;
    document.body.classList.add("bp-open-body");
    if (window.BEAT_AMBIENT) ambientOn();
    var list = fitList(raw);
    castList = gatherCast(list.cast);
    setBusy(false);
    showGen("");
    var at = list.startIndex || 0;
    if (msgId) {
      var wanted = String(msgId);
      for (var i = 0; i < list.length; i++) {
        if (String(list[i].msgId || "") === wanted) { at = i; break; }
      }
    }
    begin(list, at);
    if (at < list.length) {
      autoPlay = true;
      root.classList.add("bp-auto");
      scheduleAuto();
    }
    try { root.focus(); } catch (e) {}
    return true;
  }

  function close() {
    if (!root) return;
    clearTimeout(genPoll);
    clearTimeout(autoTimer);
    ambientOff();
    closeArcade();
    autoPlay = false;
    autoHeld = false;
    root.classList.remove("bp-auto");
    root.hidden = true;
    showGen("");
    document.body.classList.remove("bp-open-body");
    if (lastFocus && lastFocus.focus) { try { lastFocus.focus(); } catch (e) {} }
    lastFocus = null;
  }

  /* A different screen means a different number of pages. Re-fit on resize while the stage is
     open, keeping the reader on the same sentence: the current beat is located again by its
     message id and opening words, so re-chunking does not throw the cursor back to the start. */
  var refitTimer = 0;
  var refitPending = false;

  /* Re-split the scene for the current viewport and put the cursor back on the sentence it was
     on. The page count depends on the viewport height, so a shorter window means more pages and
     the beat at `index` can land inside a different page than before. Matching on the opening
     words alone was not enough - a split that moved simply matched nothing and fell back to
     the first page of the whole message, which read as the stage jumping backwards. So the
     anchor is the fitted page sharing the longest prefix with the current one, the end of the
     script stays the end, and failing every match the cursor is clamped rather than reset. */
  function refitStage() {
    if (!root || root.hidden) return;
    var cur = beats[index] || null;
    var curMid = cur && cur.msgId;
    var curText = cur ? (cur.text || "") : "";
    var wasLast = beats.length > 0 && index >= beats.length - 1;
    var raw = collectScene();
    if (!raw.length) return;
    var fitted = fitList(raw);
    if (!fitted.length) return;
    var at = Math.max(0, Math.min(index, fitted.length - 1));
    if (curMid) {
      var same = [];
      for (var i = 0; i < fitted.length; i++) {
        if (fitted[i].msgId === curMid) same.push(i);
      }
      if (same.length) {
        at = same[0];
        var best = 0;
        for (var a = 0; a < same.length; a++) {
          var probe = fitted[same[a]].text || "";
          var shared = 0;
          while (shared < curText.length && shared < probe.length &&
                 curText.charAt(shared) === probe.charAt(shared)) shared++;
          if (shared > best) { best = shared; at = same[a]; }
        }
      }
    }
    if (wasLast) at = fitted.length - 1;
    beats = fitted;
    buildDots();
    go(Math.max(0, Math.min(at, beats.length - 1)));
  }

  addEventListener("resize", function () {
    if (!root || root.hidden) return;
    clearTimeout(refitTimer);
    refitTimer = setTimeout(function () {
      if (!root || root.hidden) return;
      /* Tapping the input on a phone opens the keyboard, which is a resize - not a new screen.
         Re-splitting under the reader's hands is what threw the cursor back and hid the box
         they had just tapped, so hold the refit until the box lets go. */
      if (sayBox && document.activeElement === sayBox) { refitPending = true; return; }
      refitStage();
    }, 220);
  });

  /* The arcade in the stage: the same quiz-or-game panel the wait screens use, mounted
     inside the beat player instead of floating over the page. */
  function closeArcade() {
    if (!arcade) return;
    var el = arcade;
    arcade = null;
    if (window.WaitGame && typeof window.WaitGame.release === "function") {
      window.WaitGame.release();
    }
    el.remove();
    if (root) root.style.removeProperty("--bp-arcade");
  }

  function openArcade() {
    if (arcade) { closeArcade(); return; }
    if (!root) return;
    arcade = document.createElement("aside");
    arcade.className = "bp-arcade wg";
    arcade.id = "bp-arcade";
    root.append(arcade);
    if (window.WaitGame && typeof window.WaitGame.openPanel === "function") {
      window.WaitGame.openPanel(arcade, closeArcade);
    } else {
      closeArcade();
    }
  }

  /* Show the quiz-or-game arcade by itself while a turn is generating. The stage already owns
     the wait; opening the arcade here puts the quiz or a mini game on screen during the wait
     without the reader having to reach for the game button. */
  function ensureArcade() {
    if (arcade) return;
    if (window.WAIT_GAME === false) return;
    /* Same ten-minute snooze the floating panel's X sets: sendTurn() must not pop the arcade
       back up on the next message while the reader has hidden it. The game button (openArcade)
       still opens it on demand. */
    if (window.WaitGame && typeof window.WaitGame.snoozed === "function"
        && window.WaitGame.snoozed()) return;
    openArcade();
  }

  /* Put the arcade away once the turn lands, unless a quiz is still waiting to be answered. */
  function autoCloseArcade() {
    if (!arcade) return;
    if (window.WaitGame && typeof window.WaitGame.quizPending === "function"
        && window.WaitGame.quizPending()) return;
    closeArcade();
  }

  window.BeatPlayer = {
    open: open,
    close: close,
    perform: perform,
    offer: function () {
      if (!window.BEAT_AUTO_OPEN) return;
      if (root && !root.hidden) return;
      open();
    }
  };

  /* The stage opens from the Play button in the impersonation menu, and by itself on a scene
     load when the global option is on. A turn in flight is left alone. */
  function autoOpen() {
    if (!window.BEAT_AUTO_OPEN) return;
    var gen = document.getElementById("gen");
    if (gen && !gen.hidden) return;
    open();
  }

  function boot() {
    var play = document.getElementById("play-stage");
    if (play) {
      play.addEventListener("click", function (ev) {
        ev.preventDefault();
        var box = play.closest("details");
        if (box) box.open = false;
        open();
      });
    }
    autoOpen();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
