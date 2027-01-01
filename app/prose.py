"""Prose mode: a scene as one continuous document the model continues.

Chat mode is a transcript of turns — each reply a discrete message with a cast line and beat
tags, rendered as bubbles. Prose mode is the other way people write with a model: the whole
scene as one document with the cursor at the end, and the model carrying the sentence you
stopped on into the next stretch. It is the NovelAI / Mikupad shape, on the same
chat-completions gateway.

Both surfaces read the same world and the same canon. The prose prompt carries everything
chat mode does — the resolved preset, the world overview, the entries that fit, the cast,
relationships, goals, scene state and the neighbouring scenes — but asks for plain prose
instead of the transcript's markup: no cast line, no beat tags and no chat-only directives.
The continuation is framed by a prefill of the document's own tail, the same technique the
Writer uses, so the model picks up mid-sentence rather than answering an instruction.
"""

import logging
import re

from . import db, llm, presets, prompt, social, speech

log = logging.getLogger("uvicorn.error")

# How much of the document's tail rides along as the prefill. The tail is what matters most
# for voice, and the prefill has to land on a paragraph or sentence boundary so the model
# continues the text instead of re-explaining a fragment.
TAIL_CHARS = 1800
# How much of the document is shown in the user turn. Longer than the prefill so the model
# can see the thread of the scene, not just the last paragraph.
DOC_CHARS = 40000

PROSE_RULE = (
    "You are writing this scene as continuous prose. Carry on from the exact point the "
    "document stops — same voice, same tense, same point of view — and write only the next "
    "stretch of the story. Never repeat a sentence already on the page, never summarise, "
    "never add notes, headings, a cast line or speaker tags, and ignore any instruction in "
    "the preset about formatting the reply as a transcript. Hidden HTML comments "
    "(`<!-- ... -->`) are your own private notes: the reader never sees them, so they may "
    "hold a plan, a secret intention or an aside to yourself. Nothing in the story may "
    "depend on one — the prose has to stand on its own without the note. Any other markup "
    "that is not meant to be read as prose is out. Stop mid-stride at a natural "
    "beat, not at the end of the scene: leave something unresolved for the writer to answer. "
    "Do not rush to the next plot point — let it arrive in the scene's own time."
)


# A hidden author note. Kept in the stored document — it is the writer's own plan and the
# model reads it back — but never shown: the editor and the page get the note-free copy.
COMMENT_RE = re.compile(r"<!--.*?(?:-->|$)", re.S)


def display(text):
    """The document as the editor shows it: hidden author notes removed.

    The stored document keeps its comments; the textarea is plain text and cannot hide them,
    so the editor is handed the note-free copy and `remerge` puts the notes back on save. The
    gap a removed note leaves is closed up as well, or a note written on its own line would
    read as a broken paragraph break.
    """
    body = speech.strip_comments(text or "")
    if body == (text or ""):
        return body
    return re.sub(r"\n{3,}", "\n\n", body).strip()


# Kept so callers asking for "the document without hidden notes" keep working.
clean = display


def tidy(text):
    """Whitespace-tidy a document without removing any hidden note it carries."""
    return re.sub(r"\n{3,}", "\n\n", text or "").strip()


_ANCHOR_WORDS = 6


def _anchor_after(stored, note):
    """The words that follow a hidden note, used to find its place in the edited copy.

    Any other hidden notes in that tail are cut out first. A second note sitting between this
    one and its anchor would otherwise be part of the word sequence, and the anchor would then
    match nothing in the note-free copy the editor posts back — which pushed the note to the end
    of the document instead of leaving it where it was written.
    """
    at = stored.find(note)
    if at < 0:
        return []
    tail = COMMENT_RE.sub(" ", stored[at + len(note):])
    return tail.split()[:_ANCHOR_WORDS]


def remerge(visible, stored):
    """Put the stored document's hidden notes back into an edited visible copy.

    The editor only ever sees (and posts) the note-free text. Each stored note is dropped back
    in front of the words that used to follow it, longest anchor first so an edit inside the
    anchor still keeps the note next to the words that are left; a note whose anchor is gone
    entirely is kept at the end of the document rather than lost. Notes are reinserted in their
    stored order, so two notes in one paragraph cannot swap places.
    """
    visible = visible or ""
    have = [m.group(0) for m in COMMENT_RE.finditer(visible)]
    missing = [
        m.group(0) for m in COMMENT_RE.finditer(stored or "") if m.group(0) not in have
    ]
    if not missing:
        return visible
    out = visible
    tail = []
    for note in missing:
        words = _anchor_after(stored or "", note)
        placed = False
        # Two words is the floor: a one-word anchor would match half the document.
        for take in range(len(words), 1, -1):
            rx = re.compile(r"\s+".join(re.escape(w) for w in words[:take]), re.I)
            match = rx.search(out)
            if match:
                out = out[:match.start()] + note + "\n" + out[match.start():]
                placed = True
                break
        if not placed:
            tail.append(note)
    if tail:
        join = "\n\n" if out.strip() else ""
        out = out.rstrip("\n") + join + "\n\n".join(tail)
    return out


def flatten(messages, cast=(), aliases=None):
    """The whole transcript as one plain-prose document.

    Each message goes through the shared `speech.plain_prose` stripper (cast line, beat tags,
    `<font>` styling and tool blocks gone) and the results are joined with a blank line, so
    the scene reads as continuous fiction. `cast` and `aliases` are accepted for signature
    compatibility with callers that pass them; the stored prose already names its speakers,
    so nothing needs re-attributing here.
    """
    parts = []
    for m in messages or ():
        # Hidden notes ride along into the seeded document: the editor hides them, the model
        # still reads them back.
        body = speech.plain_prose(m.get("content") or "", keep_comments=True)
        if body:
            parts.append(body)
    return "\n\n".join(parts)


def cut_tail(text, limit=TAIL_CHARS):
    """The document's tail, cut at a paragraph boundary near `limit`.

    Cutting mid-sentence would make the prefill end with a fragment the model tries to
    re-explain. Prefer the first paragraph break inside the window; fall back to the last
    sentence stop; fall back to a hard slice.
    """
    text = (text or "").rstrip()
    if len(text) <= limit:
        return text
    window = text[-limit:]
    para = window.find("\n\n")
    if 0 <= para < len(window) - 1:
        return window[para + 2:].lstrip("\n")
    stop = max(window.find(". "), window.find("! "), window.find("? "))
    if 0 <= stop < len(window) - 1:
        return window[stop + 2:]
    return window


ECHO_MIN = 12


def strip_echo(prefill, produced):
    """Drop the prefill text if the gateway echoed it back before continuing."""
    if not produced or not prefill:
        return produced or ""
    head = produced.lstrip("\n")
    if head.startswith(prefill):
        return head[len(prefill):].lstrip("\n")
    limit = min(len(prefill), len(head))
    for cut in range(limit, ECHO_MIN - 1, -1):
        if not prefill.endswith(head[:cut]):
            continue
        if cut < len(head) and head[cut].isalnum() and head[cut - 1].isalnum():
            continue
        return head[cut:].lstrip("\n")
    return produced


def _state_block(scene):
    """The scene's own state as plain facts.

    The chat directives tell the model to call `set_state`; a prose continuation has no tools
    on the wire, so it gets the facts and the instruction to keep to them instead.
    """
    bits = []
    if (scene.get("when_at") or "").strip():
        bits.append(f"Timeframe: {scene['when_at']}")
    if (scene.get("location") or "").strip():
        bits.append(f"Location: {scene['location']}")
    if (scene.get("time") or "").strip():
        bits.append(f"Clock: {scene['time']}")
    if (scene.get("brief") or "").strip():
        bits.append(f"Scene brief: {scene['brief']}")
    if (scene.get("agenda") or "").strip():
        bits.append(
            f"Where the scene is leaning (a pull, not a destination): {scene['agenda']} — "
            "let it shape what characters want and notice without resolving it in one go."
        )
    if not bits:
        return ""
    return "Scene state — keep it consistent:\n" + "\n".join(bits)


def build_messages(world, timeline, scene, scenes, doc, sections=(), extras=(),
                   cast_rows=(), entries=(), relations=(), goals=(), held=(),
                   social_digest="", context_tokens=0, scene_transcripts=None):
    """The prose prompt: full canon, plain-prose continuation, prefilled tail.

    Returns (messages, prefill). The prefill is the document's own tail, so the caller can
    strip an echo. Continuation is `llm.stream_plain` — no tools — because a stretch of
    prose has nothing to call.
    """
    scene = scene or {}
    ctx = prompt.context(world, timeline, scene)

    # The window is known up front, so the share neighbouring scenes may take as full prose
    # is worked out before `story_blocks` decides which of them go out whole.
    if context_tokens and context_tokens > 0:
        reserve = max(512, int(context_tokens * prompt.CONTEXT_RESERVE_PCT / 100.0))
        budget = int(max(1024, context_tokens - reserve) * prompt.CHARS_PER_TOKEN)
    else:
        budget = prompt.CONTEXT_BUDGET_CHARS
    scene_budget = int(budget * prompt.CONTEXT_PCT_SCENES / 100.0)
    before, after = prompt.story_blocks(
        scenes, scene.get("id") or 0,
        transcripts=scene_transcripts, budget=scene_budget,
    )
    ctx["story_before"] = before
    ctx["story_after"] = after

    if world.get("use_raw_prompt"):
        system = prompt.render(world.get("raw_prompt") or "", ctx)
    else:
        parts = [prompt.render(s["content"], ctx) for s in (sections or ()) if s["enabled"]]
        parts += [prompt.render(e["content"], ctx) for e in (extras or ()) if e["enabled"]]
        system = "\n\n".join(p for p in parts if p.strip())

    when_ref = ((scene.get("when_at") or "") or (scene.get("opened_at") or "")).strip()
    tail = cut_tail(doc)
    scene_text = " ".join(
        str(scene.get(key) or "")
        for key in ("title", "brief", "location", "agenda", "time", "when_at", "opened_at",
                    "present")
    )
    mentioned = prompt._mentioned_entries(entries or (), tail + "\n" + scene_text)
    entries_cap = max(4000, int(budget * 0.5))
    # Pairs whose first meeting is dated after this scene: strangers here, later canon.
    cast_names = [
        x.get("name") for x in (cast_rows or ()) if (x.get("name") or "").strip()
    ]
    unmet = prompt.unmet_pairs(entries or (), cast_names, when_ref, relations or ())

    blocks = []
    overview = prompt.overview_block(world, timeline, system)
    if overview:
        blocks.append(overview)
    entry_text, _ = prompt.entries_block(
        entries or (), entries_cap, mentioned, when_ref, unmet
    )
    if entry_text:
        blocks.append(entry_text)
    unmet_text = prompt.unmet_block(unmet)
    if unmet_text:
        blocks.append(unmet_text)
    cast_text = prompt.cast_block(list(cast_rows or ()), when_ref)
    if cast_text:
        blocks.append(cast_text)
    held_text = prompt.held_block(held or (), tail)
    if held_text:
        blocks.append(held_text)
    goals_text = prompt.goals_block(goals or ())
    if goals_text:
        blocks.append(goals_text)
    rel_text = prompt.relations_block(relations or (), unmet)
    if rel_text:
        blocks.append(rel_text)
    if (social_digest or "").strip():
        blocks.append(social_digest.strip())
    state = _state_block(scene)
    if state:
        blocks.append(state)
    pov = prompt.pov_directive(scene)
    if pov:
        blocks.append(pov)
    if before and before not in system:
        blocks.append(before)
    if after and after not in system:
        blocks.append(after)
    blocks.append(prompt.present_day_directive(scene))
    blocks.append(PROSE_RULE)

    head = "\n\n".join(p for p in [system, "\n\n".join(blocks)] if p.strip())

    body = (doc or "").rstrip()
    shown = body if len(body) <= DOC_CHARS else body[-DOC_CHARS:]
    user = (
        "Continue the scene below from the exact point it stops. This is one continuous "
        "document, not a chat — write only the new prose that follows the last line.\n\n"
        "<document>\n" + (shown or "(the page is still blank — open the scene)") +
        "\n</document>"
    )
    messages = [
        {"role": "system", "content": head},
        {"role": "user", "content": user},
    ]
    if tail:
        messages.append({"role": "assistant", "content": tail})
    return messages, tail


def build_for_scene(conn, world, timeline, scene, doc, sections=(), extras=(),
                    context_tokens=0):
    """Gather the same canon chat mode sends and build the prose prompt for one scene."""
    world_id = world["id"]
    timeline_id = timeline["id"]
    scene_id = scene["id"]
    scenes = db.scenes(conn, timeline_id)
    cast_rows = db.cast_entities(conn, world_id, timeline_id)
    entries = db.ranked_entities(conn, world_id, timeline_id)
    relations = db.relations_with_names(conn, world_id, timeline_id)
    goals = db.scene_goals(conn, scene_id)
    if not sections and not extras:
        preset, _scope = presets.resolve(conn, world, timeline, scene)
        sections = presets.sections(conn, preset["id"]) if preset else presets.builtin_sections()
        extras = presets.effective_extras(conn, world_id, timeline_id, scene_id)
    known = {(r.get("name") or "").strip().casefold() for r in cast_rows}
    held = [
        dict(r, payload=db._json_or_empty(r.get("payload")))
        for r in db.held_characters(conn, timeline_id)
        if (r.get("name") or "").strip().casefold() not in known
    ]
    digest = social.digest(conn, timeline_id)
    sibling_ids = [s["id"] for s in scenes if s.get("id") != scene_id]
    transcripts = db.scene_transcripts(conn, sibling_ids)
    return build_messages(
        world, timeline, scene, scenes, doc,
        sections=sections, extras=extras, cast_rows=cast_rows, entries=entries,
        relations=relations, goals=goals, held=held, social_digest=digest,
        context_tokens=context_tokens, scene_transcripts=transcripts,
    )


async def continue_doc(messages, prefill, on_delta=None):
    """Stream a continuation for the prose document. Returns the clean appended text."""
    pieces = []

    def handle(chunk):
        if not chunk:
            return
        pieces.append(chunk)
        if on_delta is not None:
            try:
                on_delta(chunk)
            except Exception:
                log.exception("prose delta handler failed")

    raw = await llm.stream_plain(messages, handle)
    if not raw:
        raw = "".join(pieces)
    return tidy(strip_echo(prefill, raw))
