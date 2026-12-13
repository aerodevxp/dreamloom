import json
import os

import httpx

BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY", "none")
MODEL = os.environ.get("LLM_MODEL", "local-model")
MAX_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "4"))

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
