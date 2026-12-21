"""Runtime configuration, editable from the UI.

Every knob here used to be read from the environment at import time, which made an .env edit
plus a container restart the only way to point the app at a different model server. That is
wrong for values which legitimately differ per user and per install, so they live in a table
now and the environment becomes the fallback layer rather than the only layer.

Three rules hold this together:

  * Only keys in SPEC are written. An unknown name posted from a form is dropped, so a typo
    can never create a setting nothing reads.
  * A blank value means *not overridden*. value() falls through to the environment and then
    to the default in SPEC, which is why clearing the password box restores the default
    rather than producing an empty password that matches nothing.
  * Secrets are masked on the way out and only rewritten when they actually change. The form
    posts the mask back untouched; save() skips it.

The cache is a plain module dict, cleared on every write. The app is one process, so there is
nothing to coordinate, and reads sit in the hot path of every model call.
"""

import logging
import os

from . import db

log = logging.getLogger("uvicorn.error")

# What the secret inputs render when a value is already stored.
MASK = "••••••••"

STR = "str"
SECRET = "secret"
INT = "int"

# key -> (default, kind, help). The default is what value() returns when neither the table nor
# the environment has anything, so it is also the reset target.
SPEC = {
    "LLM_BASE_URL": (
        "http://localhost:11434/v1",
        STR,
        "Base URL of the OpenAI-compatible text server. /chat/completions is appended to it.",
    ),
    "LLM_MODEL": ("local-model", STR, "Model name sent on every text call."),
    "LLM_API_KEY": ("none", SECRET, "Bearer token for the text server. Most local servers ignore it."),
    "IMAGE_MODEL": (
        "",
        STR,
        "Model for thumbnails. Blank leaves generation off; uploads still work.",
    ),
    "IMAGE_BASE_URL": ("", STR, "Base URL of the image server. Blank reuses the text base URL."),
    "IMAGE_SIZE": ("1024x1024", STR, "Size passed to the image endpoint."),
    "MAX_TOOL_ROUNDS": (
        "4",
        INT,
        "Tool-calling rounds allowed per turn before the model is made to answer.",
    ),
    "LLM_RETRIES": ("3", INT, "Total attempts for one retryable upstream failure."),
    "LLM_RETRY_BACKOFF": ("1.5", STR, "Base seconds between retries; doubles each attempt."),
    "LLM_RETRY_BACKOFF_CAP": ("15", STR, "Ceiling on that wait."),
    "CONTEXT_MESSAGES": ("40", INT, "Turns of transcript sent to the model."),
    "SCENE_SUMMARY_CHARS": ("400", INT, "How much of one sibling scene's summary is carried."),
    "SUMMARY_EVERY_MESSAGES": ("15", INT, "Turns between recap checkpoints inside a long scene."),
    "IMPORT_CHUNK_CHARS": ("4000", INT, "Characters per extraction passage."),
    "IMPORT_MAX_CHUNKS": ("60", INT, "Passages an import may send before it truncates."),
    "APP_USER": ("admin", STR, "Basic auth user name."),
    "APP_PASSWORD": ("changeme", SECRET, "Basic auth password."),
    "FONT_SCALE": ("1.0", STR, "Global text size multiplier, applied on every page."),
}

GROUPS = [
    (
        "Text model",
        "Where the prose comes from. Base URL without a trailing slash; the path is appended.",
        ["LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"],
    ),
    (
        "Images",
        "Thumbnails attach to worlds, timelines and scenes. With no model set, the Generate "
        "buttons say so and uploads still work.",
        ["IMAGE_MODEL", "IMAGE_BASE_URL", "IMAGE_SIZE"],
    ),
    (
        "Generation",
        "How hard a failing upstream is retried, and how many tool rounds a turn may spend.",
        ["MAX_TOOL_ROUNDS", "LLM_RETRIES", "LLM_RETRY_BACKOFF", "LLM_RETRY_BACKOFF_CAP"],
    ),
    (
        "Context",
        "How much history and how much of a sibling scene's recap reaches the prompt, and how "
        "an import is sliced.",
        [
            "CONTEXT_MESSAGES",
            "SCENE_SUMMARY_CHARS",
            "SUMMARY_EVERY_MESSAGES",
            "IMPORT_CHUNK_CHARS",
            "IMPORT_MAX_CHUNKS",
        ],
    ),
    (
    (
        "Display",
        "Global text size. The multiplier feeds the --font-scale variable in base.html.",
        ["FONT_SCALE"],
    ),
        "Access",
        "Basic auth. Changing the password challenges the redirect that follows — that prompt is "
        "the new pair being requested, and the old one stops working at once.",
        ["APP_USER", "APP_PASSWORD"],
    ),
]

# The two model fields are the only ones a server can answer for itself, so they get a picker
# instead of a bare box. Each draws its list from its own base URL; both sign the call with the
# text key, because the image server is normally the same host and the same credentials.
MODEL_SOURCES = {"LLM_MODEL": "LLM_BASE_URL", "IMAGE_MODEL": "IMAGE_BASE_URL"}
MODEL_KEY = "LLM_API_KEY"

_cache = None


def _env(key):
    return (os.environ.get(key) or "").strip()


def _rows():
    """Every override currently stored. Cached until something writes."""
    global _cache
    if _cache is None:
        try:
            with db.session() as conn:
                _cache = {
                    r["key"]: r["value"]
                    for r in conn.execute("SELECT key, value FROM setting")
                    if (r["value"] or "") != ""
                }
        except Exception:
            # A settings table that cannot be read must not stop the app booting: the
            # environment and the defaults still describe a working install.
            log.exception("could not read settings — falling back to the environment")
            _cache = {}
    return _cache


def value(key):
    """Live value for one key: override, else environment, else default."""
    if key not in SPEC:
        raise KeyError(key)
    stored = _rows().get(key)
    if stored is not None:
        return stored
    return _env(key) or SPEC[key][0]


def number(key, low, high):
    """value() as an int, clamped. A typo in a box must not stop a turn mid-request."""
    try:
        parsed = int(str(value(key)).strip())
    except (TypeError, ValueError):
        parsed = int(SPEC[key][0])
    return max(low, min(high, parsed))


def decimal(key, low, high):
    """value() as a float, clamped. Used for the retry backoff pair."""
    try:
        parsed = float(str(value(key)).strip())
    except (TypeError, ValueError):
        parsed = float(SPEC[key][0])
    return max(low, min(high, parsed))


def is_overridden(key):
    return key in _rows()


def font_scale():
    """value() as a float for the UI zoom knob, clamped to a sane range."""
    return decimal("FONT_SCALE", 0.75, 1.5)


def source(key):
    """Where the live value came from: 'settings', 'environment' or 'default'."""
    if key in _rows():
        return "settings"
    if _env(key):
        return "environment"
    return "default"


def groups():
    """SPEC laid out for the page, secrets masked and each field carrying its provenance.

    `model` marks the two fields a picker can fill, and carries the ids of the base URL and
    key inputs it needs: the browser cannot know the mapping, and spelling the key names out
    in the template would put the same knowledge in two places.
    """
    out = []
    for title, blurb, keys in GROUPS:
        fields = []
        for key in keys:
            if key not in SPEC:
                continue
            _default, kind, help_text = SPEC[key]
            stored = is_overridden(key)
            live = value(key)
            fields.append(
                {
                    "key": key,
                    "kind": kind,
                    "help": help_text,
                    "default": _default,
                    "source": source(key),
                    "model": key in MODEL_SOURCES,
                    "base_key": MODEL_SOURCES.get(key, ""),
                    "key_key": MODEL_KEY if key in MODEL_SOURCES else "",
                    # The mask goes in the box so the eye sees "something is set" without the
                    # secret being readable; posting it back unchanged means "leave it alone".
                    "shown": MASK if (kind == SECRET and stored) else ("" if kind == SECRET else live),
                    "configured": bool(live),
                }
            )
        out.append({"title": title, "blurb": blurb, "fields": fields})
    return out


def save(conn, form):
    """Write every known key from a submitted form. Returns how many rows changed."""
    changed = 0
    for key, (_default, kind, _help) in SPEC.items():
        if key not in form:
            continue
        raw = str(form.get(key) or "").strip()
        if kind == SECRET and raw == MASK:
            continue  # untouched
        if kind == INT:
            try:
                raw = str(int(raw))
            except ValueError:
                raw = SPEC[key][0]
        before = value(key)
        if raw:
            conn.execute(
                "INSERT INTO setting (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, raw),
            )
        else:
            conn.execute("DELETE FROM setting WHERE key = ?", (key,))
        if raw != before:
            changed += 1
    global _cache
    _cache = None
    return changed


def reset(conn):
    """Drop every override, restoring the environment and the defaults."""
    global _cache
    count = conn.execute("SELECT COUNT(*) FROM setting").fetchone()[0]
    conn.execute("DELETE FROM setting")
    _cache = None
    return count
