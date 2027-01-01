"""Read SillyTavern character cards (JSON or PNG) and map them onto a world card.

A card is prose in named boxes, and the entity schema is now typed. So the mapping is explicit
rather than a blob: the character's `description` becomes `look` (it is overwhelmingly
appearance and bearing in practice), `personality` becomes `personality`, and the whole raw
block is kept in `content` as notes so nothing is lost if the split reads wrong. Greetings,
example dialogue and the scenario become lore entries of their own.

One file is one card, but the caller may hand several over at once and fold the results into a
single world. Nothing here assumes how many there are: `build_world` produces one payload per
card and the caller merges them.
"""

import base64
import json
import re
import struct
import zlib

from .db import normalize_kind

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CARD_KEYWORDS = {"chara", "ccv3", "character", "card"}
MAX_CARD_BYTES = 4 * 1024 * 1024
DESCRIPTION_LIMIT = 600
FALLBACK_NAME = "Imported card"

CARD_HINT = (
    "\n\nThe passage is one or more character cards, not prose. Every named character is a "
    "single entry of kind npc: put their appearance in `look`, their manner in "
    "`personality`, their speech in `voice`. If several cards are present, keep their "
    "characters apart — one npc entry per card, never folded into one — and let each card's "
    "scenario, greetings, example dialogue and lorebook residue become entries of their own. "
    "Give every named person, place, faction and item its own entry rather than leaving them "
    "inside one blob."
)

SOURCE_FIELDS = (
    ("Description", "description"),
    ("Personality", "personality"),
    ("Scenario", "scenario"),
    ("First message", "first_mes"),
    ("Alternate greetings", "alternate_greetings"),
    ("Example dialogue", "mes_example"),
    ("System prompt", "system_prompt"),
    ("Post-history instructions", "post_history_instructions"),
    ("Creator notes", "creator_notes"),
    ("Character book", "character_book"),
)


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


def _clamp(text: str, limit: int = DESCRIPTION_LIMIT) -> str:
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[:limit].rsplit(" ", 1)[0] + "…"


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


def _render_book(book) -> str:
    if not isinstance(book, dict):
        return ""
    lines = []
    for entry in book.get("entries") or []:
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        content = _text(entry.get("content"))
        if not content:
            continue
        keys = _split(entry.get("keys") or entry.get("key"))
        label = _text(entry.get("comment")) or _text(entry.get("name"))
        if not label:
            label = keys[0] if keys else "lorebook entry"
        lines.append(f"### {label} ({', '.join(keys) or 'no keys'})\n{content}")
    return "\n\n".join(lines)


def _render_source(name: str, core: dict) -> str:
    """Render a card as source text, naming the character in every heading.

    Extraction is chunked on paragraph boundaries, so a section can land in a chunk that
    carries no `# name` heading above it. Repeating the name in each heading keeps every chunk
    attributable. That only matters once several cards share one source, but it costs nothing
    for one card and makes the import page's source editor easier to read as well.
    """
    parts = [f"# {name}"]
    for label, key in SOURCE_FIELDS:
        value = _render_book(core.get(key)) if key == "character_book" else _text(core.get(key))
        if value:
            parts.append(f"## {name} — {label}\n{value}")
    return "\n\n".join(parts)


def build_world(card: dict, fallback_name: str = "") -> dict:
    """Map a card onto world fields and typed seed entries.

    `seed_entries` are full entities — kind, name, keywords and a value map — so the preview
    and the extractor's fold-in both work on typed fields from the first second, before any
    model call. `content` keeps the original prose as notes so a bad split is recoverable.

    A card with no name of its own and no filename falls back to `FALLBACK_NAME`; merging two
    such cards would otherwise produce identically named entries, so the caller numbers them.
    """
    core = card["data"] if isinstance(card.get("data"), dict) else card

    name = _text(core.get("name")) or fallback_name.strip() or FALLBACK_NAME
    description = _text(core.get("description"))
    personality = _text(core.get("personality"))
    system = _text(core.get("system_prompt"))
    post = _text(core.get("post_history_instructions"))
    keywords = ", ".join(_split(core.get("tags")))

    seeds = []

    if description or personality:
        seeds.append({
            "kind": "npc",
            "name": name,
            "keywords": keywords,
            "values": {
                "look": description,
                "personality": personality,
                "content": "\n\n".join(p for p in (description, personality) if p),
            },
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
            # SillyTavern's `constant` flag is the same idea as Dreamloom's trigger mode:
            # a non-constant entry with keys is keyword-triggered ("when mentioned"), a
            # constant one is always in the prompt. Preserving it keeps an imported
            # worldbook from becoming a wall of always-on lore, exactly as ST ran it.
            seeds.append({
                "kind": normalize_kind(entry.get("type") or entry.get("kind")),
                "name": label,
                "keywords": ", ".join(keys),
                "trigger": "always" if entry.get("constant") or not keys else "keywords",
                "values": {"content": content},
            })

    return {
        "name": name,
        "description": _clamp(description),
        "tone": _clamp(personality, 400),
        "rules": "\n\n".join(p for p in (system, post) if p),
        "source_text": _render_source(name, core),
        "seed_entries": seeds,
    }
