"""Per-kind entity schema: which fields a kind has, and what each field is for.

Hardcoded rather than data-driven. The editor, the extractor, the lookup, the merge rules and
the image prompt all have to know a field's *shape* — a single line or a paragraph, does it
reach the prompt or only the picture — and a `field` table would only move that knowledge
somewhere it cannot be checked at import time or typed in the template.

Every kind has a NAME and KEYWORDS outside this table. What differs is the body: an NPC is
looked at, a rule is read. So each field carries a `use`:

  * "prompt" — carried into the prompt whenever the entity is in the cast, and when the
    lookup returns it.
  * "brief"  — a one-line hint carried into the prompt, but only from the lookup. It is
    support, not the subject, so it never pads the cast block.
  * "body"   — the kind's own main text. Only lore and rule have one.
  * "hidden" — never reaches the prompt on its own. Secrets, notes.

`pick` marks what an image prompt may read. That is the whole reason `look` exists, and the
reason personality must stay out of it: a picture of a guarded, funny person is still a
picture of a person.

Anything not listed for a kind is simply not stored for it, so a location cannot grow a
`personality` by accident.

**No import of db here.** db imports this module at its own top, before it has defined KINDS,
so `from .db import KINDS` would land on a half-built module. Nothing below needs it: unknown
kinds fall back to lore on their own. The kind/field agreement is asserted in db.init_db,
which runs once the cycle is long done.
"""

import re

TEXT = "text"
PARA = "para"
DATE = "date"

PROMPT = "prompt"
BRIEF = "brief"
BODY = "body"
HIDDEN = "hidden"

FIELD_SPEC = {
    "npc": (
        ("look", "Look", TEXT, PROMPT, True,
         "Build, face, hair, dress and bearing — what a picture of them would show."),
        ("personality", "Personality", PARA, PROMPT, False,
         "How they behave, what they want from a scene, and how they push."),
        ("gender", "Gender", TEXT, PROMPT, True,
         "Optional. How they should be described and drawn — woman, man, non-binary. Left "
         "blank, it is read from the pronouns already used in their look and voice. A gender "
         "that changed over time is written here too: 'man until 2019, woman since'."),
        ("born", "Date Born", DATE, PROMPT, False,
         "Optional. When set, the age a character has in a scene is worked out from that "
         "scene's own date and stated in the prompt, so a jump between years cannot leave "
         "them the wrong age. Pick the day from the calendar; the date is kept as YYYY-MM-DD."),
        ("voice", "Voice", TEXT, PROMPT, False,
         "How they speak: register, rhythm, favourite turns of phrase."),
        ("facts", "Facts", PARA, PROMPT, False,
         "Settled facts about them, one per line — answered in the wait quiz or written "
         "by hand. Stated in the prompt on every turn."),
        ("wants", "Wants", PARA, BRIEF, False,
         "What they are driving at, and what they will trade for it."),
        ("secrets", "Secrets", PARA, HIDDEN, False,
         "What they are hiding. Kept out of the prompt unless fetched."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Anything that does not fit above."),
    ),
    "location": (
        ("look", "Look", TEXT, PROMPT, True,
         "What is seen on arrival: architecture, ground, light, weather."),
        ("mood", "Mood", TEXT, PROMPT, False,
         "The feeling the place gives off, in a few words."),
        ("features", "Features", PARA, PROMPT, False,
         "Notable fixtures, hazards, and the ways in and out."),
        ("secrets", "Secrets", PARA, HIDDEN, False,
         "What is not obvious from standing in it."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Administrative detail that does not fit above."),
    ),
    "faction": (
        ("look", "Look", TEXT, PROMPT, True,
         "Colours, dress, heraldry, architecture, the marks they leave."),
        ("goal", "Goal", PARA, PROMPT, False,
         "What the faction is for and what it is after."),
        ("members", "Members", PARA, PROMPT, False,
         "Named people, ranks, and how it is actually structured."),
        ("secrets", "Secrets", PARA, HIDDEN, False,
         "What members are not told."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Anything that does not fit above."),
    ),
    "item": (
        ("look", "Look", TEXT, PROMPT, True,
         "Material, make, size, wear and finish."),
        ("function", "Function", PARA, PROMPT, False,
         "What it does and how it is used."),
        ("history", "History", PARA, PROMPT, False,
         "Where it came from and who has carried it."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Anything that does not fit above."),
    ),
    "lore": (
        ("content", "Content", PARA, BODY, False,
         "The fact itself, stated plainly enough to be read on its own."),
        ("hooks", "Hooks", PARA, BRIEF, False,
         "What this fact sets up, threatens or explains."),
    ),
    "rule": (
        ("content", "Rule", PARA, BODY, False,
         "The rule, stated plainly."),
        ("exception", "Exception", PARA, BRIEF, False,
         "How it can be bent, and at what price."),
    ),
}

# The columns the entity table needs, unioned across every kind. db.py creates these; nothing
# else should guess at them.
ALL_KEYS = tuple(dict.fromkeys(key for spec_row in FIELD_SPEC.values() for key, *_ in spec_row))

# Fields a model must never invent. A made-up birth date is worse than none: every later age
# would then be confidently wrong, and nothing in the prompt would say so. Kept out of the
# extraction schema, the splitter and the wand; still stored, rendered and editable by hand.
NOT_EXTRACTED = ("born", "facts")

# --------------------------------------------------------------------------- dates

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_ISO = re.compile(r"(?<!\d)([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})(?!\d)")
_DMY = re.compile(r"(?<!\d)([0-9]{1,2})(?:st|nd|rd|th)?[ ,]+([A-Za-z]+)\.?,? +([0-9]{4})(?!\d)")
_MDY = re.compile(r"([A-Za-z]+)\.? +([0-9]{1,2})(?:st|nd|rd|th)?,? +([0-9]{4})(?!\d)")
_MY = re.compile(r"([A-Za-z]+)\.?,? +([0-9]{4})(?!\d)")
# A bare four-digit token is a last resort, so it has to look like a year: not a fragment
# of a longer number (a phone number or id) and inside a range a date can plausibly fall in.
# Without this, prose like "call 5555" parsed as a year and sorted a scene to the far end.
_YEAR = re.compile(r"(?<!\d)([0-9]{4})(?!\d)")
_MIN_YEAR = 1000
_MAX_YEAR = 3999
_MDAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _leap(year):
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _safe(year, month, day):
    """A plausible (year, month, day) with the unknown pieces left None.

    A year outside `_MIN_YEAR`–`_MAX_YEAR` is refused rather than stored: a bare
    four-digit token picked out of prose is far more often an id, a room number or a price
    than a year, and accepting it sorted scenes and ages by nonsense.
    """
    if not (_MIN_YEAR <= year <= _MAX_YEAR):
        return None
    if month is not None and not (1 <= month <= 12):
        month = None
    if month is None:
        day = None
    elif day is not None:
        last = 28 if (month == 2 and not _leap(year)) else _MDAYS[month - 1]
        day = None if day < 1 else min(day, last)
    return (year, month, day)


def date_parts(text):
    """Best-effort (year, month, day) from free text; missing pieces are None.

    Scene dates reach here in several shapes - `2026-12-25` from a suggestion,
    `Friday, December 25, 2026` as prose the model wrote - and a birth date may be only a
    year. Each shape is tried in turn and anything unreadable returns None, which callers
    treat as "no age to state" rather than raising.
    """
    s = str(text or "").strip()
    if not s:
        return None
    m = _ISO.search(s)
    if m:
        return _safe(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = _DMY.search(s)
    if m and m.group(2).lower() in MONTHS:
        return _safe(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
    m = _MDY.search(s)
    if m and m.group(1).lower() in MONTHS:
        return _safe(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))
    m = _MY.search(s)
    if m and m.group(1).lower() in MONTHS:
        return _safe(int(m.group(2)), MONTHS[m.group(1).lower()], None)
    m = _YEAR.search(s)
    if m:
        return _safe(int(m.group(1)), None, None)
    return None


def age_on(born_text, when_text):
    """(years, approximate) for a birth date on the day a scene is set, or None.

    `approximate` is true when either side is short of a full date - a bare year, or a month
    without a day - because the birthday cannot be checked against the scene's own date.
    """
    born = date_parts(born_text)
    when = date_parts(when_text)
    if not born or not when:
        return None
    by, bm, bd = born
    wy, wm, wd = when
    years = wy - by
    exact = bool(bm and bd and wm and wd)
    if exact:
        if (wm, wd) < (bm, bd):
            years -= 1
    elif bm and wm and wm < bm:
        years -= 1
    return years, not exact


def age_line(entity, when_text):
    """The computed age as a prompt line, or empty when there is nothing safe to say."""
    born = str(entity.get("born") or "").strip()
    when = str(when_text or "").strip()
    if not born or not when:
        return ""
    found = age_on(born, when)
    if found is None:
        return ""
    years, approximate = found
    if years < 0:
        return (f"Age: not yet born in this scene (born {born}; scene set {when}) - they "
                "cannot appear or act here.")
    if years > 150:
        return ""
    counted = ("about " if approximate else "") + str(years)
    return (f"Age: {counted} in this scene (born {born}; scene set {when}). "
            "Their age follows the date - keep to it.")


def iso_date(text):
    """YYYY-MM-DD when text is a full date, else ''.

    The editor's calendar control is the browser's own <input type="date">, which only
    understands a full ISO day. A partial value ("1984", "March 1984") is not something it
    can hold, so the editor keeps that as text rather than letting the calendar blank it.
    """
    parts = date_parts(text)
    if not parts or not parts[1] or not parts[2]:
        return ""
    year, month, day = parts
    return f"{year:04d}-{month:02d}-{day:02d}"


# ------------------------------------------------------------------------ gender

# Words a gender field may use for the person. Longest first, so "trans woman" is matched
# before "woman" and "woman" before "man".
_GENDER_WORDS = (
    "trans woman", "trans man", "trans female", "trans male", "transwoman", "transman",
    "non-binary", "non binary", "nonbinary", "agender", "genderfluid", "gender fluid",
    "demigirl", "demiboy", "androgynous", "intersex", "woman", "man", "female", "male",
    "girl", "boy",
)
# Whole words only. Without the boundaries the alternation matched "man" inside
# "human", "romantic" or "manage" and turned those fields into "Gender: man".
_GENDER_RE = re.compile(
    r"(?<![a-z])("
    + "|".join(re.escape(word) for word in sorted(_GENDER_WORDS, key=len, reverse=True))
    + r")(?![a-z])"
)
_PRONOUN_WORDS = (
    ("she/her", ("she", "her", "hers", "herself")),
    ("he/him", ("he", "him", "his", "himself")),
    ("they/them", ("they", "them", "theirs", "themself", "themselves")),
)
_GENDER_PRONOUNS = {
    "woman": "she/her", "girl": "she/her", "female": "she/her",
    "trans woman": "she/her", "trans female": "she/her", "transwoman": "she/her",
    "man": "he/him", "boy": "he/him", "male": "he/him",
    "trans man": "he/him", "trans male": "he/him", "transman": "he/him",
    "non-binary": "they/them", "nonbinary": "they/them", "non binary": "they/them",
    "agender": "they/them", "genderfluid": "they/them", "gender fluid": "they/them",
}
# A pronoun set typed into the gender field, however it is spaced or capitalised.
_PRONOUN_SET_RE = re.compile(
    r"(?<!\w)(she|he|they)\s*/\s*(her|him|them)(?!\w)", re.I
)
# What a bare pronoun set settles, when no gender word is stored.
_PRONOUN_GENDER = {"she/her": "woman", "he/him": "man"}
_BEFORE_WORDS = ("until", "before", "till", "formerly", "used to be", "was ", "were ")
_AFTER_WORDS = ("since", "from", "now", "after", "as of", "currently")


def _date_lt(left, right):
    """Whether partial date `left` falls before `right`, comparing only the shared pieces."""
    for a, b in zip(left, right):
        if a is None or b is None:
            continue
        if a != b:
            return a < b
    return False


def _gender_note(text):
    """Read a gender field into {"now", "before", "change", "when"}.

    A plain word ("woman") has no history. A time-based note — "man until 2019, woman since"
    or "woman (was a man until March 2019)" — names the change: `before` is what they were
    until that date, `now` what they have been since, and `change` keeps the clause it was
    written in so the prompt can say it in their own words.
    """
    raw = str(text or "").strip()
    if not raw:
        return {"now": "", "before": "", "change": "", "when": None}
    now = before = change = ""
    when = None
    # Split the original text, not a lowercased copy: `change` is quoted back in the prompt
    # and the words the model wrote ("March 2019") should keep their own casing.
    for clause in (piece.strip() for piece in re.split(r"[,;()[\]|/]+", raw)):
        low = clause.lower()
        if not low:
            continue
        found = _GENDER_RE.search(low)
        word = found.group(0) if found else ""
        parts = date_parts(clause)
        was = any(token in low for token in _BEFORE_WORDS)
        became = any(token in low for token in _AFTER_WORDS)
        if was and word:
            before = before or word
        if became and word:
            now = word
        if parts and word and (was or became) and when is None:
            when, change = parts, clause
        if word and not was and not became and not now:
            now = word
    return {"now": now, "before": before, "change": change, "when": when}


def pronouns_of(entity):
    """The pronouns this entry's own prose uses for them, or '' when it is unclear.

    There is no pronoun field: a record already describes its person in third person — "she
    keeps her hands..." in look, voice or personality — so the words are right there to read.
    One set has to stand clearly ahead of the others; prose that mixes them says nothing safe.
    """
    text = " ".join(
        str(entity.get(key) or "")
        for key in ("look", "personality", "voice", "facts", "wants", "secrets", "content")
    ).lower()
    words = re.findall(r"[a-z]+", text)
    counts = {
        label: sum(1 for word in words if word in stems)
        for label, stems in _PRONOUN_WORDS
    }
    ordered = sorted(counts.items(), key=lambda pair: pair[1], reverse=True)
    if not ordered or ordered[0][1] == 0:
        return ""
    if len(ordered) > 1 and ordered[1][1] == ordered[0][1]:
        return ""
    return ordered[0][0]


def _pronoun_set(text):
    """A pronoun set written out in text ("she/her", "they / them"), normalised, or ''.

    The gender field's own help text talks about pronouns, so people do type a set there
    rather than a word. `_gender_note` splits on slashes and only looks for gender words, so
    without this a field holding just "she/her" produced no gender line at all. Returns one
    of the labels in `_PRONOUN_WORDS` when the two halves match a known set — and nothing
    when the field names more than one set, which says nothing safe to draw by.
    """
    found = {
        f"{match.group(1).lower()}/{match.group(2).lower()}"
        for match in _PRONOUN_SET_RE.finditer(str(text or ""))
    }
    if len(found) != 1:
        return ""
    label = found.pop()
    return label if any(label == known for known, _stems in _PRONOUN_WORDS) else ""


def gender_state(entity, as_of=""):
    """(word, pronouns, line) for an entry on a scene date.

    `word` is the gender to describe and draw on that date — "woman", "man", "non-binary" —
    resolved through a time-based note when the record carries one, so a scene set before the
    change does not put the present back into the past. `pronouns` comes from the gender word
    when it settles them, else from a pronoun set typed into the gender field, else from the
    pronouns the entry's own prose already uses. `line` is ready for the prompt or the image
    brief, and empty when the record says nothing.
    """
    note = _gender_note(entity.get("gender"))
    word = note["now"]
    own = _pronoun_set(entity.get("gender"))
    if not word:
        word = _PRONOUN_GENDER.get(own or pronouns_of(entity), "")
    pronouns = _GENDER_PRONOUNS.get(word, "") or own or pronouns_of(entity)
    line = ""
    if note["now"] and note["before"] and note["when"] is not None:
        seen = date_parts(as_of)
        if seen and _date_lt(seen, note["when"]):
            present = word
            word = note["before"]
            pronouns = _GENDER_PRONOUNS.get(word, "") or pronouns
            line = (
                f"Gender: {word} in this scene ({as_of}) — {note['change']}; "
                f"present-day {present}. Draw and describe them as they are in this scene."
            )
        elif seen:
            line = (
                f"Gender: {word} — {note['change']}; earlier {note['before']}. "
                "Draw them as they are now, and keep the history in mind."
            )
        else:
            line = f"Gender: {word} — {note['change']}."
    if not line:
        if word and pronouns:
            line = f"Gender: {word} ({pronouns})"
        elif word:
            line = f"Gender: {word}"
        elif pronouns:
            line = f"Pronouns: {pronouns}"
    return word, pronouns, line


def gender_line(entity, as_of=""):
    """The gender as a prompt line — words plus pronouns, or the history — or ''."""
    return gender_state(entity, as_of)[2]


def spec(kind):
    """The field table for a kind, falling back to lore for anything unknown."""
    return FIELD_SPEC.get(kind) or FIELD_SPEC["lore"]


def keys(kind):
    return [field[0] for field in spec(kind)]


def labels_for(kind):
    """The editor's shape for one kind: ordered dicts the template renders as controls."""
    return [
        {"key": key, "label": label, "kind": control, "help": help_text, "pick": pick,
         "manual": key in NOT_EXTRACTED}
        for key, label, control, _use, pick, help_text in spec(kind)
    ]


def labels():
    """Every field label, keyed by column, for a template that must render many kinds."""
    out = {}
    for fields in FIELD_SPEC.values():
        for key, label, control, _use, _pick, _help in fields:
            out.setdefault(key, {"label": label, "kind": control})
    return out


def keys_by_kind():
    return {kind: keys(kind) for kind in FIELD_SPEC}


def prompt_keys(kind):
    """Fields that travel with the entity whenever it is in the cast."""
    return [field[0] for field in spec(kind) if field[3] == PROMPT]


def lookup_keys(kind):
    """Fields a lookup returns: the public prompt fields, the one-line hint, and the body.

    BODY matters here: a lore or rule entry keeps its whole fact in `content` and has no
    PROMPT field at all, so restricting a lookup to PROMPT+BRIEF returned only the `hooks` or
    `exception` tail and never the fact itself — the model looked an entry up and was told
    nothing. `content` on other kinds is admin notes, which is why it is not in prompt_keys.
    """
    return [field[0] for field in spec(kind) if field[3] in (PROMPT, BRIEF, BODY)]


def pick_keys(kind):
    return [field[0] for field in spec(kind) if field[4]]


def search_columns():
    """Columns a free-text lookup matches on: anything public, never a secret."""
    out = ["name", "keywords"]
    for kind, fields in FIELD_SPEC.items():
        out += [field[0] for field in fields if field[3] in (PROMPT, BRIEF, BODY)]
    return list(dict.fromkeys(out))


def text_value(value):
    """A field value as trimmed text, whatever shape it arrived in.

    A form always hands back strings, but the extractor and the splitter hand back whatever
    JSON the model wrote: a list of phrases, a dict, a number. `str()` on a list turned it
    into its Python repr — "['tall', 'grey-eyed']" — which then sat in the prompt and in the
    entry as literal brackets. Lists join on newlines and dicts as `key: value` lines, so the
    words the model meant survive; None and blank become empty.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return "\n".join(part for part in (text_value(v) for v in value) if part)
    if isinstance(value, dict):
        return "\n".join(f"{k}: {v}" for k, v in value.items() if text_value(v))
    return str(value).strip()


def values_from(kind, source, prefix=""):
    """A trimmed {column: value} for the kind's own fields, read off a form or a dict."""
    out = {}
    for key in keys(kind):
        raw = source.get(f"{prefix}{key}") if prefix else source.get(key)
        out[key] = text_value(raw)
    return out


def body_of(entity):
    """Every stored field joined, for sameness scoring and empty checks."""
    return "\n\n".join(
        str(entity.get(key) or "").strip()
        for key in ALL_KEYS
        if str(entity.get(key) or "").strip()
    )


def render(entity, wanted=None, as_of=""):
    """The entity as labelled prose: only the wanted columns, only when they hold something.

    Used by the lookup result and by the cast block, so the model reads `Look: …` rather than
    a bare paragraph it cannot place.

    `as_of` is the date the scene is set on. With it, an entity that has a `born` date also
    gets its age for that date - the age is a function of the scene, not of the character, so
    it has to be recomputed at every turn rather than stored once.
    """
    kind = entity.get("kind") or "lore"
    chosen = wanted if wanted is not None else lookup_keys(kind)
    lines = []
    for key in chosen:
        value = str(entity.get(key) or "").strip()
        if key == "gender":
            # Blank column still speaks: the pronouns their own prose uses settle it.
            stated = gender_line(entity, as_of)
            if stated:
                lines.append(stated)
            continue
        if not value:
            continue
        label = next((f[1] for f in spec(kind) if f[0] == key), key.title())
        lines.append(f"{label}: {value}")
        if key == "born":
            age = age_line(entity, as_of)
            if age:
                lines.append(age)
    return "\n".join(lines)


def describe(entity):
    """One line naming an entity and what it looks like, for lists."""
    look = str(entity.get("look") or "").strip()
    return look or str(entity.get("content") or "").strip()


def label_of(kind, key):
    return next((field[1] for field in spec(kind) if field[0] == key), key.title())
