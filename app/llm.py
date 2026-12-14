import json
import os
import re

import httpx

from . import db

BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "none")
MODEL = os.environ.get("LLM_MODEL", "local-model")
MAX_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "4"))
CHUNK_SIZE = int(os.environ.get("IMPORT_CHUNK_CHARS", "4000"))
MAX_CHUNKS = int(os.environ.get("IMPORT_MAX_CHUNKS", "60"))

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
            "description": "Record the current location, time and active agenda after they change.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string", "description": "Where the scene now is."},
                    "time": {"type": "string", "description": "Time of day or elapsed time."},
                    "agenda": {"type": "string", "description": "What is currently being pursued."},
                },
                "required": ["location", "time", "agenda"],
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

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
}


async def generate(messages, lookup, state):
    async with httpx.AsyncClient(timeout=300) as client:
        for _ in range(MAX_ROUNDS):
            resp = await client.post(
                f"{BASE_URL}/chat/completions",
                headers=HEADERS,
                json={
                    "model": MODEL,
                    "messages": messages,
                    "tools": TOOLS,
                    "tool_choice": "auto",
                },
            )
            resp.raise_for_status()
            msg = resp.json()["choices"][0]["message"]
            calls = msg.get("tool_calls") or []

            if not calls:
                return msg.get("content") or ""

            messages.append(msg)
            for call in calls:
                name = call["function"].get("name")
                raw = call["function"].get("arguments") or "{}"
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    args = {}

                if name == "set_state":
                    result = state(args)
                else:
                    result = lookup(args.get("query") or raw)

                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result,
                })

        resp = await client.post(
            f"{BASE_URL}/chat/completions",
            headers=HEADERS,
            json={"model": MODEL, "messages": messages},
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"].get("content") or ""


async def summarize(title, previous, messages):
    lines = "\n\n".join(f"{m['role']}: {m['content']}" for m in messages)
    prompt = f"Scene title: {title}\n"
    if previous.strip():
        prompt += f"\nSummary so far:\n{previous.strip()}\n"
    prompt += f"\nTranscript:\n{lines}"
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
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
        resp.raise_for_status()
        return (resp.json()["choices"][0]["message"].get("content") or "").strip()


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


def _merge(result, data, seen):
    for field in ("description", "tone", "rules"):
        value = (data.get(field) or "").strip()
        if value and not result[field]:
            result[field] = value
    for entry in data.get("entries") or []:
        name = (entry.get("name") or "").strip()
        kind = db.normalize_kind(entry.get("kind"))
        content = (entry.get("content") or "").strip()
        key = (kind, name.lower())
        if not name or not content or key in seen:
            continue
        seen.add(key)
        result["entries"].append({
            "kind": kind,
            "name": name,
            "keywords": (entry.get("keywords") or "").strip(),
            "content": content,
        })


def seed(result, entries):
    """Put already-trusted entries at the front and mark them seen."""
    seen = {(e["kind"], e["name"].lower()) for e in result["entries"]}
    fresh = []
    for entry in entries:
        key = (entry["kind"], entry["name"].lower())
        if key in seen:
            continue
        seen.add(key)
        fresh.append(entry)
    result["entries"] = fresh + result["entries"]
    result["seeded"] = len(fresh)
    return result


async def _extract_chunk(client, chunk, index, total, hint=""):
    resp = await client.post(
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
    resp.raise_for_status()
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
    seen = {(e["kind"], e["name"].lower()) for e in result["entries"]}

    if progress:
        progress(0, len(chunks))

    async with httpx.AsyncClient(timeout=300) as client:
        for i, chunk in enumerate(chunks):
            data = await _extract_chunk(client, chunk, i, len(chunks), hint)
            _merge(result, data, seen)
            if progress:
                progress(i + 1, len(chunks))

    return result
