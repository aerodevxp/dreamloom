"""Split prose into speaker-attributed segments.

Two layers, both asked of the model:

  1. A tag on dialogue. `[char:Name]` and `[asleep:Name]` mark a spoken line, and are what put
     that beat's own name plate and portrait on it. Description, action and narration are
     written plain: asking the model to tag every beat made it mislabel its own prose, and an
     untagged run already reads as narration. `[guide]` and the
     older `[narrator]` spelling are still read — every reply stored before the rule was
     narrowed carries them — and are accepted though never required. A tool name
     (`[set_state]`) opens a block that is kept whole rather than split into speech. Anything
     else in brackets (`[1]`, `[REDACTED]`) stays literal text.

Parsing tolerates an untagged reply rather than refusing it: untagged prose is split
structurally and never guessed at. Paragraphs become beats and quoted speech — or a
dialogue-dash line — is lifted into its own beat, so a reply with no beat tags still reads as
narration and bubbles. What it does *not* get is a name plate per bubble; the faces above it
say who is in the reply. Nothing in the split infers a speaker from distance, from a speech
verb, or from who spoke last, so the renderer shows exactly what the prose says and nothing
else.

Who is in a message is derived in code from the names its prose uses — a mention scan is a safe
answer to "who is in this message" in a way it never was to "who said this line". Older
replies carry a `[cast: ...]` line that is stripped on the way in and still supplies the names
for those messages.

A third layer sits under both and touches only the *rendering*: markdown emphasis is converted
to tags first, then each run of prose is sanitised against a small tag allowlist (emphasis,
`mark`, `br`, lists, quote, code) so the model can mark up a line without being trusted with
raw HTML. Attributes are never kept: how a line looks is the speaking character's styling,
applied in CSS from their colour, voice and portrait, not something the model chooses per
beat. The splitting above never sees the tags — a `<p>` inside a beat stays inside it — and
anything outside the allowlist is escaped to text or dropped, tag with its text kept.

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

`rename_speaker` and `retire_speaker` carry a name change across a world's prose, and
`rewrite_name` / `retire_name` take them to the stored columns — because a name is the key
every `[char:Name]`, every `message.speaker` and every `scene.player` resolves by.
"""

import html
import json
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


# A model handed its tools in JSON shape sometimes writes the call out as a fenced block
# instead of in the `[set_state]` form the parser reads. Left in the prose it reaches the
# splitter as an ordinary paragraph, so every quoted value inside it becomes a speech bubble
# and the reader is handed `{"name": "set_state", ...}` in their own transcript. The fence is
# rebuilt into the tool block the parser already knows, and a bare tool-call fence that will
# not parse is dropped. Parsing cleans it, so replies stored before this fix read right too.
FENCE_EDGE = re.compile(r"(?m)^[ \t]*```[ \t]*([A-Za-z_-]*)[ \t]*$")
TOOL_FENCES = ("tool_call", "tool", "function_call", "tool_use")


def _fence_block(body):
    """A fenced block as the `[tool]` form the parser reads, or "" when it is not a call."""
    text = (body or "").strip()
    if not text.startswith("{"):
        return ""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    name = str(data.get("name") or "").strip()
    # `kind_of` answers None for a name it does not recognise, so the kind has to be read
    # out before it can be compared — `kind_of(name, {})[0]` raised TypeError on any fenced
    # JSON block that was not a tool call, taking down the whole parse of that reply.
    kind = kind_of(name, {}) if name else None
    if not kind or kind[0] != "state":
        return ""
    args = data.get("arguments")
    if not isinstance(args, (dict, list)):
        args = {}
    return "\n[" + name + "]\n" + json.dumps(args, ensure_ascii=False) + "\n"


# A model writing a line in a language other than the story's tends to print the line and then
# its own English rendering of it, italicised, right after the quote: "\u0412\u043e\u0442. \u0423\u0436\u0435 \u043b\u0443\u0447\u0448\u0435."
# *There. Better.* The prompt asks it not to and it does it anyway — every Russian line in the
# Grace & Glory transcript (14 of them) carried its gloss, in italics, on the same line. The
# app already offers the reader a translation on click, so the second copy is a duplicate that
# makes the page read like a bilingual edition nobody asked for.
#
# Italics are also how this writer marks a thought, so the strip is narrow rather than greedy:
# the quoted run has to be foreign-only, the italic run Latin-only, and the two close enough in
# length that one could be a rendering of the other. See `strip_glosses`.
FOREIGN_SCRIPT = re.compile(
    r"[\u0370-\u03ff\u0400-\u052f\u0590-\u05ff\u0600-\u06ff\u0900-\u097f"
    r"\u0e00-\u0e7f\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]"
)
LATIN_LETTER = re.compile(r"[A-Za-z]")
GLOSS_RUN = re.compile(
    r"[ \t]*(?:\*\*(?=\S)(?P<bold>[^*\n]{1,240})(?<=\S)\*\*"
    r"|(?<!\*)\*(?!\*)(?=\S)(?P<ital>[^*\n]{1,240})(?<=\S)\*"
    r"|<em>(?P<em>[^<\n]{1,240})</em>)"
)


def strip_glosses(text):
    """Cut the English gloss a model hung off its own foreign-language dialogue.

    Only the pair is touched: the spoken line stays exactly as written, the italic rendering
    after it goes, and the whitespace before it with it so the next quote sits square against
    the first. Nothing here decides who spoke or whether the line is speech — it runs before
    the cast line and the beat tags, which then see the prose as it should have been written.

    Two things keep a thought from being eaten. The quote must hold no Latin letters at all, so
    an English line followed by English italics is never a candidate; and the italic run must
    fall between 0.4 and 3 times the quote's length, which a sentence of narration after a
    short line of dialogue does not — "\u0421\u044f\u0434\u044c \u0443\u0436\u0435." *She turns away and says nothing.* survives, while every
    actual translation in the transcript is inside that band.
    """
    if not text or not FOREIGN_SCRIPT.search(text):
        return text
    out = []
    pos = 0
    for match in QUOTED.finditer(text):
        if match.start() < pos:
            continue
        quote = match.group(0)
        if not FOREIGN_SCRIPT.search(quote) or LATIN_LETTER.search(quote):
            continue
        run = GLOSS_RUN.match(text, match.end())
        if not run:
            continue
        gloss = (run.group("bold") or run.group("ital") or run.group("em") or "").strip()
        if not gloss or FOREIGN_SCRIPT.search(gloss) or not LATIN_LETTER.search(gloss):
            continue
        ratio = len(gloss) / max(len(quote) - 2, 1)
        if not 0.4 <= ratio <= 3.0:
            continue
        out.append(text[pos:match.end()])
        pos = run.end()
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)


def _unfence(text):
    """Turn a fenced tool call back into prose the parser understands, or drop it."""
    if not text or "```" not in text:
        return text
    out, pos = [], 0
    for opening in FENCE_EDGE.finditer(text):
        if opening.start() < pos:
            continue
        shut = FENCE_EDGE.search(text, opening.end())
        end = shut.start() if shut else len(text)
        stop = shut.end() if shut else len(text)
        info = (opening.group(1) or "").strip().lower()
        block = _fence_block(text[opening.end():end])
        out.append(text[pos:opening.start()])
        if block:
            out.append(block)
        elif info in TOOL_FENCES:
            out.append("")
        else:
            out.append(text[opening.start():stop])
        pos = stop
    out.append(text[pos:])
    return "".join(out)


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


# HTML comments in prose — an author-note habit some imported presets (SillyTavern character
# cards) ask the model to use: "<!-- Character Y is going to smile.-->". They are never part
# of the story. Removed before the quote-splitting so a quoted word inside a note can never
# surface as a spoken beat; an unclosed comment (mid-stream) is hidden to the end too.
COMMENT = re.compile(r"<!--.*?(?:-->|$)", re.S)


def _strip_comments(text):
    if not text or "<!--" not in text:
        return text
    return COMMENT.sub("", text)


# Public alias: prose documents (stored, seeded or continued) use the same stripper as the
# chat renderer, so a hidden author note can never surface in either surface.
strip_comments = _strip_comments


# Legacy: older replies carry a leading `[cast: ...]` line. Nothing writes one any more — who
# is in a reply is read off its prose — but stored messages still hold theirs, so it is still
# stripped on the way in, and the names it gave still stand for those older messages.
CAST_LINE = re.compile(r"[ \t]*\[[ \t]*cast[ \t]*:?[^\]\n]*\][ \t]*\n?", re.I)

MAX_CAST = 12

# Where a bubble arrives from. The renderer hangs the tail, the resting tilt and the entrance
# on this, so it is a presentation constant rather than a parsing one — but it is decided here
# because the spikes that carry a name are made here.
SIDES = ("left", "right", "top-left", "top-right", "top")

# Silhouettes for the avatar wash behind a speaking beat. Chosen by name, so the same face keeps
# the same shape and side across reloads, stream repaints and restarts. The masks themselves
# live in the stylesheet; these are only the labels it keys on.
MOTIFS = ("star", "circle", "blob", "hexagon", "heart", "diamond")


def _mix(name):
    """A small, stable, process-independent hash for a speaker name.

    DJB2 (offset 5381). The same `*33` step from a zero seed mapped this project's casts onto
    only four of the six motifs — a whole world read as blob, circle and diamond, with the
    star and hexagon never drawn. The non-zero offset mixes the opening characters too, which
    is where names differ most, so all six silhouettes show up again.
    """
    total = 5381
    for ch in name:
        total = (total * 33 + ord(ch)) & 0xFFFFFFFF
    return total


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
    return SIDES[_mix(name) % len(SIDES)]


def wash_for(name):
    """The avatar wash's silhouette and side. Stable for the life of the name.

    Returns `{"shape": "", "side": "left"}` for a beat with nobody on it — narration never
    carries a face, so it never carries a wash either. The client mirrors this calculation in
    `washFor` so a streamed beat and its server-rendered twin use the same mask.
    """
    name = (name or "").strip().lower()
    if not name:
        return {"shape": "", "side": "left"}
    total = _mix(name)
    shape = MOTIFS[total % len(MOTIFS)]
    side = "left" if (total // len(MOTIFS)) % 2 == 0 else "right"
    return {"shape": shape, "side": side}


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


# What a run *outside* the quote marks is. `None` is plain narration; `"quote"` is prose that
# is speech end to end and simply carries no marks of its own to split on; `"action"` is the
# speaker's own doing — "she breathes", "the cup goes down" — which is not said aloud.
ACTION = "action"
STILL_SPEECH = "quote"

# Inline styles are no longer accepted from the model: dialogue is styled per character by the
# stylesheet, from the speaker's colour, voice and portrait. Tags still pass through the
# allowlist below, but attributes do not reach the page.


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
    masked = MARKUP.sub(lambda m: re.sub(r"[^\n]", "\x00", m.group(0)), text)
    return COMMENT.sub(lambda m: re.sub(r"[^\n]", "\x00", m.group(0)), masked)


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


def _attrs(tag, attrs):
    """The opening tag. Attributes are never kept — the character styles the beat."""
    return f"<{tag}>"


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


def _cast_map(cast, aliases=None):
    """Lowercased speaker name or alias → canonical cast name.

    `cast` supplies the canonical names in load order. `aliases` is the optional alias →
    canonical map built from entity rows; canonical names always win a collision so a nickname
    cannot shadow somebody's real name.
    """
    out = {c.strip().lower(): c.strip() for c in cast or () if c and c.strip()}
    for alias, canonical in (aliases or {}).items():
        alias = (alias or "").strip().lower()
        canonical = (canonical or "").strip()
        if alias and canonical:
            out.setdefault(alias, canonical)
    return out


def _canonical_names(names, cast_map):
    """Map listed names through aliases, keeping order and dropping duplicates."""
    out, seen = [], set()
    for raw in names or ():
        name = (raw or "").strip()
        if not name:
            continue
        name = cast_map.get(name.lower(), name)
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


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


def _fx_for(text, quoted):
    """A presentation hint for one run, decided once so stream and save agree.

    This is the same vocabulary the beat player classifies on (shout / whisper / thought),
    moved to the server so the chat can paint it too. The rules are deliberately crude -
    caps-heavy or `!!` is a shout, a parenthetical or a trailing ellipsis is a whisper, and a
    short narration sentence with a thinking verb is a thought. Anything else is plain, and
    an empty string means the renderer adds nothing.
    """
    flat = re.sub(r"<[^>]+>", "", text or "")
    t = flat.strip()
    if not t:
        return ""
    if quoted:
        if re.fullmatch(r"\(.*\)", t):
            return "whisper"
        letters = re.sub(r"[^A-Za-z]", "", t)
        caps = re.sub(r"[^A-Z]", "", t)
        if len(letters) >= 4 and len(caps) / len(letters) >= 0.75:
            return "shout"
        if "!!" in t:
            return "shout"
        if len(t) <= 26 and re.search(r"(\u2026|\.\.\.)\s*$", t):
            return "whisper"
        return ""
    if len(t) <= 95 and re.search(
        r"\b(think|thinks|wonder|wonders|recall|recalls|remember|remembers|hope|hopes|"
        r"realise|realises|realize|realizes|decide|decides)\b",
        t,
        re.I,
    ):
        return "thought"
    return ""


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
        "fx": _fx_for(text, said),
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
            if not name:
                return None
            return ("char", cast_map.get(name.lower(), name))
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
    # Everything after the cast line is prose. The blank line that separates them is
    # formatting, not a leading break in the first beat: left in, `_inline` turned it
    # into a `<br>` that the streamed text never had, so the finished reply no longer
    # matched what had streamed and the client re-dealt the whole turn.
    return names, True, body[match.end():].lstrip("\n")


def _mentioned(body, cast_map):
    """Cast names the prose actually writes down, in cast order.

    The map carries aliases too, so "Raph" finds the entry named "Raphael Beauregard" and the
    canonical name is what gets returned. Word boundaries keep a short nickname from matching
    inside a longer word.
    """
    low = (body or "").lower()
    found, seen = [], set()
    for name_low, name in cast_map.items():
        if not name_low:
            continue
        if re.search(r"(?<!\w)" + re.escape(name_low) + r"(?!\w)", low):
            key = name.lower()
            if key not in seen:
                seen.add(key)
                found.append(name)
    return found


# Sentence openers and pronouns that are capitalised in ordinary prose and would otherwise be
# read as names by the invention scan below. Kept tight: a word here is never treated as a
# character, which is the safe direction to err.
_COMMON_WORDS = {
    "the", "a", "an", "and", "but", "so", "then", "when", "while", "after", "before",
    "there", "here", "this", "that", "these", "those", "he", "she", "they", "it",
    "his", "her", "their", "its", "him", "them", "we", "you", "yes", "no", "not",
    "still", "just", "now", "nobody", "someone", "somebody", "everyone", "everything",
    "nothing", "something", "both", "each", "every", "one", "once", "if", "as", "at",
    "on", "in", "for", "with", "by", "from", "to", "of", "or", "nor", "yet",
    "because", "though", "although", "unless", "until", "since", "where", "why", "how",
    "what", "who", "which", "whose", "without", "beside", "behind", "above", "below",
    "inside", "outside", "across", "over", "under", "toward", "towards", "against",
    "around", "between", "among", "through", "during", "within", "upon",
}


def _invented(body, cast_map, limit=4):
    """Names the prose ties to a line of speech but that are not on the cast.

    A model is allowed to bring a stranger onto the stage, and it does so by naming them
    against a quote - "Mira says" or "...", Mira said". When it also forgets the cast line
    those names used to be dropped entirely, which put the prose back under somebody already
    on the cast. Only a capitalised word directly attached to a dialogue verb is recovered, so
    a stray capital at the start of a sentence can never invent a character.
    """
    known = set(cast_map or {})
    found = []
    for m in re.finditer(r"(?<!\w)([A-Z][a-z]{2,})(?!\w)", body or ""):
        word = m.group(1)
        low = word.lower()
        if low in known or low in _COMMON_WORDS:
            continue
        if any(low == f.lower() for f in found):
            continue
        if not _says(body, m.start(), m.end()):
            continue
        found.append(word)
        if len(found) >= limit:
            break
    return found


def _derive(body, cast_map, fallback=""):
    """Who a reply is about, from who it names. The code's answer to a forgotten cast line.

    This is what used to be done per quote and guessed at. At message granularity it is safe:
    a name who only gets described is still in the message, so listing them is right rather
    than merely close. Known cast names come first; a name the prose invents against a quote
    is recovered after them, so a stranger is never silently replaced by the cast.
    """
    found = _mentioned(body, cast_map)
    for word in _invented(body, cast_map):
        if word.lower() not in {n.lower() for n in found}:
            found.append(word)
    fallback = (fallback or "").strip()
    if fallback:
        fallback = cast_map.get(fallback.lower(), fallback)
    if fallback and fallback.lower() not in {n.lower() for n in found}:
        found.append(fallback)
    return found


def prose_cast(text, cast=(), aliases=None):
    """Who a reply is about, read off the prose itself.

    Everything that used to be read off a stored cast line now comes from here: the faces
    above a message, the held-character bookkeeping. The names a reply actually writes down,
    plus any walk-on it names against a line of speech. A legacy `[cast: ...]` line, if one is
    still stored on the message, is ignored here — those messages keep using the line for
    their own faces through `take_cast`/`parse`.
    """
    body = _strip_comments(_decode((text or "").replace("\r\n", "\n")))
    return _derive(body, _cast_map(cast, aliases))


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


def _char_beats(name, body, out, asleep=False, action=True):
    """One `[char:Name]` run as beats, a quoted line and the prose around it each on its own.

    The tag names the speaker for the whole run, so prose on either side of a quote stays
    theirs: `She says: "Nah!"` becomes two beats — the lead-in, then the spoken line — and
    `"Nah!" they say.` keeps the tail under the same name instead of dropping it to the
    narrator. Every piece is its own beat, so dialogue always lands on its own line.

    `action` is the same switch `_segment` takes: for a character beat the unquoted prose is
    their own doing (an aside), and a typed character turn keeps that even with no quote in
    it. A default beat written without quotes anywhere is speech throughout instead.
    """
    before = len(out)
    for paragraph in PARAGRAPH.split(body):
        if not paragraph.strip():
            continue
        pos = 0
        for start, end, kind in _spans(paragraph):
            if kind != "quote":
                continue
            chunk = paragraph[pos:start]
            if chunk.strip():
                out.append(
                    _segment("char", name, chunk.strip(), spoken=True, action=action,
                             asleep=asleep)
                )
            out.append(
                _segment("char", name, paragraph[start:end], spoken=True, action=action,
                         asleep=asleep)
            )
            pos = end
        rest = paragraph[pos:]
        if rest.strip():
            out.append(
                _segment("char", name, rest.strip(), spoken=True, action=action, asleep=asleep)
            )
    if len(out) == before:
        out.append(
            _segment("char", name, body.strip("\n"), spoken=True, action=action, asleep=asleep)
        )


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


def parse(text, cast=(), fallback="", aliases=None):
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
    text = _unfence(text)
    text = _strip_comments(text)
    text = strip_glosses(text)
    cast_map = _cast_map(cast, aliases)
    names, found, text = take_cast(text)
    names = _canonical_names(names, cast_map)
    text = label_tags(text, cast_map)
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

    out = []
    for segment in _tagged_segments(text, cast_map):
        body = segment["text"]
        if not body.strip() and segment["speaker"] != "char":
            continue
        if segment["speaker"] == "state":
            # A tool block the model wrote into the prose instead of calling the tool is
            # bookkeeping, not story: the state update is already applied by the tool call,
            # and painting the raw JSON in a chat bubble is noise. Dropped here so every
            # renderer (server template, live stream, beat player, prose) agrees.
            continue
        if segment["speaker"] == "char":
            # A beat tag belongs to its own paragraph. Everything after the next blank line is
            # narration again, not the character's: the model is only asked to name dialogue, so
            # untagged prose that follows a spoken line has to read as the narrator's and must
            # not be carried into the speech beat above it. Before this split, an untagged
            # paragraph after `[char:Name]` was absorbed into that character's beat — which is
            # the mislabelling the dialogue-only rule is meant to end.
            tag = (segment.get("tag") or "").lower()
            parts = PARAGRAPH.split(body.strip("\n"), maxsplit=1)
            _char_beats(
                segment["name"], parts[0].strip("\n"), out,
                asleep=tag.startswith("[asleep"),
            )
            if len(parts) > 1 and parts[1].strip():
                _prose_beats(parts[1], out)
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


def parse_message(text, cast=(), default="", aliases=None, player=False):
    """Whole-message attribution when default is set, otherwise normal parsing.

    A message the player typed while playing a character is theirs throughout, so the cast line
    is that one name and every beat is theirs — a quote does not make it somebody else's.

    `player` marks a message the writer typed. A player turn is never attributed to another
    character and never assumed to be spoken dialogue:

      * Playing a character: the message belongs to that character only. Only words the
        player wrapped in quotation marks are speech; the rest is their character's inner
        thought, action or narration (an aside, not a bubble). A line with no quote marks is
        no longer treated as something said aloud.
      * Guiding: the message is the writer's own narration/direction. It gets no cast, no
        character beat and no quote splitting — no matter whose name it mentions — so the UI
        cannot present the guide's words as another character's dialogue.

    Assistant replies (no `player`) keep the old attribution: their cast line is derived from
    who the prose names and quoted runs are speech.
    """
    default = (default or "").strip()
    body = _decode((text or "").replace("\r\n", "\n"))
    body = _unfence(body)
    body = _strip_comments(body)
    if player and not default:
        _, _, body = take_cast(body)
        body = body.strip("\n")
        if not body.strip():
            return []
        seg = _segment("narrator", "", body)
        piece = _piece(body, plain=None)
        seg["parts"] = [piece]
        seg["text"] = piece["text"]
        seg["html"] = piece["html"]
        seg["spoken"] = False
        seg["cast"] = []
        seg["side"] = side_for("")
        return [seg]
    if default:
        default = _cast_map(cast, aliases).get(default.lower(), default)
        _, _, body = take_cast(body)
        body = body.strip("\n")
        if not body.strip():
            return []
        # A spoken line and the prose around it are separate beats under the same name, so
        # dialogue sits on its own line and the lead-in and tail stay theirs rather than
        # falling back to the narrator. The action switch is the old whole-beat rule split per
        # piece: the player's unquoted prose is their own doing, an assistant beat with quotes
        # keeps the same, and a default beat with no quotes anywhere is speech throughout.
        action = True if player else bool(QUOTED.search(_mask_tags(body)))
        out = []
        _char_beats(default, body, out, action=action)
        for seg in out:
            seg["cast"] = [default]
            seg["side"] = side_for(default)
        return out
    return parse(text, cast, default, aliases)


_TAG_STRIP = re.compile(r"<[^>]+>")

# A stored tool block ([set_state] followed by its JSON) is bookkeeping, not prose. The same
# list drives the beat parser (STATE_TAGS) so a new tool is stripped everywhere at once.
_TOOL_BLOCK = re.compile(
    r"\[(?:%s)\]\s*(?:\{[^{}]*\})?" % "|".join(sorted(STATE_TAGS)), re.IGNORECASE
)
# Chat beat tags — [char:Name], [asleep:Name], [guide] — are markup a plain document does not
# carry. The prose around them already says who spoke ("my mother says"), so dropping the tag
# leaves the fiction reading continuously.
_SPEAK_TAG = re.compile(
    r"\[(?:char|npc|speaker|asleep|guide|narrator)\s*(?::[^\[\]\n]{1,60})?\]",
    re.IGNORECASE,
)


def plain_prose(text, keep_comments=False):
    """A stored message as plain prose: cast line, beat tags, styling and tool blocks gone.

    The stored reply is already prose — paragraph breaks, quotation marks and the author's own
    wording are all there. What it also carries is presentation: the leading cast line,
    `[char:Name]` / `[guide]` beat tags, `<font>` styling and `[set_state]` tool blocks. Those
    are stripped and everything else is kept as written. Shared by the prose editor (which
    seeds its document with it) and by the prompt, which carries neighbouring scenes as full
    prose where the window allows it.
    """
    body = html.unescape(text or "").replace("\r\n", "\n")
    _, _, body = take_cast(body)
    # Hidden author notes (`<!-- ... -->`) are the writer's own plans, kept in the stored
    # transcript but never shown. `keep_comments` is for the prose document, which holds the
    # notes itself (hidden on screen); everywhere else they are stripped.
    notes = []
    if keep_comments:
        def hold(match):
            notes.append(match.group(0))
            return "\x00%d\x00" % (len(notes) - 1)
        body = COMMENT.sub(hold, body)
    else:
        body = _strip_comments(body)
    body = _TOOL_BLOCK.sub("", body)
    body = _SPEAK_TAG.sub("", body)
    body = _TAG_STRIP.sub("", body)
    body = "\n".join(" ".join(line.split()) for line in body.split("\n"))
    if notes:
        body = re.sub(r"\x00(\d+)\x00", lambda m: notes[int(m.group(1))], body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def strip_tools(text):
    """Prose with stored tool blocks (`[set_state]` + JSON, and friends) removed.

    Used on the transcript handed back to the model: the block was already applied as a tool
    call, and feeding it back taught the model to write the JSON into the prose instead of
    calling the tool again. Only the block goes; the prose around it is untouched.
    """
    if not text:
        return text
    body = _TOOL_BLOCK.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def as_passage(text, cast=(), aliases=None):
    """A stored message as plain prose, ready to re-extract world entries from.

    Speaker tags become a plain `Name:` label so the extractor can still tell who is talking,
    markup is flattened back to text, and tool blocks (`[set_state]` and the rest) are dropped
    entirely: their JSON is scene bookkeeping, not prose, and fed to an extractor it comes
    back as gibberish entries. A message with nothing but tool blocks yields "".
    """
    out = []
    for segment in parse_message(text, cast, "", aliases):
        if (segment.get("speaker") or "") == "state":
            continue
        body = _TAG_STRIP.sub(" ", segment.get("text") or "")
        body = html.unescape(body)
        body = " ".join(body.split())
        if not body:
            continue
        name = (segment.get("name") or "").strip()
        out.append(f"{name}: {body}" if name else body)
    return "\n\n".join(out)


# ------------------------------------------------------------- beat auto-tagging

# How fiction ties a line to its speaker. Used by the auto-tagger below, so the list is the
# verbs that actually carry dialogue in prose rather than every verb of utterance in English.
_SPEECH_VERBS = {
    "say", "says", "said", "ask", "asks", "asked", "answer", "answers", "answered",
    "reply", "replies", "replied", "whisper", "whispers", "whispered", "murmur", "murmurs",
    "murmured", "mutter", "mutters", "muttered", "mumble", "mumbles", "mumbled",
    "drawl", "drawls", "drawled", "breathe", "breathes", "breathed", "add", "adds", "added",
    "cry", "cries", "cried", "call", "calls", "called", "snap", "snaps", "snapped",
    "hiss", "hisses", "hissed", "shout", "shouts", "shouted", "tell", "tells", "told",
    "begin", "begins", "began", "continue", "continues", "continued", "finish", "finishes",
    "finished", "laugh", "laughs", "laughed", "sigh", "sighs", "sighed", "groan", "groans",
    "groaned", "grunt", "grunts", "grunted", "offer", "offers", "offered", "admit", "admits",
    "admitted", "agree", "agrees", "agreed", "protest", "protests", "protested",
    "correct", "corrects", "corrected", "insist", "insists", "insisted", "repeat", "repeats",
    "repeated", "echo", "echoes", "echoed", "purr", "purrs", "purred", "growl", "growls",
    "growled", "yell", "yells", "yelled", "scream", "screams", "screamed",
}

# A sentence ends at terminal punctuation and the space after it. Text runs are cut here so a
# paragraph that changes subject between sentences can be tagged per subject instead of all
# under the name it opened with.
_SENTENCE_BREAK = re.compile(r"[.!?…]+[\"'”’)\]]*\s+")


def _name_tokens(cast_map):
    """Every spelling a reply may use for someone on the cast, longest first.

    Full names and stored aliases map directly. A multi-word canonical name also answers to
    each of its words on its own, because prose writes "Marilyn" where the cast line says
    "Marilyn NiceSight" — but only where the word is unambiguous: a word two people could
    both claim is dropped rather than guessed between them, unless it is a name somebody is
    actually called.
    """
    tokens = {}
    for low, canonical in cast_map.items():
        if low:
            tokens[low] = canonical
    ambiguous = set()
    for low, canonical in cast_map.items():
        for word in re.split(r"[^a-z0-9]+", low):
            if len(word) < 3:
                continue
            seen = tokens.get(word)
            if seen is not None and seen != canonical:
                ambiguous.add(word)
            else:
                tokens.setdefault(word, canonical)
    for word in ambiguous:
        if word not in cast_map:
            tokens.pop(word, None)
    return sorted(tokens.items(), key=lambda kv: (-len(kv[0]), kv[0]))


def _mention_re(tokens):
    if not tokens:
        return None
    return re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(tok) for tok, _ in tokens) + r")(?!\w)",
        re.IGNORECASE,
    )


def _mentions(text, tokens, regex):
    """(start, end, canonical) for every cast name written in the prose, in order."""
    if not regex or not text:
        return []
    by_low = {tok: canonical for tok, canonical in tokens}
    out = []
    for match in regex.finditer(text):
        name = by_low.get(match.group(0).lower())
        if name:
            out.append((match.start(), match.end(), name))
    return out


def mention_counts(text, cast, aliases=None):
    """How often each cast member is named in a message, canonical name -> count.

    Word-boundary matching keeps a short nickname ("Al") from counting inside every word, and
    the cast map folds aliases onto the canonical name so one person's several spellings add
    up rather than competing. Used to put the characters a scene is actually about at the front
    of the voice picker, right after the Guide.
    """
    cast_map = _cast_map(cast, aliases)
    tokens = _name_tokens(cast_map)
    regex = _mention_re(tokens)
    counts = {}
    for _start, _end, canonical in _mentions(text, tokens, regex):
        counts[canonical] = counts.get(canonical, 0) + 1
    return counts


def _says(text, start, end):
    """Does the prose tie this name to a line of speech?

    Covers "Indica says", "Indica drawls it", "Marilyn's voice" and the inverted "said Indica".
    A name that merely appears ("Indica gets up") answers False, so the tagger falls back on
    the paragraph's subject instead of mistaking motion for dialogue.
    """
    after = text[end:end + 64]
    if re.match(r"(?i)^\s*['’]s\s+voice\b", after):
        return True
    m = re.match(r"(?i)^\s*(?:[,;:—–-]\s*)?([a-z]+)\b", after)
    if m and m.group(1).lower() in _SPEECH_VERBS:
        return True
    before = text[max(0, start - 40):start]
    m2 = re.search(r"(?i)\b([a-z]+)\s*[.,]?\s*$", before)
    if m2 and m2.group(1).lower() in _SPEECH_VERBS:
        return True
    return False


def _text_runs(text):
    """A stretch of narration cut into sentences, so each can be attributed on its own."""
    out = []
    pos = 0
    for match in _SENTENCE_BREAK.finditer(text):
        piece = text[pos:match.end()]
        if piece.strip():
            out.append({"kind": "text", "text": piece})
        pos = match.end()
    rest = text[pos:]
    if rest.strip():
        out.append({"kind": "text", "text": rest})
    return out


def _split_runs(paragraph, spans):
    """The paragraph cut into narration sentences and quote runs, in order."""
    runs = []

    def add_text(chunk):
        if chunk.strip():
            runs.extend(_text_runs(chunk))

    pos = 0
    for start, end, kind in spans:
        if start > pos:
            add_text(paragraph[pos:start])
        if end > start:
            runs.append({"kind": kind, "text": paragraph[start:end]})
        pos = end
    if pos < len(paragraph):
        add_text(paragraph[pos:])
    return runs


def _run_speaker(runs, i, tokens, regex, prev, state):
    """Who owns this run: a dialogue verb, then the first name written in it, then the run
    before it in the same paragraph, then whoever spoke last."""
    run = runs[i]
    text = run["text"]

    if run["kind"] == "text":
        found = _mentions(text, tokens, regex)
        for start, end, name in found:
            if _says(text, start, end):
                return name
        if found:
            return found[0][2]
        return prev or ""

    # A quote or a dash line: a name inside it is usually somebody being spoken to, so only
    # the prose around it is trusted. A dash line carries its own attribution sometimes.
    if run["kind"] == "dash":
        for start, end, name in _mentions(text, tokens, regex):
            if _says(text, start, end):
                return name

    # A line of dialogue is usually introduced by the clause just before it — "Wren says" — and
    # only sometimes by the clause after. The introducing clause is checked first, so
    # `Wren says "Quiet," and Toby answers "Make me."` credits the first line to Wren instead of
    # reading "Toby answers" across the quote mark and giving it to the wrong speaker.
    before = runs[i - 1] if i > 0 else None
    if before and before["kind"] == "text":
        for start, end, name in _mentions(before["text"], tokens, regex):
            if _says(before["text"], start, end):
                return name

    nxt = runs[i + 1] if i + 1 < len(runs) else None
    if nxt and nxt["kind"] == "text":
        for start, end, name in _mentions(nxt["text"], tokens, regex):
            if _says(nxt["text"], start, end):
                return name
    if prev:
        return prev
    return state.get("last", "")


def _paragraph_tagged(paragraph, cast_map):
    for match in TAG.finditer(paragraph):
        inner = match.group(0).strip()[1:-1]
        if kind_of(inner, cast_map) is not None:
            return True
    return False


def _tag_paragraph(paragraph, cast_map, tokens, regex, state):
    if _paragraph_tagged(paragraph, cast_map):
        # A tagged paragraph still tells the tagger who was last on stage.
        for match in TAG.finditer(paragraph):
            kind = kind_of(match.group(0).strip()[1:-1], cast_map)
            if kind and kind[0] == "char" and kind[1]:
                state["last"] = kind[1]
        return paragraph

    runs = _split_runs(paragraph, _spans(paragraph))
    if not runs:
        return paragraph

    pieces = []
    tagged = 0
    prev = ""
    for i, run in enumerate(runs):
        who = _run_speaker(runs, i, tokens, regex, prev, state)
        if who:
            prev = who
            state["last"] = who
        text = run["text"]
        # Only dialogue carries a tag. Narration, action and description stay plain: asking the
        # model to name every beat made it mislabel its own prose, and the renderer never needed
        # the name on a run that was not spoken — an untagged run already reads as narration
        # under the message's cast line. The tag goes in front of the line it opens, inside the
        # paragraph, so the prose keeps the shape it was written in instead of being cut into a
        # separate paragraph per tag.
        if who and run["kind"] in ("quote", "dash"):
            if run["kind"] == "dash":
                text = DASH_LEAD.sub("", text)
            pieces.append(f"[char:{who}]\n{text.lstrip()}")
            tagged += 1
        else:
            pieces.append(text)
    if not tagged:
        return paragraph
    return "".join(pieces).strip("\n") or paragraph


# A speaker label written the way a novel sets it — `Mira: "Get back."` on its own line — is
# the same claim as `[char:Mira]` and the imported presets ("Raph: \"Mhm!\"") teach the model to
# write it that way. Read as a beat tag so the speaker and the bubble are right whichever
# spelling the model reached for. Only a name the world already knows, only at the start of a
# line, and only when a quote follows: a `Location: "..."` or a stray capital is left alone.
LABEL_TAG = re.compile(
    r"(?m)^[ \t]*([A-Z][A-Za-z'\-]*(?: [A-Z][A-Za-z'\-]*){0,3})[ \t]*:[ \t]*(?=[“\"«])"
)


def label_tags(body, cast_map):
    """Rewrite line-start `Name: \"...\"` labels into `[char:Name]` beat tags."""
    if not body or ":" not in body:
        return body

    def swap(match):
        name = cast_map.get(match.group(1).strip().lower())
        if not name:
            return match.group(0)
        return f"[char:{name}]\n"

    return LABEL_TAG.sub(swap, body)


def _tag_body(body, cast_map):
    """Write dialogue tags into an untagged reply body, leaving tagged paragraphs alone.

    Only quoted runs and dialogue-dash lines are tagged. Narration, action and description
    stay plain: a tag on every beat is what the model got wrong, and the renderer never
    needed it on a run that was not spoken.
    """
    tokens = _name_tokens(cast_map)
    regex = _mention_re(tokens)
    if not regex:
        return body
    pieces = re.split(r"(\n[ \t]*\n)", body)
    state = {"last": ""}
    out = []
    for i, piece in enumerate(pieces):
        if i % 2 == 1 or not piece.strip():
            out.append(piece)
            continue
        out.append(_tag_paragraph(piece, cast_map, tokens, regex, state))
    return "".join(out)


def normalize_reply(text: str, cast=(), aliases=None) -> str:
    """Tag the reply's beats before it is stored.

    Beats the model left untagged are tagged in code by `_tag_body`, so the stored reply always
    carries the per-beat attribution the renderer and the beat player need — that is a
    guarantee rather than a request to the model. A reply that already carries its tags keeps
    them exactly as written.

    No cast line is written. A legacy one at the top of an older reply is stripped on the way
    through; who is in the reply is read from its prose, which is the only thing the model
    writes anyway.
    """
    body = (text or "").replace("\r\n", "\n").lstrip("\n")
    body = _unfence(body)
    body = strip_glosses(body)
    if not body.strip():
        return body

    names, found, body = take_cast(body)
    cast_map = _cast_map(cast, aliases)
    if not found:
        names = _derive(_strip_comments(body), cast_map)
    label_map = _cast_map(list(cast or ()) + list(names), aliases)
    body = label_tags(body, label_map)
    body = _tag_body(body, label_map)
    return body.strip("\n")


def tag_stream(text, cast=(), aliases=None):
    """Write beat tags into a partial reply.

    The chat job publishes finished paragraphs into the message row while the turn is still
    running, and the live transcript parses that row. Tagging here means the streamed view has
    the same named beats as the stored reply. A legacy cast line at the top of an older reply
    is left off, as it is on store.
    """
    body = (text or "").replace("\r\n", "\n").lstrip("\n")
    body = strip_glosses(body)
    if not body.strip():
        return body
    _names, _found, rest = take_cast(body)
    label_map = _cast_map(cast, aliases)
    return _tag_body(label_tags(rest.strip("\n"), label_map), label_map)


def _retag(text, cast_map, build):
    """Rewrite the recognised tags of the names in `cast_map`, leaving everything else alone.

    State, narrator and cast tags are skipped: a tool block is not a person, `[guide]` is
    already the right word, and a legacy cast line is not a person's tag.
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
    """Rewrite one character's tags to their new name.

    A name is the key every tag, every `message.speaker` and every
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
    _, _, text = take_cast(text)
    return text


def retire_speaker(text, name):
    """Turn one deleted character's tagged beats into narration.

    Their lines keep their words and lose only the name, which is the honest result: the prose
    stays, and the beat renders as somebody being described or quoted rather than as a
    character who is no longer anywhere.
    """
    name = (name or "").strip()
    if not text or not name:
        return text

    text = _retag(text, {name.lower(): name}, lambda inner: "[guide]")
    _, _, text = take_cast(text)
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
