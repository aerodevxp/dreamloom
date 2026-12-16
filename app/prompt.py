import random
import re
from datetime import date, timedelta

from . import settings

# Both are reassigned by refresh() so a settings change is picked up on the next turn without
# a restart. The literals are the floor for an app that has not refreshed yet.
LIMIT = 40
SUMMARY_CHARS = 400

# How long the scene state may go unwritten before the directive stops asking and starts
# telling. DUE is a suggestion, EVERY is the hard nudge. These are prompt cadence, not
# transport, so they stay here rather than in the settings store.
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

# Where in a stamp to look for the date to anchor on. A leading `YYYY-MM-DD` is the exact
# shape the fallbacks write themselves, but a stamp that reached here from a model or a hand
# edit is more likely to carry the date inside prose — "Tuesday 2026-03-12, mid-afternoon" —
# and only looking at the front made those fall straight through to today's real date. That
# is a whole wrong era, not a wrong afternoon, so the date is searched for anywhere.
STAMPED = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

# Used only when a scene is created with the timeframe box left blank. The list is about
# moving the story along without claiming detail the world may not own.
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

# Clock times for a stock opening stamp, when the model gave nothing usable. Broad parts of
# the day rather than exact minutes, so a fallback never contradicts the prose.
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

# Likewise for a blank brief. Each is a one-line premise generic enough to fit almost any
# world, so it seeds the scene without inventing setting detail.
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


def refresh():
    """Re-read the two tunables from the settings store."""
    global LIMIT, SUMMARY_CHARS
    LIMIT = settings.number("CONTEXT_MESSAGES", 1, 500)
    SUMMARY_CHARS = settings.number("SCENE_SUMMARY_CHARS", 80, 4000)


def normalize_mode(mode):
    mode = (mode or "").strip().lower()
    return mode if mode in MODE_DIRECTIVES else "narrator"


def _stamped(previous):
    """The date inside a stamp, or None. Searched for anywhere, not just at the front."""
    match = STAMPED.search((previous or "").strip())
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def suggest_when(previous):
    """A plausible next timeframe, when the scene form was left blank.

    A real date is pushed forward by a random one to two weeks so it stays ordered without
    being exact; anything else falls back to a stock phrase. Either way the new scene lands
    *after* the one before it, which is what keeps the rail a chronology.

    The date is looked for anywhere in the previous stamp, because the thing being anchored is
    an era: a scene that fell back to today's real date when the world was ten years on would
    be off by a decade rather than by an afternoon.
    """
    base = _stamped(previous)
    if base:
        return (base + timedelta(days=random.randint(1, 14))).isoformat()
    return random.choice(WHEN_FALLBACKS)


def suggest_opened(previous):
    """A concrete opening stamp — weekday, date, clock — when nothing better is available.

    The clock a scene runs on has to start somewhere and has to carry a calendar, so a failed
    or skipped model call cannot leave the start blank or vague. A date anywhere in `previous`
    is the anchor to move forward from; anything else anchors on today, which is only right
    for a world running on the real calendar.
    """
    base = _stamped(previous)
    if base is None:
        base = date.today()
    stamp = base + timedelta(days=random.randint(0, 2))
    return f"{stamp.strftime('%A')} {stamp.isoformat()}, {random.choice(CLOCK_FALLBACKS)}"


def suggest_brief():
    return random.choice(BRIEF_FALLBACKS)


def context(world, timeline, scene):
    return {
        "world_name": world["name"],
        "world_description": world["description"],
        "world_tone": world["tone"],
        "world_rules": world["rules"],
        "scene_title": scene["title"],
        # State is read off the scene, never the timeline: it belongs to the moment.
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


def when_directive(scene):
    """Anchor the scene in time, and keep the anchor honest.

    Appended rather than authored as a section, so it survives a raw prompt override and any
    section the author deleted. A scene with no timeframe is not an error — the migration
    backfills nothing it can invent and a hand-written scene may predate this — so it asks for
    one instead of asserting a blank.

    The wording ties the timeframe to the clock on purpose. The two are one moment at two
    grains and the model is asked for both, so without saying so it will happily send a
    timeframe a few years off its own clock — and the page then prints the pair side by side
    and reads as two different scenes.
    """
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
    """Hold the scene's clock: a fixed opening stamp and a moving present.

    The opening stamp is what makes a scene a moment rather than a mood, and it never moves.
    The present is what the prose is allowed to advance, and it may widen into a span once a
    scene runs long instead of ticking exact minutes forever. The clock always carries a
    weekday and a date, because "evening" alone stops sorting a week of scenes.

    It is also the authority the timeframe is derived from wherever the two are written, so
    the directive says so rather than leaving the model to guess which of its own two answers
    wins.
    """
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
    """What the scene is for. Empty when no brief was given."""
    brief = (scene.get("brief") or "").strip()
    if not brief:
        return ""
    return (
        f"Scene brief — what this scene is meant to cover: {brief}. Steer toward it without "
        "railroading; it is the point of the scene, not a script, and the player may take it "
        "somewhere better."
    )


def agenda_directive(scene):
    """What is meant to happen. Empty when there is no agenda.

    The agenda is the intended shape of the scene, so the model needs it spelled out; the
    player may not have been shown it yet, which is why the UI can blur it.
    """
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
    """Keep `set_state` on a two-to-three turn cadence, per scene.

    Appended rather than left to a prompt section, so it survives a raw prompt override and
    any section the author deleted. `turns_since` is measured from the scene's stored stamp,
    not guessed from the transcript length, so it stays honest across long scenes. The state
    is the scene's own: rewriting it here must not touch any other scene in the arc.
    """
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


def speaker_directive(cast, scene):
    """How to tag speakers, and how to make a quote attributable without a tag.

    Empty when the world has no cast to draw from. The tagging rule is spelled out with an
    example because the failure mode is invisible in the reply — an untagged wall of prose
    reads fine and only falls apart at render time, where every line is attributed blind.

    The second half matters as much as the first: tags are the model's preference, and a quote
    buried in a `[narrator]` beat is re-attributed lexically later. Naming the speaker against
    the quote — `“Get back,” Raph said` — is what makes that lexical pass land, so it is asked
    for explicitly rather than left to chance.
    """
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
    """One sibling scene as a single line: order, title, when, recap."""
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
    """Every sibling scene of the current one, earlier and later, with its timeframe.

    There is no count cap any more: an arc only holds together if the model can see all of it,
    so an earlier scene a week before this one is always in hand and always ordered. Later
    scenes are supplied for the same reason — they are fixed points the present has to reach.
    Each summary is length-capped instead, so one sprawling scene cannot crowd out the rest.
    """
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


def assemble(world, timeline, scenes, current, sections, history, cast=(),
             turns_since_state=0):
    before, after = story_blocks(scenes, current["id"] if current else 0)
    ctx = context(world, timeline, current or {"title": ""})
    ctx["story_before"] = before
    ctx["story_after"] = after

    if world["use_raw_prompt"]:
        system = render(world["raw_prompt"], ctx)
    else:
        parts = [render(s["content"], ctx) for s in sections if s["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    extras = [point_of_view(current or {})]
    extras.append(when_directive(current or {}))
    extras.append(clock_directive(current or {}))
    brief = brief_directive(current or {})
    if brief:
        extras.append(brief)
    agenda = agenda_directive(current or {})
    if agenda:
        extras.append(agenda)
    extras.append(state_directive(turns_since_state, has_state(current or {})))
    speaker = speaker_directive(cast, current or {})
    if speaker:
        extras.append(speaker)

    # The continuity section normally carries these already. Appending them again when it does
    # not (deleted section, disabled section, raw override without the tokens) is what makes
    # the sibling scenes a guarantee rather than a default.
    if before and before not in system:
        extras.append(before)
    if after and after not in system:
        extras.append(after)

    system = "\n\n".join([system] + extras) if system.strip() else "\n\n".join(extras)

    messages = [{"role": "system", "content": system}]
    for m in history[-LIMIT:]:
        messages.append({"role": m["role"], "content": m["content"]})
    return messages
