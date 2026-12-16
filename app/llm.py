import asyncio
import base64
import json
import logging
import re

import httpx

from . import crunch, db, settings

log = logging.getLogger("uvicorn.error")

# All of these are reassigned by refresh(), which reads the settings store. They are module
# globals rather than per-call lookups because a turn makes many calls and the values must be
# consistent within it — a change lands on the next turn, never mid-request.
#
# The literals here are the floor: an app that boots and has not yet refreshed (or whose
# settings table could not be read) still points at the documented defaults instead of at
# empty strings.
BASE_URL = "http://localhost:11434/v1"
API_KEY = "none"
MODEL = "local-model"
MAX_ROUNDS = 4
CHUNK_SIZE = 4000
MAX_CHUNKS = 60
RETRIES = 3
BACKOFF = 1.5
BACKOFF_CAP = 15.0

# Statuses that mean "the upstream is busy or briefly broken", not "the request is wrong".
# Only these earn another attempt; anything else is raised on the first try because waiting
# will not fix a 400, a 404, or a 401.
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

# Image generation, kept separate from the text model on purpose: an install can have one
# without the other, and a text round-trip must never be delayed by a picture. The image base
# URL falls back to the text one because a single local server usually serves both; the model
# has no fallback because a guessed name is a 404.
IMAGE_BASE_URL = ""
IMAGE_MODEL = ""
IMAGE_SIZE = "1024x1024"

# The model picker reads one /models route for both fields, and because the image base URL
# falls back to the text one that route is usually answering for the same server twice. A
# model list cannot say which entries are generators, so these two patterns guess: an image
# mark wins outright, and a name is only offered to the text field when it carries no image
# mark (or carries a text mark beside one, which is how "gpt-image" stays out and
# "gpt-3.5-turbo" stays in). It is a filter, not a truth — the box is still typeable.
IMAGE_MARKS = re.compile(
    r"dall-?e|gpt-image|image|imagen|flux|stable-?diffusion|diffusion|sdxl|sd[-_]?[0-9]|"
    r"kandinsky|playground|midjourney|ideogram|recraft|seedream|hidream|janus|kolors|"
    r"pixart|sana|leonardo|turbo",
    re.I,
)
TEXT_MARKS = re.compile(
    r"gpt-?(oss|[0-9])|o[0-9]\b|chat|instruct|llama|mistral|mixtral|gemma|qwen|phi|deepseek|"
    r"claude|gemini|codestral|vicuna|falcon|glm|command-r|smollm|granite|nemotron|hermes|"
    r"orca|wizard|dolphin|airoboros|openchat|zephyr|solar|minicpm|exaone",
    re.I,
)

# Markdown fences around a JSON reply, which models add whether or not they are asked not to.
FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I)


def refresh():
    """Re-read every knob from the settings store. Called at startup and after each save."""
    global BASE_URL, API_KEY, MODEL, MAX_ROUNDS, CHUNK_SIZE, MAX_CHUNKS
    global RETRIES, BACKOFF, BACKOFF_CAP, IMAGE_BASE_URL, IMAGE_MODEL, IMAGE_SIZE

    BASE_URL = (settings.value("LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
    API_KEY = settings.value("LLM_API_KEY") or "none"
    MODEL = settings.value("LLM_MODEL") or "local-model"

    # Bounds are the same ones the old _env_int/_env_float clamps used, so a typo in a box
    # lands on a workable number instead of a request that cannot succeed.
    MAX_ROUNDS = settings.number("MAX_TOOL_ROUNDS", 1, 10)
    RETRIES = settings.number("LLM_RETRIES", 1, 10)
    BACKOFF = settings.decimal("LLM_RETRY_BACKOFF", 0.0, 60.0)
    BACKOFF_CAP = settings.decimal("LLM_RETRY_BACKOFF_CAP", 0.0, 60.0)
    CHUNK_SIZE = settings.number("IMPORT_CHUNK_CHARS", 200, 100000)
    MAX_CHUNKS = settings.number("IMPORT_MAX_CHUNKS", 1, 500)

    IMAGE_MODEL = settings.value("IMAGE_MODEL").strip()
    # A blank image base is meaningful — it means "same server as the text model" — so it is
    # resolved here rather than being stored as a copy that would go stale.
    IMAGE_BASE_URL = (settings.value("IMAGE_BASE_URL") or BASE_URL).rstrip("/")
    IMAGE_SIZE = settings.value("IMAGE_SIZE").strip()


def can_image():
    """Whether image generation is configured at all.

    One flag, read by the routes and the auto-generate hook. Unset is not an error — plenty of
    installs are text only — it just means the button says so instead of firing a request
    that cannot succeed.
    """
    return bool(IMAGE_MODEL)


SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_world",
            "description": "Search the world bible for entities, locations, factions, NPCs, items and lore.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Name or topic to look up."}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_state",
            "description": (
                "Record this scene's timeframe, location, time of day and active agenda after "
                "they change. The timeframe and the clock are one moment at two grains, so they "
                "are always sent together and must carry the same day. The state belongs to "
                "this scene alone, not to the timeline. The opening stamp is not written here "
                "— it is fixed when the scene is created."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "when": {
                        "type": "string",
                        "description": (
                            "When this scene happens: the same moment as `time` at a coarser "
                            "grain — that clock's own day, never a different year from it. "
                            "Advance it whenever the prose moves the scene in time."
                        ),
                    },
                    "location": {"type": "string", "description": "Where the scene now is."},
                    "time": {
                        "type": "string",
                        "description": (
                            "The live clock: weekday, date and time of day. Advance it as the "
                            "prose moves time on, and widen it into a span — "
                            "\"late afternoon into early evening\" — if the scene runs long. "
                            "`when` must agree with the day in here."
                        ),
                    },
                    "agenda": {"type": "string", "description": "What is currently being pursued."},
                },
                "required": ["when", "location", "time", "agenda"],
            },
        },
    },
]

EXTRACT_TOOL = {
    "type": "function",
    "function": {
        "name": "save_entries",
        "description": "Save world-level fields and every extracted world entry from the text.",
        "parameters": {
            "type": "object",
            "properties": {
                "description": {"type": "string", "description": "Short high-level description of the world."},
                "tone": {"type": "string", "description": "Tone and mood of the world."},
                "rules": {"type": "string", "description": "Rules of the world: physics, magic, politics, constraints."},
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": db.KINDS,
                            },
                            "name": {"type": "string"},
                            "keywords": {
                                "type": "string",
                                "description": "Comma-separated lookup terms: aliases, epithets, related topics.",
                            },
                            "content": {"type": "string"},
                        },
                        "required": ["kind", "name", "content"],
                    },
                },
            },
            "required": ["entries"],
        },
    },
}

MERGE_TOOL = {
    "type": "function",
    "function": {
        "name": "propose_merges",
        "description": "Report every group of catalogue ids that describe the same subject.",
        "parameters": {
            "type": "object",
            "properties": {
                "groups": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ids": {
                                "type": "array",
                                "items": {"type": "integer"},
                                "description": "Two or more catalogue ids, all describing one subject.",
                            },
                            "reason": {
                                "type": "string",
                                "description": "One short clause saying why these are one subject.",
                            },
                        },
                        "required": ["ids"],
                    },
                }
            },
            "required": ["groups"],
        },
    },
}

SCENE_TOOL = {
    "type": "function",
    "function": {
        "name": "save_scene",
        "description": "Report the planned scene's opening state and its framing.",
        "parameters": {
            "type": "object",
            "properties": {
                "where": {
                    "type": "string",
                    "description": (
                        "Where this scene opens. A concrete place, consistent with the world "
                        "and with the scene before it — moved on to somewhere new if that is "
                        "where the story goes next, not simply the last place again."
                    ),
                },
                "opened_at": {
                    "type": "string",
                    "description": (
                        "The moment this scene opens, as weekday, date and clock time in the "
                        "world's own calendar — 'Tuesday 2026-03-12, mid-afternoon'. At or "
                        "after the scene before it. This stamp is fixed for the scene, and "
                        "`when` must carry its day."
                    ),
                },
                "agenda": {
                    "type": "string",
                    "description": (
                        "What is meant to happen in this scene: the pressure driving it, one "
                        "short clause. An intention, not a plot summary."
                    ),
                },
                "when": {
                    "type": "string",
                    "description": (
                        "The same moment as `opened_at`, one grain coarser and in the same "
                        "year: its day at most, plus a part of the day if useful. At or after "
                        "the previous scene's timeframe."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": "Two to five concrete words, in the world's register, unnumbered.",
                },
                "brief": {
                    "type": "string",
                    "description": "One sentence: what this scene is for.",
                },
            },
        },
    },
}

EXTRACT_SYSTEM = (
    "You are a world-building analyst. Read the passage and turn it into a world bible.\n"
    "For every distinct place, faction, character, item, rule of the world and lore fact, "
    "call save_entries with a kind, a short stable name, comma-separated lookup keywords, "
    "and a content note that keeps the specifics of the text: names, numbers, relationships, "
    "sensory detail. Split compound passages into separate entries. Write entries in third "
    "person present tense and keep them self-contained enough to be read alone.\n"
    "Fill description, tone and rules from the passage when it supports them; leave them "
    "empty otherwise. Never invent material that is not implied by the text. If the passage "
    "carries nothing new, call save_entries with an empty entries list."
)

SUMMARY_SYSTEM = (
    "You keep the running notes of a roleplay. Summarise the scene in 2 to 4 sentences of "
    "plain prose: who is present, where, when, and what changed or was decided. Fold in the "
    "previous summary if one is given. No dialogue, no second person, no commentary."
)

MERGE_SYSTEM = (
    "You are tidying a world bible. You get a catalogue, one entry per line: id | kind | "
    "name | snippet. Entries were written by different passes and by hand, so the same "
    "subject is often saved more than once.\n"
    "Find the entries that are the same subject and belong in a single entry: a nickname "
    "beside its full name, the same character written twice, the same place spelled two "
    "ways, a name with a descriptor tacked on, or one subject saved under two kinds because "
    "someone guessed wrong. Call propose_merges with groups of ids only, and a short reason "
    "for each.\n"
    "Rules: a group needs at least two ids, every id must appear in the catalogue, and no id "
    "may appear in two groups. Be conservative — two characters who know each other are not "
    "one character, a faction is not its leader, and two people who share a role are not the "
    "same person. Group only what a careful editor would fold together without asking. Return "
    "an empty list when nothing is clearly the same subject, and do not repeat a group that "
    "is already a single subject."
)

SCENE_SYSTEM = (
    "You are planning the next scene of an ongoing roleplay. You get the world, the previous "
    "scene's state and the scene this one follows, and you invent only the parts of the new "
    "scene that were left blank.\n"
    "You always open the scene, even when its title, timeframe and brief were typed by hand: "
    "`where` is the concrete location it opens in, `opened_at` is the moment it opens and "
    "`agenda` is what is meant to happen in it. All three are consistent with the previous "
    "scene and free to move on from it — another room, a later hour, wherever the arc goes "
    "next. Never invent a place the world cannot already reach.\n"
    "`opened_at` always carries a weekday, a date and a clock time, expressed in the world's "
    "own calendar when it has one, and must sit at or after the previous scene's clock — later "
    "the same day, the next morning, days on. Never earlier.\n"
    "`when` and `opened_at` are one moment at two grains, so they must carry the same date and "
    "the same year. `when` is the coarser of the two: the opening's own day at most, plus a "
    "part of the day — never a different date, never a different era, and never a copy of the "
    "one before.\n"
    "The agenda is the scene's pressure: one short clause about what is meant to happen and "
    "what somebody wants, not a recap of what already happened and not a full plot. The player "
    "will not necessarily have been shown it. The title is two to five concrete words in the "
    "world's register, never numbered and never a synopsis. The brief is one sentence naming "
    "what the scene is for: a situation with a decision in it. Do not invent proper nouns the "
    "world does not already own. Report only the fields asked for, through save_scene."
)

# Appended to SCENE_SYSTEM on the tool-free retry, where there is no function schema to
# carry the shape.
JSON_NOTE = (
    "\n\nAnswer with a single JSON object and nothing else — no prose, no markdown fence. "
    "Use only the keys listed as fields to fill in, and omit any you are unsure about."
)

# Every field a planned scene can carry. `where`, `opened_at` and `agenda` are asked for on
# every draft — the scene form has no boxes for them — and the rest only when the caller left
# them blank.
SCENE_FIELDS = ("where", "opened_at", "agenda", "title", "when", "brief")

# What a failed plan round raises and that is worth surviving: a bad payload lands as
# IndexError, KeyError or TypeError; an unparseable body as ValueError; the rest is
# transport.
PLAN_ERROR = (
    httpx.HTTPStatusError,
    httpx.TransportError,
    KeyError,
    IndexError,
    TypeError,
    ValueError,
)


def headers():
    """Auth block for a request, rebuilt per call so a settings change is picked up at once."""
    return {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }


async def _pause(attempt, response=None):
    """Wait before the next attempt.

    Doubling from BACKOFF and capped, overridden by the upstream's own `Retry-After` when it
    sends one on a 429 or 503 — obeying theirs beats guessing at ours, and the cap stops a
    server that says "600" from holding the turn for ten minutes.
    """
    delay = min(BACKOFF * (2 ** (attempt - 1)), BACKOFF_CAP)
    if response is not None:
        after = (response.headers.get("retry-after") or "").strip()
        if after:
            try:
                delay = min(float(after), BACKOFF_CAP)
            except ValueError:
                pass
    if delay > 0:
        await asyncio.sleep(delay)


async def _post(client, url, **kwargs):
    """POST, retrying transient failures up to RETRIES attempts in total.

    Non-streaming bodies are already read by the time httpx returns, so a 500 here still has
    its text in hand for the final error message. Only RETRY_STATUS earns another attempt;
    anything else is raised on the first try because it will not improve by waiting.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            resp = await client.post(url, **kwargs)
        except httpx.TransportError as exc:
            if attempt >= RETRIES:
                raise
            log.warning("%s failed (%s), attempt %d/%d — retrying",
                        url, exc.__class__.__name__, attempt, RETRIES)
            await _pause(attempt)
            continue

        if resp.status_code not in RETRY_STATUS:
            resp.raise_for_status()
            return resp
        if attempt >= RETRIES:
            resp.raise_for_status()

        log.warning("%s returned %d, attempt %d/%d — retrying",
                    url, resp.status_code, attempt, RETRIES)
        await _pause(attempt, resp)


def _resolve(name, args, raw, lookup, state):
    if name == "set_state":
        return state(args)
    return lookup(args.get("query") or raw)


def _append_result(messages, call_id, result):
    messages.append({"role": "tool", "tool_call_id": call_id, "content": result})


def _parse(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


async def _plain_round(client, messages):
    resp = await _post(
        client, f"{BASE_URL}/chat/completions", headers=headers(),
        json={"model": MODEL, "messages": messages},
    )
    return resp.json()["choices"][0]["message"].get("content") or ""


async def _stream_once(client, messages, on_delta):
    """One streamed attempt. Returns (prose written, completed tool calls), or raises.

    A failing status is read out before it is raised so the eventual error carries the
    server's own body — with a local model server a 500 usually explains itself — and so the
    retry loop above can see the status it is deciding on.
    """
    content = ""
    calls = []
    payload = {
        "model": MODEL,
        "messages": messages,
        "tools": TOOLS,
        "tool_choice": "auto",
        "stream": True,
    }
    async with client.stream(
        "POST", f"{BASE_URL}/chat/completions", headers=headers(), json=payload
    ) as resp:
        if resp.status_code >= 400:
            await resp.aread()
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            obj = _parse(data)
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}

            piece = delta.get("content")
            if piece:
                content += piece
                on_delta(piece)

            for call in delta.get("tool_calls") or []:
                index = call.get("index")
                if index is None:
                    index = len(calls)
                while len(calls) <= index:
                    calls.append({"id": "", "function": {"name": "", "arguments": ""}})
                slot = calls[index]
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]

    calls = [c for c in calls if c["function"]["name"]]
    for i, call in enumerate(calls):
        if not call["id"]:
            call["id"] = f"call_{i}"
    return content, calls


async def _stream_round(client, messages, on_delta):
    """One streamed model call, retried while nothing has been written yet.

    `on_delta` has already pushed the prose into the transcript and onto the screen, so a
    failure after the first fragment is not retried: a fresh attempt starts its own `content`
    and the caller's buffer would end up holding both copies. Up to that first fragment,
    though, the round is identical to a plain POST and is retried the same way.
    """
    attempt = 0
    written = False

    while True:
        attempt += 1

        def emit(piece):
            nonlocal written
            written = True
            on_delta(piece)

        try:
            return await _stream_once(client, messages, emit)
        except httpx.HTTPStatusError as exc:
            if written or attempt >= RETRIES:
                raise
            if exc.response.status_code not in RETRY_STATUS:
                raise
            log.warning("stream returned %d, attempt %d/%d — retrying",
                        exc.response.status_code, attempt, RETRIES)
            await _pause(attempt, exc.response)
        except httpx.TransportError as exc:
            if written or attempt >= RETRIES:
                raise
            log.warning("stream failed (%s), attempt %d/%d — retrying",
                        exc.__class__.__name__, attempt, RETRIES)
            await _pause(attempt)


async def generate(messages, lookup, state):
    """Non-streaming loop. Kept for callers that want the whole reply at once."""
    async with httpx.AsyncClient(timeout=300) as client:
        for _ in range(MAX_ROUNDS):
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": messages,
                    "tools": TOOLS,
                    "tool_choice": "auto",
                },
            )
            msg = resp.json()["choices"][0]["message"]
            calls = msg.get("tool_calls") or []

            if not calls:
                return msg.get("content") or ""

            messages.append(msg)
            for call in calls:
                name = call["function"].get("name")
                raw = call["function"].get("arguments") or "{}"
                _append_result(
                    messages, call["id"], _resolve(name, _parse(raw), raw, lookup, state)
                )

        return await _plain_round(client, messages)


async def generate_stream(messages, lookup, state, on_delta):
    """Same loop as generate(), but prose is handed to on_delta the moment it arrives.

    Tool rounds still run; the fragments written before a tool call stay in the reply. A
    server that ignores `stream` yields no deltas, so the round is retried without it.
    """
    async with httpx.AsyncClient(timeout=300) as client:
        for _ in range(MAX_ROUNDS):
            content, calls = await _stream_round(client, messages, on_delta)
            if not calls:
                if not content:
                    content = await _plain_round(client, messages)
                    if content:
                        on_delta(content)
                return content

            messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": [
                    {"id": c["id"], "type": "function", "function": c["function"]}
                    for c in calls
                ],
            })
            for call in calls:
                name = call["function"].get("name")
                raw = call["function"].get("arguments") or "{}"
                _append_result(
                    messages, call["id"], _resolve(name, _parse(raw), raw, lookup, state)
                )

        content = await _plain_round(client, messages)
        if content:
            on_delta(content)
        return content


async def summarize(title, previous, messages):
    lines = "\n\n".join(f"{m['role']}: {m['content']}" for m in messages)
    prompt = f"Scene title: {title}\n"
    if previous.strip():
        prompt += f"\nSummary so far:\n{previous.strip()}\n"
    prompt += f"\nTranscript:\n{lines}"
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": MODEL,
                "messages": [
                    {"role": "system", "content": SUMMARY_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
            },
        )
        return (resp.json()["choices"][0]["message"].get("content") or "").strip()


async def _fetch_models(base, key):
    """(status, names, note) for one base URL's model list.

    The single place `/models` is read, shared by the settings picker and the text probe so
    the two cannot report different things about the same server.

    `status` is "ok" with names, "empty" when the server answered without listing anything,
    "404" when it has no such route, a string HTTP code when it refused, or "error" when it
    could not be reached. The note is ready to show. A 404 is deliberately not an "error": a
    server that cannot enumerate may still serve completions perfectly well.
    """
    base = (base or "").strip().rstrip("/")
    if not base:
        return "error", [], "No base URL is set."
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            resp = await client.get(
                f"{base}/models",
                headers={
                    "Authorization": f"Bearer {key or 'none'}",
                    "Content-Type": "application/json",
                },
            )
    except httpx.TransportError as exc:
        return "error", [], f"Could not reach {base} ({exc.__class__.__name__})."

    if resp.status_code == 200:
        try:
            listed = resp.json().get("data") or []
        except (json.JSONDecodeError, ValueError):
            listed = []
        names = []
        for item in listed:
            if not isinstance(item, dict):
                continue
            # `id` is the OpenAI field; a couple of local forks say `name` instead.
            name = str(item.get("id") or item.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
        if not names:
            return "empty", [], f"{base} answered, but listed no models."
        return "ok", names, ""
    if resp.status_code in (401, 403):
        return str(resp.status_code), [], f"{base} rejected the key (HTTP {resp.status_code})."
    if resp.status_code == 404:
        return "404", [], f"{base} has no /models route (HTTP 404)."
    return str(resp.status_code), [], f"{base} answered HTTP {resp.status_code}: {resp.text[:160]}"


def _looks_like(name, target):
    """Whether a model name plausibly belongs to the field being filled.

    A guess, and treated as one: it only ever narrows a list that is already typeable. An
    image mark disqualifies a name from the text field unless a text mark sits beside it, which
    is what keeps "gpt-image-1" out and "gpt-3.5-turbo" in.
    """
    inspired = bool(IMAGE_MARKS.search(name))
    if target == "image":
        return inspired
    return not inspired or bool(TEXT_MARKS.search(name))


async def list_models(base="", key="", target="text"):
    """(ok, names, note) for the settings page's model picker.

    `base` and `key` come from the form, so an address you have typed but not saved can be
    listed. A blank base falls back to the live one for `target`, and a blank or masked key to
    the live key — the mask never has to be decoded in the browser.

    The image field falls back to the text server, so in the common single-server install both
    pickers read the same `/models` route and get the same list back. The endpoint has no way
    to say which entries draw pictures, so `_looks_like()` separates them and the note admits
    it. If nothing matches, the whole list is returned rather than an empty box: a misspelled
    filter must never look like a server with no models.

    Only real successes are `ok`. A server that cannot enumerate still leaves the field
    typeable; failing here must not block a save.
    """
    base = (base or "").strip()
    if not base:
        base = IMAGE_BASE_URL if target == "image" else BASE_URL
    if not key or key == settings.MASK:
        key = API_KEY

    status, names, note = await _fetch_models(base, key)
    if status != "ok":
        return False, names, note

    kind = "image" if target == "image" else "text"
    kept = [n for n in names if _looks_like(n, target)]
    if not kept:
        return True, names, (
            f"{base} lists {len(names)} model(s) and none look like {kind} models, so all "
            "are shown — pick the right one by hand."
        )
    if len(kept) < len(names):
        return True, kept, (
            f"{len(kept)} of {len(names)} look like {kind} models; the rest are hidden. "
            "Type a name it missed."
        )
    return True, kept, ""


async def probe_text() -> tuple:
    """(ok, note) for the configured text endpoint.

    Asks for the model list rather than spending a completion: it proves the base URL, the
    auth header and reachability, which is everything a wrong address gets wrong. A server
    that does not implement /models answers 404, which the note says out loud rather than
    reporting as a hard failure — it may still be perfectly usable.
    """
    if not MODEL:
        return False, "No model name is set."
    status, names, note = await _fetch_models(BASE_URL, API_KEY)
    if status == "ok":
        return True, f"Reached {BASE_URL}. It offers: {', '.join(names[:6])}."
    if status == "empty":
        return True, note
    if status == "404":
        return True, note + " That can be normal — try a turn before assuming it is wrong."
    return False, note


async def probe_image() -> tuple:
    """(ok, note) from one real generation.

    A base URL that answers a GET proves nothing about /images/generations, so this spends a
    single small image and checks the bytes are actually an image. It is a click, not a loop.
    """
    if not can_image():
        return False, "No image model is set, so generation is off."
    from . import thumbs

    try:
        data = await imagine("a plain colour swatch, flat, no text")
    except Exception as exc:
        return False, f"{IMAGE_BASE_URL} failed: {str(exc) or exc.__class__.__name__}"
    found = thumbs.sniff(data)
    if found is None:
        return False, (
            f"{IMAGE_BASE_URL} answered, but the body is not an image "
            f"({len(data)} bytes). Check the path and the response format."
        )
    return True, f"{IMAGE_BASE_URL} returned a {found[0]} image ({len(data)} bytes)."


async def propose_merges(catalogue: str, used: int, total: int) -> dict:
    """Ask the model which catalogue ids are the same subject.

    Returns the raw tool payload: {"groups": [{"ids": [...], "reason": "..."}]}. Cleaning the
    ids up is crunch.hydrate's job, not this function's.
    """
    note = ""
    if total > used:
        note = (
            f"\n\nOnly the first {used} of {total} entries are listed; "
            "propose groups from these alone."
        )
    prompt = f"Catalogue ({used} entries):\n\n{catalogue}{note}"
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": MODEL,
                "messages": [
                    {"role": "system", "content": MERGE_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                "tools": [MERGE_TOOL],
                "tool_choice": {"type": "function", "function": {"name": "propose_merges"}},
            },
        )
        msg = resp.json()["choices"][0]["message"]
        for call in msg.get("tool_calls") or []:
            raw = call["function"].get("arguments") or "{}"
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                continue
    return {}


def _picked(data, want):
    """Only the wanted keys, non-empty, trimmed. {} when the payload had nothing usable."""
    if not isinstance(data, dict):
        return {}
    got = {}
    for key in want:
        value = str(data.get(key) or "").strip()
        if value:
            got[key] = value
    return got


def _json_object(text):
    """The first JSON object in a model reply, fenced or not. {} when there is none."""
    text = FENCE.sub("", text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


async def plan_scene(world, timeline, previous, cast, want):
    """Invent the values a caller left blank for a new scene, and always its opening.

    `want` is the list of blank field names; only those keys are read back out, so anything
    already typed by hand survives untouched. `where`, `opened_at` and `agenda` are expected
    to be in it unconditionally — the new scene is placed, timed and given its intent even
    when its title, timeframe and brief were typed — and an absent answer simply falls through
    to what the scene inherited.

    `when` and `opened_at` are asked for separately, so they can come back in different years;
    db.add_scene repairs the pair on the way in. Nothing here reconciles them because the
    saving light is the arbitrary year in the opening stamp, not anything this function knows.

    Any failure is the caller's to absorb — it falls back to the inherited state and the stock
    phrases — so this returns {} rather than raising on a bad answer. The POST itself still
    retries, because a transient 500 here costs a whole scene draft.

    Two rounds, each guarded. The forced function call is what most endpoints honour and is
    tried first; a server that rejects `tools`/`tool_choice`, or a model that answers in prose
    despite one, would otherwise abort the whole scene. The retry is a plain completion with
    the shape spelled out and a JSON object parsed out of the reply — fences and stray prose
    tolerated. Only when both rounds fail does this come back empty, and the draft then opens
    on its inherited place, clock and brief.
    """
    lines = [
        f"World: {world['name']}",
        f"Description: {world['description'] or '—'}",
        f"Tone: {world['tone'] or '—'}",
        f"Rules: {world['rules'] or '—'}",
    ]
    if previous:
        lines += [
            "",
            "The scene it follows:",
            f"Title: {previous['title']}",
            f"When: {previous['when_at'] or '—'}",
            f"Opened: {previous.get('opened_at') or '—'}",
            f"Where: {previous.get('location') or '—'}",
            f"Clock: {previous.get('time') or '—'}",
            f"Agenda: {previous.get('agenda') or '—'}",
            f"What happens: {previous.get('brief') or '—'}",
            f"How it went: {previous.get('summary') or '—'}",
        ]
    if cast:
        lines += ["", "Cast: " + ", ".join(cast)]
    lines += ["", "Fill in only these fields: " + ", ".join(want)]
    prompt = "\n".join(lines)

    async with httpx.AsyncClient(timeout=120) as client:
        # The forced function call, which is the shape the endpoint is most likely to honour
        # and costs one round-trip.
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": [
                        {"role": "system", "content": SCENE_SYSTEM},
                        {"role": "user", "content": prompt},
                    ],
                    "tools": [SCENE_TOOL],
                    "tool_choice": {"type": "function", "function": {"name": "save_scene"}},
                },
            )
            msg = resp.json()["choices"][0]["message"]
            for call in msg.get("tool_calls") or []:
                try:
                    data = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    continue
                got = _picked(data, want)
                if got:
                    return got
            log.warning("scene plan returned no usable save_scene call — trying plain JSON")
        except PLAN_ERROR as exc:
            log.warning("scene plan tool round failed (%s) — trying plain JSON", exc)

        # Plain JSON with no tools: a server that rejects `tools` or `tool_choice`, or a
        # model that ignores a forced function, still gets a chance at answering.
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": [
                        {"role": "system", "content": SCENE_SYSTEM + JSON_NOTE},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            content = resp.json()["choices"][0]["message"].get("content") or ""
            return _picked(_json_object(content), want)
        except PLAN_ERROR as exc:
            log.warning("scene plan plain round failed (%s) — falling back to stock values", exc)

    return {}


def _image_bytes(resp) -> bytes:
    """Image bytes out of an image response.

    Three shapes are accepted because OpenAI-compatible image servers disagree on all of
    them: base64 inside `data[0].b64_json`, a URL to fetch from `data[0].url`, and — on a few
    local forks — the raw image as the whole body. Content type is checked before JSON is
    attempted, so a PNG body is never parsed as text.
    """
    kind = (resp.headers.get("content-type") or "").lower()
    if kind.startswith("image/"):
        return resp.content

    try:
        body = resp.json()
    except (json.JSONDecodeError, ValueError):
        return resp.content

    items = body.get("data") if isinstance(body, dict) else None
    if not items:
        return resp.content
    first = items[0] if isinstance(items[0], dict) else {}
    if first.get("b64_json"):
        try:
            return base64.b64decode(first["b64_json"])
        except (ValueError, TypeError) as exc:
            raise ValueError("The server returned unreadable image data.") from exc
    if first.get("url"):
        url = first["url"]
        if url.startswith("data:"):
            _, _, encoded = url.partition(",")
            return base64.b64decode(encoded)
        with httpx.Client(timeout=120, headers=headers()) as plain:
            fetched = plain.get(url)
            fetched.raise_for_status()
            return fetched.content
    return resp.content


async def imagine(prompt: str, reference: bytes = None) -> bytes:
    """Draw one image for `prompt` and return its bytes.

    `reference` is the world's own thumb, sent as a data URL where the API takes one; the
    style is then whatever the world already looks like rather than a fresh guess. The field
    is optional here even so — a server that ignores `image` still returns a picture.
    """
    if not IMAGE_MODEL:
        raise ValueError(
            "Image generation is not configured. Set an image model in settings "
            "(and an image base URL if it is not the same server as the text model)."
        )

    payload = {"model": IMAGE_MODEL, "prompt": prompt, "n": 1}
    if IMAGE_SIZE:
        payload["size"] = IMAGE_SIZE
    if reference:
        payload["response_format"] = "b64_json"
        payload["image"] = "data:image/png;base64," + base64.b64encode(reference).decode("ascii")

    async with httpx.AsyncClient(timeout=300) as client:
        resp = await _post(
            client, f"{IMAGE_BASE_URL}/images/generations", headers=headers(), json=payload
        )
    data = _image_bytes(resp)
    if not data:
        raise ValueError("The image endpoint returned no image.")
    return data


def _units(text):
    """Break text into the smallest pieces that still respect a boundary.

    Order of preference: blank line, single newline, sentence end, hard slice.
    """
    units = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        for line in block.split("\n"):
            line = line.strip()
            if not line:
                continue
            if len(line) <= CHUNK_SIZE:
                units.append(line)
                continue
            buf = ""
            for sentence in SENTENCE_BREAK.split(line):
                if len(sentence) > CHUNK_SIZE:
                    if buf:
                        units.append(buf)
                        buf = ""
                    for i in range(0, len(sentence), CHUNK_SIZE):
                        units.append(sentence[i:i + CHUNK_SIZE])
                    continue
                if buf and len(buf) + len(sentence) + 1 > CHUNK_SIZE:
                    units.append(buf)
                    buf = ""
                buf = f"{buf} {sentence}" if buf else sentence
            if buf:
                units.append(buf)
    return units


def _pack(units):
    chunks = []
    cur = ""
    for unit in units:
        if cur and len(cur) + len(unit) + 1 > CHUNK_SIZE:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n{unit}" if cur else unit
    if cur:
        chunks.append(cur)
    return chunks


def chunk_text(text):
    return _pack(_units(text)) or [text[:CHUNK_SIZE]]


def plan_chunks(text):
    """Return (total chunks, chunks that will actually be sent)."""
    total = len(chunk_text(text)) if text.strip() else 0
    return total, min(total, MAX_CHUNKS)


def _merge(result, data, index):
    for field in ("description", "tone", "rules"):
        value = (data.get(field) or "").strip()
        if value and not result[field]:
            result[field] = value
    for entry in data.get("entries") or []:
        name = (entry.get("name") or "").strip()
        kind = db.normalize_kind(entry.get("kind"))
        content = (entry.get("content") or "").strip()
        if not name or not content:
            continue
        fresh = {
            "kind": kind,
            "name": name,
            "keywords": (entry.get("keywords") or "").strip(),
            "content": content,
        }
        held = index.get((kind, name.lower()))
        if held is not None:
            # Same kind and name is the same thing: fold the new facts in rather than
            # dropping them, which is how a card ends up as two half characters.
            crunch.absorb(held, fresh)
            continue
        index[(kind, name.lower())] = fresh
        result["entries"].append(fresh)


def seed(result, entries):
    """Put already-trusted entries at the front, folding duplicates onto the first."""
    index = {
        (e["kind"], e["name"].lower()): e for e in result["entries"]
    }
    fresh = []
    for entry in entries:
        key = (entry["kind"], entry["name"].lower())
        held = index.get(key)
        if held is not None:
            crunch.absorb(held, entry)
            continue
        index[key] = entry
        fresh.append(entry)
    result["entries"] = fresh + result["entries"]
    result["seeded"] = len(fresh)
    return result


async def _extract_chunk(client, chunk, index, total, hint=""):
    resp = await _post(
        client,
        f"{BASE_URL}/chat/completions",
        headers=headers(),
        json={
            "model": MODEL,
            "messages": [
                {"role": "system", "content": EXTRACT_SYSTEM + hint},
                {
                    "role": "user",
                    "content": f"Passage {index + 1} of {total}:\n\n{chunk}",
                },
            ],
            "tools": [EXTRACT_TOOL],
            "tool_choice": {"type": "function", "function": {"name": "save_entries"}},
        },
    )
    msg = resp.json()["choices"][0]["message"]
    for call in msg.get("tool_calls") or []:
        raw = call["function"].get("arguments") or "{}"
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            continue
    return {}


async def extract(text, hint="", entries=None, progress=None):
    total, used = plan_chunks(text)
    chunks = chunk_text(text)[:used]
    result = {
        "description": "",
        "tone": "",
        "rules": "",
        "entries": [],
        "seeded": 0,
        "truncated": total > used,
        "chunks_used": used,
    }
    if entries:
        seed(result, entries)
    index = {(e["kind"], e["name"].lower()): e for e in result["entries"]}

    if progress:
        progress(0, len(chunks))

    async with httpx.AsyncClient(timeout=300) as client:
        for i, chunk in enumerate(chunks):
            data = await _extract_chunk(client, chunk, i, len(chunks), hint)
            _merge(result, data, index)
            if progress:
                progress(i + 1, len(chunks))

    return result
