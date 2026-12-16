"""Thumbnail files for worlds, timelines and scenes.

Kept on disk, in a directory beside the database, rather than in the database or under
/static:

  * beside the database, because it is already the thing that is mounted on a volume and
    has to survive a rebuild. A thumb directory anywhere else is lost on `docker compose up
    --build`.
  * not in the database, because a row per image makes every backup a blob and every read a
    full row fetch for bytes the browser could cache.
  * not under /static, because BasicAuth deliberately lets /static through unauthenticated.
    Thumbs carry world names, scene titles and image prompts, so they are served by an
    authenticated route in main.py instead.

Filenames are random and content-typed by magic bytes, never by the uploaded name: two
scenes called the same thing must not collide, and a `.png` that is really a JPEG still has
to render.
"""

import base64
import logging
import os
import re
import secrets
from pathlib import Path

log = logging.getLogger("uvicorn.error")

# The same variable and the same default db.DB_PATH uses, read here instead of imported.
# Importing db would close a cycle — db imports thumbs for drop_thumb(), so thumbs importing
# db means db is still half-built when this module executes and db.DB_PATH does not exist
# yet. thumbs is a leaf utility on the filesystem; it should not need the database module at
# all. The default must stay in step with db.DB_PATH.
DB_PATH = os.environ.get("DB_PATH", "data/worlds.db")

DATA_DIR = Path(DB_PATH).parent
THUMB_DIR = DATA_DIR / "thumbs"

MAX_BYTES = 8 * 1024 * 1024

# Magic bytes → extension and media type. Only formats every browser renders natively, and
# only ones an image endpoint or a file picker actually produces.
PNG = (b"\x89PNG\r\n\x1a\n", ".png", "image/png")
JPEG = (b"\xff\xd8\xff", ".jpg", "image/jpeg")
GIF = (b"GIF87a", ".gif", "image/gif")
GIF89 = (b"GIF89a", ".gif", "image/gif")
WEBP_HEAD = b"RIFF"
WEBP_MARK = b"WEBP"
WEBP = (WEBP_HEAD, ".webp", "image/webp")

MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}

# A stored filename is always one we made, but it is still normalised on the way back out so
# a hand-edited column can never walk out of the directory.
SAFE = re.compile(r"[A-Za-z0-9_-]+\.[a-z]{3,4}")


class ThumbError(ValueError):
    pass


def sniff(data: bytes):
    """(extension, media type) for the image magic in `data`, or None.

    WEBP is two markers with a length between them, so it cannot be a plain prefix test: the
    RIFF header is checked, then the WEBP tag at offset 8, where the format puts it.
    """
    if data.startswith(PNG[0]):
        return PNG[1], PNG[2]
    if data.startswith(JPEG[0]):
        return JPEG[1], JPEG[2]
    if data.startswith(GIF[0]) or data.startswith(GIF89[0]):
        return GIF[1], GIF[2]
    if data.startswith(WEBP_HEAD) and data[8:12] == WEBP_MARK:
        return WEBP[1], WEBP[2]
    return None


def to_bytes(value):
    """Image bytes from an upload: base64 text, a data URL, or raw bytes."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    text = (value or "").strip()
    if not text:
        raise ThumbError("The image was empty.")
    if text.startswith("data:"):
        _, _, text = text.partition(",")
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise ThumbError("The image could not be decoded.") from exc


def validate(data: bytes):
    """Extension for `data`, or raise. Size first: a 40 MB upload need not be sniffed."""
    if not data:
        raise ThumbError("The image was empty.")
    if len(data) > MAX_BYTES:
        raise ThumbError(f"That image is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    found = sniff(data)
    if found is None:
        raise ThumbError("That file is not a PNG, JPEG, GIF or WebP image.")
    return found[0]


def path(name):
    """Absolute path for a stored name. Non-conforming names are refused, not followed."""
    base = Path(name or "").name
    if not SAFE.fullmatch(base):
        return None
    return THUMB_DIR / base


def media(name):
    return MEDIA.get(Path(name or "").suffix.lower(), "application/octet-stream")


def read(name):
    """Bytes of a stored thumb, or None. Used as a style reference, never for serving."""
    target = path(name)
    if target is None:
        return None
    try:
        return target.read_bytes()
    except OSError:
        return None


def store(data: bytes) -> str:
    """Write image bytes under a fresh random name and return it."""
    ext = validate(data)
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(16) + ext
    (THUMB_DIR / name).write_bytes(data)
    return name


def drop(name):
    """Delete a stored thumb. Best effort — a missing file is not an error worth raising."""
    target = path(name)
    if target is None:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        log.warning("could not remove thumb %s", name)


PROMPT_TAIL = (
    "Painterly illustration, cinematic light, no text, no lettering, no watermark, "
    "no frame or border."
)


def suggest(target, row, world):
    """A first-pass image prompt from the row's own text.

    Deliberately cheap and literal: the point is a usable starting image, not a prompt
    engineer. The world's tone is carried at every level because it is the one field that
    decides whether the result reads as the same setting, and the tail keeps the output
    usable as a thumbnail rather than as a poster with titles on it.
    """
    tone = (world.get("tone") or "").strip()
    style = f" Tone: {tone}." if tone else ""
    name = (world.get("name") or "an unnamed world").strip()

    if target == "world":
        body = (world.get("description") or "").strip()
        head = f'An establishing illustration of the world "{name}".'
        scene = ""
    elif target == "timeline":
        head = f'An illustration of a story arc in the world "{name}".'
        body = (row.get("title") or "").strip()
        scene = (world.get("description") or "").strip()
    else:
        head = f'An illustration of a scene from the world "{name}".'
        scene = (row.get("summary") or "").strip()
        body = " ".join(
            p for p in (
                (row.get("title") or "").strip(),
                (row.get("brief") or "").strip(),
                (row.get("location") or "").strip(),
            ) if p
        )

    parts = [head]
    if body:
        parts.append(body)
    if scene and scene != body:
        parts.append(scene)
    parts.append(style.strip())
    parts.append(PROMPT_TAIL)
    return " ".join(p for p in parts if p).strip()[:1200]
