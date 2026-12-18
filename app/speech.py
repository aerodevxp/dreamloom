"""Split prose into speaker-attributed segments.

Two layers, in order:

  1. Tags. `[narrator]`, `[char:Name]` and `[asleep:Name]`, each leading a line. A bare
     `[Name]` also works when the name is in the scene's cast. A tool name (`[set_state]`) opens
     a block that is kept whole rather than split into speech. Anything else in brackets
     (`[1]`, `[REDACTED]`) stays literal text.
  2. Untagged prose. Paragraphs become beats and quoted speech — or a dialogue-dash line — is
     lifted into its own beat. Attribution scores every cast name in that paragraph on both
     sides of the quote and prefers a name sitting against a speech verb. A quote that nothing
     names belongs to whoever last spoke dialogue — carried across the whole message, past
     narration and past blocks — and only then to the scene's player, and then to narration.

Layer 2 is why a reply that forgets to tag still reads as speakers, and why old transcripts
gain structure. Parsing happens off the stored text at render time, never at write time, so
nothing depends on the schema.

A third layer sits under both and touches only the *rendering*: markdown emphasis is converted
to tags first, then each run of prose is sanitised against a small tag allowlist (emphasis,
`mark`, `br`, lists, quote, code) so the model can style a line without being trusted with raw
HTML. Any allowlisted tag may also carry a `style` attribute, filtered to a property allowlist
that includes `animation` — the keyframe names it may use all live in style.css, so motion is a
fixed vocabulary rather than arbitrary CSS. The splitting above never sees the tags — a `<p>`
inside a beat stays inside it — and anything outside the allowlist is escaped to text or
dropped, tag with its text kept.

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

Layer 2's scoring is also reused as a *write*-time repair by `normalize_reply`, so an
attribution the renderer could only infer becomes one the model reads back on every later turn.
That repair has two votes: the score itself, and — for a line that names exactly one cast
member and no verb — that name. Neither vote falls back to the last speaker or to the scene's
player, because those are guesses worth keeping out of storage.

Getting that repair *wrong* is worse than not doing it, though, which is what the strictness
below is for. A mis-promoted line is invisible: it reads fine, it renders attributed, and every
later turn hands the wrong name back to the model as the one who said it. So promotion needs a
vote it can trust — a speech verb sitting against the quote, or a paragraph that names exactly
one cast member — and anything weaker is left inline, where the renderer's guess is only a
guess. The same reasoning shrinks the distance a name is believed from, and stops
"Raph said nothing" from claiming the quote that follows it.

The other half of that is `restamp`, which rebuilds a whole message with every beat explicitly
tagged so a wrong attribution can be corrected by hand and *stays* corrected. `rename_speaker`
and `retire_speaker` do the same job for a name that has moved or gone, and `rewrite_name` /
`retire_name` carry them across a world's transcript and its stored columns — because a name is
the key that every `[char:Name]`, every `message.speaker` and every `scene.player` resolves by,
and renaming an entity used to orphan all three.

`unattributed` is the outside half of all this: after a reply is generated it lists the quotes
that nothing in the reply owns — no tag, no name against them — and the turn is sent back to
the model for a pass that adds only tags. A guess the renderer makes cannot be relied on, and a
guess `normalize_reply` freezes is only as good as the prose was; asking the model to say who
spoke, with its own reply in front of it, is the one step that actually settles the question
rather than inferring it.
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

# "Raph said nothing." — the verb is there and the name is right against the quote, and yet
# Raph is precisely *not* the one talking. Without this the following line was handed to
# whoever the prose had just described staying quiet.
SILENT = re.compile(
    r"\b(?:says?|said|asks?|asked|tells?|told|repl(?:y|ies|ied)|answers?|answered)\s+"
    r"(?:nothing|no more|not a word|none)\b",
    re.I,
)

# How far a name may sit from the quote and still be believed, and the bonus for landing a
# speech verb between the two. The verb bonus is larger than the whole distance allowance, so
# "Raph said" at forty characters beats a stray "Raph" at three. The reach used to be 200 and a
# paragraph-long stretch of prose could drag a name in from the far side of it.
REACH = 140
VERB_GAP = 60
VERB_BONUS = 45
# A name *after* the quote is a slightly weaker signal than one before it.
TRAILING_PENALTY = 18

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
    line-based helpers (`_line_bounds`) still find the line they are looking for.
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


def _segment(speaker, name, text, spoken=False, action=False):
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

    The tag it arrived under is carried, because `restamp` has to be able to write the block
    back out as itself rather than as somebody speaking.
    """
    body, tagged = markup(text)
    return {
        "speaker": "state",
        "name": "",
        "tag": tag,
        "text": body,
        "spoken": False,
        "html": tagged,
        "parts": [{"text": body, "quoted": False, "action": False, "html": tagged}],
    }


def kind_of(inner: str, cast_map: dict):
    """Classify a tag body. Returns ("narrator", "") / ("char", name) / ("state", "") / None.

    `[asleep:Name]` attributes the beat to that character like `[char:Name]` does. It is a
    separate spelling because a sleeper is still in the scene but is not speaking or deciding,
    and the model needs a tag that says so without a fake line of dialogue.

    A tool name opens a block rather than a speaker: the quotes inside it are values, so it is
    kept whole. That is checked before the cast list, because a bare `[set_state]` means the
    call and not somebody who happens to be called that.
    """
    low = inner.strip().lower()
    if low == "narrator":
        return ("narrator", "")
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


def _score(paragraph, name_low, start, end, blocked):
    """How strongly this name owns the span at [start, end), and whether a verb said so.

    Returns `(score, confident)`: lower is better, `None` is no, and `confident` is true only
    when a real speech verb sat between the name and the quote. The confidence flag is what
    `_attribute`'s strict mode votes on — a distance alone is a guess, and a guess is not good
    enough to freeze into storage.

    Both directions count. A name *inside another quote* does not, since that is somebody
    being spoken to rather than the one speaking. `paragraph` is expected to be masked, so a
    name sitting in an attribute is not read as somebody in the line.

    `SILENT` is checked before the verb bonus is paid: "Raph said nothing" puts a speech verb
    right against the quote and Raph is exactly the one not talking, so the bonus is withheld
    and Raph has to win on distance like anyone else.
    """
    pattern = re.compile(r"\b" + re.escape(name_low) + r"\b")
    best = None
    sure = False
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
        bonus = (
            len(gap) <= VERB_GAP
            and SPEECH_VERB.search(gap)
            and not SILENT.search(gap)
        )
        if bonus:
            score -= VERB_BONUS
        if best is None or score < best:
            best, sure = score, bool(bonus)
    return best, sure


def _attribute(paragraph, spans, start, end, cast_map, strict=False):
    """The cast name this span most likely belongs to, or "" when nothing is close enough.

    Scored against a masked copy so the tag markup between a name and its quote counts as
    neither distance nor a word.

    `strict` is for the *write*-time repair, where a wrong answer is frozen and comes back at
    the model on every later turn. There it only accepts a name a speech verb vouched for, or
    — when the whole paragraph names exactly one cast member — that name, which is about as
    certain and much narrower than carrying the last speaker over. Anything weaker returns "",
    the line is left inline, and the renderer's guess stays a guess instead of becoming the
    record.
    """
    body = _mask_tags(paragraph)
    blocked = [s for s in spans if s[0] != start]
    best_name, best, sure = "", None, False
    for name_low, name in cast_map.items():
        score, confident = _score(body, name_low, start, end, blocked)
        if score is None:
            continue
        if best is None or score < best:
            best, best_name, sure = score, name, confident
    if not strict or (best_name and sure):
        return best_name

    hits = {
        name
        for name_low, name in cast_map.items()
        if re.search(r"\b" + re.escape(name_low) + r"\b", body, re.I)
    }
    return hits.pop() if len(hits) == 1 else ""


def _line_bounds(text, start, end):
    """The line the span at [start, end) sits on, as a slice of boundaries."""
    left = text.rfind("\n", 0, start) + 1
    right = text.find("\n", end)
    if right < 0:
        right = len(text)
    return left, right


def _line_attribute(body, start, end, cast_map):
    """The one cast name sharing this quote's line, when the score found nothing.

    A fallback for the line that names its speaker without a speech verb — `Wren, quiet: “You
    took your time”` scores badly on distance to a verb, so it used to be left inline where it
    then rendered as narration and lost its speaker on the way into storage. A line naming
    exactly one cast member is about as certain as a score, and much narrower than carrying the
    last speaker over, which would write a guess into the transcript.

    Two names on the line is a conversation, so nothing is returned and the score (or the
    renderer) keeps it. A name *inside* the quote is excluded — that is usually the person
    being spoken to, and `“Raph, get back”` said by Wren would otherwise attribute itself to
    Raph. The line is read masked, so a name in an attribute is not counted either, while the
    newlines that find the line are preserved.
    """
    masked = _mask_tags(body)
    left, right = _line_bounds(masked, start, end)
    around = masked[left:start] + "\n" + masked[end:right]
    hits = {
        name
        for name_low, name in cast_map.items()
        if re.search(r"\b" + re.escape(name_low) + r"\b", around, re.I)
    }
    return hits.pop() if len(hits) == 1 else ""


def _paragraph_beats(paragraph, cast_map, fallback, last, out):
    """Turn one paragraph into beats. Returns the speaker to carry forward.

    Narration stays narration; each quote or dash line becomes its own beat. Attribution runs
    in three steps, widest evidence first: the score, then a line that names exactly one cast
    member, and only then whoever last spoke dialogue, then the scene's player.

    The line step is the one that was missing. "Whoever spoke last" is a coin flip in a
    two-hander and it was outranking a name written physically on the same line as the quote.
    A lost speaker is still a much smaller error than flattening the rest of the reply into
    narration, so the fallback chain stays — it just starts one step narrower.

    `last` outlives the paragraph, so a run of bare quotes keeps handing back and forth
    between the people already talking instead of collapsing into description.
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
            name = _line_attribute(paragraph, start, end, cast_map)
        if not name:
            name = last or (fallback or "").strip()
        if name:
            last = name
            # A dash line is speech with no marks of its own; a quoted run keeps whatever sits
            # beside it as that character's action rather than as speech.
            out.append(_segment("char", name, text, spoken=True, action=kind != "dash"))
        else:
            out.append(_segment("narrator", "", text))
        pos = end

    rest = paragraph[pos:]
    if rest.strip():
        out.append(_segment("narrator", "", rest))
    return last


def _prose_beats(body, cast_map, fallback, last):
    """Beats for an untagged run, and the speaker to carry on from.

    Paragraph by paragraph, so a name cannot leak across a blank line; `last` can and should,
    because a forgotten tag is a lost speaker rather than a change of scene.
    """
    out = []
    for paragraph in PARAGRAPH.split(body):
        if not paragraph.strip():
            continue
        last = _paragraph_beats(paragraph, cast_map, fallback, last, out)
    return out, last


def _tagged_segments(text, cast_map):
    """Split on recognised tags, carrying the tag literal each segment opened under.

    The literal is kept because `_state_segment` and `restamp` both need to write a tool block
    back out as the call it was rather than as prose.
    """
    segments = []
    current = {"speaker": "narrator", "name": "", "text": ""}
    pos = 0
    for match in TAG.finditer(text):
        kind = kind_of(match.group(0).strip()[1:-1], cast_map)
        if kind is None:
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
    {"speaker", "name", "text", "spoken", "html", "parts"}.

    The tag grammar and the blank-line split are the whole contract and do not change: HTML
    never takes part in the split, so a `<p>` inside a beat stays inside it. Only the runs of
    prose that come back are sanitised for the renderer.

    `speaker` is "narrator", "char" or "state". A state beat comes from a tool block and is
    taken whole — its quoted values are not speech, so nothing in it is cut out as a bubble.

    The last speaker of *dialogue* is tracked across the whole message and seeded by every
    attributed beat, including a `[char:Name]` or an `[asleep:Name]` one, so narration sitting
    between two lines does not reset it. That is what lets an untagged quote fall to the person
    who was already talking instead of to the player or to nobody.
    """
    text = (text or "").replace("\r\n", "\n")
    if not text.strip():
        return []

    cast_map = _cast_map(cast)
    out = []
    last = ""
    for segment in _tagged_segments(text, cast_map):
        body = segment["text"]
        if not body.strip() and segment["speaker"] != "char":
            continue
        if segment["speaker"] == "state":
            # A tool block, kept unsplit. It runs until the next recognised tag, so whatever
            # field lines follow the tag stay in it.
            out.append(
                _state_segment(body.strip("\n"), segment.get("tag") or "[set_state]")
            )
            continue
        if segment["speaker"] == "char":
            # Already attributed; keep the beat whole rather than re-guessing inside it. Its
            # unquoted runs are this character's action, since the only mark it can carry is a
            # quote and anything else in a `[char:Name]` beat is theirs too.
            last = segment["name"] or last
            out.append(
                _segment("char", segment["name"], body.strip("\n"), spoken=True, action=True)
            )
            continue
        beats, last = _prose_beats(body, cast_map, fallback, last)
        out.extend(beats)

    # An empty beat is normally dropped — a tag nobody has written into yet is nothing to show.
    # A *character* beat is the exception: its tag already answers "who is speaking", so
    # dropping it makes the face and the name blink out from under a line that is one token
    # away. Kept, a half-arrived beat holds its place instead of flickering.
    return [s for s in out if s["text"].strip() or s["speaker"] == "char"]


def parse_message(text, cast=(), default=""):
    """Whole-message attribution when default is set, otherwise normal parsing.

    A message the player typed while playing a character is theirs throughout, but the two
    halves of it are not the same thing: a line with no quote marks is speech — that is what
    typing it means — while one that does carry quotes is cut properly and the runs outside
    them become their action.

    A narration-mode message goes through `parse`, so it gets the same carried-last-speaker
    rule as a reply: an untagged quote belongs to whoever was already talking, not to the
    player and not to the page.
    """
    default = (default or "").strip()
    if default:
        body = (text or "").replace("\r\n", "\n").strip("\n")
        if not body.strip():
            return []
        action = bool(QUOTED.search(_mask_tags(body)))
        return [_segment("char", default, body, spoken=True, action=action)]
    return parse(text, cast)


def _segments(text, cast_map):
    """Split on recognised tags: [(body, tag literal, kind)], unknown tags left in the body.

    The tag literal is kept verbatim rather than canonicalised, so a `[asleep:Wren]` beat
    survives a repair pass as itself instead of becoming `[char:Wren]`.
    """
    found = []
    pos = 0
    for match in TAG.finditer(text):
        kind = kind_of(match.group(0).strip()[1:-1], cast_map)
        if kind is None:
            continue
        found.append((text[pos:match.start()], match.group(0).strip(), kind))
        pos = match.end()
    found.append((text[pos:], "", None))
    return found


def _promote_body(body, cast_map):
    """Rewrite one narrator run with its attributable quotes lifted into `[char:Name]` beats.

    Returns None when nothing in the run could be attributed, so the caller can leave the
    original text — and its surrounding whitespace — exactly as it was.

    Two votes decide a quote, and both are read out of the prose in front of them. The score is
    the first, but only its *confident* half: a name sitting against a real speech verb owns
    the quote outright. Failing that, a line naming exactly one cast member owns every quote on
    it, which is what catches `Wren, quiet: “You took your time”` — a name with no verb is a
    weak signal to the score and used to be left inline, where the beat then rendered as
    narration and lost its speaker on the way into storage.

    A bare distance guess is *not* a vote here. This is what gets written into the transcript
    and read back by the model on every later turn, so a wrong answer is worse than no answer:
    an unpromoted line still renders attributed by the fallback chain, but a mis-promoted one
    renders fine *and* teaches the next turn the wrong speaker.

    Neither vote is the renderer's fallback. There is no carrying the last speaker over and no
    dropping to the scene's player, because both of those are guesses and promoting a guess
    writes it into the transcript.

    Narration between the lifted beats keeps its own `[narrator]` tag, so a sentence
    introducing a line stays plain description rather than becoming an aside inside the
    speaker's beat.
    """
    spans = _spans(body)
    if not spans:
        return None

    runs = []
    pos = 0
    for start, end, kind in spans:
        name = _attribute(body, spans, start, end, cast_map, strict=True) or _line_attribute(
            body, start, end, cast_map
        )
        if not name:
            continue
        before = body[pos:start].strip()
        if before:
            runs.append(f"[narrator]\n{before}")
        quote = body[start:end].strip()
        if kind == "dash":
            quote = "— " + DASH_LEAD.sub("", quote).strip()
        runs.append(f"[char:{name}]\n{quote}")
        pos = end

    if not runs:
        return None
    tail = body[pos:].strip()
    if tail:
        runs.append(f"[narrator]\n{tail}")
    return "\n\n".join(runs)


def _promote_quotes(text, cast_map):
    parts = []
    for body, tag, kind in _segments(text, cast_map):
        promoted = None
        if kind is not None and kind[0] == "narrator":
            promoted = _promote_body(body, cast_map)
        if promoted is None:
            if tag:
                parts.append(tag)
            parts.append(body)
        else:
            # The run carries its own tags now; the narrator tag that opened it is redundant.
            parts.append("\n" + promoted + "\n")
    return "".join(parts)


def normalize_reply(text: str, cast=()) -> str:
    """Make every speaker explicit before the reply is stored.

    Two passes, both narrow. The first only ever pins the opening beat: a reply that starts on
    prose with no tag is narration, and is stamped as such rather than left to the renderer's
    fallback. The second lifts a quoted line into its own `[char:Name]` beat wherever the
    prose already says who is speaking — `_attribute`'s confident score, or, when that finds no
    verb to work with, a line naming exactly one cast member. A quote nothing identifies is left
    inline, where the renderer still attributes it to whoever spoke last rather than to nobody.

    A beat the model already tagged is never touched by either pass — not rewritten, not
    re-attributed, not moved. That includes `[char:Name]` for whoever the player is currently
    speaking for: the player's own voice being theirs to write does not make a line the model
    has already given them removable.

    The point is that attribution stops being a display-time guess. A forgotten tag used to
    cost the beat its speaker on screen *and* on every later turn, because the stored prose is
    what the model reads back. Promoting it fixes both at once: the beat renders attributed,
    and the transcript handed over next turn already carries the tag.

    This runs *after* the retag pass in `main.run_chat`, so what it sees is already the model's
    repaired best answer rather than its first draft. Anything it still cannot place is left
    inline deliberately: a second guess written over the top of the model's own words is worse
    than the renderer's live one.
    """
    text = (text or "").replace("\r\n", "\n").lstrip("\n")
    if not text:
        return text

    cast_map = _cast_map(cast)
    head = TAG.match(text)
    if not (head and kind_of(head.group(0).strip()[1:-1], cast_map)):
        text = "[narrator]\n" + text

    if not cast_map:
        return text
    return _promote_quotes(text, cast_map)


def unattributed(text, cast=()):
    """Quoted lines in this reply that nothing in it owns, as short extracts.

    This is the audit the retag pass runs on. `parse` can always produce *a* speaker for a
    quote — that is what the fallback chain is for — but a fallback is a guess, and the guess
    most often reached ("whoever spoke last") is exactly the coin flip that puts a line in the
    wrong mouth. So the question asked here is not "who said it" but "does the reply say who
    said it": a tag of its own, a name sitting against the quote, or the only cast member on
    that line. Anything else is listed and sent back to the model.

    Structural beats are skipped. A `[char:Name]` beat is already answered; a tool block's
    quoted values are field names, not speech. Only narrator prose is searched, which is the
    same body `_promote_body` would lift out of — so a quote this lists is exactly a quote the
    writer would have had to tag and did not.

    Deliberately *not* reusing `_promote_body`: that returns None for a run where nothing was
    confident and a string when everything was, but says nothing about a run where it managed
    two of three. The per-span walk is the only way to see the third.
    """
    cast_map = _cast_map(cast)
    text = (text or "").replace("\r\n", "\n")
    if not text.strip() or not cast_map:
        return []

    missing = []
    for body, _tag, kind in _segments(text, cast_map):
        if kind is not None and kind[0] != "narrator":
            continue
        spans = _spans(body)
        for start, end, _kind in spans:
            if _attribute(body, spans, start, end, cast_map, strict=True):
                continue
            if _line_attribute(body, start, end, cast_map):
                continue
            quote = _bare(body[start:end])
            if len(quote) >= 2:
                missing.append(" ".join(quote.split())[:140])
    return missing


def restamp(text, cast=(), default="", names=None, segments=None):
    """Re-emit a message with every beat explicitly tagged, overriding the ones picked.

    This is the correction path. `normalize_reply` only promotes where the prose is confident
    about who is speaking; when it is wrong, or when the model tagged the wrong mouth, nothing
    could put it right short of editing the message by hand and inventing the tags yourself.
    Here the beats are already cut — the same list the page rendered — and every one is written
    back with a tag in front of it, so a corrected line is attributed in the transcript the
    model reads on the next turn and *stays* corrected.

    `names` is indexed by beat: `""` forces narration, a name forces that character, and
    `None` — a beat the form did not offer, or did not submit — is left as it already was. A
    tool block keeps its own tag rather than becoming somebody speaking.

    The text is the sanitised run, so re-parsing it finds the same beats and the same marks.
    Beat count is not something the caller has to be careful about: a mismatch falls back to
    leaving everything as it stands rather than writing a half-applied correction.
    """
    text = (text or "").replace("\r\n", "\n").strip("\n")
    if not text.strip():
        return text

    if segments is None:
        segments = parse_message(text, cast, default)
    if names is None or len(names) != len(segments):
        names = [None] * len(segments)

    beats = []
    for seg, forced in zip(segments, names):
        if forced is None:
            if seg["speaker"] == "char":
                tag = f"[char:{seg['name']}]"
            elif seg["speaker"] == "state":
                tag = seg.get("tag") or "[set_state]"
            else:
                tag = "[narrator]"
        elif forced == "":
            tag = "[narrator]"
        else:
            tag = f"[char:{forced}]"
        beats.append(tag + "\n" + seg["text"].strip("\n"))
    return "\n\n".join(beats)


def _retag(text, cast_map, build):
    """Rewrite the recognised tags of the names in `cast_map`, leaving everything else alone.

    State and narrator tags are skipped: a tool block is not a person and `[narrator]` is
    already the right word, so neither should be turned into somebody's name.
    """
    out = []
    pos = 0
    for match in TAG.finditer(text):
        inner = match.group(0).strip()[1:-1]
        kind = kind_of(inner, cast_map)
        if kind is None or kind[0] in ("state", "narrator"):
            continue
        out.append(text[pos:match.start()])
        out.append(build(inner))
        pos = match.end()
    out.append(text[pos:])
    return "".join(out)


def rename_speaker(text, old, new):
    """Rewrite one character's tags to their new name.

    A name is the key every tag, every `message.speaker` and every `scene.player` is resolved
    by, and nothing used to rewrite the prose when an entity was renamed. The beats kept
    parsing — `kind_of` does not need cast membership — so the damage was quiet: the avatar
    404s, the colour falls back, and the model reads a name that is no longer in the list.
    """
    old = (old or "").strip()
    new = (new or "").strip()
    if not text or not old or not new or old.casefold() == new.casefold():
        return text
    cast_map = {old.lower(): old}

    def build(inner):
        low = inner.strip().lower()
        for prefix in ("char:", "npc:", "speaker:", "asleep:"):
            if low.startswith(prefix):
                return f"[{prefix[:-1]}:{new}]"
        return f"[{new}]"

    return _retag(text, cast_map, build)


def retire_speaker(text, name):
    """Turn one deleted character's tagged beats into narration.

    Their lines keep their words and lose only the name, which is the honest result: the prose
    stays, and the beat renders as somebody being described or quoted rather than as a
    character who is no longer anywhere.
    """
    name = (name or "").strip()
    if not text or not name:
        return text
    return _retag(text, {name.lower(): name}, lambda inner: "[narrator]")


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
