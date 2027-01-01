/* Action cues — one glyph in the margin so "something happened" reads at a glance.

   The pieces with quotes are dialogue and read fine on their own. What is hard to follow is the
   action between them — a step, a grabbed wrist, a look — which in the stage view is italic
   caption prose and nothing else. This puts a single mark in front of every action, chosen from
   the action's own words, so the kind of thing happening is legible before the sentence is read.

   Nothing is stored and nothing is generated: the mark is a pure function of the text, so an old
   beat renders with the same mark it had live, and retuning the word list retunes every view at
   once. Both the chat transcript (.act spans) and the type stage (beat player) read this table. */
(function () {
  "use strict";

  /* Most specific bucket first: the first bucket with a word in the beat wins, so the same text
     always gets the same mark. Intimacy leads because a scene can carry several kinds of action
     in one line and that is the one the reader most needs to catch. */
  var BUCKETS = [
    {
      cue: "🔥",
      motion: "heat",
      words: [
        "kiss", "kisses", "kissed", "kissing", "lip", "lips", "tongue", "tongues",
        "moan", "moans", "moaned", "groan", "groans", "groaned", "gasp", "gasps", "gasped",
        "whimper", "whimpers", "whimpered", "pant", "pants", "panted", "panting",
        "thrust", "thrusts", "thrusting", "grind", "grinds", "grinding", "straddle",
        "straddles", "straddling", "undress", "undresses", "undressed", "undressing",
        "naked", "nude", "nudity", "nipple", "nipples", "breast", "breasts",
        "thigh", "thighs", "hips", "climax", "climaxes", "orgasm", "orgasms",
        "shudder", "shudders", "shuddered", "shivering", "arched", "arching",
        "strip", "strips", "stripped", "stripping", "foreplay", "fingering",
        "inside her", "inside him", "inside them", "between her legs", "between his legs",
      ],
    },
    {
      cue: "💥",
      motion: "impact",
      words: [
        "hit", "hits", "hitting", "strike", "strikes", "struck", "slap", "slaps", "slapped",
        "punch", "punches", "punched", "kick", "kicks", "kicked", "slam", "slams", "slammed",
        "shove", "shoves", "shoved", "wrench", "wrenches", "wrenched",
        "yank", "yanks", "yanked", "snatch", "snatches", "snatched",
        "grab", "grabs", "grabbed", "seize", "seizes", "seized",
        "crash", "crashes", "crashed", "shatter", "shatters", "shattered",
        "crack", "cracks", "cracked", "blow", "blows", "bite", "bites", "bit",
        "snarl", "snarls", "snarled", "wrestle", "wrestles", "wrestled",
        "stagger", "staggers", "staggered", "flinch", "flinches", "flinched",
      ],
    },
    {
      cue: "🌧",
      motion: "drift",
      words: [
        "rain", "rains", "raining", "rainfall", "storm", "storms", "thunder", "lightning",
        "snow", "snows", "snowing", "fog", "mist", "sun", "sunlight", "dawn", "dusk",
        "shadow", "shadows", "fire", "flame", "flames", "water", "cold", "chill", "chills",
        "heat", "warmth", "wind", "breeze", "smell", "smells", "scent", "sweat",
      ],
    },
    {
      cue: "🔔",
      motion: "ring",
      words: [
        "knock", "knocks", "knocked", "ring", "rings", "rang", "creak", "creaks", "creaked",
        "click", "clicks", "clicked", "bang", "bangs", "banged", "bell", "chime", "chimes",
        "echo", "echoes", "echoed", "buzz", "buzzes", "buzzed", "phone", "alarm",
      ],
    },
    {
      cue: "🤲",
      motion: "reach",
      words: [
        "touch", "touches", "touched", "brushing", "brushes", "brushed",
        "stroke", "strokes", "stroked", "caress", "caresses", "caressed",
        "cradle", "cradles", "cradled", "cup", "cups", "cupped", "palm", "palms",
        "hug", "hugs", "hugged", "embrace", "embraces", "embraced",
        "nuzzle", "nuzzles", "nuzzled", "pat", "pats", "patted",
        "squeeze", "squeezes", "squeezed", "hand", "hands", "handed", "fingers",
      ],
    },
    {
      cue: "👀",
      motion: "peer",
      words: [
        "look", "looks", "looked", "looking", "stare", "stares", "stared",
        "glance", "glances", "glanced", "watch", "watches", "watched",
        "gaze", "gazes", "gazed", "study", "studies", "studied",
        "notice", "notices", "noticed", "spot", "spots", "spotted",
        "scan", "scans", "scanned", "peer", "peers", "peered",
        "eye", "eyes", "eyed", "eyebrow", "eyebrows", "glimpse", "glimpses",
      ],
    },
    {
      cue: "😏",
      motion: "smirk",
      words: [
        "smile", "smiles", "smiled", "smiling", "grin", "grins", "grinned",
        "smirk", "smirks", "smirked", "laugh", "laughs", "laughed", "laughing",
        "chuckle", "chuckles", "chuckled", "frown", "frowns", "frowned",
        "scowl", "scowls", "scowled", "wince", "winces", "winced",
        "sigh", "sighs", "sighed", "huff", "huffs", "huffed",
        "cry", "cries", "cried", "sob", "sobs", "sobbed", "tear", "tears",
        "breathe", "breathes", "breathed", "breathing", "breath", "snort", "snorts",
        "rolls", "rolled", "brow", "brows", "flush", "flushes", "flushed", "blush",
        "blushes", "blushed",
      ],
    },
    {
      cue: "✋",
      motion: "wave",
      words: [
        "wave", "waves", "waved", "point", "points", "pointed", "gesture", "gestures",
        "gestured", "nod", "nods", "nodded", "shrug", "shrugs", "shrugged",
        "reach", "reaches", "reached", "hold", "holds", "held", "lift", "lifts", "lifted",
        "pass", "passes", "passed", "place", "places", "placed", "set", "sets",
        "fold", "folds", "folded", "beckon", "beckons", "beckoned", "offer", "offers",
        "offered", "gesturing", "pull", "pulls", "pulled", "tug", "tugs", "tugged",
      ],
    },
    {
      cue: "🚶",
      motion: "step",
      words: [
        "walk", "walks", "walked", "walking", "step", "steps", "stepped", "stride",
        "strides", "strode", "cross", "crosses", "crossed", "approach", "approaches",
        "approached", "climb", "climbs", "climbed", "run", "runs", "ran", "running",
        "dash", "dashes", "dashed", "hurry", "hurries", "hurried",
        "enter", "enters", "entered", "leave", "leaves", "left", "exit", "exits", "exited",
        "retreat", "retreats", "retreated", "turn", "turns", "turned",
        "pivot", "pivots", "pivoted", "kneel", "kneels", "knelt",
        "rise", "rises", "rose", "stand", "stands", "stood", "sit", "sits", "sat",
        "sink", "sinks", "sank", "lower", "lowers", "lowered",
      ],
    },
    {
      cue: "⏳",
      motion: "wait",
      words: [
        "silence", "silent", "silently", "pause", "pauses", "paused",
        "wait", "waits", "waited", "waiting", "moment", "moments", "beat", "beats",
        "still", "stillness", "seconds", "second", "hangs", "hanging", "held",
      ],
    },
  ];

  var COMPILED = [];
  for (var i = 0; i < BUCKETS.length; i++) {
    var words = [];
    for (var j = 0; j < BUCKETS[i].words.length; j++) {
      words.push(BUCKETS[i].words[j].replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    }
    COMPILED.push({
      cue: BUCKETS[i].cue,
      motion: BUCKETS[i].motion,
      re: new RegExp("(?<!\\w)(?:" + words.join("|") + ")(?!\\w)", "i"),
    });
  }

  var FALLBACK = "\u25B8"; /* ▸ */

  function match(text) {
    var t = String(text || "");
    if (!t.trim()) return null;
    for (var k = 0; k < COMPILED.length; k++) {
      if (COMPILED[k].re.test(t)) return COMPILED[k];
    }
    return null;
  }

  function glyph(text) {
    var found = match(text);
    return found ? found.cue : FALLBACK;
  }

  /* The motion that goes with the cue — the same bucket, so the animation always agrees
     with the glyph. The neutral fallback has no bucket and keeps the plain breathe. */
  function motion(text) {
    var found = match(text);
    return found ? found.motion : "breathe";
  }

  /* Mark every action span in the transcript. Runs on load and whenever the page gains markup
     (a streamed beat, or the freshly-fetched transcript after a turn lands), so the saved view
     and the live one cannot disagree. */
  function decorate(scope) {
    var host = scope && scope.querySelectorAll ? scope : document;
    var els = host.querySelectorAll(".act");
    for (var m = 0; m < els.length; m++) {
      var el = els[m];
      var text = el.textContent || "";
      /* Both attributes are rewritable: retuning the word list must reach an action
         already on the page, not only the ones that arrive after it. */
      el.dataset.cue = glyph(text);
      el.dataset.cueMotion = motion(text);
      var hostBeat = el.closest ? el.closest(".beat") : null;
      if (hostBeat) hostBeat.dataset.cueMotion = el.dataset.cueMotion;
    }
  }

  window.ActionCue = { glyph: glyph, motion: motion, decorate: decorate };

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
