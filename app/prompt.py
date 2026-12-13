import os

LIMIT = int(os.environ.get("CONTEXT_MESSAGES", "40"))


def context(world, scene):
    return {
        "world_name": world["name"],
        "world_description": world["description"],
        "world_tone": world["tone"],
        "world_rules": world["rules"],
        "scene_location": scene["location"],
        "scene_time": scene["time"],
        "scene_agenda": scene["agenda"],
    }


def render(text, ctx):
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def assemble(world, scene, sections, history):
    ctx = context(world, scene)

    if world["use_raw_prompt"]:
        system = render(world["raw_prompt"], ctx)
    else:
        parts = [render(s["content"], ctx) for s in sections if s["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    messages = [{"role": "system", "content": system}]
    for m in history[-LIMIT:]:
        messages.append({"role": m["role"], "content": m["content"]})
    return messages
