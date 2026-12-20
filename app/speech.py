"""Split prose into speaker-attributed segments.

Two layers, and only the first is asked of the model:

  1. A cast line. The reply opens with `[cast: Name, Name]` — everyone who speaks in it or is
     physically present in it, from the world's cast. A bare `[cast]` means a reply that is
     description with nobody named in it. The line is one decision per message rather than one
     per line, which is why it survives where per-beat tagging did not: listing a name who is
     only mentioned is harmless, while gluing a name to the wrong mouth is not.
  2. Per-beat tags, optional. `[char:Name]`, `[guide]` and `[asleep:Name]` still work and still
     win for the beat they open, but nothing is required to be tagged. The older `[narrator]`
     spelling is still read, because every reply stored before the mode was renamed carries it.
     A tool name (`[set_state]`) opens a block that is kept whole rather than split into speech.
     Anything else in brackets (`[1]`, `[REDACTED]`) stays literal text.

Untagged prose is split structurally and never guessed at. Paragraphs become beats and quoted
speech — or a dialogue-dash line — is lifted into its own beat, so a reply with no beat tags
still reads as narration and bubbles. What it does *not* get is a name plate per bubble; that
is what the cast line above it is for. Nothing in the split infers a speaker from distance,
from a speech verb, or from who spoke last, so the renderer shows exactly what the prose says
and nothing else.

The cast line is derived in code when the model forgets it — every cast name the prose
mentions — because a mention scan is a safe answer to "who is in this message" in a way it
never was to "who said this line". `unattributed` only lists what is genuinely missing, so the
one repair pass is rare and cheap.

A third layer sits under both and touches only the *rendering*: markdown emphasis is converted
to tags first, then each run of prose is sanitised against a small tag allowlist (emphasis,
`mark`, `br`, lists, quote, code) so the model can style a line without being trusted with raw
HTML. Any allowlisted tag may also carry a `style` attribute, filtered to a property allowlist
that includes `animation` — the keyframe names it may use all live in style.css, so motion is a
fixed vocabulary rather than arbitrary CSS. The splitting above never sees the tags — a `<p>`
inside a beat stays inside it — and anything outside the allowlist is escaped to text or
dropped, tag with its text kept.

Entities are decoded on the way in (`_decode`). A model reaching for an arrow or a quote mark
writes HTML as often as it writes the character, and left alone `-->` reached the renderer
as text, was escaped a second time, and the reader was shown the literal entity. Decoding first
also means a `"` pair counts as speech and an `&lt;b>` arrives as a real tag. Only the
parsed copy is decoded; the stored message is left exactly as it was written.

Splitting on quote marks has one trap that is worth naming here because it is invisible until
it happens: a quote inside an *attribute* (`style="opacity:.8"`) is not a quote in the prose.
Read as one, it cut the tag in half, the fragment before it stopped parsing as a tag, and the
attribute value surfaced as a bubble of its own — "opacity:.8" spoken aloud. So every pass that
looks for quotation marks first masks the markup out (`_mask_tags`), which leaves only the
quotes that are actually around speech.

The split then has a second, quieter way to halve a tag: an emphasis *around* a quote —
`<em>"hi"</em>`, which is what `*"hi"*` becomes — has the open half fall in one run and the
close half in the next. Sanitised one run at a time the pair no longer balances, and the quote
came out plain. So `_parts` carries the open-tag stack across every boundary: the run before a
quote is closed and the run after it reopened, so the emphasis survives on both sides and each
piece still stands alone as balanced markup.

Every run also carries a *role* the renderer paints by: a quote is something said, an action is
the speaker's own prose with nothing said, and everything else is plain narration. The role is
decided here rather than guessed in the template, and the two are mutually exclusive — a quote
is never also an action. A block opened by a tool tag has no role at all: it is not a beat of
story, so it is carried whole, and the quote marks inside it are values rather than speech.

The marks around a quote are the one thing the split *removes*, and both renderers put the same
pair back: the theme's own `“ ”`, taken from here so the streamed beats and the server's markup
are identical down to the character. Keeping them in the run instead meant the client wrapped
an already-wrapped string, every bubble reflowed on the last render, and a line that had been
live for ten seconds visibly changed under the reader.

Every beat also carries a `side` — where on the column its bubble arrives from. It is derived
from the speaker's name and nothing else, so the same character always speaks from the same
corner, across beats, messages and reloads; two people in a scene are told apart by where their
bubbles come from as well as by colour, shape and voice. Narration and any beat with nobody on
it keep the plain left.

`set_cast` is the correction path: the page posts which names are in the message and the line
is rewritten, so a correction is stored in the transcript the model reads back rather than
being a display-only lie. `rename_speaker` and `retire_speaker` carry a name change across a
world's prose, cast lines included, and `rewrite_name` / `retire_name` take them to the stored
columns — because a name is the key every `[char:Name]`, every `message.speaker` and every
`scene.player` resolves by.
"""

import html
import re
from html.parser import HTMLParser

TAG = re.compile(r"[ \t]*\[[^\[\]\n]{1,80}\][ \t]*")
QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|«[^»\n]*»')
# The pair a quote is written in, and the pair both renderers hang back on it. Filled from here
# rather than typed twice, so a change to one cannot leave the live view disagreeing with the
# saved one.
OPEN = "\u201c"
CLOSE = "\u201d"
MARKS_OPEN = OPEN + '"‘«'
MARKS_CLOSE = CLOSE + '"’»'
# A line that opens on a dash is dialogue in the trade-paperback convention. Only the en and
# em dashes: a bare hyphen at line start is far more likely to be a bullet.
DASH_LINE = re.compile(r"(?m)^[ \t]*[—–][ \t]*[^\n]+$")
DASH_LEAD = re.compile(r"^[ \t]*[—–][ \t]*")
PARAGRAPH = re.compile(r"\n[ \t]*\n")
EMPHASIS = re.compile(r"\*{1,3}")


def _decode(text):
    """Turn HTML entities in the prose back into the characters they stand for.

    A model typing `-->` or `"` is writing HTML, not the arrow or the quote. Left alone
    the entity survived to the renderer as *text*, was escaped a second time on the way out, and
    the reader was shown the literal `-->` — which is exactly what unformatted HTML looks
    like when nothing catches it.

    It runs before the split, so a `"` pair is seen as speech and an `<b&gt;` arrives as
    a real tag rather than as angle brackets in the prose. Only the parsed copy is decoded: the
    stored message keeps the bytes it was written with, so a later pass sees the same input this
    one did.
    """
    if not text or "&" not in text:
        return text
    return html.unescape(text)


# The cast line, and only ever at the very top of a message. Anchored there on purpose: a
# `[cast: ...]` typed mid-reply is left as prose rather than being hoisted, so what the reader
# sees and what was stored cannot disagree about where the line lives.
CAST_LINE = re.compile(r"[ \t]*\[[ \t]*cast[ \t]*:?[^\]\n]*\][ \t]*\n?", re.I)

# The sentinel `unattributed` returns when a reply carries speech but no cast line at all.
NO_HEADER = "__header__"

MAX_CAST = 12

# Where a bubble arrives from. The renderer hangs the tail, the resting tilt and the entrance
# on this, so it is a presentation constant rather than a parsing one — but it is decided here
# because the spikes that carry a name are made here.
SIDES = ("left", "right", "top-left", "top-right", "top")


def side_for(name):
    """The side a speaker's bubbles arrive from. Stable for the life of the name.

    `hash()` is salted per process, so every bubble would move on a restart; the name is mixed
    by hand instead and the same person speaks from the same corner forever. A beat with nobody
    on it — narration, a state block — keeps the plain left, which is also what an untagged
    reply reads as.
    """
    name = (name or "").strip().lower()
    if not name:
        return "left"
    total = 0
    for ch in name:
        total = (total * 33 + ord(ch)) & 0xFFFFFFFF
    return SIDES[total % len(SIDES)]


# Tool names, as a model would spell them back at the reader. A small local model does not
# always make a tool call and instead types the call into the prose. The quote marks inside such
# a block are field values, not lines, so the block is taken whole — bubble-splitting it turns
# one state update into a dozen short pieces of dialogue.
STATE_TAGS = {
    "set_state", "lookup_world", "save_entries", "save_scene", "split_entity",
    "propose_merges",
}

# Markdown emphasis shorthands. Models reach for these far more readily than for tags, so
# `**x**` and `*x*` become the allowlisted tags before the sanitiser runs — the same sanitiser,
# so a shorthand is no more trusted than an angle bracket. Asterisks must sit against
# non-space, and no pair crosses a line break, so a lone `*` or a `**` scene break stays
# literal. No `_underscore_`: names and filenames are full of underscores.
#
# A tag has to start on a letter after the optional `/`, which is what keeps prose out of it:
# `<em>` is markup, and `3 < 4 and more > 5` is not — masked whole, that used to swallow the
# prose between the two signs and any quote sitting in it. A comment (`<!-- x -->`) is not
# matched either and is escaped, which reads better than having its text eaten.
MARKUP = re.compile(r"</?[^\W\d_][^<>]*>")
# The same shape, split into the parts that decide the open-tag stack: a slash for a close, a
# name to compare against the allowlist. Attributes and a stray `>` fall off the end.
TOKEN = re.compile(r"<(/?)([^\W\d_][^\s<>]*)")
BOLD_ITALIC = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*")
BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
ITALIC = re.compile(r"\*(?=\S)(.+?)(?<=\S)\*")

# The things the model can reach the reader with that a plain text node cannot: emphasis, a
# highlight, a line break, a list, a quote, inline code. Deliberately short. A tag outside this
# set is dropped and its text kept, which reads better than the literal angle brackets did —
# and it keeps a half-understood tag set from silently eating `<` in prose.
ALLOWED = {
    "b", "strong", "i", "em", "u", "s", "small", "sub", "sup", "span", "mark",
    "br", "hr", "p", "ul", "ol", "li", "blockquote", "code", "pre",
}

VOID = {"br", "hr"}

MAX_STYLE = 300

# What a run *outside* the quote marks is. `None` is plain narration; `"quote"` is prose that
# is speech end to end and simply carries no marks of its own to split on; `"action"` is the
# speaker's own doing — "she breathes", "the cup goes down" — which is not said aloud.
ACTION = "action"
STILL_SPEECH = "quote"

# Inline styles are the one place the model could reach past the tag set, so they are parsed by
# hand rather than trusted. No `position`, no `url(...)`, so a style can never take a beat out
# of the flow, cover the page, or fetch anything.
#
# `animation` is allowed because motion is half the point of styling dialogue, but the keyframe
# *names* have to exist in style.css — the model can pick a move, not invent one. A moving
# animation needs `display: inline-block` to take effect at all: `transform` does not apply to
# a non-replaced inline box, which is the default for every one of these tags.
STYLE_PROPS = {
    "color", "background", "background-color", "font-style", "font-weight", "font-size",
    "font-family", "font-variant", "text-decoration", "text-transform", "letter-spacing",
    "word-spacing", "line-height", "text-align", "text-shadow", "opacity", "filter",
    "display", "transform", "animation", "animation-name", "animation-duration",
    "animation-delay", "animation-direction", "animation-iteration-count",
    "animation-timing-function", "animation-fill-mode",
}


def _mask_tags(text):
    """Blank out every tag with same-length filler, keeping the newlines inside it.

    The point is that quote marks inside a tag are not quotes in the prose. `style="opacity:.8"`
    carries a pair around a value, and read as speech it cut the tag in half at `style=`: the
    leading fragment stopped parsing as a tag, was escaped to text, and the attribute value came
    out as a bubble of its own. Asking the splitter about the masked string means it only ever
    sees quotes that are actually around words.

    The filler is one character per character so every offset still indexes the original, which
    is what lets the caller slice real text against spans found here. Newlines are left alone so
    line-based helpers still find the line they are looking for.
    """
    return MARKUP.sub(lambda m: re.sub(r"[^\n]", "\x00", m.group(0)), text)


def _open_at(chunk, pos):
    """The allowlisted tags still open at offset `pos`, outermost first.

    Replayed from the start of the chunk rather than tracked across calls, so it is right
    wherever it is asked: the caller wants the stack at a boundary, not the one it happened to
    be holding. Chunks are a paragraph and there are usually one or two spans in one, so the
    replay is cheap. A close for a tag that is not open is ignored, matching `_Clean`.
    """
    stack = []
    for match in TOKEN.finditer(chunk):
        if match.start() >= pos:
            break
        name = match.group(2).lower()
        if name not in ALLOWED or name in VOID:
            continue
        if match.group(1):
            if name in stack:
                while stack.pop() != name:
                    pass
        else:
            stack.append(name)
    return stack


def _reopen(stack):
    return "".join(f"<{tag}>" for tag in stack)


def _reclose(stack):
    return "".join(f"</{tag}>" for tag in reversed(stack))


def _style(raw):
    kept = []
    for decl in (raw or "").split(";"):
        name, _, value = decl.partition(":")
        name = name.strip().lower()
        value = value.strip()
        if name not in STYLE_PROPS or not value:
            continue
        if any(bad in value for bad in ("url(", "expression", "<", ">")):
            continue
        # The declaration is about to be written back inside a `"`-quoted attribute, so its own
        # quotes have to go. A pair around the whole value is dropped; anything left inside is
        # downgraded to `'`, which is valid in every property here and cannot end the attribute
        # early — `font-family:"Lexend"` used to do exactly that and cost the tag its style.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        value = value.replace('"', "'")
        kept.append(f"{name}: {value}"[:MAX_STYLE])
    return "; ".join(kept)


def _attrs(tag, attrs):
    """The opening tag, with the style attribute rebuilt from the allowlist."""
    style = _style(dict(attrs).get("style"))
    return f'<{tag} style="{style}">' if style else f"<{tag}>"


class _Clean(HTMLParser):
    """Rebuild one run of prose with only the allowlisted tags.

    A parser rather than a regex sweep because tags have to be *balanced* to be safe: an
    unclosed `<b>` would run its bold to the end of the beat, and an unclosed `<span>` cannot
    leak past the beat (each part is rendered on its own) but would still look wrong. So the
    open stack is tracked and everything left open at the end is closed here.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.open = []
        self.seen = False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag not in ALLOWED:
            return
        self.seen = True
        self.out.append(_attrs(tag, attrs))
        if tag not in VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag not in ALLOWED:
            return
        self.seen = True
        if tag in VOID:
            self.out.append(f"<{tag}>")
            return
        self.out.append(_attrs(tag, attrs))
        self.out.append(f"</{tag}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag not in ALLOWED or tag in VOID or tag not in self.open:
            return
        # Close anything opened after this tag first, so the output nests the way it was read.
        while self.open:
            held = self.open.pop()
            self.out.append(f"</{held}>")
            if held == tag:
                break

    def handle_data(self, data):
        self.out.append(html.escape(data, quote=False))

    def result(self):
        while self.open:
            self.out.append(f"</{self.open.pop()}>")
        return "".join(self.out)


def _inline(text):
    """Rewrite markdown emphasis as tags, and line breaks as `<br>`.

    Any tags already in the run are masked out first — a placeholder cannot be mistaken for
    an asterisk — so a pair is free to wrap one, and the tags are restored verbatim
    afterwards. Newlines become `br` here rather than surviving as text because a run that
    gains markup loses `pre-wrap` on the way out (see `.msg-body[data-html]`), and without
    this a styled paragraph would collapse onto one line.
    """
    if not text:
        return text

    held = []

    def stash(match):
        held.append(match.group(0))
        return f"\x00{len(held) - 1}\x00"

    masked = MARKUP.sub(stash, text)
    masked = BOLD_ITALIC.sub(r"<strong><em>\1</em></strong>", masked)
    masked = BOLD.sub(r"<strong>\1</strong>", masked)
    masked = ITALIC.sub(r"<em>\1</em>", masked)
    masked = masked.replace("\n", "<br>")
    return re.sub(r"\x00(\d+)\x00", lambda m: held[int(m.group(1))], masked)


def markup(text):
    """Sanitise one run of prose. Returns (html, has_tags)."""
    if not text:
        return "", False
    clean = _Clean()
    clean.feed(_inline(text.replace("\r\n", "\n")))
    clean.close()
    return clean.result(), clean.seen


def looks_tagged(text):
    return bool(text) and "<" in text and ">" in text


def _cast_map(cast):
    return {c.strip().lower(): c.strip() for c in cast or () if c and c.strip()}


def _bare(text):
    return EMPHASIS.sub("", text).strip(" \"“”«»—–…").strip()


def _unmark(raw):
    """Drop the pair a quote was written in, keeping what is inside.

    Both renderers hang the same pair back on, so the marks are only ever removed here — which
    is what makes a streamed beat and the saved one byte-identical. A run that opens and closes
    on the same mark family loses both; anything odd is left exactly as it came in, so a lone
    apostrophe or an em dash at the front survives.
    """
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] in MARKS_OPEN and text[-1] in MARKS_CLOSE:
        inner = text[1:-1]
        if inner.strip():
            return inner
    return text


def _piece(raw, quoted=False, plain=None, lead="", tail=""):
    """One sanitised run.

    `quoted` marks speech that carried marks — those are stripped here and the renderer hangs
    its own pair back on. `plain` says what an unquoted run is: `None` for narration,
    `STILL_SPEECH` for prose that is speech with no marks to split on, `ACTION` for the
    speaker's own doing. The two roles never both apply, because a run either had marks or it
    did not.

    `lead` and `tail` are tags reopened and reclosed around a split boundary so an emphasis
    that spans one still balances on both sides. The marks are stripped *before* the lead is
    prefixed, because `_unmark` looks at the first and last character of the run and an
    `<em>` in front of it would hide the opening quote.
    """
    inner = _unmark(raw) if quoted else raw
    text, tagged = markup(lead + inner + tail)
    said = quoted or plain == STILL_SPEECH
    return {
        "text": text,
        "quoted": said,
        "action": plain == ACTION and not said,
        "html": tagged,
    }


def _parts(chunk, plain=None):
    """Cut one beat into quoted and unquoted runs for the renderer, each already sanitised.

    All the runs between quote marks are speech, so `plain` is only about the ones outside
    them: `None` for narration, `STILL_SPEECH` for a dash line or a typed message — speech end
    to end, carrying no marks to split on — and `ACTION` for a `[char:Name]` beat, where the
    unquoted prose is that character's own doing ("she breathes", "the cup goes down") and must
    not read as something said.

    The search runs against a masked copy of the chunk, so an attribute's own quotes are not
    mistaken for speech and a tag is never cut in half; the runs themselves are then sliced
    from the real text so nothing masked reaches the output.

    A tag can still *straddle* a boundary, and the ordinary case does: an emphasis around a
    quote — `<em>"hi"</em>`, which is what `*"hi"*` becomes — puts half the pair in the run
    before and half in the run after. Sanitised one run at a time the pair no longer balances,
    so the quote used to come out plain while an empty `<em></em>` was left in front of it.
    Each boundary therefore closes what is open at it and reopens it on the far side: both
    halves stay intact and every piece is still balanced on its own, which is what the parser
    needs. A quote *inside* the marks is unaffected — there the boundary is within the tag pair
    already.
    """
    parts = []
    pos = 0
    for match in QUOTED.finditer(_mask_tags(chunk)):
        start, end = match.span()
        here = _open_at(chunk, start)
        parts.append(
            _piece(
                chunk[pos:start],
                plain=plain,
                lead=_reopen(_open_at(chunk, pos)),
                tail=_reclose(here),
            )
        )
        parts.append(
            _piece(
                chunk[start:end],
                quoted=True,
                lead=_reopen(here),
                tail=_reclose(_open_at(chunk, end)),
            )
        )
        pos = end
    parts.append(_piece(chunk[pos:], plain=plain, lead=_reopen(_open_at(chunk, pos))))
    return [p for p in parts if p["text"]] or [_piece(chunk, plain=plain)]


def _segment(speaker, name, text, spoken=False, action=False, asleep=False):
    body, tagged = markup(text)
    plain = None
    if spoken:
        plain = ACTION if action else STILL_SPEECH
    parts = _parts(text, plain)
    return {
        "speaker": speaker,
        "name": name,
        "text": body,
        "spoken": spoken,
        "asleep": asleep,
        "side": side_for(name),
        "html": tagged or any(p["html"] for p in parts),
        "parts": parts,
    }


def _state_segment(text, tag="[set_state]"):
    """One tool block, kept whole and never split.

    Every run of an ordinary beat is cut on its quote marks; inside a block like
    `[set_state]` those marks are field values (`{"location": "the loft"}`), so splitting would
    bubble each value and leave the labels behind as narration between them — one state update
    arriving as a dozen short lines of dialogue. The block is a single unquoted part instead,
    still sanitised like any other run so a stray tag cannot leak out of it.
    """
    body, tagged = markup(text)
    return {
        "speaker": "state",
        "name": "",
        "tag": tag,
        "text": body,
        "spoken": False,
        "side": "left",
        "html": tagged,
        "parts": [{"text": body, "quoted": False, "action": False, "html": tagged}],
    }


def kind_of(inner: str, cast_map: dict):
    """Classify a tag body.

    Returns ("narrator", "") / ("char", name) / ("state", "") / ("cast", "") / None.

    `[guide]` and the older `[narrator]` both give ("narrator", ""). The mode was renamed and
    the tag with it, but the *speaker kind* keeps its old name here because the stylesheet is
    keyed on it (`data-kind="narrator"`) — renaming the value would touch every stored reply's
    rendering for no visible gain. Old prose in the database keeps parsing either way.

    `[asleep:Name]` attributes the beat to that character like `[char:Name]` does. It is a
    separate spelling because a sleeper is still in the scene but is not speaking or deciding,
    and the model needs a tag that says so without a fake line of dialogue.

    A tool name opens a block rather than a speaker: the quotes inside it are values, so it is
    kept whole. That is checked before the cast list, because a bare `[set_state]` means the
    call and not somebody who happens to be called that.

    `[cast: ...]` is matched here too, but only so `_tagged_segments` can skip it — the first
    line of a message is consumed by `take_cast` long before this is asked about the prose.
    """
    low = inner.strip().lower()
    if low in ("guide", "narrator"):
        return ("narrator", "")
    if low == "cast" or low.startswith("cast:"):
        return ("cast", "")
    if low in STATE_TAGS:
        return ("state", "")
    for prefix in ("char:", "npc:", "speaker:", "asleep:"):
        if low.startswith(prefix):
            name = inner.split(":", 1)[1].strip()
            return ("char", name) if name else None
    known = cast_map.get(low)
    if known:
        return ("char", known)
    return None


def _spans(paragraph):
    """Dialogue spans in this paragraph: (start, end, kind), in order, non-overlapping.

    Found on a masked copy, so a `style="..."` between words is not offered up as somebody
    speaking and its value never becomes a beat. Offsets are the same in both strings, so the
    caller slices the real paragraph with them.

    A dash line is taken whole and any quote inside it is dropped, because the line is already
    one beat and splitting it again would chop a single speech in two.
    """
    body = _mask_tags(paragraph)
    found = []
    for m in QUOTED.finditer(body):
        if len(_bare(paragraph[m.start():m.end()])) >= 2:
            found.append((m.start(), m.end(), "quote"))
    for m in DASH_LINE.finditer(body):
        if len(_bare(paragraph[m.start():m.end()])) >= 2:
            found.append((m.start(), m.end(), "dash"))
    found.sort()
    kept = []
    for span in found:
        if kept and span[0] < kept[-1][1]:
            continue
        kept.append(span)
    return kept


def take_cast(text):
    """Split the leading cast line off a message. Returns (names, found, rest).

    Only ever the first thing in the reply, after leading blank lines. Anything later is left
    in the prose, so where the line lives is not a thing the reader and the renderer can
    disagree about. A bare `[cast]` returns an empty list with `found` still true: "this reply
    names nobody" is an answer, and is different from "no answer was given".
    """
    body = (text or "").replace("\r\n", "\n").lstrip("\n")
    match = CAST_LINE.match(body)
    if not match:
        return [], False, body

    inner = match.group(0).strip()[1:-1]
    _, _, listed = inner.partition(":")
    names, seen = [], set()
    for raw in listed.split(","):
        name = raw.strip().strip("“”\"'")
        low = name.lower()
        if not name or low in seen:
            continue
        seen.add(low)
        names.append(name)
        if len(names) >= MAX_CAST:
            break
    return names, True, body[match.end():]


def _mentioned(body, cast_map):
    """Cast names the prose actually writes down, in cast order."""
    low = (body or "").lower()
    found = []
    for name_low, name in cast_map.items():
        if re.search(r"\b" + re.escape(name_low) + r"\b", low):
            found.append(name)
    return found


def _derive(body, cast_map, fallback=""):
    """Who a reply is about, from who it names. The code's answer to a forgotten cast line.

    This is what used to be done per quote and guessed at. At message granularity it is safe:
    a name who only gets described is still in the message, so listing them is right rather
    than merely close. Only names already on the cast can be found, so a stray common word
    cannot wander in.
    """
    found = _mentioned(body, cast_map)
    fallback = (fallback or "").strip()
    if fallback and fallback.lower() not in {n.lower() for n in found}:
        found.append(fallback)
    return found


def set_cast(text, names, cast=()):
    """Rewrite the cast line of a message. The correction path, and how a rename carries.

    `names` is canonicalised against the world's cast — first spelling wins, duplicates and
    blanks drop — so a checkbox post cannot inject a name the world does not have or the same
    person twice. An empty list still writes a bare `[cast]`, because "nobody named" is a
    stored answer rather than an absent one.
    """
    cast_map = _cast_map(cast)
    body = (text or "").replace("\r\n", "\n").lstrip("\n")
    _, _, body = take_cast(body)
    body = body.strip("\n")

    kept, seen = [], set()
    for raw in names or ():
        name = (raw or "").strip()
        if not name:
            continue
        name = cast_map.get(name.lower(), name)
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        kept.append(name)
        if len(kept) >= MAX_CAST:
            break

    head = f"[cast: {', '.join(kept)}]" if kept else "[cast]"
    return f"{head}\n\n{body}" if body else head


def _paragraph_beats(paragraph, out):
    """Turn one paragraph into beats: narration outside the quotes, a run per quote.

    No attribution happens here at all. A quote becomes a beat of speech and a dash line
    becomes one too; who says it is the message's cast line's business, and the beat only says
    it when a tag already did.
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
            out.append(_segment("narrator", "", text, spoken=True, action=False))
        else:
            out.append(_segment("narrator", "", text, spoken=True, action=True))
        pos = end

    rest = paragraph[pos:]
    if rest.strip():
        out.append(_segment("narrator", "", rest))


def _prose_beats(body, out):
    """Beats for an untagged run. Paragraph by paragraph, so a blank line ends a beat run."""
    for paragraph in PARAGRAPH.split(body):
        if paragraph.strip():
            _paragraph_beats(paragraph, out)


def _tagged_segments(text, cast_map):
    """Split on recognised tags, carrying the tag literal each segment opened under.

    The literal is kept because `_state_segment` needs to write a tool block back out as the
    call it was rather than as prose. A `[cast: ...]` that survived `take_cast` — a second one
    mid-reply — is stepped over without consuming it, so it stays legible text.
    """
    segments = []
    current = {"speaker": "narrator", "name": "", "text": ""}
    pos = 0
    for match in TAG.finditer(text):
        kind = kind_of(match.group(0).strip()[1:-1], cast_map)
        if kind is None or kind[0] == "cast":
            continue
        current["text"] += text[pos:match.start()]
        segments.append(current)
        current = {
            "speaker": kind[0],
            "name": kind[1],
            "tag": match.group(0).strip(),
            "text": "",
        }
        pos = match.end()
    current["text"] += text[pos:]
    segments.append(current)
    return segments


def parse(text, cast=(), fallback=""):
    """Split prose into ordered segments:
    {"speaker", "name", "text", "spoken", "asleep", "side", "html", "parts", "cast"}.

    `cast` is stamped onto every beat and is the message's answer to who is in it: the line the
    model wrote, or one derived from who the prose names plus `fallback` when it wrote none.
    The renderer reads it off the first beat and puts the faces above the message; without it a
    bubble is just a bubble.

    `side` is where the beat's bubble arrives from. It is taken from the beat's own tag, or from
    the only name on the cast line when there is one, so a solo reply speaks from that person's
    corner and an untagged two-hander speaks from the plain left.

    The tag grammar and the blank-line split are the whole contract and do not change: HTML
    never takes part in the split, so a `<p>` inside a beat stays inside it. Only the runs of
    prose that come back are sanitised for the renderer.

    `speaker` is "narrator", "char" or "state" — "narrator" being the internal name for a beat
    opened by `[guide]`, or by the older `[narrator]` spelling. A state beat comes from a tool
    block and is taken whole — its quoted values are not speech, so nothing in it is cut out as
    a bubble. A `[guide]` or `[narrator]` beat is skipped when it holds no text at all.

    A char beat is one the model tagged, and its unquoted prose is that character's action rather
    than speech; an untagged quote is a narrator beat like any other, and its words are the cast
    line's business.
    """
    text = _decode((text or "").replace("\r\n", "\n"))
    names, found, text = take_cast(text)
    if not text.strip():
        if not found:
            return []
        return [
            {
                "speaker": "narrator", "name": "", "text": "", "spoken": False,
                "asleep": False, "side": side_for(names[0] if len(names) == 1 else ""),
                "html": False,
                "parts": [{"text": "", "quoted": False, "action": False, "html": False}],
                "cast": names,
            }
        ]

    cast_map = _cast_map(cast)
    out = []
    for segment in _tagged_segments(text, cast_map):
        body = segment["text"]
        if not body.strip() and segment["speaker"] != "char":
            continue
        if segment["speaker"] == "state":
            out.append(
                _state_segment(body.strip("\n"), segment.get("tag") or "[set_state]")
            )
            continue
        if segment["speaker"] == "char":
            # Already attributed; keep the beat whole rather than re-splitting it, and read its
            # unquoted prose as the character's own action.
            tag = (segment.get("tag") or "").lower()
            out.append(
                _segment(
                    "char", segment["name"], body.strip("\n"), spoken=True, action=True,
                    asleep=tag.startswith("[asleep"),
                )
            )
            continue
        _prose_beats(body, out)

    # An empty beat is normally dropped — a tag nobody has written into yet is nothing to show.
    # A *character* beat is the exception: its tag already answers "who is speaking", so
    # dropping it makes the face and the name blink out from under a line that is one token
    # away. Kept, a half-arrived beat holds its place instead of flickering.
    out = [s for s in out if s["text"].strip() or s["speaker"] == "char"]

    if not found:
        names = _derive(text, cast_map, fallback)
    solo = names[0] if len(names) == 1 else ""
    for seg in out:
        seg["cast"] = names
        # A beat with its own name always speaks from that name's corner; a beat without one
        # borrows the only name on the line, so a solo reply keeps the side it always had.
        seg["side"] = side_for(seg["name"] or solo)
    return out


def parse_message(text, cast=(), default=""):
    """Whole-message attribution when default is set, otherwise normal parsing.

    A message the player typed while playing a character is theirs throughout, so the cast line
    is that one name and every beat is theirs — a quote does not make it somebody else's. The
    two halves of it are still not the same thing: a line with no quote marks is speech, while
    one that does carry quotes is cut properly and the runs outside them become their action.

    A narration-mode message goes through `parse`, so its cast comes off who it names.
    """
    default = (default or "").strip()
    if default:
        body = _decode((text or "").replace("\r\n", "\n"))
        _, _, body = take_cast(body)
        body = body.strip("\n")
        if not body.strip():
            return []
        action = bool(QUOTED.search(_mask_tags(body)))
        seg = _segment("char", default, body, spoken=True, action=action)
        seg["cast"] = [default]
        seg["side"] = side_for(default)
        return [seg]
    return parse(text, cast, default)


def normalize_reply(text: str, cast=()) -> str:
    """Make the cast line explicit before the reply is stored.

    A reply that arrives without one has it written here, derived from the cast names its own
    prose uses. That is the whole job: no beat is re-tagged, no quote is promoted, and nothing
    the model wrote is moved. A reply that already carries a line — even a bare `[cast]` — is
    left exactly as it is, because a line that says "nobody" is an answer and not a gap.

    Deriving rather than asking is deliberate. A mention scan is the safe half of the old
    system: it could never put a line in the wrong mouth, only add somebody to a list. What it
    cannot do is name someone the prose never writes down, which is what the one repair pass in
    `main.run_chat` exists for, and which `normalize_reply` runs *after*.

    Everything is stored as `[cast: ...]` at the top of the message, which is also what the
    model reads back on every later turn — so the cast survives the render and is not a
    display-time guess.
    """
    body = (text or "").replace("\r\n", "\n").lstrip("\n")
    if not body.strip():
        return body

    names, found, body = take_cast(body)
    if not found:
        names = _derive(body, _cast_map(cast))
    return set_cast(body, names, cast)


def unattributed(text, cast=()):
    """Problems with a reply's cast line, as a list of short items.

    `NO_HEADER` means there is speech and no line at all. Any other item is a cast member who
    speaks or is written into the reply but is missing from the line. Both are checked against
    the prose, never against what the line "should" have been.

    A tool block is skipped, since its quoted values are field names rather than speech. Only
    replies with something actually said are audited at all, so a description-only turn can
    never be sent back.

    Deliberately narrow: a line that lists somebody who is merely present is right, not a
    problem, and a reply whose line is complete is finished however many people it holds.
    """
    text = _decode((text or "").replace("\r\n", "\n"))
    if not text.strip():
        return []

    cast_map = _cast_map(cast)
    names, found, body = take_cast(text)
    if not _spans(body):
        return []

    mentioned = _mentioned(body, cast_map)
    if not found:
        return [NO_HEADER, *mentioned]

    known = {n.lower() for n in names}
    return [n for n in mentioned if n.lower() not in known]


def _retag(text, cast_map, build):
    """Rewrite the recognised tags of the names in `cast_map`, leaving everything else alone.

    State, narrator and cast tags are skipped: a tool block is not a person, `[guide]` is
    already the right word, and the cast line is rewritten as a line rather than as a tag.
    """
    out = []
    pos = 0
    for match in TAG.finditer(text):
        inner = match.group(0).strip()[1:-1]
        kind = kind_of(inner, cast_map)
        if kind is None or kind[0] in ("state", "narrator", "cast"):
            continue
        out.append(text[pos:match.start()])
        out.append(build(inner))
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def rename_speaker(text, old, new):
    """Rewrite one character's tags, and their place in any cast line, to their new name.

    A name is the key every tag, every cast line, every `message.speaker` and every
    `scene.player` is resolved by, and nothing used to rewrite the prose when an entity was
    renamed. The beats kept parsing — `kind_of` does not need cast membership — so the damage
    was quiet: the avatar 404s, the colour falls back, and the model reads a name that is no
    longer in the list.
    """
    old = (old or "").strip()
    new = (new or "").strip()
    if not text or not old or not new or old.casefold() == new.casefold():
        return text

    def build(inner):
        low = inner.strip().lower()
        for prefix in ("char:", "npc:", "speaker:", "asleep:"):
            if low.startswith(prefix):
                return f"[{prefix[:-1]}:{new}]"
        return f"[{new}]"

    text = _retag(text, {old.lower(): old}, build)
    names, found, body = take_cast(text)
    if found:
        text = set_cast(
            body, [new if n.lower() == old.lower() else n for n in names], [new]
        )
    return text


def retire_speaker(text, name):
    """Turn one deleted character's tagged beats into narration and drop them from the cast.

    Their lines keep their words and lose only the name, which is the honest result: the prose
    stays, and the beat renders as somebody being described or quoted rather than as a
    character who is no longer anywhere.
    """
    name = (name or "").strip()
    if not text or not name:
        return text

    text = _retag(text, {name.lower(): name}, lambda inner: "[guide]")
    names, found, body = take_cast(text)
    if found:
        text = set_cast(body, [n for n in names if n.lower() != name.lower()])
    return text


def _world_messages(conn, world_id):
    return conn.execute(
        "SELECT m.id, m.content FROM message m JOIN scene s ON s.id = m.scene_id "
        "JOIN timeline t ON t.id = s.timeline_id WHERE t.world_id = ?",
        (world_id,),
    ).fetchall()


def rewrite_name(conn, world_id, old, new):
    """Carry a rename across a world: stored prose, the speaker column, and the played name.

    All three resolve by name, so all three have to move together or a rename leaves a
    transcript pointing at somebody who no longer exists. Runs inside the caller's transaction
    — `update_entity` already holds one — so the row and the prose cannot disagree if the save
    fails. Returns how many messages were rewritten.
    """
    touched = 0
    for row in _world_messages(conn, world_id):
        before = row["content"] or ""
        after = rename_speaker(before, old, new)
        if after != before:
            conn.execute("UPDATE message SET content = ? WHERE id = ?", (after, row["id"]))
            touched += 1
    conn.execute(
        "UPDATE message SET speaker = ? WHERE lower(speaker) = lower(?) AND scene_id IN ("
        " SELECT s.id FROM scene s JOIN timeline t ON t.id = s.timeline_id"
        " WHERE t.world_id = ?)",
        (new, old, world_id),
    )
    conn.execute(
        "UPDATE scene SET player = ? WHERE lower(player) = lower(?) AND timeline_id IN ("
        " SELECT id FROM timeline WHERE world_id = ?)",
        (new, old, world_id),
    )
    return touched


def retire_name(conn, world_id, name):
    """Carry a deletion across a world: tags become narration, stamps and players are cleared.

    A scene left "playing Raph" with no Raph row lights no cast chip, colours nothing, and
    hands the model a name it cannot find. Clearing it back to narration is the honest state —
    the player picks somebody real again. Returns how many messages were rewritten.
    """
    touched = 0
    for row in _world_messages(conn, world_id):
        before = row["content"] or ""
        after = retire_speaker(before, name)
        if after != before:
            conn.execute("UPDATE message SET content = ? WHERE id = ?", (after, row["id"]))
            touched += 1
    conn.execute(
        "UPDATE message SET speaker = '' WHERE lower(speaker) = lower(?) AND scene_id IN ("
        " SELECT s.id FROM scene s JOIN timeline t ON t.id = s.timeline_id"
        " WHERE t.world_id = ?)",
        (name, world_id),
    )
    conn.execute(
        "UPDATE scene SET player = '' WHERE lower(player) = lower(?) AND timeline_id IN ("
        " SELECT id FROM timeline WHERE world_id = ?)",
        (name, world_id),
    )
    return touched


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
