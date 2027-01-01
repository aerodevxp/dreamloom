"""The Writer: journal documents the reader composes and the AI continues.

A journal is a *document*, not a transcript. The reader writes prose in a novel-style editor
and asks the model to carry on from where the page stops — the continuation is spliced into
their own text (inline) or offered as a block to accept (suggest). Nothing here touches scenes
or the chat pipeline; the only shared pieces are `llm.stream_plain` for the tool-free stream,
`fields.render` for the character's own entry, and `prompt.overview_block` for the world's
backdrop (an arc's description overrides the world's, same as everywhere else).

Why the prompt is shaped the way it is: the model is given the document's own tail as an
assistant prefill, so the completion it produces is a continuation of a sentence it is already
mid-way through rather than a reply to an instruction. That is the NovelAI behaviour, on a
chat-completions gateway that has no `/v1/completions`.
"""

import logging

from . import db, fields, llm, prompt

log = logging.getLogger("uvicorn.error")

# How much of the document tail rides along as the prefill, and how much of the body is sent
# in the user turn. A journal can grow long; the tail is what matters most for voice.
TAIL_CHARS = 1200
BODY_CHARS = 12000
RECENT_CHARS = 400
RECENT_COUNT = 2

KIND_WORD = {
    "journal": "journal",
    "letter": "letter",
    "memoir": "memoir",
    "dream": "dream",
    "note": "note",
}


def _cut_tail(text, limit=TAIL_CHARS):
    """The document's tail, cut at a paragraph boundary near `limit`.

    Cutting mid-sentence would make the prefill end with a fragment the model tries to
    re-explain. Prefer the last blank line inside the window; fall back to the last sentence
    stop; fall back to a hard slice.
    """
    text = text or ""
    if len(text) <= limit:
        return text
    window = text[-limit:]
    para = window.rfind("\n\n")
    if para > 0:
        return window[para + 2:].lstrip("\n")
    stop = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
    if stop > 0:
        return window[stop + 2:]
    return window


# Shortest shared prefix accepted as an echo when the whole prefill did not come back
# verbatim. The prefill is the document's tail (up to TAIL_CHARS); a gateway echoing it
# sends a long run of it, never a single coincidental letter. Without this floor a
# prefill ending in "s" matched a continuation starting "she" and ate its first letter.
ECHO_MIN = 12


def _strip_echo(prefill, produced):
    """Drop the prefill text if the model echoed it back before continuing.

    Some gateways ignore the prefill and answer with it repeated at the front. Stripping the
    shared prefix means the spliced text starts at the genuinely new prose. Only a real
    echo is stripped: the whole prefill returned verbatim, or a long run of it ending on a
    word boundary — a one-letter coincidence must not chop the first word of the answer.
    """
    if not produced or not prefill:
        return produced or ""
    head = produced.lstrip("\n")
    # The common case: the entire prefill came back at the front, then the continuation.
    if head.startswith(prefill):
        return head[len(prefill):].lstrip("\n")
    # A gateway that re-wrapped the tail may have trimmed it. Accept a long shared prefix
    # that ends on a word boundary, never a mid-word fragment.
    limit = min(len(prefill), len(head))
    for cut in range(limit, ECHO_MIN - 1, -1):
        if not prefill.endswith(head[:cut]):
            continue
        if cut < len(head) and head[cut].isalnum() and head[cut - 1].isalnum():
            continue
        return head[cut:].lstrip("\n")
    return produced


def build_messages(world, entry, entity=None, recent=()):
    """The three-message frame: system brief, context + instruction, then the prefill.

    Returns (messages, prefill). `prefill` is also kept so the caller can strip an echo.
    """
    kind = db.normalize_journal_kind(entry.get("kind"))
    kind_word = KIND_WORD.get(kind, "journal")
    body = (entry.get("body") or "").rstrip()
    entity = entity or {}
    who = (entity.get("name") or "").strip()
    paragraphs = db.normalize_paragraphs(entry.get("paragraphs"))
    style = (entry.get("style") or "").strip()

    if who:
        voice = (
            f"Voice: {who}, first person. Stay inside {who}'s head — only what they see, "
            f"hear, think and remember. Never slip into third-person omniscient and never "
            f"enter another character's mind: show other people only from outside, through "
            f"{who}'s eyes."
        )
    else:
        voice = (
            "Voice: first person. Stay inside the narrator's head — only what they see, "
            "hear, think and remember. Never slip into third-person omniscient and never "
            "enter another character's mind."
        )

    system_bits = [
        f"You are the drafting partner for {who or 'the writer'}'s {kind_word} in the "
        f"world of {world.get('name') or 'this setting'}. You continue a document the writer "
        "is composing. Write only the next stretch of prose — no commentary, no headings, "
        "no summary, no replying to the writer.",
        voice + " Use the same tense the document already uses.",
    ]
    if style:
        system_bits.append(f"Style: {style}")
    system_bits.append(
        "Continue from the exact point the page stops. Never repeat a sentence already "
        "written. Do not wrap the entry up, do not sign off, do not end with a closing "
        "beat — stop mid-stride so the writer can carry on. Aim for about "
        f"{paragraphs} paragraph{'s' if paragraphs != 1 else ''}."
    )
    system = "\n\n".join(system_bits)

    # Context: world backdrop, tone/rules, the character's entry, recent entries, the body.
    ctx_bits = []
    overview = prompt.overview_block(world, None)
    if overview:
        ctx_bits.append(overview)
    meta = []
    if (world.get("tone") or "").strip():
        meta.append("Tone: " + world["tone"].strip())
    if (world.get("rules") or "").strip():
        meta.append("Rules: " + world["rules"].strip())
    if meta:
        ctx_bits.append(" · ".join(meta))

    if entity:
        rendered = fields.render(entity)
        if rendered:
            ctx_bits.append(
                f"{who or 'The narrator'} — who they are:\n{rendered}"
            )

    if recent:
        lines = [f"Earlier entries by {who or 'the narrator'} (for voice continuity):"]
        for row in recent:
            title = (row.get("title") or "Untitled").strip()
            snippet = (row.get("body") or "").strip().replace("\n", " ")[:RECENT_CHARS]
            lines.append(f"--- {title}\n{snippet}")
        ctx_bits.append("\n".join(lines))

    doc = body if len(body) <= BODY_CHARS else body[-BODY_CHARS:]
    ctx_bits.append(
        "Document so far:\n<document>\n" + (doc or "(the page is still blank)") +
        "\n</document>\n\nContinue from where it stops. Write only the new prose."
    )

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(ctx_bits)},
    ]

    prefill = _cut_tail(body)
    if prefill:
        messages.append({"role": "assistant", "content": prefill})

    return messages, prefill


async def continue_entry(world, entry, entity=None, recent=(), on_delta=None):
    """Stream a continuation for one journal entry. Returns the new prose (echo stripped).

    `on_delta` receives raw pieces as they arrive so the route can stream them to the page.
    The returned text is the clean continuation to splice in.
    """
    messages, prefill = build_messages(world, entry, entity=entity, recent=recent)
    pieces = []

    def handle(chunk):
        if not chunk:
            return
        pieces.append(chunk)
        if on_delta is not None:
            try:
                on_delta(chunk)
            except Exception:
                log.exception("writer delta handler failed")

    raw = await llm.stream_plain(messages, handle)
    if not raw:
        raw = "".join(pieces)
    clean = _strip_echo(prefill, raw)
    return clean.rstrip()


def recent_for(conn, world_id, entity_id, exclude_id=None):
    """The last few entries for the same character, newest first, for voice continuity."""
    if not entity_id:
        return []
    found = db.journal_rows(conn, world_id, entity_id=entity_id, limit=RECENT_COUNT + 4)
    out = []
    for row in found:
        if exclude_id is not None and row["id"] == exclude_id:
            continue
        if not (row.get("body") or "").strip():
            continue
        out.append(row)
        if len(out) >= RECENT_COUNT:
            break
    return out
