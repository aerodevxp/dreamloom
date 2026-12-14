import os

LIMIT = int(os.environ.get("CONTEXT_MESSAGES", "40"))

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


def context(world, scene):
    return {
        "world_name": world["name"],
        "world_description": world["description"],
        "world_tone": world["tone"],
        "world_rules": world["rules"],
        "scene_location": scene["location"],
        "scene_time": scene["time"],
        "scene_agenda": scene["agenda"],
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


def assemble(world, scene, sections, history):
    ctx = context(world, scene)

    if world["use_raw_prompt"]:
        system = render(world["raw_prompt"], ctx)
    else:
        parts = [render(s["content"], ctx) for s in sections if s["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    system = f"{system}\n\n{point_of_view(scene)}" if system.strip() else point_of_view(scene)

    messages = [{"role": "system", "content": system}]
    for m in history[-LIMIT:]:
        messages.append({"role": m["role"], "content": m["content"]})
    return messages
