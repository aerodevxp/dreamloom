import os

LIMIT = int(os.environ.get("CONTEXT_MESSAGES", "40"))
STORY_LIMIT = int(os.environ.get("SCENE_SUMMARY_CONTEXT", "5"))

# How long the world state may go unwritten before the directive stops asking and starts
# telling. DUE is a suggestion, EVERY is the hard nudge.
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


def normalize_mode(mode):
    mode = (mode or "").strip().lower()
    return mode if mode in MODE_DIRECTIVES else "narrator"


def context(world, timeline, scene):
    return {
        "world_name": world["name"],
        "world_description": world["description"],
        "world_tone": world["tone"],
        "world_rules": world["rules"],
        "scene_title": scene["title"],
        "scene_location": timeline["location"],
        "scene_time": timeline["time"],
        "scene_when": scene.get("when_at") or "",
        "scene_agenda": timeline["agenda"],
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
    """
    when = (scene.get("when_at") or "").strip()
    if not when:
        return (
            "Scene timeframe: this scene has no timeframe recorded. Call set_state this turn "
            "with `when` filled in — a date, a time of day, an elapsed mark, whatever fits the "
            "world's own calendar — before writing the prose."
        )
    return (
        f"Scene timeframe: this scene happens at {when}. It is an anchor, not a label: when "
        "the prose moves the scene in time, call set_state with the advanced `when` on the "
        "same turn and keep it current. Do not move it for texture alone."
    )


def has_state(timeline):
    return any(
        (timeline.get(key) or "").strip() for key in ("location", "time", "agenda")
    )


def state_directive(turns_since, timeline_filled=False):
    """Keep `set_state` on a two-to-three turn cadence.

    Appended rather than left to a prompt section, so it survives a raw prompt override and
    any section the author deleted. `turns_since` is measured from the stored stamp, not
    guessed from the transcript length, so it stays honest across long scenes.
    """
    try:
        since = int(turns_since)
    except (TypeError, ValueError):
        since = 0

    if not timeline_filled:
        return (
            "World state: none is recorded for this timeline. On this turn call set_state with "
            "the location, the time of day, the active agenda and the scene's `when` as they "
            "stand, then keep them current."
        )
    if since >= STATE_EVERY:
        return (
            f"World state: {since} of your turns have gone by without writing it. Call "
            "set_state before the prose this turn and restate every field as it now stands — "
            "the location, the clock, the agenda and the scene's `when` — even if only the "
            "timeframe has moved."
        )
    if since >= STATE_DUE:
        return (
            "World state: two turns have passed. Call set_state this turn and correct whatever "
            "is now stale, including the scene's `when` if time has passed in the fiction, "
            "rather than waiting for something bigger to happen."
        )
    if since <= 0:
        return (
            "World state is freshly written. Leave it alone unless the scene actually moves "
            "this turn."
        )
    return (
        "World state: keep it honest — if the scene moves or the clock advances, call "
        "set_state as part of this turn."
    )


def speaker_directive(cast, scene):
    """How to tag speakers. Empty when the world has no cast to draw from."""
    names = [c.strip() for c in cast or () if c and c.strip()]
    if not names:
        return ""
    text = (
        "Speaker tags: begin every beat on a new line with a tag and nothing before it. "
        "Use [narrator] for description, environment, action and anything not spoken by one "
        "character. For a line spoken or performed by a cast member, tag it [char:Name] with "
        "the name exactly as listed and write their words and business under that tag. One "
        "tag per beat; several paragraphs may share it, so keep a continuous run of narration "
        "or a continuous run of one speaker under a single tag instead of re-tagging each "
        "line. Never put a tag mid-line, never nest tags, and never tag a speaker outside "
        f"this list: {', '.join(names)}."
    )
    if normalize_mode(scene.get("mode")) == "character":
        who = (scene.get("player") or "").strip()
        if who:
            text += f" Do not write [char:{who}] beats; the player supplies those."
    return text


def story_blocks(scenes, current_id):
    """Summaries of the sibling scenes around the current one, earlier and later."""
    before, after = [], []
    passed = False
    for s in scenes:
        if s["id"] == current_id:
            passed = True
            continue
        summary = (s.get("summary") or "").strip()
        if not summary:
            continue
        if passed:
            after.append(f"- {s['title']}: {summary}")
        else:
            before.append(f"- {s['title']}: {summary}")
    return "\n".join(before[-STORY_LIMIT:]), "\n".join(after[:STORY_LIMIT])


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
    extras.append(state_directive(turns_since_state, has_state(timeline)))
    speaker = speaker_directive(cast, current or {})
    if speaker:
        extras.append(speaker)
    if before and before not in system:
        extras.append("Earlier scenes in this timeline:\n" + before)
    if after and after not in system:
        extras.append("Later scenes in this timeline, already written:\n" + after)

    system = "\n\n".join([system] + extras) if system.strip() else "\n\n".join(extras)

    messages = [{"role": "system", "content": system}]
    for m in history[-LIMIT:]:
        messages.append({"role": m["role"], "content": m["content"]})
    return messages
