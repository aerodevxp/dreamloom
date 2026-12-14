"""Split prose into speaker-attributed segments.

Two layers, in order:

  1. Tags. `[narrator]` and `[char:Name]`, each leading a line. A bare `[Name]` also works
     when the name is in the scene's cast. Anything else in brackets (`[1]`, `[REDACTED]`)
     stays literal text.
  2. Untagged prose. Paragraphs become beats and quoted speech is lifted into its own beat,
     attributed to the nearest cast name in the run-up, then to the scene's player, then to
     nobody and rendered as narration.

Layer 2 is why a reply that forgets to tag still reads as speakers, and why old transcripts
gain structure. Parsing happens off the stored text at render time, never at write time, so
nothing depends on the schema.

Every segment also carries `parts`: the text cut into quoted and unquoted runs, so the
renderer can colour the dialogue by speaker and leave the prose alone.
"""

import re

TAG = re.compile(r"[ \t]*\[[^\[\]\n]{1,80}\][ \t]*")
QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|«[^»\n]*»')
PARAGRAPH = re.compile(r"\n[ \t]*\n")
EMPHASIS = re.compile(r"\*{1,3}")


def _cast_map(cast):
    return {c.strip().lower(): c.strip() for c in cast or () if c and c.strip()}


def _bare(text):
    return EMPHASIS.sub("", text).strip(" \"“”«»—–…").strip()


def _parts(chunk):
    """Cut one beat into quoted and unquoted runs for the renderer."""
    parts = []
    pos = 0
    for match in QUOTED.finditer(chunk):
        before = chunk[pos:match.start()]
        if before:
            parts.append({"text": before, "quoted": False})
        parts.append({"text": match.group(0), "quoted": True})
        pos = match.end()
    rest = chunk[pos:]
    if rest:
        parts.append({"text": rest, "quoted": False})
    return parts or [{"text": chunk, "quoted": False}]


def _segment(speaker, name, text):
    return {"speaker": speaker, "name": name, "text": text, "parts": _parts(text)}


def kind_of(inner: str, cast_map: dict):
    """Classify a tag body. Returns ("narrator", "") / ("char", name) / None."""
    low = inner.strip().lower()
    if low == "narrator":
        return ("narrator", "")
    for prefix in ("char:", "npc:", "speaker:"):
        if low.startswith(prefix):
            name = inner.split(":", 1)[1].strip()
            return ("char", name) if name else None
    known = cast_map.get(low)
    if known:
        return ("char", known)
    return None


def _nearest(run_up, cast_map, fallback):
    """Who the lifted quote most likely belongs to: nearest cast name, else the player."""
    low = run_up.lower()
    best, best_at = "", -1
    for name_low, name in cast_map.items():
        at = low.rfind(name_low)
        if at > best_at:
            best, best_at = name, at
    return best or (fallback or "").strip()


def _paragraph_beats(paragraph, cast_map, fallback):
    """Narration stays narration; each quote becomes its own beat with a speaker."""
    beats = []
    pos = 0
    for match in QUOTED.finditer(paragraph):
        spoken = match.group(0)
        if len(_bare(spoken)) < 2:
            continue
        before = paragraph[pos:match.start()]
        if before.strip():
            beats.append(("narrator", "", before))
        run_up = paragraph[max(0, match.start() - 240):match.start()]
        name = _nearest(run_up, cast_map, fallback)
        beats.append(("char" if name else "narrator", name, spoken))
        pos = match.end()

    rest = paragraph[pos:]
    if rest.strip():
        beats.append(("narrator", "", rest))
    return beats or [("narrator", "", paragraph)]


def _tagged_segments(text, cast_map):
    segments = []
    current = {"speaker": "narrator", "name": "", "text": ""}
    pos = 0
    for match in TAG.finditer(text):
        kind = kind_of(match.group(0).strip()[1:-1], cast_map)
        if kind is None:
            continue
        current["text"] += text[pos:match.start()]
        segments.append(current)
        current = {"speaker": kind[0], "name": kind[1], "text": ""}
        pos = match.end()
    current["text"] += text[pos:]
    segments.append(current)
    return segments


def parse(text, cast=(), fallback=""):
    """Split prose into ordered segments: {"speaker", "name", "text", "parts"}."""
    text = (text or "").replace("\r\n", "\n")
    if not text.strip():
        return []

    cast_map = _cast_map(cast)
    out = []
    for segment in _tagged_segments(text, cast_map):
        body = segment["text"]
        if not body.strip():
            continue
        if segment["speaker"] == "char":
            # Already attributed; keep the beat whole rather than re-guessing inside it.
            out.append(_segment("char", segment["name"], body.strip("\n")))
            continue
        for kind, who, chunk in _paragraph_beats(body, cast_map, fallback):
            out.append(_segment(kind, who, chunk.strip("\n")))

    return [s for s in out if s["text"].strip()]


def parse_message(text, cast=(), default=""):
    """Whole-message attribution when default is set, otherwise normal parsing."""
    default = (default or "").strip()
    if default:
        body = (text or "").replace("\r\n", "\n").strip("\n")
        return [_segment("char", default, body)] if body.strip() else []
    return parse(text, cast)


def normalize_reply(text: str, cast=()) -> str:
    """Make the opening speaker explicit before the reply is stored."""
    text = (text or "").replace("\r\n", "\n").lstrip("\n")
    if not text:
        return text
    head = TAG.match(text)
    if head and kind_of(head.group(0).strip()[1:-1], _cast_map(cast)):
        return text
    return "[narrator]\n" + text


def cast_of(entities) -> list:
    """The speaker list for a world: its NPCs, in load order.

    Falls back to every named entity when the world has no NPC at all. An entity's kind is a
    label the importer or the Add form guessed at, not something enforced: a character saved
    before the alias map existed, or added while the kind select sat on its first option, is
    filed under something else and would otherwise be invisible to the picker, the tag parser
    and the colour map alike. Preferring NPCs keeps the fallback from widening a world that
    has a proper cast. Names dedupe case-insensitively, first spelling wins.
    """
    named = [(e.get("kind") or "", (e.get("name") or "").strip()) for e in entities]
    npcs = [name for kind, name in named if kind == "npc"]
    chosen = npcs or [name for _, name in named]
    seen = set()
    out = []
    for name in chosen:
        low = name.lower()
        if not low or low in seen:
            continue
        seen.add(low)
        out.append(name)
    return out
