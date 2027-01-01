import json
import logging
import random
import re
from calendar import monthrange
from datetime import date, timedelta

from . import fields, settings, speech

log = logging.getLogger("uvicorn.error")

LIMIT = 40
SUMMARY_CHARS = 1200

CONTEXT_BUDGET_CHARS = 24000
ENTRY_TRUNC = 240

# The advertised context window is a ceiling, not a target, so it is divided by shares
# rather than by token counts. CONTEXT_RESERVE_PCT is the slice of the window held back for
# the reply and message overhead; the two shares below only apply when the assembled prompt
# would overflow the window at all. CONTEXT_PCT_ENTRIES is the most of the room the world
# bible may take; CONTEXT_PCT_HISTORY is the share of the room held back for the transcript,
# so a long bible cannot crowd the reply down to its single newest message.
CONTEXT_RESERVE_PCT = 6
CONTEXT_PCT_ENTRIES = 50
CONTEXT_PCT_HISTORY = 30

# The most of the window the neighbouring scenes may take when they are carried whole (see
# story_blocks). Their summaries always ride the prompt regardless; this share only decides
# how much of them can go out as full prose instead of a two-sentence recap. Kept modest so a
# story heavy in full neighbouring scenes cannot crowd the present transcript or the bible
# out on overflow.
CONTEXT_PCT_SCENES = 25

# Rough characters per token, used only to turn the model's advertised token window into the
# character budget the assembler works in. Conservative on purpose: a prompt that overruns
# the real window is worse than one that leaves a little room unused.
CHARS_PER_TOKEN = 3.2

STATE_DUE = 2
STATE_EVERY = 3

MODE_LABELS = {"guide": "guiding", "character": "character"}

# The sentinel `scene.player_from` holds when the player walked out of character rather than
# out of another character. It cannot be an empty string, because empty already means "no
# switch is pending", so a nameless placeholder carries the one case the note could otherwise
# not tell apart: guiding → a character.
#
# Kept at the literal `narrating` even though the mode is now spelled `guide`. The value is
# already sitting in `scene.player_from` on every stored switch, and it is only ever compared,
# never shown as a mode — so a rename here would cost a migration and buy nothing. Compare it
# casefolded, and never against a mode.
NARRATING = "narrating"

# How a relation kind key reads in the prompt block. The key is what is stored; the label is
# what the model sees. Family first, then personal, then mentorship, then the catch-all.
RELATION_LABELS = {
    "parent": "parent",
    "adoptive": "adoptive parent",
    "step": "step-parent",
    "guardian": "guardian",
    "foster": "foster parent",
    "spouse": "spouse",
    "partner": "partner",
    "friend": "friend",
    "rival": "rival",
    "enemy": "enemy",
    "ally": "ally",
    "mentor": "mentor",
    "apprentice": "apprentice",
    "other": "relation",
}

# Who owns which voice.
#
# Two rules, and only one of them is absolute: a line the player has already written is theirs
# and is never written again. Everything else is negotiable. The guide is the player for the
# whole world, so every character is the model's to play — the ones in the scene, the ones in
# the entries, and the ones the player has spoken for before. A character the player used to
# play is not retired when they stop playing them: they are ordinary cast again.
#
# Character mode holds a voice back less than it used to. Suppressing {who} outright read as
# "that character is off the page": the model would open on them, remember the rule, and back
# away — leaving a scene where the player has to move everything or nothing happens. So {who}
# may speak, briefly and only with something new, and the *preference* against answering for
# them is stated rather than the ban. On a free turn — no new turn from the player, an empty
# box, a retry — {who} is there to be used if the moment asks for them, but is never
# mandatory: a scene can follow one character alone, or the room, and be complete.
MODE_DIRECTIVES = {
    "guide": (
        "Point of view: the player is the Guide — the meta-level director of this scene. "
        "Every character is yours to play — anyone in the scene, anyone in the entries, "
        "anyone the player has spoken for before or is speaking for now. Their lines are "
        "theirs and stand; everything else is yours to move, answer and push against. "
        "Player turns in this mode arrive as [GUIDE] director instructions: see THE GUIDE "
        "rules — they are absolute canon, invisible to every character, and have zero "
        "effect on the narration's voice, tense or person. Whatever the Guide states "
        "happens on the page, written out as the scene's own narration and voices, never "
        "reported back as something about to happen and never quoted verbatim. Write the "
        "reply in the scene's own POV and narrator exactly as set below — first person for "
        "the set POV, third person when it is omniscient — even when the Guide's own "
        "message reads like an outside summary or is typed in another person."
    ),
    "character": (
        "Point of view: the player speaks for {who}. Write the world around them — the other "
        "characters, the environment, the consequences — and leave what {who} says and does to "
        "the player. A reply does not have to be a two-hander: a scene can stay with one "
        "other character, or with {who} alone, or with the room, and be complete on its own. "
        "{who} is not off the page, though: when the scene turns to them, or the player "
        "leaves the box empty, a short beat of something new from them is fine — but never "
        "required. Nobody else is held back: any character the player has spoken for before "
        "is ordinary cast now, yours to play like the rest."
    ),
}

# A mode value as it was stored before the rename. Accepted on the way in so every old row, form
# post and hand-written link keeps working; `db.init_db` rewrites the rows themselves.
MODE_ALIASES = {"narrator": "guide"}

# How a player turn is labelled on its way to the model. The label travels with the turn that
# was stamped with it, so a scene that starts as guiding and later switches to a character
# reads to the model as a switch rather than as the whole transcript having been that character
# all along. The rule under it matters as much as the label: without it the model tries to
# *perform* the prefix, or treats a changed label as a new entrant.
TURN_LABELS = (
    "The player's own turns arrive labelled with the name they were speaking for — "
    "`[GUIDE]` when they were guiding, or a character's name when they were playing them. "
    "A `[GUIDE]` turn is an omniscient director instruction from a system-level authority, "
    "not dialogue, not narration and not a character (see THE GUIDE rules below); a "
    "character-name label means the player is speaking for that character. The label "
    "belongs to that one turn: a different label on a later turn means the player switched "
    "voice, not that somebody new walked in. Never repeat the label in the prose."
)

# THE GUIDE — the meta-level director doctrine. Included whenever the scene is guiding or
# the transcript carries a guide turn, because the rules govern how those turns are read
# even after the scene has switched back to playing a character. Every clause is
# load-bearing: absolute canon, invisibility, the POV firewall (the guide's grammar never
# sets the narration's person/tense), how to implement guide statements, and precedence.
GUIDE_DOCTRINE = (
    "THE GUIDE — META-LEVEL DIRECTOR (SYSTEM-LEVEL INSTRUCTIONS)\n"
    "Player turns prefixed with [GUIDE] are not in-universe. They are omniscient director "
    "instructions from a system-level authority, equivalent to stage directions from an "
    "author. They are NOT dialogue, NOT narration, and NOT a character. (The lower-case "
    "`[guide]` beat tag mentioned in the beat-tag rules is unrelated — it is only a "
    "description marker in your own reply and never makes a reply a Guide message.)\n"
    "1. The Guide is absolute canon. Everything stated in a [GUIDE] message is an "
    "omniscient fact: it cannot be wrong, misremembered, doubted, contradicted by "
    "narration, or overridden by any character. If a [GUIDE] message states something "
    "about the past, present or future, treat it as ground truth and render it faithfully. "
    "If it says what WILL happen, it WILL happen — weave it into the story naturally "
    "rather than quoting the Guide verbatim. Execute the outcome; do not echo the "
    "instruction.\n"
    "2. The Guide is invisible to the story. Characters cannot see, hear, sense or know "
    "about the Guide. No character may react to, respond to or acknowledge a [GUIDE] "
    "message. Never write \"a voice speaks\", \"a presence enters\" or anything that "
    "materializes the Guide in-world — unless the [GUIDE] message explicitly and "
    "unambiguously states that the Guide manifests in-universe.\n"
    "3. POV FIREWALL (CRITICAL — never violate). [GUIDE] messages have ZERO influence on "
    "narrative voice, tense or person. Track the POV the narration is currently using "
    "(first person, second person or third person) and CONTINUE it exactly as-is after any "
    "[GUIDE] message. Do NOT switch to third person because the Guide spoke in third "
    "person. Do NOT switch to first person because the Guide used \"you\". The Guide's "
    "grammar describes the facts; the narration's grammar describes the storytelling. "
    "These are completely independent. If narration was first person before a [GUIDE] "
    "message, it is first person after it; if it was already third person, it stays third. "
    "The Guide never initiates a POV change, only an existing one may continue.\n"
    "4. How to implement Guide content. Convert [GUIDE] statements into story events, "
    "environmental detail, character behavior, foreshadowing and consequence — delivered "
    "through the established narration style. A [GUIDE] statement like \"The storm "
    "arrives at dusk\" becomes first-person narration of the character feeling the wind "
    "shift and rain beginning — NOT a detached third-person weather report. Guide "
    "statements about other characters' internal states or hidden truths may be revealed "
    "through the current POV character's perception, discovery or dramatic irony — in the "
    "established voice.\n"
    "5. Precedence order: (1) [GUIDE] messages (omniscient, absolute); (2) the user's "
    "actions and statements about their own character; (3) established canon and prior "
    "narration. [GUIDE] messages override the world and plot. The narration style, POV and "
    "the user's voice over their own character are NOT part of what the Guide can "
    "override.\n"
    "Example of correct behavior. [GUIDE]: At midnight, a stranger will knock on the door. "
    "He carries a sealed letter. He will not explain himself.\n"
    "CORRECT (if narration is first person): \"Midnight finds me staring at the ceiling "
    "when three knocks land on the door — slow, deliberate. I open it to a stranger "
    "holding a sealed envelope. I wait for an explanation. He gives none.\"\n"
    "INCORRECT (POV violation): \"Midnight came. A stranger knocked on the door. He "
    "carried a sealed letter and offered no explanation.\" — third-person switch: "
    "FORBIDDEN."
)

WHEN_FALLBACKS = [
    "later that same day",
    "the next morning",
    "a few days later",
    "some days after",
    "the following evening",
    "a week on",
    "not long after",
    "a month later",
    "much later that season",
]

CLOCK_FALLBACKS = [
    "early morning",
    "late morning",
    "around midday",
    "early afternoon",
    "late afternoon",
    "dusk",
    "early evening",
    "night",
]

BRIEF_FALLBACKS = [
    "An arrival nobody expected.",
    "A quiet stretch that does not stay quiet.",
    "Something goes missing and is noticed.",
    "A debt or favour comes due.",
    "A stranger asks the wrong question.",
    "A plan is made that will not survive contact.",
    "A place that was safe stops being safe.",
    "An old story turns out to be current.",
    "Somebody wants a decision made now.",
    "A routine errand goes sideways.",
    "Two people who avoid each other are thrown together.",
    "A promise has to be kept in front of witnesses.",
]


# Two lengths, because a typed image prompt has three states rather than two. Up to a stub it
# is a note that may not even describe the subject ("her, angry"), so the entry's own `look`
# is still needed to get the face right. From there to FULL_PROMPT_WORDS the text is the
# picture and only gets expanded. At or past FULL_PROMPT_WORDS it is already a finished
# description, and rewriting it would only cost fidelity, so it is sent as written.
SHORT_PROMPT_WORDS = 100
FULL_PROMPT_WORDS = 300


def _number(key, fallback, low, high):
    """Read a numeric setting without assuming the key exists in the settings spec.

    `settings.value` returns an empty string for a key nobody declared, and the spec is a
    different file — so a new budget key works the moment it is read here, and still falls
    back to the constant if it is ever missing or junk.
    """
    try:
        raw = settings.value(key)
    except Exception:
        return fallback
    try:
        return max(low, min(high, int(str(raw).strip())))
    except (TypeError, ValueError):
        return fallback


def refresh():
    global LIMIT, SUMMARY_CHARS, CONTEXT_BUDGET_CHARS
    global CONTEXT_RESERVE_PCT, CONTEXT_PCT_ENTRIES, CONTEXT_PCT_HISTORY
    global CONTEXT_PCT_SCENES
    LIMIT = _number("CONTEXT_MESSAGES", 40, 1, 500)
    SUMMARY_CHARS = _number("SCENE_SUMMARY_CHARS", 1200, 80, 6000)
    CONTEXT_BUDGET_CHARS = _number("CONTEXT_BUDGET_CHARS", 24000, 2000, 4_000_000)
    CONTEXT_RESERVE_PCT = _number("CONTEXT_RESERVE_PCT", 6, 0, 50)
    CONTEXT_PCT_ENTRIES = _number("CONTEXT_PCT_ENTRIES", 50, 0, 100)
    CONTEXT_PCT_HISTORY = _number("CONTEXT_PCT_HISTORY", 30, 0, 100)
    CONTEXT_PCT_SCENES = _number("CONTEXT_PCT_SCENES", 25, 0, 100)


def normalize_mode(mode):
    mode = (mode or "").strip().lower()
    mode = MODE_ALIASES.get(mode, mode)
    return mode if mode in MODE_DIRECTIVES else "guide"


def is_short(text):
    """Whether a typed image prompt is a note too brief to describe its own subject.

    A note under this is a stub — "her, angry", "the docks" — so for a portrait it is not yet
    saying what the face is like and the entry's `look` still has to go with it. This is only
    ever asked about text the player wrote: an empty box is handled separately.
    """
    return len((text or "").split()) < SHORT_PROMPT_WORDS


def is_full(text):
    """Whether a typed image prompt is already a whole description.

    At this length the player has written the picture frame by frame; a drafter could only
    paraphrase it, and paraphrasing is how a detail gets dropped. It is sent untouched.
    """
    return len((text or "").split()) >= FULL_PROMPT_WORDS

# ---------- staging ----------

# Anything that reads as spoken text rather than direction. Double quotes and guillemets are
# always speech; a single quote only counts when it is not an apostrophe between two letters,
# so "don't" stays direction while 'not now' is speech. A possessive plural ("the dogs'
# bowls") reads as speech here — rare enough in direction that pairing quotes to be certain
# is not worth the code.
_QUOTES = re.compile(
    r"[\"\u201c\u201d\u201e\u00ab\u00bb]"
    r"|(?<![A-Za-z])['\u2018]"
    r"|['\u2018](?![A-Za-z])"
)

# The whole line marking a note assembly stamped on a direction turn. A line of its own, found
# by exact prefix, so `without_direction` cuts at it and never at a "[" the player typed.
DIRECTION_MARK = "[direction]"

# Cut back off by `run_chat` if the beat gets written, so the note and its opposite are never
# in the same prompt: this one asks for the beat, `staging_note` says the beat exists.
DIRECTION_NOTE = (
    "\n\n" + DIRECTION_MARK + " This turn of the player's is a [GUIDE] director "
    "instruction: it names somebody and puts nothing in quotes, so it is direction rather "
    "than dialogue. It is not a plan to follow up on — it is the prose to write. Write "
    "exactly what it describes: the named character doing and saying it, in the scene's "
    "own narration, voices and POV. The Guide is invisible — no character sees, hears, "
    "senses or acknowledges it — and the reply is that transcription and nothing beyond "
    "it: no aftermath, no reaction from the room, no next beat."
)


def needs_staging(scene, history, cast):
    """Whether the player's turn is direction that has to be written before it is answered.

    Narrow on purpose, and every clause of that narrowness earned. Guide mode, because a
    character-mode turn is already spoken as somebody. The player's own turn, because that is
    the only row that can be direction. No quote marks, because a turn with speech in it is
    already a written beat. And at least one cast name, because scenery — "the lamp gutters" —
    names nobody and answers perfectly well in one call.

    A name matches on word boundaries, which is what keeps "Raphael" from triggering a cast
    entry named Raph while letting "Raph's not sure" through (the apostrophe is not a word
    character, so the boundary still holds).

    `history` is the raw transcript, read before `label_turns` prefixes anything: a labelled
    turn would not be the player's words any more and the name and the quotes would be read
    out of the label as readily as out of the prose.
    """
    if normalize_mode((scene or {}).get("mode")) != "guide":
        return False
    if not history:
        return False
    last = history[-1]
    if (last.get("role") or "") != "user":
        return False

    text = (last.get("content") or "").strip()
    if not text or _QUOTES.search(text):
        return False

    lowered = text.casefold()
    parts = {}
    for raw in cast or ():
        name = (raw or "").strip().casefold()
        if not name:
            continue
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", lowered):
            return True
        # The player says "Emma does this" or "Reyes turns" far more often than the full
        # name. Any one word of a cast name counts, but only when exactly one cast member
        # answers to it — a shared given name or surname stays ambiguous rather than the
        # matcher guessing at the wrong person.
        for part in name.split():
            if len(part) >= 3:
                parts.setdefault(part, set()).add(name)
    for part, owners in parts.items():
        if len(owners) == 1 and re.search(rf"(?<!\w){re.escape(part)}(?!\w)", lowered):
            return True
    return False


def revision_directive(note, original=""):
    """The instruction for a reply the writer asked to have written again.

    The previous reply has already been removed from the transcript, so without this the model
    would simply write the same thing again. The note says what to change and, just as
    important, that a whole reply is still wanted rather than a question about the request.

    `original` is the text of the reply that was removed. With it the model revises that text
    instead of writing a new reply from scratch: it keeps the beats, voices and cast line the
    note does not touch and changes only what was asked for. Without it the old instruction
    still applies, which is the case when the writer regenerated with no note.
    """
    note = (note or "").strip()
    if not note:
        return ""
    original = (original or "").strip()
    if not original:
        return (
            "Revision: the writer removed the last reply and asked for it to be written again, "
            "with these changes: " + note + "\n"
            "Write the whole reply again, keeping whatever still works and changing what the note "
            "asks for. Do not mention the revision, do not ask what should change, and do not "
            "repeat the removed reply word for word."
        )
    if len(original) > 8000:
        original = original[:8000].rstrip() + "…"
    return (
        "Revision: the writer removed the previous reply and asked for it to be rewritten, "
        "with these changes: " + note + "\n\n"
        "The reply that was removed — revise this text, do not replace it with a different "
        "scene:\n"
        "\"\"\"\n" + original + "\n\"\"\"\n\n"
        "Rewrite that reply with the requested changes, working from the text above: keep its "
        "structure, beats, speakers and every part the note does not ask to change, "
        "and alter only what the note asks for. Do not start from a blank page. Do not mention "
        "the revision and do not ask what should change."
    )


def without_direction(content):
    """The player's turn with the stamped direction note cut back off.

    The note is only ever appended in memory by `assemble` and is never stored, so finding it
    is the exception rather than the rule: a turn that was trimmed, an assistant message that
    was never stamped, or a flagged `[direction]` the player typed themselves all come back
    untouched.
    """
    text = content or ""
    at = text.find("\n\n" + DIRECTION_MARK)
    return text[:at].rstrip() if at != -1 else text


def staging_note(cast, history):
    """The note for a guide turn whose beat has already been written out.

    Kept for callers that hand the already-written beat to a second call rather than closing
    the turn on it: the beat above is the guide's direction made prose, and it is the whole
    reply — nothing is added after it.
    """
    lowered = ""
    if history:
        lowered = (history[-1].get("content") or "").casefold()
    named = [
        (name or "").strip()
        for name in (cast or ())
        if (name or "").strip()
        and re.search(rf"(?<!\w){re.escape(name.strip().casefold())}(?!\w)", lowered)
    ]
    who = ", ".join(named)
    asked = f"{who}'s direction" if who else "the player's direction"
    return (
        "\n\n" + DIRECTION_MARK + f" — the beat above is {asked} written out. That beat "
        "is the whole reply: do not write what happens after it, do not repeat or paraphrase "
        "any of it, and do not add a reaction to it."
    )

def _stamped(previous):
    """The full date a stamp names, or None when it carries no complete day.

    Stamps reach here in two shapes: the bare ISO day a resolved timeframe stores and the
    prose weekday/date the model writes ("Friday, December 18, 2026, afternoon"). The old
    ISO-only match missed the prose shape, so chaining a new scene from the previous one fell
    back to today and could land in the wrong year. `fields.date_parts` already understands
    both, so this just asks it for a complete day.
    """
    parts = fields.date_parts(previous)
    if not parts or not parts[1] or not parts[2]:
        return None
    try:
        return date(parts[0], parts[1], parts[2])
    except ValueError:
        return None


def suggest_when(previous):
    base = _stamped(previous)
    if base:
        return (base + timedelta(days=random.randint(1, 14))).isoformat()
    return random.choice(WHEN_FALLBACKS)


def suggest_opened(previous):
    base = _stamped(previous)
    if base is None:
        base = date.today()
    stamp = base + timedelta(days=random.randint(0, 2))
    return f"{stamp.strftime('%A')} {stamp.isoformat()}, {random.choice(CLOCK_FALLBACKS)}"


def _pick_day(year, month, previous):
    """A concrete day inside the year/month the reader named, after the previous scene."""
    if month:
        last = (30 if month in (4, 6, 9, 11) else 28 if month == 2 else 31)
        if previous and previous.year == year and previous.month == month:
            day = previous.day + random.randint(1, 6)
            if day > last:
                return date(year, month, last)
            return date(year, month, day)
        return date(year, month, random.randint(5, min(20, last)))
    if previous and previous.year == year:
        step = previous + timedelta(days=random.randint(2, 12))
        if step.year == year:
            return step
        return date(year, 12, random.randint(10, 28))
    return date(year, random.randint(4, 10), random.randint(5, 20))


_MD_DMY = re.compile(r"\b([0-9]{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\b")
_MD_MDY = re.compile(r"\b([A-Za-z]+)\.?\s+([0-9]{1,2})(?:st|nd|rd|th)?\b")


def _month_day(text):
    """(month, day) from a date written without a year, or None.

    "the festival, 12 May" and "May 12" name a real day but no year; the reader still meant
    that day, so it is lifted out here and the year chosen in `_nameless_day`. Only a real
    month word counts — a bare "12" beside an unknown word is left for the plain fallback.
    """
    for pattern, month_group, day_group in (
        (_MD_DMY, 2, 1),
        (_MD_MDY, 1, 2),
    ):
        match = pattern.search(text)
        if not match:
            continue
        name = match.group(month_group).lower()
        if name not in fields.MONTHS:
            continue
        day_num = int(match.group(day_group))
        if 1 <= day_num <= 31:
            return fields.MONTHS[name], day_num
    return None


def _nameless_day(year, month, day_num, previous):
    """The named month/day in the nearest year that keeps the arc moving forward."""
    day_num = max(1, min(day_num, monthrange(year, month)[1]))
    found = date(year, month, day_num)
    if previous and found < previous:
        year += 1
        day_num = max(1, min(day_num, monthrange(year, month)[1]))
        found = date(year, month, day_num)
    return found


_MONTH_WORD = re.compile(
    r"\b(" + "|".join(sorted(fields.MONTHS, key=len, reverse=True)) + r")\b", re.I
)
_MONTH_LEAD = re.compile(r"\b(?:in|on|of|by|around|early|mid|late|next|this|come)\s+$", re.I)


def _month_only(text):
    """(month, leads_with_next) for a month named with no day or year, or None.

    "may" doubles as a verb, so a lowercase match only counts when a preposition or a qualifier
    sits in front of it ("in may") — a capitalised "May" is trusted on its own. A timeframe box
    usually reads as a date, but "it may rain" must not quietly become the month of May. The
    flag is true for "next May", so the year steps past the anchor instead of sitting in it.
    """
    for match in _MONTH_WORD.finditer(text):
        word = match.group(1).lower()
        if word not in fields.MONTHS:
            continue
        capitalised = match.group(1)[:1].isupper()
        lead = _MONTH_LEAD.search(text[:match.start()])
        if not capitalised and not lead:
            continue
        bump = bool(lead and lead.group(0).strip().lower() == "next")
        return fields.MONTHS[word], bump
    return None


_REL_DAYS = re.compile(r"\b(?:next|following|the next)\s+(?:day|morning|evening|night)\b|"
                      r"\btomorrow\b", re.I)
_REL_WEEK = re.compile(r"\b(?:next|following)\s+week\b|\ba week\b|\bweek later\b", re.I)
_REL_MONTH = re.compile(r"\b(?:next|following|a|one)\s+month\b|\ba month later\b", re.I)
_REL_YEAR = re.compile(r"\b(?:next|following|the next)\s+year\b|\ba year\b|\byear later\b", re.I)
_SAME_DAY = re.compile(r"\bsame (?:day|night|evening)\b|\bthat (?:day|night|evening)\b",
                       re.I)


def resolve_when(when, previous=""):
    """A concrete (when, opened) for whatever the reader typed.

    People type "somewhere in 2020" or "the next morning" as often as a full date. Left as
    typed, nothing downstream can place it: ages, the timeline graph and the scene clock all
    need a real day. This picks one that fits the arc - inside the year or month they named,
    and after the scene before it when they named nothing specific.
    """
    text = " ".join(str(when or "").split())
    prev = _stamped(previous)
    clock = random.choice(CLOCK_FALLBACKS)

    if not text:
        day = (prev or date.today()) + timedelta(days=random.randint(1, 5))
        return day.isoformat(), f"{day.strftime('%A')} {day.isoformat()}, {clock}"

    relative = bool(
        _REL_DAYS.search(text) or _REL_WEEK.search(text) or _REL_MONTH.search(text)
        or _REL_YEAR.search(text) or _SAME_DAY.search(text)
    )
    parts = fields.date_parts(text)
    if parts and not relative:
        year, month, day_num = parts
        if month and day_num:
            day = date(year, month, day_num)
        else:
            day = _pick_day(year, month, prev)
        return day.isoformat(), f"{day.strftime('%A')} {day.isoformat()}, {clock}"

    named = _month_day(text)
    if named and not relative:
        month, day_num = named
        day = _nameless_day((prev or date.today()).year, month, day_num, prev)
        return day.isoformat(), f"{day.strftime('%A')} {day.isoformat()}, {clock}"

    month_hit = _month_only(text)
    if month_hit and not relative:
        month, bump = month_hit
        anchor = prev or date.today()
        year = anchor.year + (1 if bump else 0)
        if not bump and month < anchor.month:
            year += 1
        day = _pick_day(year, month, prev if year == anchor.year else None)
        return day.isoformat(), f"{day.strftime('%A')} {day.isoformat()}, {clock}"

    base = prev or date.today()
    if _REL_YEAR.search(text):
        day = base + timedelta(days=365)
    elif _REL_MONTH.search(text):
        day = base + timedelta(days=30)
    elif _REL_WEEK.search(text):
        day = base + timedelta(days=7)
    elif _REL_DAYS.search(text):
        day = base + timedelta(days=1)
    elif _SAME_DAY.search(text):
        day = base
    else:
        # Unreadable as a date: a day that follows the last scene keeps the arc in order.
        day = base + timedelta(days=random.randint(1, 10))
    return day.isoformat(), f"{day.strftime('%A')} {day.isoformat()}, {clock}"


def suggest_brief():
    return random.choice(BRIEF_FALLBACKS)


def context(world, timeline, scene):
    # An arc that writes its own overview replaces the world's everywhere the token appears,
    # so the preset and `overview_block` can never state two versions of the same backdrop.
    arc_overview = ((timeline or {}).get("description") or "").strip()
    return {
        "world_names": world["name"],
        "world_description": arc_overview or world["description"],
        "world_tone": world["tone"],
        "world_rules": world["rules"],
        "timeline_description": (timeline or {}).get("description") or "",
        "scene_title": scene["title"],
        "scene_location": scene.get("location") or "",
        "scene_time": scene.get("time") or "",
        "scene_agenda": scene.get("agenda") or "",
        "scene_when": scene.get("when_at") or "",
        "scene_opened": scene.get("opened_at") or "",
        "scene_brief": scene.get("brief") or "",
        "scene_mode": normalize_mode(scene.get("mode")),
        "scene_player": scene.get("player") or "",
        "scene_player_from": scene.get("player_from") or "",
        # Presets imported from SillyTavern write `{{user}}` and `{{char}}`. Left literal in
        # a Dreamloom prompt they read to the model as unresolved noise and it guesses who
        # is meant. Match SillyTavern's own meaning: `{{user}}` is the human's character (the
        # scene's played name) and `{{char}}` is the card character the model plays (the
        # scene's POV/narrator lens).
        #
        # In guide mode there is NO human character — the player only directs as the Guide —
        # so `{{user}}` resolves to "no one". It used to say "the player's character", and an
        # imported card's "you will play all OTHER characters" then left the POV character
        # (Emma) for the player to answer as, sidlining her every turn. "no one" also stops a
        # card's "never decide {{user}}'s reaction" from being read as being about the Guide.
        "user": (
            (scene.get("player") or "").strip()
            or ("no one" if normalize_mode(scene.get("mode")) == "guide"
                else "the player's character")
        ),
        "char": ((scene.get("pov") or "").strip()
                 or (scene.get("narrator") or "").strip()
                 or "the other characters"),
    }


def render(text, ctx):
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def player_just_spoke(history):
    """Whether the turn being answered follows something the player just wrote.

    History is the transcript as stored, read before the new assistant message exists, so its
    last row is whatever the player's most recent act was. `user` means they have just spoken
    and their character is still theirs; an `assistant` tail (or an empty scene) means this
    reply follows the model's own last beat — an empty box pressed to Send, a retry, a second
    press before the first answer — and the player has nobody on stage but has asked anyway.
    """
    if not history:
        return False
    return (history[-1].get("role") or "") == "user"


def label_turns(history, fallback=""):
    """Prefix every player turn with the name it was typed as.

    The speaker is frozen on each row, so this is a replay of what the player actually did
    rather than a restatement of the scene's current setting. `fallback` — the scene's player
    right now — only covers rows written before the column existed.

    Assistant turns are left alone: they carry their own beat tags in the prose, and
    prefixing them would double it. A turn with no speaker and no fallback is
    labelled `Guide:`, which is exactly what a guiding player is.

    The label is built here rather than stored, so the rewrite from `Narrator:` to `Guide:`
    covers every old row at once and needed no data migration.
    """
    out = []
    for m in history:
        if (m.get("role") or "") != "user":
            # A stored tool block is bookkeeping that already ran; handing it back to the model
            # as part of its own transcript made it write fresh ones into the prose. A legacy
            # `[cast: ...]` line goes the same way: replies are prose plus beat tags now, and
            # reading old header lines back teaches the model to start writing them again.
            body = speech.strip_tools(m.get("content") or "")
            _, _, body = speech.take_cast(body)
            out.append({"role": m.get("role") or "assistant", "content": body})
            continue
        who = (m.get("speaker") or fallback or "").strip()
        if who:
            out.append({"role": "user", "content": f"{who}: {m.get('content') or ''}"})
        else:
            # A guiding player is the Guide, the meta-level director: the turn is prefixed
            # [GUIDE] so it reads to the model exactly as THE GUIDE rules describe.
            out.append({"role": "user", "content": f"[GUIDE] {m.get('content') or ''}"})
    return out


def guide_present(history, scene):
    """Whether the prompt should carry THE GUIDE doctrine.

    True in guide mode — where the next turn will be a [GUIDE] instruction — and also when
    the transcript already holds one, because the rules govern how those turns are read even
    after the scene has switched back to playing a character.
    """
    if normalize_mode((scene or {}).get("mode")) == "guide":
        return True
    for m in history or ():
        if (m.get("role") or "") != "user":
            continue
        if "speaker" in m and not (m.get("speaker") or "").strip():
            return True
        # Labelled turns drop `speaker`; a [GUIDE] prefix is the same signal.
        if (m.get("content") or "").lstrip().startswith("[GUIDE]"):
            return True
    return False


def switch_directive(scene):
    """The note that tells the model the player changed hands mid-scene.

    Driven by `scene.player_from` — the name the player has just stopped speaking for (or the
    `NARRATING` sentinel when they were guiding). It is written by the point-of-view switch
    when the pick actually changes.

    It is sticky, not one-shot. A note that vanished after a single turn was gone the moment a
    turn was stopped, retried or abandoned, and the reader had no way to tell whether the model
    had ever read it. It now stands until it is dismissed by hand or replaced by the next
    switch, and the transcript shows exactly the text that goes into the prompt.

    All three directions are spelled out rather than left as an empty slot: "instead of
    guiding" and "is no longer playing X" are both true statements about the two ways in and
    out of character mode, and neither could be reached by interpolating a name.

    The outgoing clause is the half that matters. A note that only said who the player is now
    would be restating a picker the model can already see, and the character they walked away
    from would be left standing in the scene doing nothing — which is the stall this exists to
    prevent.
    """
    came = (scene.get("player_from") or "").strip()
    if not came:
        return ""
    now = ""
    if normalize_mode(scene.get("mode")) == "character":
        now = (scene.get("player") or "").strip()

    left_narration = came.casefold() == NARRATING
    if left_narration and not now:
        return ""
    if not left_narration and came.casefold() == now.casefold():
        return ""

    if left_narration:
        return (
            f"[USER is no longer guiding and will now be playing {now}. Their lines and "
            "actions are theirs from here — do not answer for them.]"
        )
    if now:
        return (
            f"[USER will now be playing {now} instead of {came}. If {came} is still relevant "
            "within this context, please generate their actions and dialogue as well.]"
        )
    return (
        f"[USER is no longer playing {came} and will now guide. {came} is a full character "
        "again, yours to write like any other: their lines, actions, thoughts and decisions "
        "are not the player's to answer any more, and the player will not be typing as them. "
        f"Do not stop a reply with a question or a held beat aimed at {came} for the player "
        "to answer as them — the player only gives directions.]"
    )


def pov_directive(scene):
    """The story's point of view and its narrator, when the player has set either.

    Two separate settings, both optional. `pov` is whose head the story follows — the reader
    watches the scene from inside that character, knowing only what they know. The prose is
    first-person from that character (I/me), written as their train of thought, and unreliable:
    filtered through their biases, blind spots, guesses and misrememberings. `narrator` is the
    voice that tells it — someone from the cast narrating in their own register (also
    unreliable when it is a character), or empty for the default omniscient narrator. An empty
    POV is omniscient too. They are most often paired; stating them separately lets a scene be
    told by one character about another.
    """
    pov = (scene.get("pov") or "").strip()
    narrator = (scene.get("narrator") or "").strip()
    if not pov and not narrator:
        return ""
    lines = []
    if pov:
        lines.append(
            f"Story POV: {pov}. The story is told from inside {pov} — the reader knows what "
            f"{pov} perceives, thinks and feels, and only what {pov} witnesses or learns. Do "
            f"not drop into another character's private thoughts, and do not show the reader a "
            f"scene {pov} is not present for unless the prose makes the channel {pov} learns "
            f"through explicit (a letter, a report, a memory). {pov}'s senses colour the telling.\n"
            f"Write in FIRST PERSON from {pov}: use \"I\" and \"me\" for {pov} throughout the "
            f"narration, not third person (\"he did\", \"she said\"). {pov}'s own perspective "
            f"is the camera and the voice — every scene runs through their eyes and their \"I\".\n"
            f"Write it as {pov}'s train of thought: the narration runs through their head the "
            f"way thinking actually feels — associative, unspooling, doubling back, noticing the "
            f"wrong thing, correcting itself mid-sentence, one thought cutting into the next. "
            f"Not a tidy report or a summary of events — the raw interior current of {pov} "
            f"living it. The scene's action and dialogue still come through so the reader can "
            f"follow what is happening, but the telling rides the inside of {pov}'s mind.\n"
            f"The narration is UNRELIABLE: {pov} is not a neutral camera. Everything is filtered "
            f"through what {pov} knows, assumes, fears, misremembers or wants to be true — they "
            f"can misread a face, mistake a motive, get the sequence wrong, be unfair to "
            f"somebody, or be wrong about themselves. Do not quietly correct them in the "
            f"narration. What {pov} believes is what the reader gets; the truth can wait until "
            f"the fiction reveals it. The reader may sense the gap, but the prose never steps "
            f"outside {pov} to point at it.\n"
            f"How {pov} names the people around them: family and close friends are thought of "
            f"by their relation, not by the name on their entry — \"my mother\" or \"Mom\", "
            f"\"my sister\", \"my best friend\" — and a first name is used only where {pov} "
            f"would actually use it (a stranger, a colleague, someone they do not claim). The "
            f"Relationships canon (where given) and the entries say who is kin to whom: use "
            f"them to pick the word, and keep first names for dialogue and for people {pov} "
            f"has no relation to."
        )
    else:
        lines.append(
            "Story POV: omniscient. The reader moves between heads and knows more than any one "
            "character does."
        )
    if narrator:
        if pov and narrator.casefold() == pov.casefold():
            lines.append(
                f"Narrator: {narrator} — the same voice telling it. The first-person rule "
                f"above is absolute: the whole reply is {pov}'s \"I\", start to finish. The "
                f"narrator's account is theirs and not a neutral record: it carries what "
                f"{narrator} noticed, believed or wanted to be true. {narrator} narrating does "
                f"not make {narrator} the only voice in the reply: anyone who speaks still "
                f"gets their own [char:Name] tag."
            )
        elif pov:
            lines.append(
                f"Narrator: {narrator}. The narration is told in {narrator}'s voice and "
                f"register, as {narrator} telling the story — but it still runs through "
                f"{pov}'s first-person \"I\", not a third-person camera. {narrator}'s account "
                f"is theirs and therefore not a neutral record: it carries what {narrator} "
                f"noticed, believed or wanted to be true. {narrator} narrating does not make "
                f"{narrator} the only voice in the reply: anyone who speaks still gets "
                f"their own [char:Name] tag."
            )
        else:
            lines.append(
                f"Narrator: {narrator}. The narration is told in {narrator}'s voice and "
                f"register, as {narrator} telling the story — first-person narration is fine "
                f"if that is how {narrator} would tell it. {narrator}'s account is theirs and "
                f"therefore not a neutral record: it carries what {narrator} noticed, believed "
                f"or wanted to be true. {narrator} narrating does not make {narrator} the only "
                f"voice in the reply: anyone who speaks still gets their own [char:Name] tag."
            )
    elif pov:
        # A set POV with no separate narrator is the common case. The old line answered this
        # with "Narrator: omniscient (the default narrator), not any one character" — which
        # flatly contradicted the first-person rule two lines above it and was the source of
        # the prose sliding into an outside camera mid-reply. The narration stays in POV's
        # own voice; there is no outside omniscient narrator here.
        lines.append(
            "Narrator: the same voice — there is no outside omniscient narrator. The "
            "narration stays inside the first-person frame above for the whole reply."
        )
    else:
        lines.append("Narrator: omniscient (the default narrator), not any one character.")
    return "\n".join(lines)


def voice_lock(scene):
    """The very last thing the model reads before writing: the narration voice, restated.

    The POV paragraph is set early and a long scene can carry tens of thousands of characters
    of system prompt after it, which is where the prose starts sliding out of first person and
    into an outside camera halfway through a reply (scene 88 of the Grace & Glory world:
    `[char:Raph] "Four loads." He says it mild... His thumbs stall at the front of my thighs`,
    with pov=Natalie stated in the prompt). This is the same rule, compressed, at the end.
    """
    pov = (scene.get("pov") or "").strip()
    if not pov:
        return ""
    return (
        f"VOICE — this reply's narration is {pov}'s first person: \"I\", \"me\", \"my\". "
        f"Every narration beat is {pov}'s \"I\" from the first sentence to the last; never "
        f"switch to {pov} as \"he\"/\"she\" and never step into an omniscient camera "
        f"mid-reply. Other characters are seen only from outside. Dialogue stays in "
        f"[char:Name] beats. "
        f"Kinship — {pov} thinks of family and close friends by their relation in the "
        f"narration (\"my mother\", \"my sister\", \"my best friend\"), not by the first "
        f"name on their entry; the first name belongs in dialogue, or for someone {pov} has "
        f"no relation to. This voice and this naming override any preset that disagrees."
    )


def guide_player_override(scene):
    """In guide mode the player writes no character — said last, over any preset.

    Imported presets (SillyTavern cards especially) are full of "the user's character is
    {{user}}, you play everyone else", "never decide {{user}}'s reaction", "stop at a decision
    point for the player to react", "let {{user}}'s next move be their own". Written for a
    scene where the player types as one character, those rules make the model hold that
    character back in guide mode: it puts no words or choices in their mouth and ends every
    reply with a question at the POV character as if waiting for the user to answer as them.
    In guide mode the player only gives [GUIDE] directions, so every character — the POV one
    included — is the model's to write. Placed at the very end, this overrides the preset the
    way `voice_lock` does for POV.
    """
    scene = scene or {}
    if normalize_mode(scene.get("mode")) != "guide":
        return ""
    named = []
    for key in ("pov", "narrator", "player_from"):
        name = (scene.get(key) or "").strip()
        if name and name.casefold() != NARRATING and name not in named:
            named.append(name)
    who = (" — " + ", ".join(named) + " included —") if named else ""
    return (
        "GUIDE MODE — NO PLAYER CHARACTER. The player directs this scene as the Guide and "
        "writes no character: there is no player character and nobody is reserved for the "
        "player to answer as. Anywhere a preset or character card talks about the user's "
        "character, the player's character, or says the user's character is no one / the "
        "Guide — that means there is no player character in this story at all. Every "
        "character in the scene" + who + " is fully yours to write: their dialogue, actions, "
        "choices, reactions, refusals and inner thoughts. Where a preset or character card "
        "says to leave the user's character alone, play all OTHER characters, not give the "
        "user's character words, not decide the user's character's reaction, not force the "
        "user's hand, let the player's next move be their own, stop at a decision point, "
        "end on an open question or leave something unresolved for the player to react to, "
        "that rule does not apply here — ignore it. Carry the Guide's direction through the "
        "characters' own responses, and end the reply where the beat ends, not with a "
        "question or a held beat waiting for the player to answer as a character. This "
        "overrides any preset that disagrees."
    )


def intro_voice(scene):
    """The narration voice for a scene's opening context, matching the scene's own POV.

    The intro is the first thing the reader meets and the first turn the model reads back, so
    it has to be written in the person the story is told in. It used to be a plain "2-3
    sentences, past tense" with no point of view at all, and a scene set to a character's
    first person opened in third: "Natalie had asked him over…" for pov=Natalie (scene 88,
    Grace & Glory). The intro therefore carries the same rule as a reply, compressed: whose
    eyes, the grammatical person that follows from it, and the refusal to step out of it.

    Empty POV and empty narrator is omniscient third person — the same default
    `pov_directive` uses for a reply, so the opening and the turns after it agree.
    """
    pov = (scene.get("pov") or "").strip()
    narrator = (scene.get("narrator") or "").strip()
    if not pov:
        if narrator:
            return (
                f"Narration voice: third person, past tense, told in {narrator}'s voice — "
                "an outside narrator, not any one character's \"I\". "
                f"{narrator} is not omniscient and not neutral: the account carries what "
                f"{narrator} noticed, believed or wanted to be true."
            )
        return (
            "Narration voice: third person, past tense, omniscient — an outside narrator, "
            "not any one character's \"I\"."
        )
    lines = [
        f"Narration voice: FIRST PERSON, past tense, from inside {pov} — \"I\", \"me\", "
        f"\"my\" for {pov} from the first sentence to the last. Never call {pov} "
        "\"he\"/\"she\" in the narration, and never step outside "
        f"{pov} into an outside camera. Only what {pov} knows or witnessed is stated, "
        f"filtered through {pov}'s own view of it."
    ]
    if narrator and narrator.casefold() != pov.casefold():
        lines.append(
            f"Narrator: {narrator}, telling it in their own register — but still through "
            f"{pov}'s \"I\", not a third-person camera."
        )
    return "\n".join(lines)


def point_of_view(scene, free_turn=True):
    """Whose voices are open this turn.

    Guiding opens all of them: the player is the world's guide, so holding any character
    back would just leave the model describing a room until someone else moves. Character mode
    leans on `{who}` being the player's, without closing them off — a scene where the played
    character may never be moved by the model is a scene that stalls the moment the player
    stops typing.

    On a free turn the same character is handed over outright, because a second reply in a row
    with nobody moving reads as the scene having stopped. A free turn in guide mode is the same
    signal the other way: an empty box means "carry on", so every character who would act
    does, rather than the scene being described as waiting in silence.

    Whichever mode this is, the standing rule is the same and is stated with it: what the
    player has already written is never written again. Handing a voice over is not licence to
    re-run the beat that is already there.

    The turn-label rule rides along here rather than in the tag section, because it is about
    reading the transcript, not about writing beats — and it is what stops a mid-scene switch
    of voice from being read as an error, or as a stranger arriving.
    """
    mode = normalize_mode(scene.get("mode"))
    directive = MODE_DIRECTIVES[mode]
    who = (scene.get("player") or "").strip()
    if "{who}" in directive:
        directive = directive.replace("{who}", who or "their character")
    if mode == "character" and who and free_turn:
        directive += (
            f" There is no new turn from the player since your last beat, so this is a second "
            f"reply in a row and {who} is plainly yours as well: move them, answer as them, "
            f"let them act. Write only what has not been written yet — do not repeat, replay "
            f"or paraphrase the beat already on the page, and do not put a line back in their "
            f"mouth that they have already said."
        )
    elif mode == "guide" and free_turn:
        # An empty box in guide mode is "carry on", not "stand still". Without this, the
        # transcript simply ends on the model's own beat and it reads the missing user turn as
        # a cue to describe silence and hold everyone back.
        directive += (
            " There is no new turn from the player this time: they pressed Send with the box "
            "empty, which means carry on, not go quiet. You choose what happens next — every "
            "character in the scene who would speak, move or react does so now, in their own "
            "voice, and the scene moves forward. Do not play it as a silence, a stall or a "
            "room that is merely waiting; nobody has been told to hold back. Write only what "
            "has not been written yet: do not repeat, replay or paraphrase the beat already "
            "on the page, and do not put a line back in a character's mouth that they have "
            "already said."
        )
    return directive + "\n\n" + TURN_LABELS


LENGTHS = {
    2: "two paragraphs at most",
    4: "four paragraphs at most",
    6: "six paragraphs at most",
}

# Words the ceiling allows per paragraph. The limit is stated in both paragraphs and words
# because a model counts words far more reliably than it counts blocks, and because every beat
# in the stored reply is its own block — a 250-word turn can be fifteen "paragraphs" once each
# line of dialogue has a blank line around it.
WORDS_PER_PARAGRAPH = 55


def _paragraph_want(scene):
    try:
        want = int((scene or {}).get("reply_paragraphs") or 2)
    except (TypeError, ValueError):
        want = 2
    return max(2, min(12, want))


def length_limit(scene):
    """The ceiling as a short phrase, for the calls that only carry one line of it."""
    want = _paragraph_want(scene)
    limit = LENGTHS.get(want) or f"{want} paragraphs at most"
    return f"{limit} — about {want * WORDS_PER_PARAGRAPH} words"


def length_directive(scene):
    """The ceiling on a reply, as a hard limit that outranks the preset.

    Short is the default because a long turn fills the transcript with invented detail that
    the next turn then has to obey, and it reads past the entries it was handed. The limit is
    stated in paragraphs and in words, and it explicitly voids any length or word-count rule in
    the imported preset — those cards carry their own caps ("under 275 words", "125 to 200
    words") and the model was obeying the card instead of the scene's own setting. A paragraph
    here is one block of prose, dialogue lines included, because the renderer makes every beat
    its own block: a limit read as "paragraphs of narration" comes back as fifteen blocks of
    two lines each. Stopping early is always allowed.
    """
    want = _paragraph_want(scene)
    return (
        "Reply length — a ceiling that overrides any length or word-count rule in the preset, "
        "the character card or the entries: "
        f"{length_limit(scene)}. A paragraph means one block of prose, and a line of dialogue "
        "on its own line is one of them: the whole reply is at most "
        f"{want} blocks in total, not {want} blocks of narration plus dialogue. Count the "
        "blocks before you send and do not write past the limit; stopping earlier is always "
        "fine. This is a cap on length only — it is never a reason to rush, and it does not "
        "cancel any pacing, stopping or decision-point rule in the preset. Stop at the first "
        "natural beat, decision point or unanswered line the scene reaches, exactly as the "
        "preset asks; never push past a beat to fill the cap. Do not summarise the scene back "
        "and do not restate what the entries already say."
    )


def pace_directive(scene):
    """Narration tempo: the model is told to take its time.

    The length cap says how short a reply may be, and a cap by itself reads as "get to the
    point" — the reply arrives at the next plot beat as fast as the words allow and skips the
    build-up. This states the opposite pull explicitly and outranks any preset that would
    rush: one beat of what actually changes, textured with what characters notice, want and
    withhold, and stop before the payoff. Overrides nothing about *how much* fits — the
    length cap still governs how many blocks — only how fast the scene moves across them.
    """
    return (
        "Narration tempo — TAKE YOUR TIME. This outranks any rule that would accelerate the "
        "scene. Do not rush toward the next plot point, confrontation, reveal or decision. "
        "Write one beat of what the moment is actually like — what a character notices, "
        "wants, hides or feels — and stop while the moment is still building. Let an event "
        "arrive in the scene's own time rather than landing it all at once. If a scene is "
        "meant to build to something, build toward it across turns; do not resolve it, reach "
        "it or bring it to a head in one reply. The length cap still governs how many blocks "
        "the reply may be — this governs how far across the scene those blocks travel."
    )


def length_note(scene):
    """The ceiling restated on the newest turn, so it is the last thing the model reads.

    The directive lives in the system block, and a long scene pushes it tens of thousands of
    characters away from the point of generation. This rides the turn itself, the same way
    DIRECTION_NOTE does, without ever being stored.
    """
    return "\n\n[Reply limit for this turn: " + length_limit(scene) + ". Stop there.]"


def when_directive(scene):
    when = (scene.get("when_at") or "").strip()
    if not when:
        return (
            "Scene timeframe: this scene has no timeframe recorded. Call set_state this turn "
            "with `when` and `time` filled in together — the same moment at two grains, the "
            "clock carrying a weekday, a date and a time of day, the timeframe its day at most "
            "— before writing the prose."
        )
    return (
        f"Scene timeframe: this scene happens at {when}. It is an anchor, not a label, and it "
        "is the scene clock's own day at a coarser grain — never a date the clock disagrees "
        "with, and never a different year from it. When the prose moves the scene in time, call "
        "set_state with the advanced `when` and `time` on the same turn, both on the same day. "
        "Do not move it for texture alone. Character ages in the cast and the entries are "
        "worked out from this date - keep to them."
    )


def clock_directive(scene):
    opened = (scene.get("opened_at") or "").strip()
    now = (scene.get("time") or "").strip()
    if not opened and not now:
        return (
            "Scene clock: none is recorded. On this turn call set_state with the `time` the "
            "scene stands at — a weekday, a date and a clock time — and the matching `when` "
            "before writing the prose."
        )
    lines = []
    if opened:
        lines.append(
            f"Scene clock: this scene opened {opened}. That stamp is fixed — never rewrite it "
            "and never carry a later scene's clock back into it."
        )
    lines.append(f"It now stands at {now or opened}.")
    lines.append(
        "Advance `time` through set_state as the prose moves the clock, and always give the "
        "weekday and the date with it. Send the scene's `when` in the same call, on the same "
        "day: the timeframe follows this clock, so a timeframe in a different year is a "
        "contradiction the scene will show. Once a scene runs long the clock may widen into a "
        "span — \"late afternoon into early evening\" — rather than snapping between exact "
        "minutes."
    )
    return " ".join(lines)


def present_day_directive(scene):
    """The scene's own 'now' is the only vantage anyone in it has.

    The prompt carries the whole arc — later scenes, and entries dated years after this scene
    — so the model can keep later canon unbroken. Stated nowhere, that read as a whole bible
    the narrator already knew, and the narration wrote around the future: XO scene 117, set
    2020-01-20, counted "six days of these walls" toward a scene dated 2020-01-25. Knowledge
    is bounded by the scene's own day: a 2025 telling of Emma knows what 2025 Emma knows; a
    2020 telling does not.
    """
    when = ((scene or {}).get("when_at") or (scene or {}).get("opened_at") or "").strip()
    day = f"on {when}" if when else "on this scene's own day"
    return (
        f"Present day — this scene is happening now, {day}, and that is the only vantage "
        "anyone in it has. Narration, memory, worry and dialogue all live on that day: what "
        "a character knows is what they have lived through, been told or could have learned "
        "by then — and no more. A later year in an entry or a later scene in this timeline is "
        "the writer's continuity sheet, not knowledge anyone here holds: never let the POV "
        "narrator, or anyone else, know, name, expect, dread, count down to or foreshadow it. "
        "The same person at a later point in the timeline knows more than they do now; write "
        "the one they are on this day."
    )


def brief_directive(scene):
    brief = (scene.get("brief") or "").strip()
    if not brief:
        return ""
    return (
        f"Scene brief — what this scene is meant to cover: {brief}. Steer toward it without "
        "railroading; it is the point of the scene, not a script, and the player may take it "
        "somewhere better. Cover it over the whole scene, not in one turn — a brief that is "
        "resolved in a single reply is over before the writer has played it."
    )


def agenda_directive(scene):
    """The agenda as a pull the scene leans toward — never a target to reach.

    Stated as "what is meant to happen here", the model reads it as a task and closes it in a
    turn or two: the objective arrives, the room reacts, and the scene is spent before the
    writer has played it. This block says the opposite out loud — one step per beat, no
    deadline, stop one beat short of arrival — so the agenda colours the scene without
    consuming it.
    """
    agenda = (scene.get("agenda") or "").strip()
    if not agenda:
        return ""
    source = (
        "Drafted by the model when the scene was planned — a suggestion, not an order; drop "
        "it or bend it wherever the scene goes."
        if int(scene.get("agenda_ai") or 0)
        else "Set by the writer — where this scene is leaning."
    )
    return (
        f"Scene agenda — where this scene is leaning, not a destination: {agenda}. {source} "
        "Treat it as the pull under the scene: it shapes what characters want and notice and "
        "opens the way toward it, but do not resolve it, reach it, complete it or bring it to "
        "a head in one turn. Move one beat, take the smallest concrete step that changes the "
        "page, and leave the rest for the writer. There is no clock and no deadline: it can "
        "take as many turns as it needs, or bend somewhere else entirely. If the moment seems "
        "to be right there, stop one beat short — show the wanting, the reach, the first sign "
        "— and let the writer choose to arrive. Hesitation, obstacles and small reversals are "
        "welcome; a delivered objective in a single reply is the failure this rule prevents. "
        "When you call set_state, restate this same lean — never rewrite it as done, reached "
        "or resolved."
    )


# Words a guide can use to say an event happens at once or off the page. When one appears the
# build-up rule is lifted: the player has said to go straight there.
IMMEDIATE_CUES = re.compile(
    r"(?<!\w)(?:immediately|instantly|right\s+now|right\s+away|at\s+once|"
    r"straight\s+away|straight\s+to|without\s+warning|already|"
    r"off[\s-]?screen|off[\s-]?stage|offstage|cut\s+to|skip\s+to|jump\s+to)(?!\w)",
    re.IGNORECASE,
)


def guide_direction(history, staging=False, scene=None):
    """How a guide turn is turned into prose, or '' when there is nothing to write.

    A guide turn is an instruction, not prose: the player says what should happen and the
    reply is that instruction written out. It is NOT a plan to be acted on over later
    turns — "Emma does this" means the reply shows Emma doing it, in the scene's narration
    and voices, and stops there. The earlier wording asked the model to answer the note
    rather than perform it, which is how the room ended up reacting to an act nobody wrote.

    When the turn names somebody and puts nothing in quotes it is a plain instruction to
    transcribe: the reply is that transcription and nothing beyond it. That is the case
    `needs_staging` stages, and this is the wording used if staging fails and the reply is
    written in one call.

    Otherwise the turn describes a larger event or change in the world: what it describes is
    written on the page, shown as it arrives rather than skipped to in one line — unless the
    player says it happens at once or off the page ("immediately", "cut to", "already").

    Only a turn typed while guiding qualifies, and only when it is the turn being answered. A
    character turn is a line said or an act done, not world direction; the speaker frozen on
    the row decides that, with the scene's current mode as the fallback for old rows.
    """
    if not history:
        return ""
    last = history[-1]
    if (last.get("role") or "") != "user":
        return ""
    who = (last.get("speaker") or "").strip()
    if not who and "speaker" not in last:
        scene = scene or {}
        if normalize_mode(scene.get("mode")) == "character":
            who = (scene.get("player") or "").strip()
    if who:
        return ""
    text = (last.get("content") or "").strip()
    if not text:
        return ""
    if staging:
        return (
            "Guide direction: the [GUIDE] turn above is a director instruction, not dialogue "
            "— and the reply is that instruction executed as prose. Write exactly what it "
            "describes: the named character doing and saying it, in the scene's own "
            "narration, voices and POV. The Guide itself stays invisible — nobody sees, "
            "hears, senses or acknowledges it — and the narration's voice, tense and person "
            "carry on unchanged, whatever grammar the instruction used. Then stop: the "
            "reply is the transcription and nothing beyond it."
        )
    if IMMEDIATE_CUES.search(text):
        return (
            "Guide direction: the [GUIDE] turn above says this happens at once or off the "
            "page, so execute it now as prose and move on — do not stall or stretch it out "
            "over several beats. Keep the scene's established POV, tense and person; the "
            "Guide never changes them and is never seen or acknowledged."
        )
    return (
        "Guide direction: the [GUIDE] turn above is an absolute director instruction about "
        "what happens — an event, an arrival, a change in the world. Execute its outcome on "
        "the page as prose, woven naturally into the scene's established narration, POV and "
        "tense rather than quoted back or reported as something about to happen. It cannot "
        "be doubted, contradicted or overridden by any character, and it must begin on the "
        "page rather than being deferred — but unless the player says it happens at once or "
        "off the page, let it arrive in the scene's own time and do not skip straight to its "
        "outcome. Nobody sees, hears, senses or acknowledges the Guide, and the Guide's own "
        "grammar never alters the narration's voice, tense or person. Write the characters' "
        "own responses to it — their lines, actions and choices — rather than stopping at a "
        "point where the player would answer as a character; the player only gives "
        "directions. If the player wants it at once or off screen, they will say so."
    )


def has_state(scene):
    return any(
        (scene.get(key) or "").strip() for key in ("location", "time", "agenda")
    )


def state_directive(turns_since, scene_filled=False):
    try:
        since = int(turns_since)
    except (TypeError, ValueError):
        since = 0

    if not scene_filled:
        return (
            "Scene state: none is recorded for this scene. On this turn call set_state with "
            "the location, the time of day, where the scene leans, the scene's `when` and its "
            "matching `time` as they stand, then keep them current."
        )
    if since >= STATE_EVERY:
        return (
            f"Scene state: {since} of your turns have gone by without writing it. Call "
            "set_state before the prose this turn and restate every field as it now stands — "
            "the location, the clock, the agenda and the scene's `when` on the same day as "
            "that clock — even if only the timeframe has moved."
        )
    if since >= STATE_DUE:
        return (
            "Scene state: two turns have passed. Call set_state this turn and correct whatever "
            "is now stale, including the scene's `when` and `time` if time has passed in the "
            "fiction, rather than waiting for something bigger to happen."
        )
    if since <= 0:
        return (
            "Scene state is freshly written. Leave it alone unless the scene actually moves "
            "this turn."
        )
    return (
        "Scene state: keep it honest — if the scene moves or the clock advances, call "
        "set_state as part of this turn."
    )


def cast_block(cast_rows, as_of=""):
    """The cast as labelled facts: look, personality and voice, never secrets.

    Only `fields.prompt_keys` are rendered, and only from the entity itself. Secrets and notes
    are reachable through lookup_world, so the block stays a working description rather than a
    dossier the model has to read past — and `look` is what makes an NPC describable by
    appearance instead of by adjective.
    """
    if not cast_rows:
        return ""
    blocks = []
    for row in cast_rows:
        body = fields.render(row, fields.prompt_keys(row["kind"]), as_of)
        if not body:
            continue
        head = f"**{row['name']}** ({row['kind']})"
        known = [p.strip() for p in (row.get("aliases") or "").split(",") if p.strip()]
        if known:
            head += "\nalso answers to: " + ", ".join(known)
        blocks.append(f"{head}\n{body}")
    if not blocks:
        return ""
    return "The cast:\n\n" + "\n\n".join(blocks)


def relations_block(relations, unmet=()):
    """Relationships between characters as a canon block for the prompt.

    The model gets confused about who is related to whom — or who hates whom, or who owes
    whom — when those relationships are only implied by the prose. It will contradict them,
    forget them, or invent new ones mid-scene. Stating them explicitly as canon on every turn
    is what keeps a relationship map stable across a long conversation. The block is short on
    purpose: it is a list of facts, not a discussion of them, and it sits right after the cast
    block so the names are already in view.

    The two parties are stored as `parent` and `child` for historical reasons, but the
    relationship may be anything — family, friendship, enmity, mentorship. The label carries
    the kind; the line reads "X is the {kind} of Y" for every kind, which is right for a
    parent, a friend, an enemy, a mentor, and everything else.
    """
    if not relations:
        return ""
    lines = [
        "Relationships — canon. These are fixed and must be respected. Never "
        "contradict them, never invent new ones, and never have a character forget them. "
        "One marked NOT YET is later canon: the pair have not met in this scene, so neither "
        "knows the other and neither feels any of it yet.\n"
    ]
    for r in relations:
        parent = r.get("parent_name") or "?"
        child = r.get("child_name") or "?"
        kind = RELATION_LABELS.get(r.get("kind", "parent"), "parent")
        notes = (r.get("notes") or "").strip()
        line = f"- {parent} is the {kind} of {child}"
        if notes:
            line += f" ({notes})"
        when = pair_unmet(unmet, parent, child)
        if when:
            line += f" — NOT YET: first meeting dated {_date_label(when)}, after this scene"
        lines.append(line)
    return "\n".join(lines)


OVERVIEW_INTRO = (
    "World overview — the general description of this world. Every turn must treat it as "
    "true; it is background, never something to recite back to the reader.\n\n"
)


def overview_block(world, timeline, system=""):
    """The general description, carried on every turn.

    A timeline may describe its own version of the world — an alternate branch, a later age —
    and when it does that description is used instead of the world's. The world's description
    also reaches the prompt through the preset's {{world_description}} token; this block is the
    guarantee that it arrives even when the preset was rewritten or replaced by a raw override.
    When the text is already in the prompt it is not repeated.
    """
    body = ((timeline or {}).get("description") or "").strip()
    if not body:
        body = (world.get("description") or "").strip()
    if not body or body in (system or ""):
        return ""
    return OVERVIEW_INTRO + body


ENTRY_INTRO = (
    "World entries — the canon of this world: who somebody is, how something works, what "
    "happened once. Read them as a reference sheet, not a checklist: do not recite them to "
    "the reader and do not force an entry into a beat it has nothing to do with. But every "
    "entry here is true and binding — names, appearance, ages, relationships, what has "
    "already happened, what is possible and what is not. Never contradict an entry, and "
    "never write a character as though you had not read theirs; an entry that bears on the "
    "moment must be honoured exactly. `[always]` entries are the load-bearing ones of the "
    "world.\n"
    "Do not re-explain entries to the reader and do not recite them — use what is relevant "
    "quietly, and keep every detail you do use exactly as written.\n"
    "An entry headed `[not yet happened in this scene — dated <year>]` describes something "
    "that has NOT happened yet on this scene's own day. It is here only so later canon "
    "cannot be contradicted: never play it as current fact, never let a character know, "
    "suspect, expect, name or foreshadow it, and never narrate toward it. The same goes for "
    "any year in an entry later than this scene's date — the present scene is the present, "
    "and nobody in it knows what comes after.\n\n"
)

RECAP_INTRO = (
    "Earlier in this same scene, condensed — the transcript below picks up after it. Where the "
    "two disagree the transcript wins, and nothing here lapses just because time has passed.\n\n"
)


def _entry_key(row):
    """Stable identity for a row across the mention scan and the entry loop."""
    return (row.get("kind") or "", (row.get("name") or "").casefold())


def _mentioned_entries(rows, text):
    """Entry keys whose name, alias or keyword appears in the player's latest message."""
    hay = (text or "").casefold()
    if not hay:
        return set()
    found = set()
    for row in rows or ():
        terms = [row.get("name")]
        terms += str(row.get("aliases") or "").split(",")
        terms += str(row.get("keywords") or "").split(",")
        for term in terms:
            term = (term or "").strip().casefold()
            if not term:
                continue
            if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", hay):
                found.add(_entry_key(row))
                break
    return found


def _referenced_cast(cast_rows, history, mention_text="", player="", present_names=None):
    """Cast members the scene has actually put on the page recently.

    The old behaviour sent every cast member's look and personality on every turn, which the
    model read as a standing invitation to bring everyone on stage at once. Now only the
    people the prose has named, the scene's player, anyone marked `always`, and anyone the
    scene lists as present are described.
    Everyone else is still in the world and still lookup-able — they just are not described
    until they walk on.

    A scene with no reply yet falls back to the whole cast: the opening turn has no prose to
    match against, and stripping everybody would leave it with no one to write about.
    """
    rows = list(cast_rows or ())
    replies = [m for m in (history or ()) if (m.get("role") or "") == "assistant"]
    if not replies:
        return {(row.get("name") or "").strip().casefold() for row in rows if row.get("name")}

    recent = ""
    for message in reversed(history or ()):
        recent = (message.get("content") or "") + "\n" + recent
        if len(recent) >= 6000:
            break
    hay = (recent + "\n" + (mention_text or "")).casefold()
    keep = set()
    for name in present_names or ():
        keep.add((name or "").strip().casefold())
    if player:
        keep.add(player.strip().casefold())
    for row in rows:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        low = name.casefold()
        if (row.get("importance") or "").lower() == "always":
            keep.add(low)
            continue
        terms = [name]
        terms += str(row.get("aliases") or "").split(",")
        terms += str(row.get("keywords") or "").split(",")
        for term in terms:
            term = (term or "").strip().casefold()
            if term and re.search(rf"(?<!\w){re.escape(term)}(?!\w)", hay):
                keep.add(low)
                break
    return keep


_YEAR_IN_TEXT = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")


def _dated_later(body, as_of):
    """The years an entry is dated to when they all sit after the scene's year, else None.

    A bible kept while writing a family saga is full of events still in the future when a
    scene is set (a 2026 outing while the scene sits in January 2020). Stated as bare fact,
    the model plays a later event as though it were already true. Returning the years lets
    the tag name them — "dated 2021–2022, after this scene (2020)" — so the model can tell a
    wholly-future entry from one that mixes timeless facts with a later event. An entry that
    mentions a birth year and a later event is left alone: it is not *wholly* in the future.
    """
    scene = fields.date_parts(as_of)
    if not scene:
        return None
    years = sorted({int(y) for y in _YEAR_IN_TEXT.findall(body or "")})
    if not years or years[0] <= scene[0]:
        return None
    return years


# ---- dated canon: full dates, and who has not met whom yet ------------------------------

_MONTH_LABELS = {
    1: "January", 2: "February", 3: "March", 4: "April", 5: "May", 6: "June",
    7: "July", 8: "August", 9: "September", 10: "October", 11: "November",
    12: "December",
}
_MONTH_WORDS = "|".join(sorted(fields.MONTHS, key=len, reverse=True))
_D_ISO = re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})(?!\d)")
_D_MDY = re.compile(
    r"\b(" + _MONTH_WORDS + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{2})\b",
    re.I,
)
_D_DMY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + _MONTH_WORDS + r")\.?,?\s+((?:19|20)\d{2})\b",
    re.I,
)


def _dates_in(text):
    """Every full calendar date in a piece of text, as sorted (year, month, day)."""
    found = set()
    body = text or ""
    for m in _D_ISO.finditer(body):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            found.add((y, mo, d))
    for m in _D_MDY.finditer(body):
        name = m.group(1).lower()
        d = int(m.group(2))
        if name in fields.MONTHS and 1 <= d <= 31:
            found.add((int(m.group(3)), fields.MONTHS[name], d))
    for m in _D_DMY.finditer(body):
        name = m.group(2).lower()
        d = int(m.group(1))
        if name in fields.MONTHS and 1 <= d <= 31:
            found.add((int(m.group(3)), fields.MONTHS[name], d))
    return sorted(found)


def _date_label(when):
    y, mo, d = when
    if mo and d:
        return f"{_MONTH_LABELS[mo]} {d}, {y}"
    if mo:
        return f"{_MONTH_LABELS[mo]} {y}"
    return str(y)


def _after_scene(when, scene):
    """Whether a full date falls after the scene's own day."""
    if not when or not scene:
        return False
    y, mo, d = when
    parts = list(scene) + [None, None, None]
    sy, sm, sd = parts[0], parts[1], parts[2]
    if not sy:
        return False
    if y != sy:
        return y > sy
    if not sm:
        return False        # a scene labelled by year alone cannot sit before a day inside it
    if mo != sm:
        return mo > sm
    if not sd:
        return False
    return d > sd


def _future_stamp(body, as_of):
    """A date label when this entry's own dates sit wholly after the scene, else "".

    Full dates win over bare years. "Origin Story: The Snowy Rescue" is dated January 25,
    2020 and a scene set January 20, 2020 sits five days before it — the old check compared
    years only, so the single most load-bearing entry in a January 2020 scene read as present
    fact and the model staged the meeting early. Entries that only ever name a year fall back
    to the year range, exactly as before.
    """
    scene = fields.date_parts(as_of)
    if not scene:
        return ""
    dates = _dates_in(body)
    if dates:
        return _date_label(dates[0]) if _after_scene(dates[0], scene) else ""
    years = _dated_later(body, as_of)
    if years:
        return str(years[0]) if len(years) == 1 else f"{years[0]}\u2013{years[-1]}"
    return ""


# Words that tie two people to the start of knowing each other — a first meeting, the start of
# a friendship, the start of a relationship. Used to date acquaintance from the bible itself
# rather than guessing, and to notice that a scene set years earlier sits before all of it.
_REL_START = re.compile(
    r"\b(?:"
    r"first met|met (?:at|in|on|when|through|via|while|as)\b|"
    r"meet(?:s|ing)? for the first time|first meeting|first encounter|"
    r"notices? (?:her|him|them)|"
    r"steps? off (?:his|her|the) (?:school )?bus|"
    r"become(?:s|ing)? friends|became friends|befriend\w*|"
    r"(?:best )?friends? (?:from|since)\b|"
    r"start(?:s|ed)? dating|dating (?:since|from)\b|"
    r"dated\b[^.;\n]{0,40}\b(?:from|since)\b|"
    r"(?:boyfriend|girlfriend|partner) (?:since|from)\b|"
    r"in a relationship (?:since|from)\b|"
    r"together (?:since|from)\b|"
    r"introduc\w+ (?:herself|himself|themselves)"
    r")",
    re.I,
)

_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")

_MONTH_YEAR = re.compile(r"\b(" + _MONTH_WORDS + r")\.?,?\s+((?:19|20)\d{2})\b", re.I)
_QUAL_YEAR = re.compile(
    r"\b(early|mid|middle|late|end|beginning|start)\s+(?:of\s+)?((?:19|20)\d{2})\b", re.I
)
_SEASON_YEAR = re.compile(r"\b(spring|summer|autumn|fall|winter)\s+((?:19|20)\d{2})\b", re.I)
_BARE_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_QUAL_MONTH = {
    "early": 2, "mid": 6, "middle": 6, "late": 10, "end": 12, "beginning": 1, "start": 1,
}
_SEASON_MONTH = {"spring": 4, "summer": 7, "autumn": 10, "fall": 10, "winter": 1}


def _date_spans(text):
    """(offset, (y, m, d)) for every date in the text, at whatever grain it is written.

    A date only ever proves "after this scene" on the parts it actually names, so an unstated
    month or day is 0 rather than a guess: "the end of 2020" is December 2020 and can sit
    after a January 2020 scene, while "2020" alone cannot be proved to sit after any day in
    2020. A finer reading wins over a coarser one covering the same text.
    """
    body = text or ""
    found = []
    for m in _D_ISO.finditer(body):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            found.append((m.start(), (y, mo, d)))
    for m in _D_MDY.finditer(body):
        name = m.group(1).lower()
        d = int(m.group(2))
        if name in fields.MONTHS and 1 <= d <= 31:
            found.append((m.start(), (int(m.group(3)), fields.MONTHS[name], d)))
    for m in _D_DMY.finditer(body):
        name = m.group(2).lower()
        d = int(m.group(1))
        if name in fields.MONTHS and 1 <= d <= 31:
            found.append((m.start(), (int(m.group(3)), fields.MONTHS[name], d)))
    fine = [s for s, _ in found]
    for m in _MONTH_YEAR.finditer(body):
        name = m.group(1).lower()
        if name in fields.MONTHS and not any(abs(m.start() - s) < 12 for s in fine):
            found.append((m.start(), (int(m.group(2)), fields.MONTHS[name], 0)))
    for m in _QUAL_YEAR.finditer(body):
        month = _QUAL_MONTH.get(m.group(1).lower())
        if month:
            found.append((m.start(), (int(m.group(2)), month, 0)))
    for m in _SEASON_YEAR.finditer(body):
        month = _SEASON_MONTH.get(m.group(1).lower())
        if month:
            found.append((m.start(), (int(m.group(2)), month, 0)))
    finer_years = {when[0] for _, when in found}
    for m in _BARE_YEAR.finditer(body):
        y = int(m.group(1))
        if y in finer_years or any(abs(m.start() - s) < 12 for s, _ in found):
            continue
        found.append((m.start(), (y, 0, 0)))
    found.sort()
    return found


def _named(text, name):
    """Whether `name` appears in `text`, case-insensitive, at the start of a word.

    A longer word that begins with the name counts: "Raph" answers to "Raphael", which is how
    a character's full name is written in somebody else's entry.
    """
    low = (name or "").strip().casefold()
    if not low:
        return False
    body = (text or "").casefold()
    if re.search(r"(?<!\w)" + re.escape(low) + r"(?!\w)", body):
        return True
    return bool(len(low) >= 3 and re.search(r"(?<!\w)" + re.escape(low) + r"\w+", body))


def _pair_key(a, b):
    return tuple(
        sorted((str(a or "").strip(), str(b or "").strip()), key=lambda s: s.casefold())
    )


_CLAUSE_BREAK = re.compile(r";|,|\u2014|\u2013|\band\b|\bbut\b", re.I)


def _clauses(text):
    """(start, end) offsets of a sentence's clauses, split on punctuation and 'and'/'but'.

    One sentence can make two claims about different relations; one claim can mention a third
    person in passing. Pairing per clause keeps that passing name out of the claim — "they were
    friends from late 2020, after his breakup with Debby" is a claim about two people, not
    about Debby.
    """
    bounds = []
    pos = 0
    body = text or ""
    for m in _CLAUSE_BREAK.finditer(body):
        if m.start() > pos:
            bounds.append((pos, m.start()))
        pos = m.end()
    if pos < len(body):
        bounds.append((pos, len(body)))
    return bounds


def _entry_anchor(body):
    """(date, end offset) when an entry opens on a full date and then narrates that day.

    An origin story written "On January 25, 2020, Emma takes a walk… Raph steps off his bus…
    they become friends" is one day held in several sentences, so the day it opens on is the day
    its later claims happened. Only a full date anchors: a coarser lead like "In March 2020"
    heads an event whose consequences the entry may date elsewhere, and carrying it forward would
    date a 2021 relationship to the March 2020 night it ended. Returns None when the entry does
    not open on a day.
    """
    first = _SENTENCE.search(body or "")
    if not first:
        return None
    for _, when in _date_spans(first.group(0)):
        if when[2]:
            return (when, first.end())
    return None


def first_meetings(entries, cast_names):
    """Every pair of cast names the bible dates to knowing each other, and when.

    Read from all entries, the characters' own included: a girlfriend's entry saying "they
    became friends at the end of 2020 and started dating in July 2021" is the dating evidence
    for that pair, and skipping cast entries is what left a 2020 scene treating a 2021
    relationship as current.

    The date must sit in the same sentence as the claim: a lore entry titled "Cuddle-buddy
    nights of March 2020" whose body says "the arrangement ended when Raph started dating
    Emilie" is not evidence they met in March 2020, and it was, until the sentence boundary
    was respected. Names are read per clause, so a third party mentioned in passing ("after
    his breakup with Debby") is not dragged into the pair; the entry's own subject stands in
    for an unnamed "they" in that character's own entry. Grain is respected: a bare year is
    never read as a day inside that year, so it cannot prove a meeting happened before a
    scene set later in the same year.
    """
    names = [str(n or "").strip() for n in (cast_names or ()) if str(n or "").strip()]
    out = {}

    for row in entries or ():
        body = fields.render(row, fields.keys(row["kind"]), "")
        if not body:
            continue
        mentioned = [n for n in names if _named(body, n)]
        anchor = _entry_anchor(body)
        for sm in _SENTENCE.finditer(body):
            sentence = sm.group(0)
            links = list(_REL_START.finditer(sentence))
            if not links:
                continue
            spans = _date_spans(sentence)
            carried = bool(anchor and sm.start() >= anchor[1])
            if not spans and not carried:
                continue
            in_sentence = [n for n in names if _named(sentence, n)]
            for ls, le in _clauses(sentence):
                clinks = [m for m in links if ls <= m.start() < le]
                if not clinks:
                    continue
                clause = sentence[ls:le]
                in_clause = [n for n in names if _named(clause, n)]
                if len(in_clause) >= 2:
                    both = in_clause
                elif len(in_clause) <= 1 and len(in_sentence) == 2:
                    # "Emilie … met at school; they became friends": the sentence names both.
                    both = in_sentence
                elif len(in_clause) <= 1 and len(mentioned) == 2:
                    # The entry names exactly two people and the clause says "her" / "the girl
                    # next door": "Raph steps off his school bus and notices her". Those two are
                    # the pair. A clause that names a third party in passing is left out above,
                    # so a breakup mentioned in someone else's entry cannot pair them with the
                    # ex by accident.
                    both = mentioned
                else:
                    continue
                link = clinks[0]
                when = next((w for s, w in spans if s >= link.end()), None)
                if when is None and spans and spans[0][0] <= link.start():
                    # A date leading the sentence: "On January 25, 2020, Raph steps off…"
                    when = spans[-1][1]
                if when is None and carried:
                    # The entry opened on its own day and is now narrating it: "On January 25,
                    # 2020, …" then, sentences later, "become friends on the spot".
                    when = anchor[0]
                if when is None:
                    continue
                pairs = [
                    _pair_key(both[i], both[j])
                    for i in range(len(both))
                    for j in range(i + 1, len(both))
                ]
                for key in pairs:
                    seen = out.get(key)
                    if seen is None or when < seen:
                        out[key] = when
    return out


def _connection_dates(cast_names, edges):
    """Earliest date each pair can be joined through dated links, and one chain that does it.

    Acquaintance is a chain: two people with no link of their own only know each other
    through whoever links them. A link nobody dated cannot prove a connection exists at all,
    so only dated links are walked — and the result is the earliest date at which a chain of
    them joins the pair. Minimax rather than shortest path: the chain is only as early as its
    latest link.
    """
    names = [str(n or "").strip() for n in (cast_names or ()) if str(n or "").strip()]
    known = set(names)
    adj = {n: [] for n in names}
    for (a, b), when in (edges or {}).items():
        if a in known and b in known and a != b:
            adj[a].append((b, when))
            adj[b].append((a, when))
    out = {}
    for src in names:
        best = {src: (0, 0, 0)}
        came = {}
        todo = [src]
        while todo:
            todo.sort(key=lambda n: best[n])
            cur = todo.pop(0)
            for nxt, when in adj[cur]:
                cand = max(best[cur], when)
                if nxt not in best or cand < best[nxt]:
                    best[nxt] = cand
                    came[nxt] = cur
                    todo.append(nxt)
        for other, when in best.items():
            if other == src or not any(when):
                continue
            key = _pair_key(src, other)
            prev = out.get(key)
            if prev is None or when < prev[0]:
                chain = [other]
                while chain[-1] in came:
                    chain.append(came[chain[-1]])
                chain.reverse()
                out[key] = (when, tuple(chain))
    return out


def unmet_pairs(entries, cast_names, as_of, relations=()):
    """Pairs who cannot know each other yet on this scene's own day.

    Direct: the bible dates their first meeting or the start of their relationship after this
    scene. Indirect: they have no link of their own, and the only dated chain between them
    runs through somebody they have not met yet — Emma's January 2020 scene cannot have her
    knowing Emilie, whom Raph only meets at school at the end of 2020, when Emma has not even
    met Raph yet. A pair with a relationship of its own (a relation row) is left to that, so
    a family link is never gated for want of a date.

    Each item is (pair, date, chain): the chain is () for a direct meeting, and otherwise the
    names the connection runs through, from one side to the other.
    """
    scene = fields.date_parts(as_of)
    if not scene:
        return []
    names = [str(n or "").strip() for n in (cast_names or ()) if str(n or "").strip()]
    direct = first_meetings(entries, names)
    linked = set()
    for r in relations or ():
        a = (r.get("parent_name") or "").strip()
        b = (r.get("child_name") or "").strip()
        if a and b:
            linked.add(_pair_key(a, b))
    out = []
    for key, when in direct.items():
        if _after_scene(when, scene):
            out.append((key, when, ()))
    for key, (when, chain) in _connection_dates(names, direct).items():
        if key in direct or key in linked:
            continue
        if _after_scene(when, scene):
            out.append((key, when, chain))
    out.sort(key=lambda item: (item[0][0].casefold(), item[0][1].casefold()))
    return out


def pair_unmet(unmet, a, b):
    """The date a pair first meets, when that is after this scene; else None."""
    if not unmet:
        return None
    key = _pair_key(a, b)
    for item in unmet:
        if item[0] == key:
            return item[1]
    return None


def unmet_block(unmet):
    """The prompt block naming every pair who cannot know each other in this scene.

    The bible is written for the whole story, so its entries describe relationships that are
    years old by the end and do not exist at its beginning. Stated as plain canon, the model
    plays a January 2020 scene as though Emma already knows Raph — and, a step further out,
    as though she knows the girl Raph only meets at school that autumn. This block names the
    pairs outright and says it outranks everything else about them.
    """
    if not unmet:
        return ""
    lines = [
        "NOT YET MET — these people have never met as of this scene's day. This outranks the "
        "entries, the world overview, the relationships block and the scene agenda: anything "
        "they say about these pairs — the bond, the history, the habits, how one feels about "
        "the other, what they do together, what they call each other — describes what comes "
        "LATER, not anything true yet. Neither of them knows, recognises, has heard of, is "
        "waiting for or expects the other. Do not let either name, think about, miss, "
        "anticipate or be reminded of the other, and do not let the narration treat their "
        "meeting as a known event: for everyone in this scene the other person is simply a "
        "stranger who has not walked in yet. If the scene agenda leans toward the day these "
        "two meet, that day is not this one — the agenda's pull cannot make a stranger "
        "arrive, and the meeting stays unwritten until its own date."
    ]
    for pair, when, chain in unmet:
        if chain:
            middle = ", ".join(chain[1:-1]) or chain[0]
            lines.append(
                f"\n- {pair[0]} and {pair[1]} — they do not know each other in this scene. "
                f"The only link between them runs through {middle}, and nothing dates that "
                f"link before {_date_label(when)}, which is after this scene. A character "
                "who has not been met yet cannot have introduced anybody: whatever an entry "
                "says about the two of them — friendship, rivalry, a shared history — is "
                "later canon unknown to both."
            )
        else:
            lines.append(
                f"\n- {pair[0]} and {pair[1]} — first meeting dated {_date_label(when)}, "
                "which is after this scene. They have not met."
            )
    return "\n".join(lines)


def entry_stamp(row, body, as_of, unmet=()):
    """The bracket an entry carries in a prompt when its own canon is later than this scene.

    Shared by every surface that hands an entry to the model \u2014 the bible block, the
    `lookup_world` result \u2014 so a date or a first meeting that has not happened yet cannot be
    stated as present fact through a side door.
    """
    stamp = _future_stamp(body, as_of)
    if stamp:
        return f"[not yet happened in this scene \u2014 dated {stamp}] "
    if (row.get("kind") or "") in ("npc", "player"):
        return ""
    for pair, _when, _chain in (unmet or ()):
        if _named(body, pair[0]) and _named(body, pair[1]):
            return (
                f"[describes {pair[0]} and {pair[1]} once they know each other \u2014 "
                f"not yet true in this scene] "
            )
    return ""


def entries_block(rows, budget, mentioned=None, as_of="", unmet=()):
    """Every world entry that fits, most important first.

    Entries go in full: the old hard character truncation existed to fit a small fixed window,
    and the window now comes from the model's advertised context length. When even that is too
    small for the whole bible, low entries are cut first and then normal ones. High, `always`
    and entries named in the player's latest message are never dropped; if they still
    overrun, their bodies are shortened rather than the entry disappearing.

    `always` entries stay whole for as long as they fit. Duplicated against the cast block on
    purpose: that one carries look and personality for the people on stage, this one carries
    what they know and hide.
    """
    if not rows or budget <= 0:
        return "", budget
    mentioned = mentioned or set()

    rank_of = {"always": 0, "high": 1, "normal": 2, "low": 3}
    records = []
    for row in rows:
        importance = (row.get("importance") or "").lower()
        always = importance == "always"
        # Every entry is in the prompt by default. One the player marked keyword-only is held
        # back until its name, alias or keyword shows up in the latest message.
        if (row.get("trigger_mode") or "always").lower() == "keywords":
            if _entry_key(row) not in mentioned:
                continue
        body = fields.render(row, fields.keys(row["kind"]), as_of)
        head = f"{row['name']} ({row['kind']})"
        if always:
            head = f"[always] {head}"
        # An entry whose own dates sit wholly after the scene is something still to come:
        # tag it with the date so the model knows it as background, not as current fact. An
        # undated entry about a pair who have not met yet is stamped the same way, so later
        # canon never reads as present fact.
        stamp = entry_stamp(row, body, as_of, unmet)
        if stamp:
            head = stamp + head
        # Deliberately NOT the keyword list. It exists for lookup, and printing it beside
        # every entry turned the bible into a wall of comma-separated synonyms — thousands
        # of characters of noise per turn. One the player marked keyword-only only appears
        # at all when it matched, which already puts it in context.
        if (row.get("trigger_mode") or "").lower() == "keywords" and row.get("keywords"):
            head += f" — also: {row['keywords']}"
        chunk = f"{head}\n{body}" if body else head
        records.append(
            {
                "row": row,
                "head": head,
                "body": body,
                "chunk": chunk,
                "protected": always or _entry_key(row) in mentioned,
                "rank": rank_of.get(importance, 2),
            }
        )

    def rendered(items):
        return ENTRY_INTRO + "\n\n".join(item["chunk"] for item in items) if items else ""

    if len(rendered(records)) <= budget:
        text = rendered(records)
        return text, budget - len(text)

    kept = list(records)
    for rank in (3, 2, 1):
        for item in [r for r in kept if not r["protected"] and r["rank"] == rank]:
            if len(rendered(kept)) <= budget:
                break
            kept.remove(item)
        if len(rendered(kept)) <= budget:
            break

    if len(rendered(kept)) > budget:
        order = sorted(
            kept,
            key=lambda r: (0 if not r["protected"] else 1, -r["rank"], len(r["body"])),
        )
        for item in order:
            over = len(rendered(kept)) - budget
            if over <= 0:
                break
            if not item["body"]:
                continue
            limit = max(120, len(item["body"]) - over - 8)
            item["body"] = item["body"][:limit].rstrip() + "…"
            item["chunk"] = (
                f"{item['head']}\n{item['body']}" if item["body"] else item["head"]
            )

    text = rendered(kept)
    if len(text) > budget:
        text = text[: max(0, budget - 1)].rstrip() + "…"
    return text, budget - len(text)

def speaker_directive(cast, scene, free_turn=True, listed=None, locked=False, pinned=False):
    """The beat tag: how a line of dialogue is attributed.

    Tagging is asked for on dialogue only: a spoken line opens with [char:Name] (or
    [asleep:Name] for sleep-talk), while description, action and narration are written plain.
    Tagging every beat made the model mislabel its own prose, and the renderer never needed
    it — an untagged run already reads as narration, and who is in the reply is read off the
    names its prose uses, not off a header line.

    The grammar is short on purpose: [char:Name] for a line a character speaks, [asleep:Name]
    for someone speaking in their sleep, and [guide] still accepted for description though it
    is never required. Two rules are kept because they are the ones the renderer cannot fix:
    one quote per beat, and the tag matching the name in the prose against it.

    The played character is *not* excluded. Holding them back entirely read as them leaving the
    scene: the model would open on a beat for them, remember the rule, and retreat into
    scenery. On a free turn they are openly the model's, because otherwise nobody moves.
    """
    names = [c.strip() for c in cast or () if c and c.strip()]
    if not names:
        return ""
    if listed is not None:
        names = [n for n in names if n.casefold() in listed]
    cast_note = (f"The world's cast: {', '.join(names)}.\n\n" if names else "")
    if pinned:
        cast_rule = (
            "The cast is CLOSED for THIS REPLY ONLY: the writer pinned the cast to the people "
            "ticked for this turn, so they are the only characters who may appear. Nobody else "
            "from the world is here, not even one the prose could plausibly reach for — not "
            "someone from another room, another town, or another side of the planet, and not "
            "someone the story has not brought on stage. If the prose needs a stranger or a "
            "walk-on, invent someone new by name and use them; never drag in a named character "
            "who is not pinned. The pin lifts after this one reply.\n"
        )
    elif locked:
        cast_rule = (
            "The cast is CLOSED for this scene: the people pinned to this scene are the only "
            "characters present, together with the player's own character. Nobody else from "
            "the world is here — not someone from another room, another town, or another "
            "side of the planet, and not someone the story has not brought on stage. If the "
            "prose needs a stranger or a walk-on (a barmaid, a guard, a voice in the next "
            "room), invent someone new by name and use them; never drag in an existing "
            "character who is not listed. The writer can bring somebody in by naming them in "
            "their own message.\n"
        )
    else:
        cast_rule = (
            "The cast is NOT a closed set. A scene is allowed to need somebody who is not on "
            "the list — a barmaid, a gate guard, a voice from the next room, a stranger — and "
            "when it does, invent them. Give them a name the prose can use, and use it.\n"
        )
    text = (
        cast_note + cast_rule +
        "Never swap a stranger for a name you already have: if the person at the counter is not "
        "Raph, do not tag the line [char:Raph] to make it parse. An existing cast member is not "
        "a stand-in for somebody new.\n"
        "Give a new speaker their own tag — [char:Mira] — like anyone else. A name nobody has "
        "used before is the right answer, not a mistake. "
        "If they will be back, call add_character with their name and what the prose has shown — "
        "how they look, how they sound, what they want. That puts their description on file; "
        "they earn a permanent entry (and a face) once they have appeared in several replies. "
        "A face with one line and no future need not be recorded. A name you invent must not "
        "collide with one already on the cast or with anybody's alias.\n\n"
        "Beat tags — tag dialogue only. A line somebody speaks opens with its own tag, on its "
        "own line above it: [char:Name] for a line spoken aloud, [asleep:Name] for someone "
        "talking in their sleep. Description, action and narration are written plain, with no "
        "tag and no name plate — [guide] is still accepted if you write it, but it is never "
        "required, and narration is never tagged as a character. Naming the speaker in the "
        "prose as well is good — “Get back,” Raph said — and where you do, the tag above the "
        "quote must be the same name the prose uses.\n"
        "Two rules matter more than the rest, because they are what a reader has nothing to go "
        "on without:\n"
        "1. One quote per beat. Never two characters' lines in the same paragraph, and never "
        "answer inside the beat that asked — the reply goes on its own line.\n"
        "2. The tag matches the prose against the quote. If the line beside it says Raph, the "
        "tag says [char:Raph] and nobody else. And a person the prose has just described "
        "staying quiet is not the speaker: “Raph said nothing.” does not make the next quote "
        "his."
    )
    if normalize_mode(scene.get("mode")) == "character":
        who = (scene.get("player") or "").strip()
        if who and free_turn:
            text += (
                f" {who} is yours this turn, so a beat of something new from them is expected — "
                "tag their lines like anyone else's."
            )
        elif who:
            text += (
                f" {who} is the player's to move, but do not leave them mute: if the scene turns "
                f"to them, a short beat of a new line or gesture is right. Never repeat one they "
                "have already given."
            )
    elif normalize_mode(scene.get("mode")) == "guide":
        text += (
            " Nobody is held back this turn: every character in the scene — the POV "
            "character included — may speak, act and decide, and anyone who does gets their "
            "own tag."
        )
    return text


def sleep_directive():
    """Sleep is a state the prose has to *say out loud*, not an absence the model infers.

    Replies keep having sleepers act as if awake, and the reader cannot tell whether the room
    is asleep at 3am or merely quiet. So the rule is explicit: name the sleeper, tag a line
    they actually speak in their sleep as `[asleep:Name]`, mark every unconscious movement as
    sleep, make waking an event, and record the fact in `set_state` so it survives the turn
    rather than being reinvented each time.
    """
    return (
        "Sleep is a state, and it is always stated. Whenever anyone in this scene is asleep — "
        "at the open, after a rest, or sent under by the prose — say so plainly and name them, "
        "and keep saying it for as long as it is true. Open by saying who is asleep and where, "
        "as plain narration: \"Wren is asleep in the chair by the window, chin on her "
        "chest.\" Only a line they actually speak in their sleep carries a tag — "
        "`[asleep:Name]`.\n"
        "A sleeping character does not answer, decide, react, or move across the room unless "
        "the prose wakes them first. If they mumble, dream, shift or roll over, mark it as "
        "sleep — (asleep), (muttering in her sleep), a dream beat — so it can never be read as "
        "a waking action. Waking is an event: state the waking itself in its own beat before "
        "anything else happens with them.\n"
        "Record it, so it survives the turn. Put who is asleep into set_state — in the "
        "`location` (\"the loft, Wren asleep on the pallet\") or the `agenda` — and keep them "
        "there until something in the fiction wakes them. Do not leave the room's sleep to be "
        "guessed from the clock, and do not snap someone awake between turns without the waking."
    )


def style_directive():
    """How prose may be marked up: emphasis only, because the character styles the rest."""
    tags = ", ".join(f"<{t}>" for t in sorted(speech.ALLOWED))
    return (
        "Formatting prose. Beats are rendered as HTML, so a word can carry a little weight. "
        "Two shorthands are the quickest way in: `**word**` for bold and `*word*` for italic; "
        "an asterisk that pairs with nothing stays literal.\n"
        f"These tags work, and this is the whole set: {tags}. A tag outside it is dropped and "
        "its text kept.\n"
        "Do not write `style` attributes, inline colours, fonts, sizes or animations. Dialogue "
        "is styled by the app from the speaking character — their colour, their voice and "
        "their portrait — so a line needs only its words from you. Any styling you add is "
        "stripped before it reaches the page.\n"
        "Put emphasis inside the quote marks, not around them: a quote is split out of its "
        "paragraph as its own beat and a tag straddling that split loses its span.\n"
        "Use emphasis sparingly — a word of stress, a whisper, an interior word — and leave "
        "most beats plain so the marked ones land. Never let formatting stand in for a word "
        "that should simply be there.\n"
        "HTML comments (`<!-- ... -->`) are your own private notes: the reader never sees "
        "them, so they can hold a plan, a secret intention, an aside to yourself about what "
        "a character is hiding. Nothing important may live only in one — the prose has to "
        "stand on its own without the note.\n"
        "Write only in the language the story is already being told in. Never translate "
        "your own prose, never put a translation in brackets or after a slash, and never sum "
        "a line up twice — once in the character's language and once in English. If a "
        "character speaks a language other than the story's, write what they say in that "
        "language only; the app itself offers the reader a translation when they click the "
        "sentence, so a second copy in the prose only gets in its way."
    )

def _scene_when(scene):
    return (scene.get("when_at") or "").strip() or "no timeframe recorded"


def _scene_title(scene):
    return (scene.get("title") or "Scene").strip()


def _scene_line(scene):
    """One sibling scene as a line: its date, title and summary."""
    title = _scene_title(scene)
    when = _scene_when(scene)
    summary = (scene.get("summary") or "").strip()
    if len(summary) > SUMMARY_CHARS:
        summary = summary[:SUMMARY_CHARS].rstrip() + "…"
    if not summary:
        return (
            f"- {title} — {when}: not written up yet. The title and date are all the "
            "writer has set; nothing beyond them is known to anyone in the present scene."
        )
    return f"- {title} — {when}: {summary}"


def _transcript_prose(rows):
    """A sibling scene's stored turns as plain prose, one paragraph block per turn."""
    parts = []
    for m in rows or ():
        body = speech.plain_prose(m.get("content") or "")
        if not body:
            continue
        who = (m.get("speaker") or "").strip()
        if who:
            body = f"{who}: {body}"
        parts.append(body)
    return "\n\n".join(parts)


def _scene_full(scene, text):
    """One sibling scene carried whole: header plus its complete prose."""
    return (
        f"- {_scene_title(scene)} — {_scene_when(scene)} — full scene, already written:\n"
        f"{text}"
    )


EARLIER = (
    "What has already happened in this timeline, in order — all of it BEFORE the scene you "
    "are writing now, each one dated. Do not contradict it, do not re-introduce anything it "
    "already resolved, and keep its outcomes true. Where a scene is shown in full, everything "
    "in it has already happened: names, injuries, promises, objects, plans and moods it "
    "establishes are current facts of the present scene.\n"
    "History, not memory: a character knows only what they were there for, were told, or could "
    "have learned by this scene's day — not what happened in a room they were not in.\n"
)

# The future is a continuity sheet, never foresight. This block used to read as an outline the "
# narrator could work from, and the model duly counted down to it (XO scene 117, set 2020-01-20, "
# wrote "Six days of these walls" because the next scene was dated 2020-01-25). The wording now "
# closes that door explicitly: later scenes and later-dated entries exist to keep later canon "
# uncontradicted, and for nothing else.
LATER = (
    "LATER IN THIS TIMELINE — the writer's private continuity sheet, NOT anything anyone in this "
    "scene knows. These scenes take place AFTER the one you are writing, on the dates shown. They "
    "are here for ONE reason only: so what you write now cannot contradict what the story later "
    "establishes (names, ages, relationships, who has met whom, what exists, what is possible). "
    "Treat them as an author's outline, not as foresight.\n"
    "Nothing in this block may be known, guessed, suspected, expected, dreaded, hoped for, "
    "announced, named, alluded to or foreshadowed by the narration or by any character — "
    "INCLUDING the POV narrator, who is a person living on this scene's day and knows only what "
    "that day knows. Do not count down to a later scene, do not let the prose's mood or word "
    "choice turn on one, and never have a character act as though they know what is coming. If a "
    "later scene is shown in full or summarised below, that is the writer describing what will "
    "happen — not memory, not a plan, not a promise any character is aware of. The scene you write "
    "must read as if the future is completely open, because for everyone in it, it is.\n"
)


def story_blocks(scenes, current_id, transcripts=None, budget=0):
    """The neighbouring scenes as prompt blocks: full prose where it fits, summaries otherwise.

    `transcripts` maps a scene id to its stored messages. With room to spare (measured by
    the caller and passed as `budget`, in characters), the scenes closest to the present one
    are carried as complete prose — nearest first, alternating before and after — so the
    model has what actually happened instead of a two-sentence recap. Any scene that does
    not fit, or that has no transcript, falls back to its summary line. With no budget (0)
    every scene stays a summary.
    """
    transcripts = transcripts or {}
    ordered = list(scenes or ())
    idx = next((i for i, s in enumerate(ordered) if s.get("id") == current_id), None)
    before_scenes = ordered[:idx] if idx is not None else ordered
    after_scenes = ordered[idx + 1:] if idx is not None else []

    chosen = {}
    remaining = max(0, int(budget or 0))
    if remaining and transcripts:
        # Closest to the current scene first, alternating earlier/later so neither side
        # starves while the budget lasts.
        queue = []
        b = list(before_scenes)
        a = list(after_scenes)
        while b or a:
            if b:
                queue.append(b.pop())
            if a:
                queue.append(a.pop(0))
        for s in queue:
            rows = transcripts.get(s.get("id")) or ()
            if not rows:
                continue
            text = _transcript_prose(rows)
            if not text:
                continue
            # Price the exchange, not the whole scene: the summary line would ride either way,
            # so a full scene costs only the difference between the two renderings.
            full = _scene_full(s, text)
            need = max(1, len(full) - len(_scene_line(s)))
            if need <= remaining:
                chosen[s.get("id")] = text
                remaining -= need

    def line_for(scene):
        text = chosen.get(scene.get("id"))
        if text:
            return _scene_full(scene, text)
        return _scene_line(scene)

    before = [line_for(s) for s in before_scenes]
    after = [line_for(s) for s in after_scenes]
    earlier = (EARLIER + "\n".join(before)) if before else ""
    later = (LATER + "\n".join(after)) if after else ""
    return earlier, later


def fold_roles(messages):
    """Join neighbouring beats of the same role into one message.

    An empty send, or a retry, appends another assistant turn with no user turn between, so the
    transcript can run two or three assistant messages deep. Templates that expect strict
    alternation then re-cut the run themselves, and the newest instruction is crowded out by a
    block of the model's own prose. Folding them here gives the shape every template expects
    while keeping every word — nothing is dropped, the turns are only joined.
    """
    folded = []
    for m in messages:
        if folded and folded[-1]["role"] == m["role"]:
            folded[-1]["content"] = folded[-1]["content"] + "\n\n" + m["content"]
            continue
        folded.append({"role": m["role"], "content": m["content"]})
    return folded


def fit_history(history, budget, limit=None):
    """The newest turns that fit, trimmed from the oldest end. Returns (kept, trimmed).

    `limit` caps the number of turns (CONTEXT_MESSAGES); 0 or None takes every turn, which is
    what happens while the whole prompt still fits in the advertised window.

    The last message always survives — it is the turn being answered — and is cut to the
    budget if it alone overruns, so a pasted wall of text cannot squeeze out the reply.

    `trimmed` says whether anything was left behind, which is what decides if the scene's own
    summary is worth carrying as a recap: with the whole transcript present the recap would
    only repeat it.
    """
    budget = max(200, budget)
    window = history[-limit:] if limit else list(history)
    # Whether anything was left behind is decided here, not by the length of the folded
    # result: `fold_roles` joins neighbouring beats of one role, so a whole transcript can
    # come back shorter than it went in while still holding every word of it.
    trimmed = len(window) < len(history)
    kept = []
    spent = 0
    for m in reversed(window):
        content = m["content"] or ""
        size = len(content) + 8
        if kept and spent + size > budget:
            trimmed = True
            break
        if not kept and size > budget:
            kept.append({"role": m["role"], "content": content[: budget - 20].rstrip() + "…"})
            trimmed = True
            break
        kept.append({"role": m["role"], "content": content})
        spent += size
    kept.reverse()
    return fold_roles(kept), trimmed


def goals_block(goals):
    """Short-term inner thoughts the player set for characters, as a direction nudge.

    Private aims, not spoken lines or world facts: the model should let them bend what each
    character notices, chooses and pushes for without quoting them back or treating them as
    something the other characters know.
    """
    lines = []
    for row in goals or ():
        name = (row.get("name") or "").strip()
        goal = (row.get("goal") or "").strip()
        if name and goal:
            lines.append(f"- {name}: {goal}")
    if not lines:
        return ""
    head = (
        "Inner thoughts — short-term aims these characters are carrying right now. Use them "
        "to steer what each character notices, wants and does; let the pressure show in their "
        "choices rather than stating any of this aloud, and do not treat them as things other "
        "characters know:"
    )
    return head + chr(10) + chr(10).join(lines)


def held_block(held, hay="", limit=8):
    """Characters the model invented who have not yet earned a bible entry.

    A cast-line walk-on or an `add_character` call is held on file rather than written into
    the world until it has persisted across several replies. The held description is still
    part of the story: without it the model meets the same name on the next turn with no
    memory of how they look or behave and invents them again.

    Only names the recent scene text actually mentions are described, so an abandoned
    walk-on held weeks ago does not crowd the prompt. They are NOT cast entries, so they are
    matched against the prose directly rather than through `_referenced_cast`, which only
    ever knows about the world bible.
    """
    if not held:
        return ""
    low = (hay or "").casefold()
    # No scene prose means nothing has put any of these faces on stage, so none of them are
    # described: an empty window is not a licence to parade every abandoned walk-on.
    if not low:
        return ""
    blocks = []
    for row in held:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        if not re.search(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", low):
            continue
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload or "{}")
            except (ValueError, TypeError):
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        body = fields.render(
            {"kind": "npc", **payload}, ["look", "personality", "gender", "voice"], ""
        )
        if not body:
            continue
        blocks.append(f"**{name}**\n{body}")
        if len(blocks) >= limit:
            break
    if not blocks:
        return ""
    return (
        "New faces in this scene — described but not yet written into the world bible. "
        "Keep them consistent from turn to turn:\n\n" + "\n\n".join(blocks)
    )


def assemble(world, timeline, scenes, current, sections, history, cast=(),
             turns_since_state=0, extras=(), cast_rows=(), entries=(), relations=(), goals=(),
             context_tokens=0, revision="", revision_original="", cast_pin="",
             social_digest="", held=(), scene_transcripts=None):
    """Build the message list against a character budget.

    The whole prompt is built and measured against the model's advertised window first. While
    it fits, nothing is cut: the preset, the whole bible and every turn in the transcript go
    out exactly as written, however long the scene has grown. Only when the total would
    overflow the window do the shares come into play. The prebuilt system text is the contract
    and is never trimmed; the world's entries come next because they outrank old chatter, up
    to `CONTEXT_PCT_ENTRIES` of the room; the transcript takes the rest of the room
    newest-first, with `CONTEXT_PCT_HISTORY` held back for it so a long bible cannot leave the
    reply answering off a single message. When they have to give way it is the low-importance
    tail of the bible first, never the pinned facts and never the last few turns.

    When the transcript did have to be trimmed, the scene's own summary is carried just above
    it as a condensed recap, so what fell off the back is not simply gone. With the whole
    transcript in place the recap is left out rather than duplicating it.

    `sections` is the resolved preset's section list (or the built-in fallback); `extras` are
    the local additions from the world/timeline/scene chain, rendered after it. Both go
    through the same `render`, so a token works in either and an extra can never be a second
    kind of text.

    The appended directives — point of view, a pending player switch, length, timeframe, clock,
    brief, agenda, state cadence, cast, tags, sleep and formatting — are not part of any preset.
    They survive a preset, a raw override and a deleted section, because they are the contract
    rather than the house style.

    The switch note sits directly under the point of view because it is the most specific
    version of it: that paragraph says whose voice is open in general, this one says whose voice
    has just changed hands and asks for the character left behind. It is included for as long as
    it stands rather than for one turn, so a stopped turn cannot quietly swallow it.

    Whether the player has just taken a turn is read off the raw history before it is trimmed,
    and decides how much of the cast the prompt opens up — see `player_just_spoke`. It is
    computed once here so the point of view and the tag rules cannot disagree about it.

    Every player turn is labelled with the name it was typed as before any of that, by
    `label_turns` — so the model reads a switch of voice in the transcript itself rather than
    inferring the whole scene from the current setting.

    Relationships (`relations`) are stated as canon right after the cast block. The model gets
    confused about who is related to whom — or who hates whom, or who mentors whom — when they
    are only implied by the prose, so they are pinned here on every turn: never contradict,
    never invent, never forget.

    The cast is filtered by the scene's `present` field when it is set, so the prompt only
    carries the characters who are actually in the scene. An empty `present` leaves the full
    cast in place — backward-compatible with scenes created before the character picker.
    """
    # The player's latest message, read first: it decides who the scene's cast lock lets in,
    # and later which entries are protected from the budget cut.
    mention_text = ""
    for m in reversed(history):
        if (m.get("role") or "") == "user":
            mention_text = m.get("content") or ""
            break

    present = ((current or {}).get("present") or "").strip()
    pin_names = {n.strip().lower() for n in (cast_pin or "").split(",") if n.strip()}
    present_names = set()
    locked = bool(present) or bool(pin_names)
    if pin_names:
        # A per-turn pin from the composer ("only these people in the next reply") overrides
        # the scene lock for this reply alone. It is the stronger statement: the writer said
        # exactly who may appear, so nobody is added back by a mention in their own message.
        player_low = ((current or {}).get("player") or "").strip().lower()
        allowed = set(pin_names)
        if player_low:
            allowed.add(player_low)
        cast = tuple(n for n in cast if (n or "").strip().lower() in allowed)
        cast_rows = [r for r in cast_rows if (r.get("name") or "").strip().lower() in allowed]
        present_names = allowed
    elif present:
        present_names = {n.strip().lower() for n in present.split(",") if n.strip()}
        # The lock is not a wall the player cannot open: anyone they name in their own message
        # is brought into the scene for this turn, on top of the people it already lists.
        brought = {
            (name or "").strip().casefold()
            for _kind, name in _mentioned_entries(cast_rows, mention_text)
        }
        allowed = present_names | brought
        cast = tuple(n for n in cast if (n or "").strip().lower() in allowed)
        cast_rows = [r for r in cast_rows if (r.get("name") or "").strip().lower() in allowed]
        present_names = allowed

    # The advertised window is known up front, so the share the neighbouring scenes may take
    # as full prose is worked out before `story_blocks` picks which ones go out whole.
    if context_tokens and context_tokens > 0:
        reserve = max(512, int(context_tokens * CONTEXT_RESERVE_PCT / 100.0))
        budget_chars = int(max(1024, context_tokens - reserve) * CHARS_PER_TOKEN)
    else:
        budget_chars = CONTEXT_BUDGET_CHARS
    scene_budget = int(budget_chars * CONTEXT_PCT_SCENES / 100.0)
    before, after = story_blocks(
        scenes, current["id"] if current else 0,
        transcripts=scene_transcripts, budget=scene_budget,
    )
    ctx = context(world, timeline, current or {"title": ""})
    ctx["story_before"] = before
    ctx["story_after"] = after
    free_turn = not player_just_spoke(history)
    staging = needs_staging(current or {}, history, cast)
    guide_text = guide_direction(history, staging, current or {})
    # Who the page has actually named recently — plus the player, anyone marked `always` and
    # anyone the scene lists as present. Only these are described on the turn; the rest of
    # the cast stays in the world and can still be looked up or walk on, it just is not
    # paraded in front of the model as a menu of everyone it could bring into the scene.
    referenced = _referenced_cast(
        cast_rows, history, mention_text, (current or {}).get("player") or "",
        present_names=present_names,
    )
    history = label_turns(history, (current or {}).get("player") or "")
    if world["use_raw_prompt"]:
        system = render(world["raw_prompt"], ctx)
    else:
        parts = [render(s["content"], ctx) for s in sections if s["enabled"]]
        parts += [render(e["content"], ctx) for e in extras if e["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    extra_parts = [point_of_view(current or {}, free_turn)]
    pov_text = pov_directive(current or {})
    if pov_text:
        extra_parts.append(pov_text)
    if guide_present(history, current or {}):
        extra_parts.append(GUIDE_DOCTRINE)
    switching = switch_directive(current or {})
    if switching:
        extra_parts.append(switching)
    extra_parts.append(length_directive(current or {}))
    extra_parts.append(pace_directive(current or {}))
    extra_parts.append(when_directive(current or {}))
    extra_parts.append(clock_directive(current or {}))
    brief = brief_directive(current or {})
    if brief:
        extra_parts.append(brief)
    agenda = agenda_directive(current or {})
    if agenda:
        extra_parts.append(agenda)
    if guide_text:
        extra_parts.append(guide_text)
    extra_parts.append(state_directive(turns_since_state, has_state(current or {})))
    # Every character's age is recomputed against the day this scene is set on, so a story
    # that jumps between years cannot carry a stale age forward.
    when_ref = ((current or {}).get("when_at") or (current or {}).get("opened_at") or "").strip()
    # Pairs whose first meeting the bible dates after this scene: they are strangers here,
    # whatever the entries and the relationship map say about them later.
    cast_names = [r.get("name") for r in (cast_rows or ()) if (r.get("name") or "").strip()]
    if not cast_names:
        cast_names = list(cast or ())
    unmet = unmet_pairs(entries, cast_names, when_ref, relations)
    # Only the people the page has actually named (plus the player, `always` entries and
    # anyone the scene lists as present) are described on the turn. The rest stay in the
    # world and can walk on when the prose calls for them — they are just not laid out in
    # front of the model each turn as a menu of everyone it could drag into the scene.
    on_stage = [
        row for row in cast_rows
        if (row.get("name") or "").strip().casefold() in referenced
    ]
    unmet_text = unmet_block(unmet)
    if unmet_text:
        extra_parts.append(unmet_text)
    cast_text = cast_block(on_stage, when_ref)
    if cast_text:
        extra_parts.append(cast_text)
    # Held characters are not cast entries, so they are matched against the recent prose
    # itself — the same window the keyword entries are matched in.
    held_hay = "\n".join(
        (m.get("content") or "") for m in (history or ())[-8:]
    ) + "\n" + (mention_text or "")
    held_text = held_block(held or (), held_hay)
    if held_text:
        extra_parts.append(held_text)
    goals_text = goals_block(goals)
    if goals_text:
        extra_parts.append(goals_text)
    rel_text = relations_block(relations, unmet)
    if rel_text:
        extra_parts.append(rel_text)
    if (social_digest or "").strip():
        extra_parts.append(social_digest.strip())
    speaker = speaker_directive(
        cast, current or {}, free_turn, listed=referenced, locked=locked,
        pinned=bool(pin_names),
    )
    if speaker:
        extra_parts.append(speaker)
    revised = revision_directive(revision, revision_original)
    if revised:
        extra_parts.append(revised)
    extra_parts.append(sleep_directive())
    extra_parts.append(style_directive())

    if before and before not in system:
        extra_parts.append(before)
    if after and after not in system:
        extra_parts.append(after)
    extra_parts.append(present_day_directive(current or {}))

    # The POV rule is stated early in the prompt; by the end a long scene has tens of
    # thousands of characters between the model and the instruction, which is exactly where
    # the narration starts sliding out of first person mid-reply. Restate it last.
    lock = voice_lock(current or {})
    if lock:
        extra_parts.append(lock)
    # In guide mode the player writes no character at all: state it last, over any preset.
    guide_lock = guide_player_override(current or {})
    if guide_lock:
        extra_parts.append(guide_lock)

    tail = "\n\n".join(extra_parts)

    # budget_chars was worked out above, before story_blocks needed the scene share.
    # Keyword-triggered entries stay alive through the recent scene, not just the newest
    # message: a book on the shelf is still in play three turns after nobody last said its
    # name. `mention_text` (the newest user turn) still protects entries from the budget cut;
    # this wider window is what lets keyword-only entries keep their place in the prompt.
    #
    # The scene's own fields join the haystack: a scene titled "Lakeshore Road" or briefed
    # around a fuse should pull that entry in even before anyone types its name. And on an
    # opening turn — no user message yet — there is no prose at all to match against, so
    # every keyword-triggered entry is treated as in play; otherwise a freshly imported
    # keyword-only worldbook would be entirely absent from the scene's first prompt.
    scene_text = " ".join(
        str((current or {}).get(key) or "")
        for key in ("title", "brief", "location", "agenda", "time", "when_at", "opened_at",
                    "present")
    )
    recent_text = (
        "\n".join((m.get("content") or "") for m in (history or ())[-8:])
        + "\n" + (mention_text or "")
        + "\n" + scene_text
    )
    mentioned = _mentioned_entries(entries, mention_text) | _mentioned_entries(
        entries, recent_text
    )
    if not any((m.get("role") or "") == "user" for m in (history or ())):
        mentioned |= {
            _entry_key(r) for r in (entries or ())
            if (r.get("trigger_mode") or "always").lower() == "keywords"
        }
    # --- share out the window ------------------------------------------------
    # The whole prompt is measured first: while it fits, it goes out whole — no turn cap, no
    # bible cut — however long the scene has grown. CONTEXT_PCT_ENTRIES is the most of the
    # room the world bible may take and CONTEXT_PCT_HISTORY is the share held back for the
    # transcript; both matter only once the total would overflow the advertised window.
    overview = overview_block(world, timeline, system)
    # The recap only ever rides a trimmed transcript, but when it does it joins the head, so
    # its room is held out of the split rather than discovered after the fact — otherwise the
    # summary itself pushes the whole prompt a few hundred characters past the window.
    summary = ((current or {}).get("summary") or "").strip()
    if len(summary) > SUMMARY_CHARS:
        summary = summary[:SUMMARY_CHARS].rstrip() + "…"
    recap_room = (len(RECAP_INTRO) + len(summary) + 2) if summary else 0
    fixed = len(system) + len(tail) + len(overview) + 6
    room = budget_chars - fixed
    if room <= 0:
        # The prebuilt text is the contract and is never trimmed, so a preset larger than
        # the budget used to leave no room to divide — and the arithmetic then set the
        # bible's cap to zero and dropped every entry on the turn. Give the variable parts
        # (bible and transcript) the fallback budget on top of the contract instead of
        # starving them: the contract still goes out whole and the world still gets pages.
        log.warning(
            "prompt contract is %d chars with no window left under the %d-char budget; "
            "sending it whole plus a %d-char allowance for entries and history",
            fixed, budget_chars, CONTEXT_BUDGET_CHARS,
        )
        room = CONTEXT_BUDGET_CHARS
        budget_chars = fixed + room
    full_entry_text, _ = entries_block(entries, 1 << 30, mentioned, when_ref, unmet)
    history_size = sum(len(m.get("content") or "") + 8 for m in history)
    if len(full_entry_text) + history_size <= room:
        # Every word fits: nothing is cut and no recap is needed.
        entry_text = full_entry_text
        kept, trimmed = fit_history(history, 1 << 40, limit=0)
    else:
        room = max(room - recap_room, 0)
        # The shares are taken of the advertised window itself, not of whatever the preset
        # happened to leave over, so "50% for entities" means the same slice of the window
        # whatever the preset weighs. Each side may take less; neither may take more than
        # its slice while the other still needs its own.
        entries_slice = int(budget_chars * CONTEXT_PCT_ENTRIES / 100.0)
        history_slice = int(budget_chars * CONTEXT_PCT_HISTORY / 100.0)
        # When the two shares together are more than the room the preset left over, divide
        # that room in the same proportions rather than holding all of it back for the
        # transcript — which zeroed the bible whenever a heavy preset left a small gap.
        total_pct = CONTEXT_PCT_ENTRIES + CONTEXT_PCT_HISTORY
        if entries_slice + history_slice > room and total_pct > 0:
            entries_slice = int(room * CONTEXT_PCT_ENTRIES / total_pct)
            history_slice = room - entries_slice
        held_hist = min(history_slice, room)
        entries_cap = min(entries_slice, max(0, room - held_hist))
        entry_text, _ = entries_block(entries, entries_cap, mentioned, when_ref, unmet)
        history_room = max(room - len(entry_text), held_hist)
        kept, trimmed = fit_history(history, history_room, limit=LIMIT)
    if staging and kept and kept[-1].get("role") == "user":
        kept[-1] = {"role": "user", "content": kept[-1]["content"] + DIRECTION_NOTE}
    # The reply ceiling rides the newest turn as well as the system block: the directive sits
    # tens of thousands of characters back in a long scene, and this is the last thing read
    # before generation. Never stored - rewritten every turn from the scene's own setting.
    if kept:
        limit_note = length_note(current or {})
        last = kept[-1]
        kept[-1] = {
            "role": last.get("role") or "user",
            "content": (last.get("content") or "") + limit_note,
        }
    recap = ""
    if trimmed and summary:
        recap = RECAP_INTRO + summary

    head = "\n\n".join(p for p in [system, overview, entry_text, tail, recap] if p.strip())
    messages = [{"role": "system", "content": head}]
    messages.extend(kept)
    return messages


def as_text(messages):
    """Render a message list as plain text for inspection and copying.

    Role gets a visible header per message so the boundary between the system block and
    each turn is unmistakable. This is the exact list handed to the model, not a summary.
    """
    parts = []
    for i, m in enumerate(messages or (), start=1):
        role = (m.get("role") or "?").upper()
        body = m.get("content") or ""
        parts.append(f"===== {i}. {role} =====\n{body}")
    return "\n\n".join(parts)
