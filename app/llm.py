import json
import os

import httpx

BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "none")
MODEL = os.environ.get("LLM_MODEL", "local-model")
MAX_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "4"))
CHUNK_SIZE = int(os.environ.get("IMPORT_CHUNK_CHARS", "4000"))
MAX_CHUNKS = int(os.environ.get("IMPORT_MAX_CHUNKS", "60"))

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
    }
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
                                "enum": ["location", "faction", "npc", "item", "lore", "rule"],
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

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
}


async def generate(messages, lookup):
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
                raw = call["function"].get("arguments") or "{}"
                try:
                    query = json.loads(raw).get("query", "")
                except json.JSONDecodeError:
                    query = raw
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": lookup(query),
                })

        resp = await client.post(
            f"{BASE_URL}/chat/completions",
            headers=HEADERS,
            json={"model": MODEL, "messages": messages},
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"].get("content") or ""


def chunk_text(text):
    paras = [p.strip() for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
    chunks = []
    cur = ""
    for p in paras:
        while len(p) > CHUNK_SIZE:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(p[:CHUNK_SIZE])
            p = p[CHUNK_SIZE:]
        if cur and len(cur) + len(p) + 2 > CHUNK_SIZE:
            chunks.append(cur)
            cur = ""
        cur = (cur + "\n\n" + p).strip() if cur else p
    if cur:
        chunks.append(cur)
    return chunks[:MAX_CHUNKS] or [text[:CHUNK_SIZE]]


async def _extract_chunk(client, chunk, index, total):
    resp = await client.post(
        f"{BASE_URL}/chat/completions",
        headers=HEADERS,
        json={
            "model": MODEL,
            "messages": [
                {"role": "system", "content": EXTRACT_SYSTEM},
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


async def extract(text):
    chunks = chunk_text(text)
    result = {"description": "", "tone": "", "rules": "", "entries": []}
    seen = set()

    async with httpx.AsyncClient(timeout=300) as client:
        for i, chunk in enumerate(chunks):
            data = await _extract_chunk(client, chunk, i, len(chunks))
            for field in ("description", "tone", "rules"):
                value = (data.get(field) or "").strip()
                if value and not result[field]:
                    result[field] = value
            for entry in data.get("entries") or []:
                name = (entry.get("name") or "").strip()
                kind = (entry.get("kind") or "lore").strip().lower()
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

    return result
