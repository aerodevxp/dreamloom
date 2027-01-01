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

from . import accounts, db, tenancy

log = logging.getLogger("uvicorn.error")

# What the secret inputs render when a value is already stored.
MASK = "••••••••"

STR = "str"
SECRET = "secret"
INT = "int"
BOOL = "bool"

# key -> (default, kind, help). The default is what value() returns when neither the table nor
# the environment has anything, so it is also the reset target.
SPEC = {
    "LLM_BASE_URL": (
        "http://localhost:11434/v1",
        STR,
        "Base URL of the OpenAI-compatible text server. /chat/completions is appended to it.",
    ),
    "LLM_MODEL": (
        "local-model",
        STR,
        "The main model: replies, scene intros, the Writer's continuation and guide staging.",
    ),
    "LLM_MODEL_SMALL": (
        "",
        STR,
        "Small/fast model for cheap background work — scene summaries, quiz questions, entry "
        "merges and relations, alias suggestions, import extraction, image "
        "prompt drafting and correction checks. Blank uses LLM_MODEL for everything.",
    ),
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
    "CONTEXT_MESSAGES": (
        "40",
        INT,
        "Turns of transcript sent to the model while the prompt has to be trimmed. Ignored "
        "while everything still fits in the advertised window — the whole scene goes in then.",
    ),
    "CONTEXT_TOKENS": (
        "0",
        INT,
        "Advertised context window in tokens. 0 asks the API's /models route. This is the "
        "window the percentage shares below are taken of; everything is sent whole while the "
        "assembled prompt fits under it.",
    ),
    "CONTEXT_BUDGET_CHARS": (
        "24000",
        INT,
        "Fallback character budget when the API does not advertise a context window at all.",
    ),
    "CONTEXT_RESERVE_PCT": (
        "6",
        INT,
        "Percent of the advertised context window held back for the reply and message "
        "overhead. 6 leaves about a sixteenth of the window for what the model writes back.",
    ),
    "CONTEXT_PCT_ENTRIES": (
        "50",
        INT,
        "Share of the advertised window reserved for the world bible, as a percent of it. "
        "Only applied when the whole prompt would overflow the window: a prompt that fits is "
        "never cut, however big it is.",
    ),
    "CONTEXT_PCT_HISTORY": (
        "30",
        INT,
        "Share of the advertised window reserved for the transcript, as a percent of it. "
        "Only applied on overflow; the world bible cannot take this share, so a long bible "
        "cannot crowd the reply down to its single newest message.",
    ),
    "CONTEXT_PCT_SCENES": (
        "25",
        INT,
        "Share of the advertised window the neighbouring scenes may take when they are "
        "carried into the prompt as full prose instead of a short summary. Each scene's "
        "summary always rides the prompt; this only decides how much of them can go out "
        "whole. 0 keeps every neighbouring scene as a summary.",
    ),
    "SCENE_SUMMARY_CHARS": (
        "1200",
        INT,
        "How much of one sibling scene's summary is carried. Longer summaries keep more of "
        "what happened in a scene when its full transcript does not fit the window (see "
        "CONTEXT_PCT_SCENES).",
    ),
    "SUMMARY_EVERY_MESSAGES": ("15", INT, "Turns between recap checkpoints inside a long scene."),
    "IMPORT_CHUNK_CHARS": ("4000", INT, "Characters per extraction passage."),
    "IMPORT_MAX_CHUNKS": ("60", INT, "Passages an import may send before it truncates."),
    "FONT_SCALE": ("1.0", STR, "Global text size multiplier, applied on every page."),
    "STREAM_SPEED": (
        "1.5",
        STR,
        "How slowly a streamed reply is written out. Each paragraph is typed in full — one "
        "paragraph at a time, never two at once — before the next begins. The pace is a "
        "deliberate slowdown on purpose: 1.0 is a mild delay, the default 1.5 is slower, "
        "higher is slower still, lower is quicker.",
    ),
    "STREAM_REPLY": (
        "1",
        BOOL,
        "Write each reply out as it arrives, paragraph by paragraph. Off waits for the "
        "whole reply and puts it on the page at once, with no typing effect.",
    ),
    "BEAT_AUTO_OPEN": (
        "0",
        BOOL,
        "Open the beat player by itself when a scene is opened, starting on the newest "
        "reply. Off by default; the PLAY button on a reply still opens it on demand.",
    ),
    "MINUTES_ENABLED": (
        "1",
        BOOL,
        "Show Miss Minutes and her speech bubbles on the Temporal Archive. Purely "
        "cosmetic; she never blocks interaction.",
    ),
    "VOICE_BLIPS": (
        "0",
        BOOL,
        "Play a short synthetic blip per word when the beat player speaks, pitched by "
        "the character. Off by default.",
    ),
    "AMBIENT_AUDIO": (
        "0",
        BOOL,
        "Bed the beat player in a quiet generated drone for atmosphere. Off by default; "
        "press M in the stage to mute it.",
    ),
    "WAIT_GAME": (
        "1",
        BOOL,
        "Show the wait arcade while a generation is running. Off hides it on every wait "
        "screen, including the character questions.",
    ),
    "WAIT_QUIZ": (
        "1",
        BOOL,
        "Ask a multiple-choice question about a character while a generation is running. "
        "Answers are written onto the entry as settled facts.",
    ),
    "TRANSLATE_LANGS": (
        "en",
        STR,
        "Comma-separated languages you read, as codes or plain names (en, fr, 'Spanish'). "
        "Any sentence in one of these is left alone. Click a sentence in any other language "
        "to see it in your first language here; click again to put the original back.",
    ),
    "TRANSLATE_TARGET": (
        "",
        STR,
        "Which language to translate unknown sentences into. Blank uses the first entry in "
        "TRANSLATE_LANGS. Lowercase two-letter code, or a plain name.",
    ),
    "AUTO_AVATAR": (
        "1",
        BOOL,
        "After a reply, keep track of any new character the replies name and, once they have "
        "stuck around, write them into the world with a face. Needs an image model for the "
        "face; the entry is made either way.",
    ),
    "AUTO_AVATAR_AFTER": (
        "10",
        INT,
        "How many replies a new character has to appear in before they earn a world entry "
        "and an automatic face. A walk-on who shows up once or twice stays a name in the "
        "prose; one who keeps returning is written into the bible on the reply that crosses "
        "the line.",
    ),
    "IMAGE_QA": (
        "1",
        BOOL,
        "Send a generated image to the text model to check it matches the brief, and draw it "
        "again (up to IMAGE_QA_TRIES times) when it does not.",
    ),
    "IMAGE_QA_TRIES": (
        "3",
        INT,
        "How many images one Generate may draw before the last one is kept regardless.",
    ),
    "PANEL_ART": (
        "0",
        BOOL,
        "Draw a comic panel for a reply, shown in the beat player. Off by default because it "
        "adds an image call to every turn.",
    ),
    "BACKUP_ENABLED": (
        "1",
        BOOL,
        "Copy the database to a backups/ folder beside it on a schedule (SQLite's online "
        "backup API, so it is safe while the app is writing). On by default.",
    ),
    "BACKUP_INTERVAL_HOURS": (
        "24",
        INT,
        "Hours between scheduled backups. The first one runs at boot when none exists yet.",
    ),
    "BACKUP_KEEP_DAYS": (
        "14",
        INT,
        "Days of backups kept; older copies are pruned after each run.",
    ),
}

GROUPS = [
    (
        "Text model",
        "Where the prose comes from. Base URL without a trailing slash; the path is appended. "
        "LLM_MODEL does the writing; LLM_MODEL_SMALL (optional) does the cheap background "
        "work — leave it blank to use the main model for everything.",
        ["LLM_BASE_URL", "LLM_MODEL", "LLM_MODEL_SMALL", "LLM_API_KEY"],
    ),
    (
        "Images",
        "Thumbnails attach to worlds, timelines and scenes. With no model set, the Generate "
        "buttons say so and uploads still work.",
        ["IMAGE_MODEL", "IMAGE_BASE_URL", "IMAGE_SIZE",
         "AUTO_AVATAR", "AUTO_AVATAR_AFTER", "IMAGE_QA", "IMAGE_QA_TRIES", "PANEL_ART"],
    ),
    (
        "Generation",
        "How hard a failing upstream is retried, and how many tool rounds a turn may spend.",
        ["MAX_TOOL_ROUNDS", "LLM_RETRIES", "LLM_RETRY_BACKOFF", "LLM_RETRY_BACKOFF_CAP"],
    ),
    (
        "Context",
        "Context limits are shares of the selected model's advertised window, not token "
        "counts: nothing is cut while the whole prompt fits, and on overflow the bible and "
        "the transcript divide the room by their percentages. Also how much of a sibling "
        "scene's recap is carried and how an import is sliced.",
        [
            "CONTEXT_MESSAGES",
            "CONTEXT_TOKENS",
            "CONTEXT_BUDGET_CHARS",
            "CONTEXT_RESERVE_PCT",
            "CONTEXT_PCT_ENTRIES",
            "CONTEXT_PCT_HISTORY",
            "CONTEXT_PCT_SCENES",
            "SCENE_SUMMARY_CHARS",
            "SUMMARY_EVERY_MESSAGES",
            "IMPORT_CHUNK_CHARS",
            "IMPORT_MAX_CHUNKS",
        ],
    ),
    (
        "Display",
        "Global display options: text size (the --font-scale variable in base.html), how "
        "slowly replies stream in, and whether the beat player opens by itself when a scene "
        "is opened.",
        ["FONT_SCALE", "STREAM_SPEED", "STREAM_REPLY", "BEAT_AUTO_OPEN", "MINUTES_ENABLED", "VOICE_BLIPS", "AMBIENT_AUDIO", "WAIT_GAME", "WAIT_QUIZ",
         "TRANSLATE_LANGS", "TRANSLATE_TARGET"],
    ),
    (
        "Backups",
        "The database is copied out of band into a backups/ folder beside it, so it survives a "
        "rebuild. Run one by hand from the Backups card on this page at any time.",
        ["BACKUP_ENABLED", "BACKUP_INTERVAL_HOURS", "BACKUP_KEEP_DAYS"],
    ),
]

# The two model fields are the only ones a server can answer for itself, so they get a picker
# instead of a bare box. Each draws its list from its own base URL; both sign the call with the
# text key, because the image server is normally the same host and the same credentials.

MODEL_SOURCES = {"LLM_MODEL": "LLM_BASE_URL", "LLM_MODEL_SMALL": "LLM_BASE_URL", "IMAGE_MODEL": "IMAGE_BASE_URL"}
MODEL_KEY = "LLM_API_KEY"

# Which keys belong to one account and which describe the install. Everything not named
# here — the model endpoints, the retry budget, image options, the backup schedule — is
# shared: there is one upstream and one server, and two accounts pointing the same install
# at different model servers is not something that can work. Display taste is per account,
# kept in that account's own `setting` table; the shared keys live in the control store.
USER_KEYS = frozenset({
    "FONT_SCALE", "STREAM_SPEED", "STREAM_REPLY", "BEAT_AUTO_OPEN", "MINUTES_ENABLED", "VOICE_BLIPS",
    "AMBIENT_AUDIO", "WAIT_GAME", "WAIT_QUIZ",
    "TRANSLATE_LANGS", "TRANSLATE_TARGET",
})

# slug -> merged overrides. Cleared wholesale on any write; the shared half is re-read from
# the control store and the personal half from whichever account database is active.
_cache = {}


def _env(key):
    return (os.environ.get(key) or "").strip()


def _rows():
    """Every override in force for this request: shared and personal merged. Cached.

    The install-wide keys come from the control store and apply to everybody; the display
    keys come from the current account's own `setting` table. A caller outside any request
    (a maintenance script, the backup scheduler between accounts) sees the shared half only.
    """
    who = tenancy.current() or ""
    if who not in _cache:
        found = dict(accounts.shared_rows())
        if who:
            try:
                with db.session() as conn:
                    for r in conn.execute("SELECT key, value FROM setting"):
                        if (r["value"] or "") != "":
                            found[r["key"]] = r["value"]
            except Exception:
                # A settings table that cannot be read must not stop the app booting: the
                # environment and the defaults still describe a working install.
                log.exception("could not read settings — falling back to the environment")
        _cache[who] = found
    return _cache[who]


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
    return decimal("FONT_SCALE", 0.25, 1.5)


def flag(key):
    """value() as a boolean toggle. Only an explicit on reads as on."""
    return str(value(key)).strip().lower() in ("1", "true", "yes", "on")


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
                    "shared": key not in USER_KEYS,
                    "model": key in MODEL_SOURCES,
                    "base_key": MODEL_SOURCES.get(key, ""),
                    "key_key": MODEL_KEY if key in MODEL_SOURCES else "",
                    # The mask goes in the box so the eye sees "something is set" without the
                    # secret being readable; posting it back unchanged means "leave it alone".
                    "shown": MASK if (kind == SECRET and stored) else ("" if kind == SECRET else live),
                    "configured": bool(live),
                    "checked": kind == BOOL and flag(key),
                }
            )
        out.append({
            "title": title,
            "blurb": blurb,
            "fields": fields,
            "shared": all(f["shared"] for f in fields),
        })
    return out


def save(conn, form, admin=True):
    """Write every known key from a submitted form. Returns how many rows changed.

    `admin` gates the install-wide keys: a non-admin account can save its own display
    preferences but cannot repoint the model server out from under everyone else.
    """
    changed = 0
    shared_writes = {}
    for key, (_default, kind, _help) in SPEC.items():
        if key not in form:
            continue
        if key not in USER_KEYS and not admin:
            continue
        raw = str(form.get(key) or "").strip()
        if kind == SECRET and raw == MASK:
            continue  # untouched
        # A blank int box means "clear the override", not "store the default": parsing an
        # empty string fails, and falling back to the built-in default wrote an override that
        # shadowed the environment, so a cleared field could never fall through to it. Only a
        # non-empty value is parsed, and junk still falls back to the default as before.
        if kind == INT and raw:
            try:
                raw = str(int(raw))
            except ValueError:
                raw = SPEC[key][0]
        if kind == BOOL:
            try:
                vals = [str(v).strip().lower() for v in form.getlist(key)]
            except AttributeError:
                vals = [raw.lower()]
            raw = "1" if any(v in ("1", "true", "yes", "on") for v in vals) else "0"
            # Matching what the key reads as without an override means "no override", same as
            # a blank box on any other field, so an untouched toggle never shows up as a stored
            # setting. Compare against the *fallback* (environment, then default), not the
            # default alone: comparing with the default made a toggle impossible to turn back
            # on (or off) whenever an environment variable supplied the other value, because
            # the matching toggle was blanked and then fell straight back to the environment.
            fallback = str(_env(key) or SPEC[key][0]).strip().lower()
            as_flag = "1" if fallback in ("1", "true", "yes", "on") else "0"
            if raw == as_flag:
                raw = ""
        # Compare what the key will actually read as after this save, not the raw form value.
        # A boolean matching its default is blanked above so it stores no override, and the
        # blank then fell through to the environment or the default — the same value it already
        # had — so comparing raw against the live value counted every toggle as changed.
        before = value(key)
        after = raw or _env(key) or SPEC[key][0]
        if key in USER_KEYS:
            if raw:
                conn.execute(
                    "INSERT INTO setting (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, raw),
                )
            else:
                conn.execute("DELETE FROM setting WHERE key = ?", (key,))
        else:
            shared_writes[key] = raw
        if after != before:
            changed += 1
    if shared_writes:
        accounts.save_shared(shared_writes)
    _cache.clear()
    return changed


def reset(conn, admin=True):
    """Drop every override — this account's display keys, and the shared ones if admin."""
    count = conn.execute("SELECT COUNT(*) FROM setting").fetchone()[0]
    conn.execute("DELETE FROM setting")
    if admin:
        count += accounts.clear_shared()
    _cache.clear()
    return count
