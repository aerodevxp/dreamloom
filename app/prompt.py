import random
import re
from datetime import date, timedelta

from . import fields, settings

LIMIT = 40
SUMMARY_CHARS = 400

CONTEXT_BUDGET_CHARS = 24000
HISTORY_BUDGET_CHARS = 9000
ENTRY_TRUNC = 240

STATE_DUE = 2
STATE_EVERY = 3

MODE_LABELS = {"narrator": "narrator", "character": "character"}

MODE_DIRECTIVES = {
    "narrator": (
        "Point of view: the player is the narrator and speaks for the world. They describe "
        "places, events and what characters do. Write the speech and action of every character "
        "except the ones the player is currently voicing, and keep the world reacting."
    ),
    "character": (
        "Point of view: the player speaks only for {who}. Write the world around them — NPCs, "
        "environment, consequences — and never decide what {who} says or does."
    ),
}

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


def point_of_view(scene):
    mode = normalize_mode(scene.get("mode"))
    directive = MODE_DIRECTIVES[mode]
    if "{who}" in directive:
        who = (scene.get("player") or "").strip() or "their character"
        directive = directive.replace("{who}", who)
    return directive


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


def speaker_directive(cast, scene):
    names = [c.strip() for c in cast or () if c and c.strip()]
    if not names:
        return ""
    text = (
        "Speaker tags — how every beat is attributed.\n\n"
        "Begin every beat on a new line, with its tag first and nothing before it:\n\n"
        "[narrator]\n"
        "The yard is empty. A shutter bangs somewhere above.\n\n"
        f"[char:{names[0]}]\n"
        "“You took your time,” she says. “I was starting to think you would not come.”\n\n"
        "Use [narrator] for description, environment, action, and any line that is not spoken "
        "by one character. Use [char:Name] for a line that character speaks or performs, with "
        "the name exactly as listed. One tag per beat: keep a continuous run of narration, or "
        "a continuous run of a single speaker — however many paragraphs it runs to — under one "
        "tag instead of re-tagging each line. Never put a tag mid-line, never nest tags, and "
        f"never tag anyone outside this list: {', '.join(names)}.\n\n"
        "Do not lean on tags alone to make dialogue attributable. Inside a [narrator] beat, "
        "put a dialogue tag carrying the speaker's name against the quote — “Get back,” Raph "
        "said — or open the line on a dash under a [char:Name] beat. A quote with no name "
        "anywhere near it is read as narration and loses its speaker, so name them."
    )
    if normalize_mode(scene.get("mode")) == "character":
        who = (scene.get("player") or "").strip()
        if who:
            text += f" Do not write [char:{who}] beats; the player supplies those."
    return text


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


def fit_history(history, budget):
    """The newest turns that fit, trimmed from the oldest end.

    The last message always survives — it is the turn being answered — and is cut to the
    budget if it alone overruns, so a pasted wall of text cannot squeeze out the reply.
    """
    budget = max(200, budget)
    kept = []
    spent = 0
    for m in reversed(history[-LIMIT:]):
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
    return kept


def assemble(world, timeline, scenes, current, sections, history, cast=(),
             turns_since_state=0, extras=(), cast_rows=(), entries=()):
    """Build the message list against a character budget.

    The order is deliberate: the preset is the contract and is never trimmed, the world's
    entries come next because they outrank old chatter, then the scene directives, the cast
    and the tags. History gets whatever is left, newest first. When the entries are short
    everything fits and the whole bible goes in; when they are long, the low-importance tail
    is what gives way, not the pinned facts and not the last few turns.

    `sections` is the resolved preset's section list (or the built-in fallback); `extras` are
    the local additions from the world/timeline/scene chain, rendered after it. Both go
    through the same `render`, so a token works in either and an extra can never be a second
    kind of text.

    The appended directives — point of view, length, timeframe, clock, brief, agenda, state
    cadence, cast and tags — are not part of any preset. They survive a preset, a raw override
    and a deleted section, because they are the contract rather than the house style.
    """
    before, after = story_blocks(scenes, current["id"] if current else 0)
    ctx = context(world, timeline, current or {"title": ""})
    ctx["story_before"] = before
    ctx["story_after"] = after

    if world["use_raw_prompt"]:
        system = render(world["raw_prompt"], ctx)
    else:
        parts = [render(s["content"], ctx) for s in sections if s["enabled"]]
        parts += [render(e["content"], ctx) for e in extras if e["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    extra_parts = [point_of_view(current or {})]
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
    speaker = speaker_directive(cast, current or {})
    if speaker:
        extra_parts.append(speaker)

    if before and before not in system:
        extra_parts.append(before)
    if after and after not in system:
        extra_parts.append(after)

    tail = "\n\n".join(extra_parts)
    budget = CONTEXT_BUDGET_CHARS - len(system) - len(tail)
    entry_text, budget = entries_block(entries, budget)

    head = "\n\n".join(p for p in [system, entry_text, tail] if p.strip())
    messages = [{"role": "system", "content": head}]

    for m in fit_history(history, min(budget, HISTORY_BUDGET_CHARS)):
        messages.append({"role": m["role"], "content": m["content"]})
    return messages
