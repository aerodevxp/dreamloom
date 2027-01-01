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

from . import tenancy

log = logging.getLogger("uvicorn.error")

DB_PATH = os.environ.get("DB_PATH", "data/worlds.db")

DATA_DIR = Path(DB_PATH).parent
# The single-user layout's thumb folder. Live code goes through `directory()`, which
# follows the signed-in account; this name is kept for the migration that moves it.
THUMB_DIR = DATA_DIR / "thumbs"


def directory():
    """Where the active account's image files live."""
    return tenancy.thumb_dir()

MAX_BYTES = 8 * 1024 * 1024

PNG = (b"\x89PNG\r\n\x1a\n", ".png", "image/png")
JPEG = (b"\xff\xd8\xff", ".jpg", "image/jpeg")
GIF = (b"GIF87a", ".gif", "image/gif")
GIF89 = (b"GIF89a", ".gif", "image/gif")
WEBP_HEAD = b"RIFF"
WEBP_MARK = b"WEBP"
WEBP = (WEBP_HEAD, ".webp", "image/webp")

MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}

# Video for social posts. Same directory and same route as the pictures: the browser needs
# range requests to scrub a clip and Starlette's FileResponse already answers those, so a
# second serving route would only be a second thing to keep authenticated.
VIDEO_MEDIA = {".mp4": "video/mp4", ".webm": "video/webm"}

MAX_VIDEO_BYTES = 64 * 1024 * 1024

# The extension may carry digits (`mp4`, `webm`) as well as letters. A letters-only class
# silently rejected every video filename the store itself had just written, and /thumbs/
# answered 404 for a file that was sitting on disk.
SAFE = re.compile(r"[A-Za-z0-9_.-]+\.[a-z0-9]{2,5}")


class ThumbError(ValueError):
    pass


def sniff(data: bytes):
    if data.startswith(PNG[0]):
        return PNG[1], PNG[2]
    if data.startswith(JPEG[0]):
        return JPEG[1], JPEG[2]
    if data.startswith(GIF[0]) or data.startswith(GIF89[0]):
        return GIF[1], GIF[2]
    if data.startswith(WEBP_HEAD) and data[8:12] == WEBP_MARK:
        return WEBP[1], WEBP[2]
    return None


def sniff_video(data: bytes):
    if len(data) > 12 and data[4:8] == b"ftyp":
        return ".mp4", "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm", "video/webm"
    return None


def to_bytes(value):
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
    if not data:
        raise ThumbError("The image was empty.")
    if len(data) > MAX_BYTES:
        raise ThumbError(f"That image is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    found = sniff(data)
    if found is None:
        raise ThumbError("That file is not a PNG, JPEG, GIF or WebP image.")
    return found[0]


def validate_media(data: bytes):
    """Extension for a social upload: an image or a video clip."""
    if not data:
        raise ThumbError("The file was empty.")
    if len(data) > MAX_VIDEO_BYTES:
        raise ThumbError(f"That file is larger than {MAX_VIDEO_BYTES // (1024 * 1024)} MB.")
    found = sniff(data)
    if found is not None:
        return found[0]
    found = sniff_video(data)
    if found is not None:
        return found[0]
    raise ThumbError("That file is not a PNG, JPEG, GIF, WebP, MP4 or WebM.")


def media_kind(name):
    """'video' for a clip, 'image' otherwise — what the templates switch on."""
    return "video" if Path(name or "").suffix.lower() in VIDEO_MEDIA else "image"


def path(name):
    base = Path(name or "").name
    if not SAFE.fullmatch(base):
        return None
    return directory() / base


def media(name):
    suffix = Path(name or "").suffix.lower()
    return MEDIA.get(suffix) or VIDEO_MEDIA.get(suffix) or "application/octet-stream"


def read(name):
    target = path(name)
    if target is None:
        return None
    try:
        return target.read_bytes()
    except OSError:
        return None


def store(data: bytes) -> str:
    ext = validate(data)
    folder = directory()
    folder.mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(16) + ext
    (folder / name).write_bytes(data)
    return name


def store_media(data: bytes) -> str:
    ext = validate_media(data)
    folder = directory()
    folder.mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(16) + ext
    (folder / name).write_bytes(data)
    return name


def drop(name):
    target = path(name)
    if target is None:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        log.warning("could not remove thumb %s", name)


# The style tail, and the only part of a suggestion that is not read off the row. Medium,
# light and the two things an image model likes to clutter a picture with are all that belong
# here — everything else is in the scene. The wording is deliberately adjective-only, because
# "a painterly illustration of…" reintroduces exactly the framing this avoids.
PROMPT_TAIL = (
    "Painterly, cinematic light, deep focus, weathered surfaces, no text, no lettering, "
    "no watermark, no frame or border."
)

# How much of any one field a suggestion will carry. A description is a paragraph of setting,
# not a camera note, so it is capped: left whole it buries the place and the people, which are
# the two things the picture is actually of.
SETTING_CHARS = 320

# Roughly the prompt ceiling every endpoint accepts. The tail is measured out first so a long
# body cannot cut the "no text" guards off the end.
PROMPT_CHARS = 1200


def _clip(text, limit=SETTING_CHARS):
    """One field, flattened to a single line and cut on a word boundary."""
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def suggest(target, row, world, looks=()):
    """A first-pass picture built from typed fields, never from prose about the row.

    Written as what a camera would see. Nothing here says what kind of document this is — no
    "illustration of the world", no "story arc", no "scene from" — and no name is put in
    quotation marks, because a quoted string invites an image model to render lettering into
    the picture. The world's name is not visible so it is not stated; the place, the moment,
    the people and the setting all are, so they are.

    Order is most specific first: the row's own location and its people lead, its title
    follows as a caption at most, and the wide setting trails as backdrop. That inversion is
    the whole point of the function — a world description first turns every picture into an
    establishing shot of nothing in particular.

    `look` is the reason the field exists. Personality is left out (a guarded, funny person is
    still a person) and only description that could be photographed is read.
    """
    bits = []

    if target == "scene":
        bits.append(_clip(row.get("location")))
        bits.append(_clip(row.get("summary")))
        bits.append(_clip(row.get("title"), 120))
    elif target == "timeline":
        bits.append(_clip(row.get("location")))
        bits.append(_clip(row.get("time"), 80))
        bits.append(_clip(row.get("agenda")))
        bits.append(_clip(row.get("title"), 120))

    bits.append(_clip(world.get("description")))
    bits.append(_clip(world.get("tone"), 120))

    if target != "world":
        people = [_clip(look, 160) for look in looks if (look or "").strip()]
        if people:
            bits.append("; ".join(people) + ".")

    body = " ".join(b for b in bits if b).strip()
    if len(body) < 24:
        body = (body + " A wide open landscape, no figures.").strip()
    return (body[:PROMPT_CHARS - len(PROMPT_TAIL) - 2].strip() + " " + PROMPT_TAIL).strip()
