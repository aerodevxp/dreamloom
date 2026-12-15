import asyncio
import json
import logging
import os
import re

import httpx

from . import crunch, db

log = logging.getLogger("uvicorn.error")

BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "none")
MODEL = os.environ.get("LLM_MODEL", "local-model")
MAX_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "4"))
CHUNK_SIZE = os.environ.get("IMPORT_CHUNK_CHARS", "4000")
MAX_CHUNKS = int(os.environ.get("IMPORT_MAX_CHUNKS", "60"))


def _env_int(name, default, low=1, high=10):
    """Env var as an int, clamped. A typo in .env must not stop the process importing."""
    try:
        return max(low, min(high, int(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


def _env_float(name, default, low=0.0, high=60.0):
    try:
        return max(low, min(high, float(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


# How many attempts in total, so the default of 3 is "the first try and two retries". The
# upstream is a local model server that 500s when it runs the context out or a worker dies, and
# neither is permanent — but a 4xx is, so status decides whether the budget is spent at all.
RETRIES = _env_int("LLM_RETRIES", 3)
# Backoff base, doubling per attempt and capped. A local server recovers in a second or two;
# the cap only stops a long chain of 503s from parking a turn for a minute.
BACKOFF = _env_float("LLM_RETRY_BACKOFF", 1.5, high=10.0)
BACKOFF_CAP = _env_float("LLM_RETRY_BACKOFF_CAP", 15.0, high=60.0)

# Worth another attempt: the upstream broke, was briefly unreachable, or asked to be slowed.
# Everything else — 400, 401, 404, 422 — is a verdict and is raised on the first try.
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}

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
                "they change. The state belongs to this scene alone, not to the timeline. The "
                "opening stamp is not written here — it is fixed when the scene is created."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "when": {
                        "type": "string",
                        "description": (
                            "The moment this scene happens, in the world's own terms: a date, "
                            "a time of day, an elapsed mark. Advance it whenever the prose "
                            "moves the scene in time."
                        ),
                    },
                    "location": {"type": "string", "description": "Where the scene now is."},
                    "time": {
                        "type": "string",
                        "description": (
                            "The live clock: weekday, date and time of day. Advance it as the "
                            "prose moves time on, and widen it into a span — "
                            "\"late afternoon into early evening\" — if the scene runs long."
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
                        "after the scene before it. This stamp is fixed for the scene."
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
                        "When the scene happens, at or after the previous scene: a date, a "
                        "time of day, an elapsed mark — in the world's own terms. Coarser than "
                        "`opened_at` and consistent with it."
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
    "the same day, the next morning, days on. Never earlier. `when` is the coarser timeframe "
    "and has to agree with it; never a copy of the one before.\n"
    "The agenda is the scene's pressure: one short clause about what is meant to happen and "
    "what somebody wants, not a recap of what already happened and not a full plot. The player "
    "will not necessarily have been shown it. The title is two to five concrete words in the "
    "world's register, never numbered and never a synopsis. The brief is one sentence naming "
    "what the scene is for: a situation with a decision in it. Do not invent proper nouns the "
    "world does not already own. Report only the fields asked for, through save_scene."
)

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
}

# Every field a planned scene can carry. `where`, `opened_at` and `agenda` are asked for on
# every draft — the scene form has no boxes for them — and the rest only when the caller left
# them blank.
SCENE_FIELDS = ("where", "opened_at", "agenda", "title", "when", "brief")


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
        client, f"{BASE_URL}/chat/completions", headers=HEADERS,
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
        "POST", f"{BASE_URL}/chat/completions", headers=HEADERS, json=payload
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
                headers=HEADERS,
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
            headers=HEADERS,
            json={
                "model": MODEL,
                "messages": [
                    {"role": "system", "content": SUMMARY_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
            },
        )
        return (resp.json()["choices"][0]["message"].get("content") or "").strip()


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
            headers=HEADERS,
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


async def plan_scene(world, timeline, previous, cast, want):
    """Invent the values a caller left blank for a new scene, and always its opening.

    `want` is the list of blank field names; only those keys are read back out, so anything
    already typed by hand survives untouched. `where`, `opened_at` and `agenda` are expected
    to be in it unconditionally — the new scene is placed, timed and given its intent even
    when its title, timeframe and brief were typed — and an absent answer simply falls through
    to what the scene inherited.

    Any failure is the caller's to absorb — it falls back to the inherited state and the stock
    phrases — so this returns {} rather than raising on a bad answer. The POST itself still
    retries, because a transient 500 here costs a whole scene draft.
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
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=HEADERS,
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
            return {
                key: str(data.get(key) or "").strip()
                for key in want
                if str(data.get(key) or "").strip()
            }
    return {}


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
        headers=HEADERS,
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
