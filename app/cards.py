"""Read SillyTavern character cards (JSON or PNG) and map them onto a world card."""

import base64
import json
import re
import struct
import zlib

from .db import normalize_kind

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CARD_KEYWORDS = {"chara", "ccv3", "character", "card"}
MAX_CARD_BYTES = 4 * 1024 * 1024

SOURCE_FIELDS = (
    ("Description", "description"),
    ("Personality", "personality"),
    ("Scenario", "scenario"),
    ("First message", "first_mes"),
    ("Example dialogue", "mes_example"),
    ("System prompt", "system_prompt"),
    ("Post-history instructions", "post_history_instructions"),
    ("Creator notes", "creator_notes"),
)

GREETING_KEYS = ("alternate_greetings", "alternate_greetings_v2")


class CardError(ValueError):
    pass


def looks_like_card(data: bytes) -> bool:
    if data.startswith(PNG_MAGIC):
        return True
    return data.lstrip()[:1] == b"{"


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "\n".join(_text(v) for v in value if _text(v))
    return str(value).strip()


def _split(value):
    if isinstance(value, str):
        return [p.strip() for p in re.split(r"[,\n]", value) if p.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _png_payloads(data: bytes):
    pos = len(PNG_MAGIC)
    found = []
    while pos + 8 <= len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        ctype = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IEND":
            break
        if ctype not in (b"tEXt", b"zTXt", b"iTXt") or b"\x00" not in body:
            continue
        keyword, _, rest = body.partition(b"\x00")
        if keyword.decode("latin-1", "replace").strip().lower() not in CARD_KEYWORDS:
            continue
        try:
            if ctype == b"tEXt":
                found.append(rest)
            elif ctype == b"zTXt":
                found.append(zlib.decompress(rest[1:]))
            else:
                compressed = rest[0]
                _, _, after_lang = rest[2:].partition(b"\x00")
                _, _, text = after_lang.partition(b"\x00")
                found.append(zlib.decompress(text) if compressed else text)
        except (zlib.error, IndexError):
            continue
    if not found:
        raise CardError("No character card is embedded in that PNG.")
    return found


def _decode(blob: bytes):
    text = blob.strip()
    if text[:1] not in (b"{", b"["):
        try:
            text = base64.b64decode(text)
        except (ValueError, TypeError):
            return None
    try:
        obj = json.loads(text.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    core = obj["data"] if isinstance(obj.get("data"), dict) else obj
    if not (_text(core.get("name")) or _text(core.get("description"))):
        return None
    return obj


def load(data: bytes) -> dict:
    if len(data) > MAX_CARD_BYTES:
        raise CardError("That card is larger than 4 MB.")
    blobs = _png_payloads(data) if data.startswith(PNG_MAGIC) else [data]
    for blob in blobs:
        card = _decode(blob)
        if card is not None:
            return card
    raise CardError("That file is not a readable character card.")


def _render_source(name: str, core: dict) -> str:
    parts = [f"# {name}"]
    for label, key in SOURCE_FIELDS:
        value = _text(core.get(key))
        if value:
            parts.append(f"## {label}\n{value}")
    return "\n\n".join(parts)


def build_world(card: dict, fallback_name: str = "") -> dict:
    core = card["data"] if isinstance(card.get("data"), dict) else card

    name = _text(core.get("name")) or fallback_name.strip() or "Imported card"
    description = _text(core.get("description"))
    personality = _text(core.get("personality"))
    scenario = _text(core.get("scenario"))
    greeting = _text(core.get("first_mes"))
    example = _text(core.get("mes_example"))
    system = _text(core.get("system_prompt"))
    post = _text(core.get("post_history_instructions"))
    notes = _text(core.get("creator_notes")) or _text(core.get("creatorcomment"))
    keywords = ", ".join(_split(core.get("tags")))

    entries = []

    body = "\n\n".join(p for p in (description, personality) if p)
    if body:
        entries.append({"kind": "npc", "name": name, "keywords": keywords, "content": body})
    if scenario:
        entries.append({
            "kind": "lore",
            "name": f"Scenario: {name}",
            "keywords": "scenario, premise, opening situation",
            "content": scenario,
        })
    if greeting:
        entries.append({
            "kind": "lore",
            "name": f"Opening message: {name}",
            "keywords": "opening, greeting, first message",
            "content": greeting,
        })

    alternates = []
    for key in GREETING_KEYS:
        alternates.extend(_split(core.get(key)) if isinstance(core.get(key), list) else [])
    for i, alt in enumerate([a for a in (_text(x) for x in alternates) if a], start=1):
        entries.append({
            "kind": "lore",
            "name": f"Alternate greeting {i}: {name}",
            "keywords": "alternate greeting, opening variant",
            "content": alt,
        })

    if example:
        entries.append({
            "kind": "lore",
            "name": f"Example dialogue: {name}",
            "keywords": "example dialogue, voice, sample lines",
            "content": example,
        })
    if notes:
        entries.append({
            "kind": "lore",
            "name": f"Creator notes: {name}",
            "keywords": "creator notes, author",
            "content": notes,
        })

    book = core.get("character_book")
    if isinstance(book, dict):
        for i, entry in enumerate(book.get("entries") or [], start=1):
            if not isinstance(entry, dict) or entry.get("enabled") is False:
                continue
            content = _text(entry.get("content"))
            if not content:
                continue
            keys = _split(entry.get("keys") or entry.get("key"))
            label = _text(entry.get("comment")) or _text(entry.get("name"))
            if not label:
                label = keys[0] if keys else f"Lorebook entry {i}"
            entries.append({
                "kind": normalize_kind(entry.get("type") or entry.get("kind")),
                "name": label,
                "keywords": ", ".join(keys),
                "content": content,
            })

    return {
        "name": name,
        "description": description,
        "tone": personality if len(personality) <= 400 else "",
        "rules": "\n\n".join(p for p in (system, post) if p),
        "source_text": _render_source(name, core),
        "entries": entries,
    }
