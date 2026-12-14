import os

LIMIT = int(os.environ.get("CONTEXT_MESSAGES", "40"))
STORY_LIMIT = int(os.environ.get("SCENE_SUMMARY_CONTEXT", "5"))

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
        "scene_agenda": timeline["agenda"],
        "scene_mode": normalize_mode(timeline.get("mode")),
        "scene_player": timeline.get("player") or "",
    }


def render(text, ctx):
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def point_of_view(timeline):
    mode = normalize_mode(timeline.get("mode"))
    directive = MODE_DIRECTIVES[mode]
    if "{who}" in directive:
        who = (timeline.get("player") or "").strip() or "their character"
        directive = directive.replace("{who}", who)
    return directive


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


def assemble(world, timeline, scenes, current, sections, history):
    before, after = story_blocks(scenes, current["id"] if current else 0)
    ctx = context(world, timeline, current or {"title": ""})
    ctx["story_before"] = before
    ctx["story_after"] = after

    if world["use_raw_prompt"]:
        system = render(world["raw_prompt"], ctx)
    else:
        parts = [render(s["content"], ctx) for s in sections if s["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    extras = [point_of_view(timeline)]
    if before and before not in system:
        extras.append("Earlier scenes in this timeline:\n" + before)
    if after and after not in system:
        extras.append("Later scenes in this timeline, already written:\n" + after)

    system = "\n\n".join([system] + extras) if system.strip() else "\n\n".join(extras)

    messages = [{"role": "system", "content": system}]
    for m in history[-LIMIT:]:
        messages.append({"role": m["role"], "content": m["content"]})
    return messages
