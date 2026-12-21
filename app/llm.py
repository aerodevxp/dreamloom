import asyncio
import base64
import json
import logging
import re

import httpx

from . import crunch, db, fields, settings

log = logging.getLogger("uvicorn.error")

BASE_URL = "http://localhost:11434/v1"
API_KEY = "none"
MODEL = "local-model"
MAX_ROUNDS = 4
CHUNK_SIZE = 4000
MAX_CHUNKS = 60
RETRIES = 3
BACKOFF = 1.5
BACKOFF_CAP = 15.0

# How many times a reply may be sent back for a missing cast line before it is taken as it is.
# Each pass is a whole model call, and the common case never needs one at all — the line is
# derived in code from who the prose names — so this is the floor under a reply that names
# nobody while people are talking. One settles it; a model that cannot answer "who is in this"
# with its own text in front of it is not going to on a second try.
_RETAG_PASSES = 1

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

IMAGE_BASE_URL = ""
IMAGE_MODEL = ""
IMAGE_SIZE = "1024x1024"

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

FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I)


def _log_llm(label, **fields):
    """Log a raw LLM call's full inputs/outputs for debugging.

    Every field is dumped in full so the exact payload that reached the model can be read back
    from the server log. Strings, numbers and booleans go through repr; everything else is
    JSON-encoded with indent so a multi-message prompt reads as a structured block rather
    than a single escaped line.
    """
    parts = [f"=== LLM {label} ==="]
    for key, value in fields.items():
        if isinstance(value, (str, int, float, bool, type(None))):
            parts.append(f"  {key}: {value!r}")
        else:
            try:
                parts.append(f"  {key}: {json.dumps(value, indent=2, ensure_ascii=False)}")
            except Exception:
                parts.append(f"  {key}: <unserializable {type(value).__name__}>")
    parts.append(f"=== END LLM {label} ===")
    log.info("\n".join(parts))


def refresh():
    global BASE_URL, API_KEY, MODEL, MAX_ROUNDS, CHUNK_SIZE, MAX_CHUNKS
    global RETRIES, BACKOFF, BACKOFF_CAP, IMAGE_BASE_URL, IMAGE_MODEL, IMAGE_SIZE

    BASE_URL = (settings.value("LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
    API_KEY = settings.value("LLM_API_KEY") or "none"
    MODEL = settings.value("LLM_MODEL") or "local-model"

    MAX_ROUNDS = settings.number("MAX_TOOL_ROUNDS", 1, 10)
    RETRIES = settings.number("LLM_RETRIES", 1, 10)
    BACKOFF = settings.decimal("LLM_RETRY_BACKOFF", 0.0, 60.0)
    BACKOFF_CAP = settings.decimal("LLM_RETRY_BACKOFF_CAP", 0.0, 60.0)
    CHUNK_SIZE = settings.number("IMPORT_CHUNK_CHARS", 200, 100000)
    MAX_CHUNKS = settings.number("IMPORT_MAX_CHUNKS", 1, 500)

    IMAGE_MODEL = settings.value("IMAGE_MODEL").strip()
    IMAGE_BASE_URL = (settings.value("IMAGE_BASE_URL") or BASE_URL).rstrip("/")
    IMAGE_SIZE = settings.value("IMAGE_SIZE").strip()


def can_image():
    return bool(IMAGE_MODEL)


def _number(key, fallback, low, high):
    """A numeric setting that may not exist in the settings spec yet.

    `settings.value` hands back an empty string for an undeclared key, and `settings.number`
    would have to be told a default it does not have, so the fallback lives here instead. Junk
    and out-of-range values land on the same clamp as a missing one rather than raising.
    """
    try:
        raw = settings.value(key)
    except Exception:
        return fallback
    try:
        return max(low, min(high, int(str(raw).strip())))
    except (TypeError, ValueError):
        return fallback


def retag_passes():
    return _number("RETAG_PASSES", _RETAG_PASSES, 0, 5)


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
                    "when": {"type": "string", "description": "Same day as `time`, coarser."},
                    "location": {"type": "string", "description": "Where the scene now is."},
                    "time": {"type": "string", "description": "The live clock with weekday and date."},
                    "agenda": {"type": "string", "description": "What is currently being pursued."},
                },
                "required": ["when", "location", "time", "agenda"],
            },
        },
    },
]

# Every typed entity column, spelled out so the extractor can fill them. A single `values`
# object would be tidier in a schema but far worse for a small local model, which fills what
# it can see and skips what it cannot.
ENTRY_PROPERTIES = {
    "kind": {"type": "string", "enum": list(fields.FIELD_SPEC)},
    "name": {"type": "string"},
    "keywords": {"type": "string", "description": "Comma-separated lookup terms."},
}
for _key in fields.ALL_KEYS:
    ENTRY_PROPERTIES[_key] = {
        "type": "string",
        "description": f"See the field list. `{_key}` for the kinds that have it.",
    }

EXTRACT_TOOL = {
    "type": "function",
    "function": {
        "name": "save_entries",
        "description": "Save world-level fields and every extracted world entry from the text.",
        "parameters": {
            "type": "object",
            "properties": {
                "description": {"type": "string"},
                "tone": {"type": "string"},
                "rules": {"type": "string"},
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": ENTRY_PROPERTIES,
                        "required": ["kind", "name"],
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