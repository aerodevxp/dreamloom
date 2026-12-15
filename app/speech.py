"""Split prose into speaker-attributed segments.

Two layers, in order:

  1. Tags. `[narrator]` and `[char:Name]`, each leading a line. A bare `[Name]` also works
     when the name is in the scene's cast. Anything else in brackets (`[1]`, `[REDACTED]`)
     stays literal text.
  2. Untagged prose. Paragraphs become beats and quoted speech — or a dialogue-dash line — is
     lifted into its own beat. Attribution scores every cast name in that paragraph on both
     sides of the quote, prefers a name sitting against a speech verb, and falls back to
     whoever spoke last, then to the scene's player, then to narration.

Layer 2 is why a reply that forgets to tag still reads as speakers, and why old transcripts
gain structure. Parsing happens off the stored text at render time, never at write time, so
nothing depends on the schema.

Every segment also carries `parts`: the text cut into quoted and unquoted runs, so the
renderer can colour the dialogue by speaker and leave the prose alone. A segment that is
wholly spoken — a tagged beat, a dash line, the player's own turn — marks all of it quoted,
because there is no prose inside it to leave alone.
"""

import re

TAG = re.compile(r"[ \t]*\[[^\[\]\n]{1,80}\][ \t]*")
QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|«[^»\n]*»')
# A line that opens on a dash is dialogue in the trade-paperback convention. Only the en and
# em dashes: a bare hyphen at line start is far more likely to be a bullet.
DASH_LINE = re.compile(r"(?m)^[ \t]*[—–][ \t]*[^\n]+$")
DASH_LEAD = re.compile(r"^[ \t]*[—–][ \t]*")
PARAGRAPH = re.compile(r"\n[ \t]*\n")
EMPHASIS = re.compile(r"\*{1,3}")

# Verbs that introduce speech. A name beside one of these is almost certainly the speaker,
# which is worth more than a name that merely sits nearer the quote in the middle of an
# unrelated action.
SPEECH_VERB = re.compile(
    r"\b(?:says?|said|asks?|asked|repl(?:y|ies|ied)|answers?|answered|calls?|called|"
    r"shouts?|shouted|whispers?|whispered|mutters?|muttered|snaps?|snapped|cries|cried|"
    r"adds?|added|offers?|offered|warns?|warned|hisses|hissed|growls?|growled|"
    r"begins|began|continues?|continued|tells?|told|presses|pressed|urges?|urged|"
    r"breathes|breathed|sings|sang|reads|read|nods?|nodded|smiles|smiled)\b",
    re.I,
)

# How far a name may sit from the quote and still be believed, and the bonus for landing a
# speech verb between the two. The verb bonus is larger than the whole distance allowance, so
# "Raph said" at forty characters beats a stray "Raph" at three.
REACH = 200
VERB_GAP = 60
VERB_BONUS = 45
# A name *after* the quote is a slightly weaker signal than one before it.
TRAILING_PENALTY = 18


def _cast_map(cast):
    return {c.strip().lower(): c.strip() for c in cast or () if c and c.strip()}


def _bare(text):
    return EMPHASIS.sub("", text).strip(" \"“”«»—–…").strip()


def _parts(chunk, spoken=False):
    """Cut one beat into quoted and unquoted runs for the renderer.

    `spoken` means the beat *is* dialogue rather than prose that happens to contain some, so
    any text not inside quotes is still spoken and is marked quoted too. Without it a dash
    line — which carries no quote marks at all — would render untinted.
    """
    parts = []
    pos = 0
    for match in QUOTED.finditer(chunk):
        before = chunk[pos:match.start()]
        if before:
            parts.append({"text": before, "quoted": spoken})
        parts.append({"text": match.group(0), "quoted": True})
        pos = match.end()
    rest = chunk[pos:]
    if rest:
        parts.append({"text": rest, "quoted": spoken})
    return parts or [{"text": chunk, "quoted": spoken}]


def _segment(speaker, name, text, spoken=False):
    return {
        "speaker": speaker,
        "name": name,
        "text": text,
        "spoken": spoken,
        "parts": _parts(text, spoken),
    }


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


def _spans(paragraph):
    """Dialogue spans in this paragraph: (start, end, kind), in order, non-overlapping.

    A dash line is taken whole and any quote inside it is dropped, because the line is already
    one beat and splitting it again would chop a single speech in two.
    """
    found = []
    for m in QUOTED.finditer(paragraph):
        if len(_bare(m.group(0))) >= 2:
            found.append((m.start(), m.end(), "quote"))
    for m in DASH_LINE.finditer(paragraph):
        if len(_bare(m.group(0))) >= 2:
            found.append((m.start(), m.end(), "dash"))
    found.sort()
    kept = []
    for span in found:
        if kept and span[0] < kept[-1][1]:
            continue
        kept.append(span)
    return kept


def _score(paragraph, name_low, start, end, blocked):
    """How strongly this name owns the span at [start, end). Lower is better, None is no.

    Both directions count. A name *inside another quote* does not, since that is somebody
    being spoken to rather than the one speaking.
    """
    pattern = re.compile(r"\b" + re.escape(name_low) + r"\b")
    best = None
    for m in pattern.finditer(paragraph):
        occ_start, occ_end = m.span()
        if any(occ_start >= b[0] and occ_end <= b[1] for b in blocked):
            continue
        if occ_end <= start:
            gap = paragraph[occ_end:start]
            score = start - occ_end
        elif occ_start >= end:
            gap = paragraph[end:occ_start]
            score = occ_start - end + TRAILING_PENALTY
        else:
            continue
        if score > REACH:
            continue
        if len(gap) <= VERB_GAP and SPEECH_VERB.search(gap):
            score -= VERB_BONUS
        if best is None or score < best:
            best = score
    return best


def _attribute(paragraph, spans, start, end, cast_map):
    """The cast name this span most likely belongs to, or "" when nothing is close enough."""
    blocked = [s for s in spans if s[0] != start]
    best_name, best = "", None
    for name_low, name in cast_map.items():
        score = _score(paragraph, name_low, start, end, blocked)
        if score is None:
            continue
        if best is None or score < best:
            best, best_name = score, name
    return best_name


def _paragraph_beats(paragraph, cast_map, fallback, last, out):
    """Turn one paragraph into beats. Returns the speaker to carry forward.

    Narration stays narration; each quote or dash line becomes its own beat. An unattributed
    one goes to whoever spoke last, then to the scene's player — a lost speaker is a much
    smaller error than flattening the rest of the reply into narration.
    """
    spans = _spans(paragraph)
    pos = 0
    for start, end, kind in spans:
        before = paragraph[pos:start]
        if before.strip():
            out.append(_segment("narrator", "", before))
        text = paragraph[start:end]
        if kind == "dash":
            text = DASH_LEAD.sub("", text)

        name = _attribute(paragraph, spans, start, end, cast_map)
        if not name:
            name = last or (fallback or "").strip()
        if name:
            last = name
            out.append(_segment("char", name, text, spoken=True))
        else:
            out.append(_segment("narrator", "", text))
        pos = end

    rest = paragraph[pos:]
    if rest.strip():
        out.append(_segment("narrator", "", rest))
    return last


def _prose_beats(body, cast_map, fallback):
    """Beats for an untagged run. Paragraph by paragraph, so a name cannot leak across one."""
    out = []
    last = ""
    for paragraph in PARAGRAPH.split(body):
        if not paragraph.strip():
            continue
        last = _paragraph_beats(paragraph, cast_map, fallback, last, out)
    return out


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
    """Split prose into ordered segments: {"speaker", "name", "text", "spoken", "parts"}."""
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
            out.append(_segment("char", segment["name"], body.strip("\n"), spoken=True))
            continue
        out.extend(_prose_beats(body, cast_map, fallback))

    return [s for s in out if s["text"].strip()]


def parse_message(text, cast=(), default=""):
    """Whole-message attribution when default is set, otherwise normal parsing."""
    default = (default or "").strip()
    if default:
        body = (text or "").replace("\r\n", "\n").strip("\n")
        return [_segment("char", default, body, spoken=True)] if body.strip() else []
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
