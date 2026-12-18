import random
import re
from datetime import date, timedelta

from . import fields, settings, speech

LIMIT = 40
SUMMARY_CHARS = 400

CONTEXT_BUDGET_CHARS = 24000
HISTORY_BUDGET_CHARS = 9000
ENTRY_TRUNC = 240

STATE_DUE = 2
STATE_EVERY = 3

# The share of the whole budget held back for the transcript. The world bible is spent first
# because it outranks old chatter, but without a floor a big enough bible takes everything and
# the reply arrives on the strength of one message.
HISTORY_FLOOR = 0.3

MODE_LABELS = {"narrator": "narrator", "character": "character"}

# Who owns which voice.
#
# Two rules, and only one of them is absolute: a line the player has already written is theirs
# and is never written again. Everything else is negotiable. The narrator is the player for the
# whole world, so every character is the model's to play — the ones in the scene, the ones in
# the entries, and the ones the player has spoken for before. A character the player used to
# play is not retired when they stop playing them: they are ordinary cast again.
#
# Character mode holds a voice back less than it used to. Suppressing {who} outright read as
# "that character is off the page": the model would open on them, remember the rule, and back
# away — leaving a scene where the player has to move everything or nothing happens. So {who}
# may speak, briefly and only with something new, and the *preference* against answering for
# them is stated rather than the ban. On a free turn — no new turn from the player, an empty
# box, a retry — {who} is plainly the model's, because otherwise nobody moves and the scene
# stalls.
MODE_DIRECTIVES = {
    "narrator": (
        "Point of view: the player is the narrator and speaks for the world. Every character "
        "is yours to play — anyone in the scene, anyone in the entries, anyone the player has "
        "spoken for before or is speaking for now. Their lines are theirs and stand; "
        "everything else is yours to move, answer and push against."
    ),
    "character": (
        "Point of view: the player speaks for {who}. Write the world around them — the other "
        "characters, the environment, the consequences — and leave what {who} says and does to "
        "the player. {who} is not off the page, though: when the scene turns to them, or the "
        "player leaves the box empty, a short [char:{who}] beat of something new is right. "
        "Nobody else is held back: any character the player has spoken for before is ordinary "
        "cast now, yours to play like the rest."
    ),
}

# How a player turn is labelled on its way to the model. The label travels with the turn that
# was stamped with it, so a scene that starts as narration and later switches to a character
# reads to the model as a switch rather than as the whole transcript having been that character
# all along. The rule under it matters as much as the label: without it the model tries to
# *perform* the prefix, or treats a changed label as a new entrant.
TURN_LABELS = (
    "The player's own turns arrive labelled with the name they were speaking for — `Narrator:` "
    "when they were narrating, or a character's name when they were playing them. The label "
    "belongs to that one turn: a different label on a later turn means the player switched "
    "voice, not that somebody new walked in, and a `Narrator:` turn is the player describing "
    "the world rather than any character acting. Never repeat the label in the prose."
)

STAMPED = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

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

# The motion vocabulary. Every name here is a @keyframes block in style.css — the model can
# pick one, never invent one — and each is given a meaning so it is chosen for what it says
# rather than for how it looks.
STYLE_MOVES = {
    "soft-pulse": "a slow swell of opacity — breath, attention, something alive",
    "flicker": "uneven opacity — candlelight, failing magic, an unsteady signal",
    "shiver": "a small side-to-side jitter — cold, fear, impact, held-back feeling",
    "sway": "a slow lean either way — wind, a deck, dizziness, being carried",
    "rise": "drift up and fade — flight, a voice going away, something leaving",
    "sink": "drift down and fade — falling, exhaustion, something settling",
    "glow": "a glow that swells — heat, holiness, magic, a brand",
    "beat": "a two-count scale pulse — a heartbeat, a drum, knocking",
    "blur-out": "blur and fade — memory, distance, someone going under",
    "draw": "letter-spacing widening — a word drawn out, dread, an incantation",
}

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
    global LIMIT, SUMMARY_CHARS, CONTEXT_BUDGET_CHARS, HISTORY_BUDGET_CHARS
    LIMIT = _number("CONTEXT_MESSAGES", 40, 1, 500)
    SUMMARY_CHARS = _number("SCENE_SUMMARY_CHARS", 400, 80, 4000)
    CONTEXT_BUDGET_CHARS = _number("CONTEXT_BUDGET_CHARS", 24000, 2000, 400000)
    HISTORY_BUDGET_CHARS = _number("HISTORY_BUDGET_CHARS", 9000, 1000, 200000)


def normalize_mode(mode):
    mode = (mode or "").strip().lower()
    return mode if mode in MODE_DIRECTIVES else "narrator"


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


def _stamped(previous):
    match = STAMPED.search((previous or "").strip())
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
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


def opened_on(when):
    """An opening stamp on the timeframe's own day.

    A handwritten timeframe is the anchor, so the clock must not wander onto another date the
    way `suggest_opened`'s 0-to-2 day offset would — a scene dated Friday that opens on Sunday
    is a contradiction the prose then has to honour. Where the timeframe carries an ISO date
    the stamp uses that date and its weekday; otherwise the timeframe is carried as the day,
    comma and all, because both halves of "the festival, 12 May" belong to it.
    """
    day = " ".join(str(when or "").split()) or "today"
    clock = random.choice(CLOCK_FALLBACKS)
    base = _stamped(day)
    if base:
        return f"{base.strftime('%A')} {base.isoformat()}, {clock}"
    return f"{day}, {clock}"


def suggest_brief():
    return random.choice(BRIEF_FALLBACKS)


def context(world, timeline, scene):
    return {
        "world_name": world["name"],
        "world_description": world["description"],
        "world_tone": world["tone"],
        "world_rules": world["rules"],
        "scene_title": scene["title"],
        "scene_location": scene.get("location") or "",
        "scene_time": scene.get("time") or "",
        "scene_agenda": scene.get("agenda") or "",
        "scene_when": scene.get("when_at") or "",
        "scene_opened": scene.get("opened_at") or "",
        "scene_brief": scene.get("brief") or "",
        "scene_mode": normalize_mode(scene.get("mode")),
        "scene_player": scene.get("player") or "",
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

    Assistant turns are left alone: they carry their own `[tag]` attribution in the prose, and
    prefixing them would double it. A turn with no speaker and no fallback is labelled
    `Narrator:`, which is exactly what a narrating player is.
    """
    out = []
    for m in history:
        if (m.get("role") or "") != "user":
            out.append({"role": m.get("role") or "assistant", "content": m.get("content") or ""})
            continue
        who = (m.get("speaker") or fallback or "").strip() or "Narrator"
        out.append({"role": "user", "content": f"{who}: {m.get('content') or ''}"})
    return out


def point_of_view(scene, free_turn=True):
    """Whose voices are open this turn.

    Narration opens all of them: the player is the world's narrator, so holding any character
    back would just leave the model describing a room until someone else moves. Character mode
    leans on `{who}` being the player's, without closing them off — a scene where the played
    character may never be moved by the model is a scene that stalls the moment the player
    stops typing.

    On a free turn the same character is handed over outright, because a second reply in a row
    with nobody moving reads as the scene having stopped.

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
    return directive + "\n\n" + TURN_LABELS


LENGTHS = {
    2: "two paragraphs at most — a few sentences each",
    4: "four paragraphs at most",
    6: "six paragraphs at most",
}


def length_directive(scene):
    """The ceiling on a reply, and the reasons long replies hurt.

    Short is the default because a long turn fills the transcript with invented detail that
    the next turn then has to obey, and it reads past the entries it was handed. The
    instruction is a ceiling, not a target: stopping early is always allowed.
    """
    try:
        want = int(scene.get("reply_paragraphs") or 2)
    except (TypeError, ValueError):
        want = 2
    limit = LENGTHS.get(want, LENGTHS[6] if want > 6 else LENGTHS[4])
    return (
        f"Reply length: {limit}. This is a ceiling, not a target — stop at the end of the idea "
        "and leave the player something to answer. One movement of narration and one run of "
        "speech usually covers a turn. Do not summarise the scene back, do not restate what the "
        "entries already say, and do not invent new background to fill the space: spend the "
        "words on what actually changes."
    )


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
        "Do not move it for texture alone."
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


def brief_directive(scene):
    brief = (scene.get("brief") or "").strip()
    if not brief:
        return ""
    return (
        f"Scene brief — what this scene is meant to cover: {brief}. Steer toward it without "
        "railroading; it is the point of the scene, not a script, and the player may take it "
        "somewhere better."
    )


def agenda_directive(scene):
    agenda = (scene.get("agenda") or "").strip()
    if not agenda:
        return ""
    return (
        f"Scene agenda — what is meant to happen here: {agenda}. Play toward it and treat it "
        "as the scene's pressure, but let the player diverge if they want to."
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
            "the location, the time of day, the active agenda, the scene's `when` and its "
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


def cast_block(cast_rows):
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
        body = fields.render(row, fields.prompt_keys(row["kind"]))
        if body:
            blocks.append(f"**{row['name']}** ({row['kind']})\n{body}")
    if not blocks:
        return ""
    return "The cast:\n\n" + "\n\n".join(blocks)


ENTRY_INTRO = (
    "World entries. These are the facts this scene must obey. `[always]` entries outrank the "
    "transcript: if a turn of prose ever disagrees with one, the entry is right and the prose "
    "is the thing to correct. Do not re-explain them to the reader — use them, and let them "
    "stay consistent.\n\n"
)

RECAP_INTRO = (
    "Earlier in this same scene, condensed — the transcript below picks up after it. Where the "
    "two disagree the transcript wins, and nothing here lapses just because time has passed.\n\n"
)


def entries_block(rows, budget):
    """As much of the world's bible as the budget allows, most important first.

    `always` entries go in whole and are never dropped, even when they overrun the budget — a
    world whose pinned facts were quietly dropped is exactly the world that gets contradicted.
    Everything else is ranked, rendered compact, truncated hard once room runs low, and finally
    skipped. Returns the block and the budget left for history.

    Duplicated against the cast block on purpose: that one carries look and personality for the
    people on stage, this one carries what they know and hide.
    """
    if not rows or budget <= 0:
        return "", budget

    lines = []
    for row in rows:
        always = (row.get("importance") or "").lower() == "always"
        body = fields.render(row, fields.prompt_keys(row["kind"]))
        if not always and len(body) > ENTRY_TRUNC:
            body = body[:ENTRY_TRUNC].rstrip() + "…"
        head = f"[always] {row['name']} ({row['kind']})" if always else f"{row['name']} ({row['kind']})"
        if row.get("keywords"):
            head += f" — also: {row['keywords']}"
        chunk = f"{head}\n{body}" if body else head

        if len(chunk) + 2 > budget:
            if not always:
                continue
            chunk = chunk[:max(160, budget - 2)].rstrip() + "…"

        lines.append(chunk)
        budget -= len(chunk) + 2

    if not lines:
        return "", budget
    return ENTRY_INTRO + "\n\n".join(lines), budget


def speaker_directive(cast, scene, free_turn=True):
    """The tag grammar, and the two habits that keep attribution from being lost.

    The failure this guards is a reply whose speakers are named only in the prose — “Get
    back,” Raph said — with the quote itself carrying no tag. The name is right there and a
    reader has no trouble, but nothing in the markup says who spoke, so the beat is read as
    unattributed narration and arrives at the next turn that way too.

    So the rule is stated as an obligation rather than an option, with the tag as the thing
    that carries attribution and the prose name demoted to a supplement. The exceptions are
    made narrow and one-sided: a speaker carrying straight on may keep one tag, and re-tagging
    is always allowed, so the safe move is never the wrong one. Narration is the mirror case
    and is told to stay under a single tag, or the model starts re-tagging description instead.

    Two near-misses are named outright, because both are what an untagged reply gets *wrong*
    rather than merely unfinished. A bare quote sitting straight after somebody else's beat has
    no owner at all, and a name that has just been described staying quiet is the most
    convincing wrong answer there is — `Raph said nothing.` puts a speech verb flush against the
    next quote and Raph is precisely not the one talking.

    The structural half of this is what is new, and it is what the code alone could never
    enforce. One quote per beat, and never two characters' lines inside one paragraph: a second
    quote in a beat is where the model starts guessing, because the beat has one tag and two
    mouths. And the name in the tag has to be the name in the prose against that quote — a
    mismatch between the two is the misattribution the reader actually sees, and it is invisible
    to a check that only asks whether *a* tag exists.

    The played character is *not* excluded. Holding them back entirely read as them leaving the
    scene: the model would open on a beat for them, remember the rule, and retreat into
    scenery. So they are allowed, with the constraint that the line must be new — and on a free
    turn they are openly the model's, because otherwise nobody moves.

    `speech.normalize_reply` repairs what still slips through on the way in, and the retag pass
    in `main.run_chat` sends the reply back for the tags it missed, so this paragraph is the
    first line of defence rather than the only one — and the 🎙 control on each reply is the
    last, for what all of them get wrong.
    """
    names = [c.strip() for c in cast or () if c and c.strip()]
    if not names:
        return ""
    text = (
        "Speaker tags — how every beat is attributed. The tag is what carries the "
        "attribution: a quote without one has no speaker when the reply is read, and reaches "
        "the next turn that way. This is a rule, not a habit.\n\n"
        "Begin every beat on a new line, with its tag first and nothing before it:\n\n"
        "[narrator]\n"
        "The yard is empty. A shutter bangs somewhere above.\n\n"
        f"[char:{names[0]}]\n"
        "“You took your time,” she says. “I was starting to think you would not come.”\n\n"
        "Use [narrator] for description, environment, action, and any line that is not spoken "
        "by one character. Use [char:Name] for a line that character speaks or performs, with "
        "the name exactly as listed. Use [asleep:Name] for a beat about a character who is "
        "asleep.\n\n"
        "EVERY RUN OF SPEECH BY ONE OF THESE CHARACTERS GETS ITS OWN [char:Name] BEAT, however "
        "short it is. A line, a half-line, a single word: if one of them says it, it opens with "
        "their tag. Naming them in the prose as well is good — “Get back,” Raph said — but the "
        "prose name never stands in for the tag. Three of them trading lines is three tags, one "
        "per run, not one tag and two bare quotes.\n"
        "The single exception is the same speaker carrying straight on without interruption. "
        "Even then a second tag on the next line is never wrong, so re-tag rather than assume. "
        "A continuous run of narration is the mirror case: it stays under one [narrator] tag, "
        "with no re-tagging between sentences.\n"
        "Mind the two ways this goes wrong. A bare quote sitting directly after another "
        "character's beat has no owner until you give it one, so when two of them trade lines "
        "with nothing in between, tag each line. And a person the prose has just described "
        "staying quiet is not the speaker — “Raph said nothing.” does not make the next quote "
        "his, so if a beat names somebody who does not speak in it, say in the next beat who "
        "does. Keep a character's own action inside their own beat too: narration wedged "
        "between two lines is where a name gets glued to the wrong mouth.\n"
        "Never put a tag mid-line, never nest tags, and never tag anyone outside this list: "
        f"{', '.join(names)}.\n\n"
        "TWO THINGS ARE NOT OPTIONAL, because they are what makes a beat unambiguous:\n"
        "1. ONE quote per beat. Never put two characters' lines in the same paragraph, and "
        "never answer inside the beat that asked — the reply goes on its own tag, on its own "
        "line. A paragraph with two quotes in it has one tag over two mouths and can only be "
        "guessed at afterwards.\n"
        "2. The name in the tag is the name in the prose against that quote. If the line "
        "beside it says Raph, the tag above it says [char:Raph] and nobody else. When those "
        "two agree, a beat cannot be misread even by a reader who started mid-paragraph."
    )
    if normalize_mode(scene.get("mode")) == "character":
        who = (scene.get("player") or "").strip()
        if who and free_turn:
            text += (
                f" {who} is yours this turn, so a [char:{who}] beat is expected — for something "
                "they have not said or done already."
            )
        elif who:
            text += (
                f" {who} is the player's to move, but do not leave them mute: if the scene turns "
                f"to them, a short [char:{who}] beat of a new line or gesture is right. Never "
                "repeat one they have already given."
            )
    text += (
        "\n\nBefore you send, read the reply back line by line and ask of every quote: whose "
        "line is this, and does the line above it say so? If a quote has no tag of its own and "
        "no name physically against it, add the tag now. If the name in a tag disagrees with "
        "the name in the prose beside that quote, the tag is the one to change."
    )
    return text


def sleep_directive():
    """Sleep is a state the prose has to *say out loud*, not an absence the model infers.

    Replies keep having sleepers act as if awake, and the reader cannot tell whether the room
    is asleep at 3am or merely quiet. So the rule is explicit: name the sleeper, give them an
    `[asleep:Name]` beat when they are in view, mark every unconscious movement as sleep, make
    waking an event, and record the fact in `set_state` so it survives the turn rather than
    being reinvented each time.
    """
    return (
        "Sleep is a state, and it is always stated. Whenever anyone in this scene is asleep — "
        "at the open, after a rest, or sent under by the prose — say so plainly and name them, "
        "and keep saying it for as long as it is true. Open with a `[narrator]` beat that names "
        "who is asleep and where: \"Wren is asleep in the chair by the window, chin on her "
        "chest.\" While a sleeper is in view, give them their own `[asleep:Name]` beat.\n"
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
    """How to mark up a beat for meaning. Motion is a named vocabulary, not free CSS."""
    tags = ", ".join(f"<{t}>" for t in sorted(speech.ALLOWED))
    moves = "; ".join(f"`{name}` — {blurb}" for name, blurb in STYLE_MOVES.items())
    return (
        "Formatting prose. Beats are rendered as HTML, so a word can carry weight, colour, "
        "size and motion. Two shorthands work and are the quickest way in: `**word**` for bold "
        "and `*word*` for italic. An asterisk that pairs with nothing stays a literal "
        "asterisk.\n"
        f"Real tags work too, and this is the whole set: {tags}. A tag outside it is dropped "
        "and its text kept.\n"
        "Styling goes in a `style` attribute and only these properties survive: color, "
        "background, background-color, font-style, font-weight, font-size, font-family, "
        "font-variant, text-decoration, text-transform, letter-spacing, word-spacing, "
        "line-height, text-align, text-shadow, opacity, filter, display, transform, animation. "
        "There is no `position` and no `url()`, so styling never moves the layout and never "
        "fetches anything.\n"
        f"Motion comes from a fixed list of names: {moves}. Use the shorthand — "
        "`style=\"animation: flicker 1.4s ease-in-out 3\"` — keep durations around a second or "
        "two, and use a small count unless the thing is genuinely unending. Anything that "
        "moves or scales also needs `display: inline-block`, or the transform is ignored.\n"
        "Put the formatting inside the quote marks, not around them: a quote is split out of "
        "its paragraph as its own beat and a tag or a pair of asterisks straddling that split "
        "loses its span.\n"
        "Meaning first, decoration second. One or two devices in a beat, and plenty of beats "
        "left plain so the marked ones land. `strong` or `**` for force and stress; `em` or `*` "
        "for a whisper, an interior word, a title read aloud; `mark` for the one word that "
        "hits; `small` for an aside, a half-heard line, a voice going out; colour only where a "
        "light, an element or a mood is actually present. Do not paint a whole paragraph, do "
        "not animate every beat, and never let styling stand in for a word that should simply "
        "be there."
    )


def _scene_line(scene):
    when = (scene.get("when_at") or "").strip() or "no timeframe recorded"
    title = (scene.get("title") or "Scene").strip()
    summary = (scene.get("summary") or "").strip()
    if len(summary) > SUMMARY_CHARS:
        summary = summary[:SUMMARY_CHARS].rstrip() + "…"
    if not summary:
        return f"- {title} — {when}: not written up yet; treat title and timeframe as fixed."
    return f"- {title} — {when}: {summary}"


EARLIER = (
    "Earlier scenes in this timeline, in order. Every one of them already happened, so the "
    "present scene has to be reachable from them: do not contradict them, do not re-introduce "
    "anything they already resolved, and keep their outcomes true.\n"
)

LATER = (
    "Later scenes in this timeline, already written and equally canon. The present scene must "
    "lead into them and stay consistent with them — but the characters do not know the future, "
    "so play the present as if it is still open, unless the world gives them foresight.\n"
)


def story_blocks(scenes, current_id):
    before, after = [], []
    passed = False
    for s in scenes:
        if s["id"] == current_id:
            passed = True
            continue
        (after if passed else before).append(_scene_line(s))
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


def fit_history(history, budget):
    """The newest turns that fit, trimmed from the oldest end. Returns (kept, trimmed).

    The last message always survives — it is the turn being answered — and is cut to the
    budget if it alone overruns, so a pasted wall of text cannot squeeze out the reply.

    `trimmed` says whether anything was left behind, which is what decides if the scene's own
    summary is worth carrying as a recap: with the whole transcript present the recap would
    only repeat it.
    """
    budget = max(200, budget)
    window = history[-LIMIT:]
    kept = []
    spent = 0
    for m in reversed(window):
        content = m["content"] or ""
        size = len(content) + 8
        if kept and spent + size > budget:
            break
        if not kept and size > budget:
            kept.append({"role": m["role"], "content": content[: budget - 20].rstrip() + "…"})
            break
        kept.append({"role": m["role"], "content": content})
        spent += size
    kept.reverse()
    trimmed = len(kept) < len(history)
    return fold_roles(kept), trimmed


def assemble(world, timeline, scenes, current, sections, history, cast=(),
             turns_since_state=0, extras=(), cast_rows=(), entries=()):
    """Build the message list against a character budget.

    The order is deliberate: the preset is the contract and is never trimmed, the world's
    entries come next because they outrank old chatter, then the scene directives, the cast
    and the tags. History gets whatever is left, newest first — but never less than
    `HISTORY_FLOOR` of the budget, because a long bible that takes everything leaves the reply
    answering off a single message with no memory of the two before it. When the entries are
    short everything fits and the whole bible goes in; when they are long, the low-importance
    tail is what gives way, not the pinned facts and not the last few turns.

    When the transcript did have to be trimmed, the scene's own summary is carried just above
    it as a condensed recap, so what fell off the back is not simply gone. With the whole
    transcript in place the recap is left out rather than duplicating it.

    `sections` is the resolved preset's section list (or the built-in fallback); `extras` are
    the local additions from the world/timeline/scene chain, rendered after it. Both go
    through the same `render`, so a token works in either and an extra can never be a second
    kind of text.

    The appended directives — point of view, length, timeframe, clock, brief, agenda, state
    cadence, cast, tags, sleep and formatting — are not part of any preset. They survive a
    preset, a raw override and a deleted section, because they are the contract rather than the
    house style.

    Whether the player has just taken a turn is read off the raw history before it is trimmed,
    and decides how much of the cast the prompt opens up — see `player_just_spoke`. It is
    computed once here so the point of view and the tag rules cannot disagree about it.

    Every player turn is labelled with the name it was typed as before any of that, by
    `label_turns` — so the model reads a switch of voice in the transcript itself rather than
    inferring the whole scene from the current setting.
    """
    before, after = story_blocks(scenes, current["id"] if current else 0)
    ctx = context(world, timeline, current or {"title": ""})
    ctx["story_before"] = before
    ctx["story_after"] = after
    free_turn = not player_just_spoke(history)
    history = label_turns(history, (current or {}).get("player") or "")

    if world["use_raw_prompt"]:
        system = render(world["raw_prompt"], ctx)
    else:
        parts = [render(s["content"], ctx) for s in sections if s["enabled"]]
        parts += [render(e["content"], ctx) for e in extras if e["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    extra_parts = [point_of_view(current or {}, free_turn)]
    extra_parts.append(length_directive(current or {}))
    extra_parts.append(when_directive(current or {}))
    extra_parts.append(clock_directive(current or {}))
    brief = brief_directive(current or {})
    if brief:
        extra_parts.append(brief)
    agenda = agenda_directive(current or {})
    if agenda:
        extra_parts.append(agenda)
    extra_parts.append(state_directive(turns_since_state, has_state(current or {})))
    cast_text = cast_block(cast_rows)
    if cast_text:
        extra_parts.append(cast_text)
    speaker = speaker_directive(cast, current or {}, free_turn)
    if speaker:
        extra_parts.append(speaker)
    extra_parts.append(sleep_directive())
    extra_parts.append(style_directive())

    if before and before not in system:
        extra_parts.append(before)
    if after and after not in system:
        extra_parts.append(after)

    tail = "\n\n".join(extra_parts)

    # The entries are offered everything except the floor, so the transcript keeps a minimum
    # whatever the size of the bible. `entries_block` may still overrun for pinned rows, which
    # is why the room for history is measured against what was actually rendered.
    floor = int(CONTEXT_BUDGET_CHARS * HISTORY_FLOOR)
    spare = CONTEXT_BUDGET_CHARS - len(system) - len(tail)
    entry_text, _ = entries_block(entries, max(0, spare - floor))
    history_room = max(spare - len(entry_text), floor)
    kept, trimmed = fit_history(history, min(history_room, HISTORY_BUDGET_CHARS))

    recap = ""
    summary = ((current or {}).get("summary") or "").strip()
    if trimmed and summary:
        if len(summary) > SUMMARY_CHARS:
            summary = summary[:SUMMARY_CHARS].rstrip() + "…"
        recap = RECAP_INTRO + summary

    head = "\n\n".join(p for p in [system, entry_text, tail, recap] if p.strip())
    messages = [{"role": "system", "content": head}]
    messages.extend(kept)
    return messages
