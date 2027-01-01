import json
import logging
import os
import re
import sqlite3
import threading
import zlib
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from . import fields, tenancy
from .speech import cast_of, mention_counts, take_cast
from .thumbs import drop as drop_thumb

log = logging.getLogger("uvicorn.error")

DB_PATH = os.environ.get("DB_PATH", "data/worlds.db")

KINDS = ["location", "faction", "npc", "item", "lore", "rule"]

# How much an entry matters to every turn. `always` is pinned into the prompt in full and
# outranks the transcript; the rest are ranked against each other so the budget is spent on
# what matters most. Anything unrecognised reads as `normal`.
IMPORTANCE = ("always", "high", "normal", "low")
IMPORTANCE_RANK = {"always": 0, "high": 1, "normal": 2, "low": 3}

# TVA event statuses. `live` is the default and the only state that offers the prune/file
# actions; `pending` is the "PENDING SACTIMONY" stamp the archive shows for an event that is
# still being decided; `filed` and `pruned` are the terminal states, and a pruned arc is kept
# on the record (faded) rather than deleted.
SCENE_STATUS = ("live", "pending", "filed", "pruned")
SCENE_STATUS_LABEL = {
    "live": "LIVE",
    "pending": "PENDING SACTIMONY",
    "filed": "FILED",
    "pruned": "PRUNED",
}

# Development-order workflow states for an entry flagged "to be developed".
DEV_STATUS = ("backlog", "in_development", "under_review", "filed")
DEV_STATUS_LABEL = {
    "backlog": "BACKLOG",
    "in_development": "IN DEVELOPMENT",
    "under_review": "UNDER REVIEW",
    "filed": "FILED",
}

# Entry types a timeline context entry (a preset_extra row) can carry.
ENTRY_TYPES = ("CHARACTER", "LORE", "THREAD", "NOTE")


def normalize_scene_status(value):
    v = (value or "").strip().lower()
    return v if v in SCENE_STATUS else "live"


def normalize_dev_status(value):
    v = (value or "").strip().lower().replace(" ", "_").replace("-", "_")
    return v if v in DEV_STATUS else "backlog"


def normalize_entry_type(value):
    v = (value or "").strip().upper()
    return v if v in ENTRY_TYPES else "NOTE"

# Title of the timeline a world is created with. "Opening" read like a scene name — and it
# was the first scene's name too, so the timeline and its only scene were both "Opening".
FIRST_TIMELINE = "Timeline1"

# How long a job row outlives its usefulness. Ordinary rows are noise after two days, but a
# finished extraction still holds a reviewed preview nobody has committed, so those are kept
# far longer — the preview URL is job-id based and is meant to survive a refresh or a
# bookmark. An orphaned row still dies with its world through the cascade.
JOB_DAYS = 2
DRAFT_DAYS = 14
DRAFT_KINDS = ("text", "card", "entry")

# How long an invented name may sit on probation without ever being promoted. A walk-on the
# model mentioned once and never again should not stay in the held list forever; if it comes
# back later, `hold_character` simply re-adds it.
HELD_DAYS = 30

# How long a cached click-to-translate result is kept. It is a speed-up, not a record:
# anything unread for a year can be translated again on the next click.
TRANSLATION_DAYS = 365

# Fragments that only ever appear in a `repr`, never in a name a person typed. See the long
# note on clean_title() for why both shapes have to be listed.
BROKEN_TITLE = (
    "<built-in method",
    "<bound method",
    "<method '",
    " of 'str' objects",
    "object at 0x",
)

BROKEN_KEY = "\x00broken"

YEAR = re.compile(r"\b\d{4}\b")

KIND_ALIASES = {
    "place": "location",
    "city": "location",
    "town": "location",
    "region": "location",
    "settlement": "location",
    "landmark": "location",
    "group": "faction",
    "organization": "faction",
    "organisation": "faction",
    "house": "faction",
    "order": "faction",
    "character": "npc",
    "person": "npc",
    "people": "npc",
    "deity": "npc",
    "god": "npc",
    "creature": "npc",
    "object": "item",
    "artifact": "item",
    "artefact": "item",
    "weapon": "item",
    "relic": "item",
    "law": "rule",
    "constraint": "rule",
    "physics": "rule",
    "magic": "rule",
    "event": "lore",
    "history": "lore",
    "fact": "lore",
    "premise": "lore",
    "note": "lore",
}

MODES = ("narrator", "character")

# The kinds of relationship a map entry can carry. Stored as a short key; the label is what
# the picker shows and what the prompt block reads. Family comes first because it is the
# original shape and still the most common, then personal — partners, friends, rivals — then
# mentorship, then a catch-all.
RELATION_KINDS = [
    ("parent", "Parent"),
    ("adoptive", "Adoptive parent"),
    ("step", "Step-parent"),
    ("guardian", "Guardian"),
    ("foster", "Foster parent"),
    ("spouse", "Spouse"),
    ("partner", "Partner (romantic)"),
    ("friend", "Friend"),
    ("rival", "Rival"),
    ("enemy", "Enemy"),
    ("ally", "Ally"),
    ("mentor", "Mentor"),
    ("apprentice", "Apprentice"),
    ("other", "Other"),
]

# Pictures live in different columns. Worlds, arcs and scenes carry a card thumbnail; an
# entity carries a face. Keeping them apart means an entry's avatar and its card thumb can
# both exist, and a shared updater only has to know which pair it is touching.
THUMB_TABLES = {"world": "world", "timeline": "timeline", "scene": "scene", "entity": "entity"}
THUMB_COLUMNS = {"entity": ("avatar", "avatar_prompt")}

# Stored as `rgb(r, g, b)`, which is exactly what the entity colour picker submits, so a palette
# pick and a hand-mixed shade are the same kind of value in the same column. The strings are
# only ever read back into CSS, so hex would render identically — it just would not compare
# equal to a picked value, and the "next free colour" scan below is a string comparison, not a
# colour-space one. (`main.parse_color` still accepts hex and normalises it, so nothing written
# before the picker changed has to be rewritten.)
PALETTE = [
    "rgb(167, 139, 250)",
    "rgb(127, 209, 174)",
    "rgb(242, 166, 90)",
    "rgb(111, 182, 242)",
    "rgb(232, 143, 180)",
    "rgb(195, 217, 92)",
    "rgb(159, 140, 224)",
    "rgb(95, 201, 192)",
    "rgb(240, 143, 122)",
    "rgb(143, 199, 232)",
    "rgb(211, 164, 240)",
    "rgb(185, 196, 122)",
]

# Voices. A character may speak in a face of their own, so two people in a scene are told
# apart by type as well as by colour — that is the whole reason this is a per-entry column
# rather than one global setting. Only the key is stored; the actual CSS stack lives here, so
# a row can never carry a family the stylesheet has not defined and a browser never has to
# fetch a font (every stack is local, biggest fallbacks last).
#
# The list is ordered by how hard it works at legibility. Lexend and Atkinson Hyperlegible
# were both designed for readers who lose their place, which is the default for the transcript
# too — nobody should have to be assigned a readable face to get one. Verdana, Tahoma and
# Trebuchet sit next because their wide counters survive a phone at speed, the serifs are
# there for people who find them calmer, Comic Neue for anyone who reads better in it, and
# the monospace last for a character who should feel like a terminal.
FONT_STACKS = {
    "lexend": '"Lexend", "Atkinson Hyperlegible", "Segoe UI", Verdana, system-ui, sans-serif',
    "atkinson": '"Atkinson Hyperlegible", "Segoe UI", Verdana, system-ui, sans-serif',
    "verdana": 'Verdana, "DejaVu Sans", Geneva, sans-serif',
    "tahoma": 'Tahoma, "DejaVu Sans", Verdana, sans-serif',
    "trebuchet": '"Trebuchet MS", "DejaVu Sans", "Segoe UI", sans-serif',
    "comic": '"Comic Neue", "Comic Sans MS", "Comic Sans", "Segoe UI", sans-serif',
    "georgia": 'Georgia, "Iowan Old Style", "Palatino Linotype", serif',
    "iowan": '"Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif',
    "charter": '"Charter", "Bitstream Charter", "Sitka Text", Cambria, Georgia, serif',
    "courier": 'ui-monospace, "SFMono-Regular", Menlo, Consolas, "Courier New", monospace',
}

FONT_LABELS = {
    "lexend": "Lexend — the default",
    "atkinson": "Atkinson Hyperlegible",
    "verdana": "Verdana — wide and steady",
    "tahoma": "Tahoma",
    "trebuchet": "Trebuchet MS",
    "comic": "Comic Neue",
    "georgia": "Georgia",
    "iowan": "Iowan Old Style",
    "charter": "Charter",
    "courier": "Monospace",
}

# The picker's rows, in reading order, with the default first so "leave it alone" is one click.
FONT_CHOICES = [{"key": "", "label": "Default — Lexend or the system's own", "stack": ""}] + [
    {"key": key, "label": FONT_LABELS[key], "stack": stack}
    for key, stack in FONT_STACKS.items()
]

SCENE_TABLE = """
CREATE TABLE IF NOT EXISTS scene (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timeline_id INTEGER NOT NULL REFERENCES timeline(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT 'Scene',
    summary TEXT NOT NULL DEFAULT '',
    brief TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'narrator',
    player TEXT NOT NULL DEFAULT '',
    player_from TEXT NOT NULL DEFAULT '',
    pov TEXT NOT NULL DEFAULT '',
    narrator TEXT NOT NULL DEFAULT '',
    reply_paragraphs INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'live',
    when_at TEXT NOT NULL DEFAULT '',
    opened_at TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    time TEXT NOT NULL DEFAULT '',
    agenda TEXT NOT NULL DEFAULT '',
    agenda_ai INTEGER NOT NULL DEFAULT 0,
    state_at TEXT NOT NULL DEFAULT '',
    preset_id INTEGER REFERENCES prompt_preset(id) ON DELETE SET NULL,
    thumb TEXT NOT NULL DEFAULT '',
    thumb_prompt TEXT NOT NULL DEFAULT '',
    quick TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

ENTITY_COLS = ",\n    ".join(f"{key} TEXT NOT NULL DEFAULT ''" for key in fields.ALL_KEYS)

# Development orders (TVA-1049). One order per event flagged "to be developed"; the order
# carries a workflow status and a checklist of tasks. Created additively so no existing data
# has to move.
DEV_TABLES = """
CREATE TABLE IF NOT EXISTS dev_order (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    extra_id INTEGER NOT NULL REFERENCES preset_extra(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'backlog',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS dev_task (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES dev_order(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0
);
"""

QUIZ_TABLES = """
CREATE TABLE IF NOT EXISTS world_quiz (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    entity_id INTEGER REFERENCES entity(id) ON DELETE CASCADE,
    entity_name TEXT NOT NULL DEFAULT '',
    scene_id INTEGER,
    question TEXT NOT NULL DEFAULT '',
    choices TEXT NOT NULL DEFAULT '[]',
    basis TEXT NOT NULL DEFAULT '',
    reply TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created TEXT NOT NULL DEFAULT (datetime('now')),
    answered TEXT NOT NULL DEFAULT ''
);
"""

# The Writer: journal entries the reader composes, continued by the AI as prose. Kept apart
# from scenes/messages on purpose — a journal is a document, not a transcript, and its undo
# snapshot (`undo` = the body before the last continuation, `gen_from` = where it was spliced
# in) is its own small matter.
JOURNAL_TABLES = """
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    entity_id INTEGER,
    title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'journal',
    body TEXT NOT NULL DEFAULT '',
    style TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'inline',
    paragraphs INTEGER NOT NULL DEFAULT 2,
    undo TEXT NOT NULL DEFAULT '',
    pending TEXT NOT NULL DEFAULT '',
    gen_from INTEGER NOT NULL DEFAULT -1,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    updated TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# The world builder: a conversation about the bible, separate from any scene. Its own table
# so a build turn can never be mistaken for story prose or quiz canon.
BUILD_TABLES = """
CREATE TABLE IF NOT EXISTS build_message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# Characters the model invented that have not yet earned an entry. A name on a reply's
# cast line — or one `add_character` was called for — is held here until it has persisted
# across enough replies, so a one-line walk-on never becomes a permanent world entry or
# burns an image call on a face nobody will see again. `payload` carries the fuller
# description from `add_character`, used when the entry is finally created.
HELD_TABLES = """
CREATE TABLE IF NOT EXISTS held_character (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    timeline_id INTEGER NOT NULL REFERENCES timeline(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    first_seen TEXT NOT NULL DEFAULT (datetime('now')),
    updated TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(timeline_id, key)
);
"""

# Click-to-translate results. A sentence is translated only when the reader clicks it, so
# this is the memory that keeps a second click free and a re-read instant. Keyed by a hash of
# (source, target, text), which is also what the route looks up before touching the model.
TRANSLATION_TABLES = """
CREATE TABLE IF NOT EXISTS translation (
    key TEXT PRIMARY KEY,
    source_lang TEXT NOT NULL DEFAULT '',
    target_lang TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS world (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tone TEXT NOT NULL DEFAULT '',
    rules TEXT NOT NULL DEFAULT '',
    raw_prompt TEXT NOT NULL DEFAULT '',
    use_raw_prompt INTEGER NOT NULL DEFAULT 0,
    source_text TEXT NOT NULL DEFAULT '',
    preset_id INTEGER REFERENCES prompt_preset(id) ON DELETE SET NULL,
    thumb TEXT NOT NULL DEFAULT '',
    thumb_prompt TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS entity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    timeline_id INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'lore',
    name TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    aliases TEXT NOT NULL DEFAULT '',
    importance TEXT NOT NULL DEFAULT 'normal',
    unpinned INTEGER NOT NULL DEFAULT 0,
    trigger_mode TEXT NOT NULL DEFAULT 'always',
    origin TEXT NOT NULL DEFAULT '',
    {ENTITY_COLS},
    color TEXT NOT NULL DEFAULT '',
    font TEXT NOT NULL DEFAULT '',
    avatar TEXT NOT NULL DEFAULT '',
    avatar_prompt TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES timeline(id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT 'New timeline',
    location TEXT NOT NULL DEFAULT '',
    time TEXT NOT NULL DEFAULT '',
    agenda TEXT NOT NULL DEFAULT '',
    agenda_ai INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'narrator',
    player TEXT NOT NULL DEFAULT '',
    state_at TEXT NOT NULL DEFAULT '',
    preset_id INTEGER REFERENCES prompt_preset(id) ON DELETE SET NULL,
    thumb TEXT NOT NULL DEFAULT '',
    thumb_prompt TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

SCHEMA += SCENE_TABLE + """
CREATE TABLE IF NOT EXISTS message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_id INTEGER NOT NULL REFERENCES scene(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    speaker TEXT NOT NULL DEFAULT '',
    panel TEXT NOT NULL DEFAULT '',
    introduced TEXT NOT NULL DEFAULT '',
    cast_pin TEXT NOT NULL DEFAULT '',
    state_snap TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Retired by prompt presets. Kept so the migration has something to read and an old database
-- still opens; nothing writes to it any more.
CREATE TABLE IF NOT EXISTS prompt_section (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS job (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    timeline_id INTEGER REFERENCES timeline(id) ON DELETE CASCADE,
    scene_id INTEGER REFERENCES scene(id) ON DELETE CASCADE,
    entity_id INTEGER REFERENCES entity(id) ON DELETE CASCADE,
    message_id INTEGER REFERENCES message(id) ON DELETE SET NULL,
    kind TEXT NOT NULL DEFAULT 'text',
    status TEXT NOT NULL DEFAULT 'running',
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    created TEXT NOT NULL DEFAULT (datetime('now')),
    finished TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS setting (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS relation (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    timeline_id INTEGER REFERENCES timeline(id) ON DELETE CASCADE,
    parent_id INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
    child_id INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'parent',
    notes TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS relation_position (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    timeline_id INTEGER REFERENCES timeline(id) ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
    x REAL NOT NULL DEFAULT 0,
    y REAL NOT NULL DEFAULT 0
);
"""

def normalize_kind(kind):
    kind = (kind or "").strip().lower()
    if kind in KINDS:
        return kind
    return KIND_ALIASES.get(kind, "lore")


def normalize_mode(mode):
    mode = (mode or "").strip().lower()
    return mode if mode in MODES else "narrator"


def normalize_importance(value):
    value = (value or "").strip().lower()
    return value if value in IMPORTANCE else "normal"


def normalize_font(value):
    """A stored voice, or "" for "whatever the transcript uses".

    Only a key from FONT_STACKS survives, so a hand-edited row can never inject a font stack
    the stylesheet has not defined — the column holds a name, and the CSS owns the family.
    """
    key = " ".join(str(value or "").split()).strip().lower()
    return key if key in FONT_STACKS else ""


def normalize_relation_kind(value):
    """A relation kind key, or 'parent' for anything unrecognised."""
    key = " ".join(str(value or "").split()).strip().lower()
    return key if key in dict(RELATION_KINDS) else "parent"


def rank_importance(value):
    return IMPORTANCE_RANK.get(normalize_importance(value), 2)


TRIGGER_MODES = ("always", "keywords")


def normalize_trigger(value):
    """Whether an entry is always sent or only when a keyword mentions it."""
    value = (value or "").strip().lower()
    return value if value in TRIGGER_MODES else "always"


def normalize_paragraphs(value):
    try:
        want = int(value)
    except (TypeError, ValueError):
        want = 2
    return max(2, min(12, want))


def is_title_method(value):
    if value is None or isinstance(value, (str, bytes)):
        return False
    return hasattr(value, "__self__") or hasattr(value, "__func__") or callable(value)


def is_broken_title(value):
    if value is None:
        return False
    if not isinstance(value, str):
        return True
    return any(mark in value for mark in BROKEN_TITLE)


def title_of(value):
    if isinstance(value, sqlite3.Row):
        return value["title"] if "title" in value.keys() else ""
    if isinstance(value, Mapping):
        return value.get("title")
    return value


def clean_title(value, fallback="Timeline", limit=80):
    value = title_of(value)
    if is_title_method(value):
        value = ""
    if not isinstance(value, str):
        value = "" if value is None else str(value)

    value = " ".join(value.split()).strip()
    if not value or is_broken_title(value):
        branched = value.endswith("(branch)")
        value = str(fallback)
        if branched and "(branch)" not in value:
            value = f"{value} (branch)"
    return value[:limit]


def title_key(value):
    if value is None:
        return ""
    if is_title_method(value):
        return BROKEN_KEY
    key = " ".join(str(value).split()).strip().casefold()
    if not key or is_broken_title(key):
        return BROKEN_KEY
    return key


def broken_titles(conn, world_id):
    found = conn.execute(
        "SELECT title FROM timeline WHERE world_id = ?", (world_id,)
    ).fetchall()
    return sum(1 for row in found if is_broken_title(row["title"]))


def same_year(a, b):
    first = YEAR.search(str(a or ""))
    second = YEAR.search(str(b or ""))
    if first is None or second is None:
        return True
    return first.group(0) == second.group(0)


# A stamp is a day with an optional clock after it. The day carries the year and may itself
# hold commas ("Friday, December 25, 2026"), so splitting on the first comma read that stamp
# as the day "Friday" and, when the clock was put back, glued a second copy of the date in
# front. These patterns find the date wherever it sits; everything past its end is the clock.
_DATE_SPAN = re.compile(
    r"\d{4}-\d{1,2}-\d{1,2}"
    r"|\d{1,2}(?:st|nd|rd|th)?[ ,]+[A-Za-z]+\.?,? +\d{4}(?!-\d)"
    r"|[A-Za-z]+\.? +\d{1,2}(?:st|nd|rd|th)?,? +\d{4}(?!-\d)"
    r"|[A-Za-z]+\.?,? +\d{4}(?!-\d)"
    r"|\b\d{4}\b(?![-\d])"
)


def _day_clock(value):
    """(day, clock) split at the end of a stamp's last date span.

    Falls back to the whole text as the day when nothing reads as a date, because a day with no
    year is usually prose ("the festival, 12 May") whose own commas must not be mistaken for
    the clock's separator.
    """
    text = " ".join(str(value or "").split())
    if not text:
        return "", ""
    end = 0
    for match in _DATE_SPAN.finditer(text):
        if match.end() > end:
            end = match.end()
    if not end:
        return text[:80], ""
    day = text[:end].strip(" ,")
    clock = text[end:].strip(" ,")
    return day[:80], clock


def day_of(value):
    return _day_clock(value)[0]


def move_day(stamp, day):
    clock = _day_clock(stamp)[1]
    return f"{day}, {clock}" if clock else day


def current_path():
    """The database file for the account serving this request."""
    return tenancy.db_path()


def connect():
    target = tenancy.db_path()
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


# A picture file is unlinking-expensive: if the row delete rolls back, the row comes back
# pointing at a file that is already gone. Deletes inside `session()` queue their filenames
# here and the unlinks run only after the commit succeeds.
_SESSION_LOCK = threading.Lock()
_SESSION_CONNS = set()
_PENDING_DROPS = {}


def drop_thumb_after_commit(conn, name):
    """Remove a picture file once the transaction commits.

    Called from delete paths that run inside `session()`. A connection opened by hand (a
    maintenance script or a test) is committed by its own caller, so it drops immediately.
    """
    if not name:
        return
    with _SESSION_LOCK:
        if id(conn) in _SESSION_CONNS:
            _PENDING_DROPS.setdefault(id(conn), []).append(name)
            return
    drop_thumb(name)


@contextmanager
def session():
    conn = connect()
    with _SESSION_LOCK:
        _SESSION_CONNS.add(id(conn))
    committed = False
    try:
        with conn:
            yield conn
        committed = True
    finally:
        with _SESSION_LOCK:
            _SESSION_CONNS.discard(id(conn))
            pending = _PENDING_DROPS.pop(id(conn), None)
        if committed:
            for name in pending or ():
                drop_thumb(name)
        conn.close()


def _migrate_legacy(conn):
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(scene)")}
    if not cols or "world_id" not in cols:
        return

    msg_cols = {r["name"] for r in conn.execute("PRAGMA table_info(message)")}
    job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(job)")}

    if "scene_id" in msg_cols:
        conn.execute("ALTER TABLE message RENAME COLUMN scene_id TO timeline_id")
    conn.execute("ALTER TABLE scene RENAME TO timeline")
    conn.executescript(SCENE_TABLE)
    if "scene_id" not in msg_cols:
        conn.execute("ALTER TABLE message ADD COLUMN scene_id INTEGER")
    conn.execute(
        "INSERT INTO scene (timeline_id, position, title) SELECT id, 0, 'Opening' FROM timeline"
    )
    conn.execute(
        "UPDATE message SET scene_id = "
        "(SELECT s.id FROM scene s WHERE s.timeline_id = message.timeline_id)"
    )
    if "scene_id" in job_cols:
        conn.execute("ALTER TABLE job RENAME COLUMN scene_id TO timeline_id")
    log.info("migrated legacy scenes to timelines")


def _ensure_column(conn, table, column, decl):
    """Add a column when missing. Returns True only on the run that creates it."""
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column in cols:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    log.info("added column %s.%s", table, column)
    return True


MESSAGE_TABLE = """
CREATE TABLE message_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_id INTEGER NOT NULL REFERENCES scene(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    speaker TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _rebuild_message():
    probe = connect()
    try:
        cols = {r["name"] for r in probe.execute("PRAGMA table_info(message)")}
    finally:
        probe.close()

    if "timeline_id" not in cols:
        return False
    if "scene_id" not in cols:
        log.warning("message has timeline_id but no scene_id — leaving it alone")
        return False

    # `speaker` may not exist yet on a database old enough to still carry `timeline_id`; the
    # column is re-added below by init_db, so here it is only carried across when present.
    carried = "speaker" if "speaker" in cols else "''"

    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            "UPDATE message SET scene_id = "
            "(SELECT s.id FROM scene s WHERE s.timeline_id = message.timeline_id) "
            "WHERE scene_id IS NULL;"
            "DELETE FROM message WHERE scene_id IS NULL;"
            + MESSAGE_TABLE
            + f"""
INSERT INTO message_new (id, scene_id, role, content, created, speaker)
    SELECT id, scene_id, role, content, created, {carried} FROM message;
DROP TABLE message;
ALTER TABLE message_new RENAME TO message;
CREATE INDEX IF NOT EXISTS idx_message_scene ON message(scene_id);
"""
        )
        conn.execute("PRAGMA foreign_keys = ON")
    finally:
        conn.close()
    log.info("rebuilt message without the dead timeline_id column")
    return True


def _timeline_turns(conn, timeline_id):
    return conn.execute(
        "SELECT COUNT(*) FROM message m JOIN scene s ON s.id = m.scene_id "
        "WHERE s.timeline_id = ?",
        (timeline_id,),
    ).fetchone()[0]


def _timeline_has_content(conn, timeline_id):
    """True when a timeline owns anything worth keeping.

    Used as the guard before `_repair_titles` auto-collapses a duplicate-titled arc at boot.
    Checking only for messages missed scenes with no reply yet, timeline-scoped characters,
    held names, branch children, context entries and an arc's own thumbnail — all of which
    `drop_timeline` removes. An auto-collapse must only ever take a truly bare duplicate.
    """
    checks = (
        "SELECT COUNT(*) FROM scene WHERE timeline_id = ?",
        "SELECT COUNT(*) FROM entity WHERE timeline_id = ?",
        "SELECT COUNT(*) FROM held_character WHERE timeline_id = ?",
        "SELECT COUNT(*) FROM timeline WHERE parent_id = ?",
        "SELECT COUNT(*) FROM preset_extra WHERE scope = 'timeline' AND owner_id = ?",
        "SELECT COUNT(*) FROM timeline WHERE id = ? AND (thumb != '' OR thumb_prompt != '')",
    )
    for sql in checks:
        if conn.execute(sql, (timeline_id,)).fetchone()[0]:
            return True
    return bool(_timeline_turns(conn, timeline_id))


def drop_timeline(conn, timeline_id):
    # Entities stamped to this arc go with it. They have no foreign key on `timeline_id`
    # (the column is 0 for world-wide rows, which SQLite would treat as a real parent id),
    # so without this delete an arc's cast survives it as orphans pointing at nothing.
    scoped = rows(
        conn.execute(
            "SELECT id FROM entity WHERE timeline_id = ?", (timeline_id,)
        )
    )
    thumbs = [
        r["thumb"]
        for r in conn.execute(
            "SELECT thumb FROM timeline WHERE id = ? UNION ALL "
            "SELECT thumb FROM scene WHERE timeline_id = ? UNION ALL "
            "SELECT media AS thumb FROM social_post WHERE timeline_id = ? AND media != ''",
            (timeline_id, timeline_id, timeline_id),
        ).fetchall()
        if r["thumb"]
    ]
    extras_for(conn, "timeline", timeline_id)
    conn.execute(
        "DELETE FROM job WHERE timeline_id = ? OR scene_id IN "
        "(SELECT id FROM scene WHERE timeline_id = ?)",
        (timeline_id, timeline_id),
    )
    # Through the helper so the comic panels on these scenes' messages are unlinked too.
    delete_messages(
        conn, "scene_id IN (SELECT id FROM scene WHERE timeline_id = ?)", (timeline_id,)
    )
    for row in conn.execute(
        "SELECT id FROM scene WHERE timeline_id = ?", (timeline_id,)
    ).fetchall():
        extras_for(conn, "scene", row["id"])
    conn.execute("DELETE FROM scene WHERE timeline_id = ?", (timeline_id,))
    repair_scene_refs(conn)
    # Through the shared helper so a portrait shared with a surviving row (a branch copy) is
    # kept, and the loose journal/social/job references are cleared.
    delete_entities(conn, [row["id"] for row in scoped])
    conn.execute("DELETE FROM timeline WHERE id = ?", (timeline_id,))
    # Called from `session()` (and from `init_db` at boot), so the unlink waits for the
    # commit: a rollback must not leave rows pointing at pictures that are already gone.
    for name in thumbs:
        drop_thumb_after_commit(conn, name)


def extras_for(conn, scope, owner_id):
    """Clear a scope's local prompt extras. Called from every delete path that owns rows."""
    conn.execute(
        "DELETE FROM preset_extra WHERE scope = ? AND owner_id = ?", (scope, owner_id)
    )


def _repair_titles(conn, world_id=None):
    scope = "WHERE world_id = ?" if world_id is not None else ""
    args = (world_id,) if world_id is not None else ()

    kept = {}
    doomed = []
    for row in conn.execute(
        f"SELECT id, world_id, title FROM timeline {scope} ORDER BY id", args
    ).fetchall():
        group = (row["world_id"], title_key(row["title"]))
        if group in kept:
            # Only ever collapse a duplicate that owns nothing at all — see
            # `_timeline_has_content` for what counts. Auto-collapsing a real arc because
            # its title repeated would now take its cast and branches with it.
            if not _timeline_has_content(conn, row["id"]):
                doomed.append(row["id"])
                continue
        else:
            kept[group] = row["id"]

    for timeline_id in doomed:
        drop_timeline(conn, timeline_id)
    if doomed:
        log.info("collapsed %d empty duplicate timeline(s): %s",
                 len(doomed), ", ".join(str(i) for i in doomed))

    renamed = 0
    for row in conn.execute(f"SELECT id, title FROM timeline {scope}", args).fetchall():
        fixed = clean_title(row["title"], f"Timeline {row['id']}")
        if fixed != row["title"]:
            conn.execute("UPDATE timeline SET title = ? WHERE id = ?", (fixed, row["id"]))
            renamed += 1

    if world_id is None:
        scene_rows = conn.execute("SELECT id, title, position FROM scene").fetchall()
    else:
        scene_rows = conn.execute(
            "SELECT s.id, s.title, s.position FROM scene s JOIN timeline t "
            "ON t.id = s.timeline_id WHERE t.world_id = ?",
            args,
        ).fetchall()
    for row in scene_rows:
        fixed = clean_title(row["title"], f"Scene {row['position'] + 1}")
        if fixed != row["title"]:
            conn.execute("UPDATE scene SET title = ? WHERE id = ?", (fixed, row["id"]))
            renamed += 1

    return len(doomed), renamed


def repair_titles(conn, world_id=None, strict=False):
    try:
        collapsed, renamed = _repair_titles(conn, world_id)
    except Exception:
        if strict:
            raise
        log.exception("timeline title repair failed — carrying on with what is stored")
        return 0, 0

    if collapsed or renamed:
        log.info(
            "title repair%s collapsed %d, renamed %d",
            "" if world_id is None else f" on world {world_id}",
            collapsed,
            renamed,
        )
    return collapsed, renamed


def _collapse_stamp(text):
    """One date and the clock after it — or the text unchanged when it has one date or none.

    `day_of`/`move_day` used to split on the first comma, so a prose stamp like
    "June 23rd, 2020, 2:40 PM" was read as day "June 23rd" and re-stamped into
    "June 23rd, 2020, June 23, 2020, 2:40 PM". That shape is the *same* day named twice, so
    the collapse only fires when every date span parses to one date: a genuine range or two
    dates in prose ("winter 2020–2021") is left exactly as written.
    """
    spans = list(_DATE_SPAN.finditer(text))
    if len(spans) < 2:
        return text
    days = {fields.date_parts(m.group(0)) for m in spans}
    if None in days or len(days) != 1:
        return text
    day = text[spans[0].start():spans[0].end()].strip(" ,")
    clock = text[spans[-1].end():].strip(" ,")
    return f"{day}, {clock}" if clock else day


def repair_stamps(conn):
    """Rewrite any stamp the old comma-splitting helpers doubled. Safe to run every boot."""
    fixed = 0
    for table, columns in (
        ("scene", ("when_at", "opened_at", "time")),
        ("timeline", ("time", "state_at")),
    ):
        sel = ", ".join(("id",) + columns)
        for row in conn.execute(f"SELECT {sel} FROM {table}").fetchall():
            for column in columns:
                value = row[column] or ""
                repaired = _collapse_stamp(value)
                if repaired != value:
                    conn.execute(
                        f"UPDATE {table} SET {column} = ? WHERE id = ?", (repaired, row["id"])
                    )
                    fixed += 1
    if fixed:
        log.info("repaired %d doubled date stamp(s)", fixed)
    return fixed


def repair_scene_refs(conn, scene_id=None):
    """Null out quiz rows aimed at a scene that no longer exists.

    `world_quiz.scene_id` is a plain INTEGER with no foreign key, so deleting a scene (or a
    whole arc) left questions pointing at a dead id. The question itself is still good — it
    only loses its "ask this one first, in that scene" ordering — so the column is cleared
    rather than the row dropped. `scene_id` scopes the pass to one scene; None covers all.
    """
    if scene_id is None:
        sql = (
            "UPDATE world_quiz SET scene_id = NULL WHERE scene_id IS NOT NULL "
            "AND scene_id NOT IN (SELECT id FROM scene)"
        )
        args = ()
    else:
        sql = "UPDATE world_quiz SET scene_id = NULL WHERE scene_id = ?"
        args = (scene_id,)
    fixed = conn.execute(sql, args).rowcount
    if fixed:
        log.info("cleared %d question(s) pointing at a deleted scene", fixed)
    return fixed


def init_db():
    from . import presets

    with session() as conn:
        assert set(fields.FIELD_SPEC) <= set(KINDS), "a field spec exists for every kind"
        _migrate_legacy(conn)
        conn.executescript(SCHEMA)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS scene_goal ("
            "scene_id INTEGER NOT NULL REFERENCES scene(id) ON DELETE CASCADE, "
            "name TEXT NOT NULL DEFAULT '', "
            "goal TEXT NOT NULL DEFAULT '', "
            "updated TEXT NOT NULL DEFAULT (datetime('now')), "
            "PRIMARY KEY (scene_id, name))"
        )
        _ensure_column(conn, "scene", "present", "TEXT NOT NULL DEFAULT ''")
        # TVA archive: per-event status, per-timeline world-overlay switch, typed context
        # entries. Additive only — an older row keeps its words and gains the default.
        _ensure_column(conn, "scene", "status", "TEXT NOT NULL DEFAULT 'live'")
        _ensure_column(conn, "timeline", "world_overlay", "INTEGER NOT NULL DEFAULT 1")
        # An arc's own general description. Blank means it inherits the world's.
        _ensure_column(conn, "timeline", "description", "TEXT NOT NULL DEFAULT ''")
        conn.executescript(presets.TABLES)
        _ensure_column(conn, "preset_extra", "type", "TEXT NOT NULL DEFAULT 'NOTE'")
        conn.executescript(DEV_TABLES)
        conn.executescript(QUIZ_TABLES)
        conn.executescript(JOURNAL_TABLES)
        conn.executescript(BUILD_TABLES)
        from . import social as _social
        conn.executescript(_social.TABLES)
        conn.executescript(HELD_TABLES)
        conn.executescript(TRANSLATION_TABLES)
        # The Writer's table grows as the editor does. `pending` (Suggest mode) landed after
        # the table first shipped, and CREATE TABLE IF NOT EXISTS cannot add a column to an
        # existing one — so every journal column is ensured here beside its siblings, the
        # same way the entity and scene columns are.
        _ensure_column(conn, "journal", "style", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "journal", "mode", "TEXT NOT NULL DEFAULT 'inline'")
        _ensure_column(conn, "journal", "paragraphs", "INTEGER NOT NULL DEFAULT 2")
        _ensure_column(conn, "journal", "undo", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "journal", "pending", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "journal", "gen_from", "INTEGER NOT NULL DEFAULT -1")
        for table in ("world", "timeline", "scene"):
            _ensure_column(conn, table, "preset_id", "INTEGER")
        _ensure_column(conn, "world", "source_text", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "timeline", "parent_id", "INTEGER")
        _ensure_column(conn, "timeline", "location", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "timeline", "time", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "timeline", "agenda", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "timeline", "agenda_ai", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "timeline", "mode", "TEXT NOT NULL DEFAULT 'narrator'")
        _ensure_column(conn, "timeline", "player", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "timeline", "state_at", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "scene", "summary", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "scene", "brief", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "scene", "reply_paragraphs", "INTEGER NOT NULL DEFAULT 2")
        _ensure_column(conn, "scene", "player_from", "TEXT NOT NULL DEFAULT ''")
        # Story POV and narrator. Both default to empty = omniscient and are separate settings:
        # the POV is whose head the story follows, the narrator is who tells it.
        _ensure_column(conn, "scene", "pov", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "scene", "narrator", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "message", "scene_id", "INTEGER")
        _ensure_column(conn, "job", "timeline_id", "INTEGER")
        _ensure_column(conn, "job", "scene_id", "INTEGER")
        _ensure_column(conn, "job", "message_id", "INTEGER")
        _ensure_column(conn, "job", "entity_id", "INTEGER")
        # When the job closed. Empty on a running job and on every row written before
        # this column existed - the estimate skips those rather than guessing at them.
        # A finished job that predates the column is left blank on purpose: stamping it
        # with `created` would read as a zero-second run and drag every median down, so
        # the first few runs after this change simply show no estimate yet.
        _ensure_column(conn, 'job', 'finished', "TEXT NOT NULL DEFAULT ''")
        # What the job is doing right now, in words the wait screens can show.
        _ensure_column(conn, "job", "stage", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "entity", "color", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "entity", "font", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "entity", "aliases", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "entity", "importance", "TEXT NOT NULL DEFAULT 'normal'")
        # Entry kept out of the pinned-cast rail even when it is on the newest cast line.
        _ensure_column(conn, "entity", "unpinned", "INTEGER NOT NULL DEFAULT 0")
        # How an entry reaches the prompt: 'always' (every turn, the default) or 'keywords'
        # (only when its name, alias or keyword appears in the player's latest message).
        # Existing rows take the default, so the whole bible is sent from now on.
        _ensure_column(conn, "entity", "trigger_mode", "TEXT NOT NULL DEFAULT 'always'")
        # New characters can be stamped with the timeline they first appear in. 0 is world-wide
        # and is what every entry written before this column carries.
        _ensure_column(conn, "entity", "timeline_id", "INTEGER NOT NULL DEFAULT 0")
        # Who authored an entry: '' or 'manual' = the writer's own, 'ai' = invented by the
        # model mid-chat (add_character or a cast-line walk-on). Only AI-invented characters
        # are auto-drawn, so a face never appears on someone added by hand without asking.
        _ensure_column(conn, "entity", "origin", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "scene", "agenda_ai", "INTEGER NOT NULL DEFAULT 0")
        # The intro is generated once as the scene opens and kept as the first message;
        # the column holds the text for the drawer and for a regenerate.
        _ensure_column(conn, "scene", "intro", "TEXT NOT NULL DEFAULT ''")
        # Which fields the reader typed rather than the model inventing, so a scene
        # regenerate can re-run with the same pre-set fields kept as they were.
        _ensure_column(conn, "scene", "typed_fields", "TEXT NOT NULL DEFAULT ''")
        # Set while a Quick Play scene is still undated and unfiled: the timeline gets chosen
        # for it up front, and the date, place and title are worked out from its first turns.
        _ensure_column(conn, "scene", "quick", "TEXT NOT NULL DEFAULT ''")
        # Which surface this scene is read in: the chat transcript (`chat`) or the
        # novel-style prose editor (`prose`). Per-scene and non-destructive — the two
        # surfaces keep their own text and switching never loses either one.
        _ensure_column(conn, "scene", "view", "TEXT NOT NULL DEFAULT 'chat'")
        # The prose document for the completion surface. Seeded from the transcript the
        # first time a scene is opened in prose view, then edited and continued in place.
        _ensure_column(conn, "scene", "prose", "TEXT NOT NULL DEFAULT ''")
        # The exact message list sent to the model on the scene's most recent generation,
        # rendered as plain text so it can be inspected or copied from the scene drawer.
        _ensure_column(conn, "scene", "last_prompt", "TEXT NOT NULL DEFAULT ''")
        # How many messages the stored summary covered. A scene whose transcript has grown
        # past this count is due a fresh summary on the next scene switch. Rows written before
        # the column existed get the count they currently hold, so an existing summary reads as
        # up to date and is not re-written the first time the scene is opened.
        if _ensure_column(conn, "scene", "summary_turns", "INTEGER NOT NULL DEFAULT 0"):
            conn.execute(
                "UPDATE scene SET summary_turns = ("
                "SELECT COUNT(*) FROM message m WHERE m.scene_id = scene.id "
                "AND NOT (m.role = 'assistant' AND trim(m.content) = '')) "
                "WHERE trim(summary) != ''"
            )
        _ensure_column(conn, "world_quiz", "scene_id", "INTEGER")
        # Which line of the entry a question grew out of, shown under it so the writer can judge
        # the choice against the text it came from.
        _ensure_column(conn, "world_quiz", "basis", "TEXT NOT NULL DEFAULT ''")

        # Who typed a player turn, frozen on the row. Before this the scene's current player
        # was applied to every past user message at render time, so switching voice rewrote the
        # whole transcript's attribution. The backfill below snapshots the scene's player onto
        # the rows that exist now — the best guess available, and from then on they never move.
        if _ensure_column(conn, "message", "speaker", "TEXT NOT NULL DEFAULT ''"):
            conn.execute(
                "UPDATE message SET speaker = COALESCE("
                "(SELECT NULLIF(s.player, '') FROM scene s WHERE s.id = message.scene_id), '') "
                "WHERE role = 'user' AND (SELECT s.mode FROM scene s "
                "WHERE s.id = message.scene_id) = 'character'"
            )
        # A comic panel drawn for one reply, stored as a file name and served from /thumbs.
        _ensure_column(conn, "message", "panel", "TEXT NOT NULL DEFAULT ''")
        # Which characters this reply introduced, so their avatars can be redrawn from it
        # without touching anybody who was already on the cast line.
        _ensure_column(conn, "message", "introduced", "TEXT NOT NULL DEFAULT ''")
        # Per-turn cast pin: the names the player ticked to say "only these people in the
        # reply this message triggers". Empty means no per-turn pin (the scene's own lock,
        # if any, still applies).
        _ensure_column(conn, "message", "cast_pin", "TEXT NOT NULL DEFAULT ''")
        # The scene state as it stood when this message was written. A rewind deletes the
        # turns but not what their `set_state` calls wrote, so the cut needs the snapshot to
        # put the clock, place, agenda and timeframe back to where the surviving text ends.
        _ensure_column(conn, "message", "state_snap", "TEXT NOT NULL DEFAULT ''")

        # The typed entity columns. Every one is additive and defaulted to '', so an older row
        # simply has empty fields and its old `content` still reads.
        for key in fields.ALL_KEYS:
            _ensure_column(conn, "entity", key, "TEXT NOT NULL DEFAULT ''")

        # Pictures, per target's own column pair: a card thumbnail for a world, an arc or a
        # scene, an avatar for an entry.
        for target, table in THUMB_TABLES.items():
            name_col, prompt_col = THUMB_COLUMNS.get(target, ("thumb", "thumb_prompt"))
            _ensure_column(conn, table, name_col, "TEXT NOT NULL DEFAULT ''")
            _ensure_column(conn, table, prompt_col, "TEXT NOT NULL DEFAULT ''")

        if _ensure_column(conn, "scene", "mode", "TEXT NOT NULL DEFAULT 'narrator'"):
            conn.execute(
                "UPDATE scene SET mode = COALESCE("
                "(SELECT t.mode FROM timeline t WHERE t.id = scene.timeline_id), 'narrator')"
            )
        if _ensure_column(conn, "scene", "player", "TEXT NOT NULL DEFAULT ''"):
            conn.execute(
                "UPDATE scene SET player = COALESCE("
                "(SELECT t.player FROM timeline t WHERE t.id = scene.timeline_id), '')"
            )

        if _ensure_column(conn, "scene", "when_at", "TEXT NOT NULL DEFAULT ''"):
            conn.execute(
                "UPDATE scene SET when_at = COALESCE(("
                "SELECT NULLIF(t.time, '') FROM timeline t WHERE t.id = scene.timeline_id), "
                "'around ' || date(scene.created))"
            )

        if _ensure_column(conn, "scene", "opened_at", "TEXT NOT NULL DEFAULT ''"):
            conn.execute("UPDATE scene SET opened_at = when_at WHERE opened_at = ''")

        for column, decl in (
            ("location", "TEXT NOT NULL DEFAULT ''"),
            ("time", "TEXT NOT NULL DEFAULT ''"),
            ("agenda", "TEXT NOT NULL DEFAULT ''"),
            ("state_at", "TEXT NOT NULL DEFAULT ''"),
        ):
            if _ensure_column(conn, "scene", column, decl):
                conn.execute(
                    f"UPDATE scene SET {column} = COALESCE("
                    f"(SELECT t.{column} FROM timeline t WHERE t.id = scene.timeline_id), '')"
                )

        repair_titles(conn)
        repair_stamps(conn)
        repair_scene_refs(conn)
        presets.init(conn)
        presets.migrate(conn)
        presets.repair_pointers(conn)

        conn.execute("CREATE INDEX IF NOT EXISTS idx_scene_timeline ON scene(timeline_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_journal_world ON journal(world_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_journal_entity ON journal(entity_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_build_world ON build_message(world_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_message_scene ON message(scene_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_world ON entity(world_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_extra_scope ON preset_extra(scope, owner_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_relation_world ON relation(world_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_relation_timeline ON relation(timeline_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_relation_position "
                     "ON relation_position(world_id, COALESCE(timeline_id, -1), entity_id)")
        # A blank assistant row is a job's placeholder, not a turn. A restart leaves that
        # placeholder behind, and the next prompt reads it back as something the model said
        # - which shifts the transcript and can swallow the real turn after it.
        conn.execute(
            "DELETE FROM message WHERE role = 'assistant' AND trim(content) = '' "
            "AND id IN (SELECT message_id FROM job WHERE status = 'running' "
            "AND message_id IS NOT NULL)"
        )
        conn.execute("UPDATE job SET status = 'error', message = 'Interrupted by a restart.' "
                     "WHERE status = 'running'")
        # One chat turn at a time, enforced by the database. Two running turns wrote two
        # replies from prompts that each already held the other's placeholder; close any
        # duplicates an older build left behind so the partial index below can be created.
        dupes = conn.execute(
            "SELECT id FROM job WHERE kind = 'chat' AND status = 'running' ORDER BY id DESC"
        ).fetchall()
        for row in dupes[1:]:
            conn.execute(
                "UPDATE job SET status = 'error', message = 'Superseded by a newer turn.' "
                "WHERE id = ?",
                (row["id"],),
            )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_job_one_chat ON job(kind) "
            "WHERE kind = 'chat' AND status = 'running'"
        )
        # One builder turn per world at a time. The chat index above is global because only
        # one scene writes at a stretch; the builder belongs to a world, so this one is keyed
        # on world_id and scoped to kind='build'. Close any duplicates an earlier build left
        # before the index can go in.
        seen_build_worlds = set()
        for row in conn.execute(
            "SELECT id, world_id FROM job WHERE kind = 'build' AND status = 'running' "
            "ORDER BY id DESC"
        ).fetchall():
            if row["world_id"] in seen_build_worlds:
                conn.execute(
                    "UPDATE job SET status = 'error', message = 'Superseded by a newer turn.' "
                    "WHERE id = ?",
                    (row["id"],),
                )
            else:
                seen_build_worlds.add(row["world_id"])
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_job_one_build ON job(world_id) "
            "WHERE kind = 'build' AND status = 'running'"
        )
        conn.execute(
            f"DELETE FROM job WHERE created < datetime('now', '-{JOB_DAYS} days') "
            f"AND (kind NOT IN {DRAFT_KINDS} "
            f"OR created < datetime('now', '-{DRAFT_DAYS} days'))"
        )
        # A name the model invented and never used again should not stay on probation
        # forever; re-mentioning it later simply holds it again from scratch.
        conn.execute(
            f"DELETE FROM held_character WHERE updated < datetime('now', '-{HELD_DAYS} days')"
        )
        # Translations are a convenience cache, not part of the record: anything not looked
        # at in a year goes, so the table cannot grow without bound in a long-lived account.
        conn.execute(
            f"DELETE FROM translation WHERE created < datetime('now', '-{TRANSLATION_DAYS} days')"
        )

    _rebuild_message()


def check_writable():
    try:
        with session() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS _writable (id INTEGER)")
            conn.execute("INSERT INTO _writable (id) VALUES (1)")
            conn.execute("DELETE FROM _writable")
        with session() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
        return True
    except (sqlite3.Error, OSError):
        return False


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def one(cur):
    r = cur.fetchone()
    return dict(r) if r else None


def _pick_color(used, offset=0):
    # PALETTE[0] is the theme accent purple. Prefer any other unused colour first so an
    # auto-assigned cast never all reads as the generic accent; purple is only handed out
    # when it is the last colour left. An explicitly stored colour is returned by color_for
    # without ever reaching here.
    for step in range(len(PALETTE)):
        color = PALETTE[(offset + step) % len(PALETTE)]
        if color not in used and color != PALETTE[0]:
            return color
    for step in range(len(PALETTE)):
        color = PALETTE[(offset + step) % len(PALETTE)]
        if color not in used:
            return color
    return PALETTE[offset % len(PALETTE)]


def _used_colors(conn, world_id):
    return {
        r["color"]
        for r in conn.execute(
            "SELECT DISTINCT color FROM entity WHERE world_id = ? AND color != ''", (world_id,)
        )
    }


def next_color(conn, world_id):
    return _pick_color(_used_colors(conn, world_id))


def _alias_list(text):
    """Split a stored comma-separated alias list, trimmed and non-empty."""
    return [part.strip() for part in (text or "").split(",") if part.strip()]


def _scope(timeline_id):
    """SQL fragment and params limiting a query to one timeline's visible rows.

    A row stamped `timeline_id = 0` is world-wide — everything the importer writes, and every
    entry that predates scoping. A row stamped with a timeline is visible only in it. Passing
    None asks for every row regardless, which is what the world-wide list pages want.
    """
    if timeline_id is None:
        return "", ()
    return " AND (timeline_id = 0 OR timeline_id = ?)", (int(timeline_id),)


def _entity_by_name(conn, world_id, name, timeline_id=None):
    """One entity row by canonical name or alias, case-insensitive. None when unknown."""
    name = (name or "").strip()
    if not name:
        return None
    low = name.lower()
    scope_sql, scope_params = _scope(timeline_id)
    row = one(
        conn.execute(
            "SELECT * FROM entity WHERE world_id = ? AND lower(name) = lower(?)"
            + scope_sql + " ORDER BY id LIMIT 1",
            (world_id, name, *scope_params),
        )
    )
    if row:
        return row
    for row in rows(
        conn.execute(
            "SELECT * FROM entity WHERE world_id = ?" + scope_sql + " ORDER BY id",
            (world_id, *scope_params),
        )
    ):
        if any(alias.lower() == low for alias in _alias_list(row.get("aliases"))):
            return row
    return None


def color_for(conn, world_id, name, timeline_id=None):
    name = (name or "").strip()
    if not name:
        return ""
    row = _entity_by_name(conn, world_id, name, timeline_id)
    used = _used_colors(conn, world_id)
    if row is None:
        offset = zlib.crc32(name.lower().encode("utf-8")) % len(PALETTE)
        return _pick_color(used, offset)
    if row["color"]:
        return row["color"]
    color = _pick_color(used)
    conn.execute("UPDATE entity SET color = ? WHERE id = ?", (color, row["id"]))
    return color


def cast_colors(conn, world_id, player="", timeline_id=None):
    names = cast(conn, world_id, timeline_id)
    who = (player or "").strip()
    if who and who.lower() not in {n.lower() for n in names}:
        names.append(who)
    out = {}
    for name in names:
        color = color_for(conn, world_id, name, timeline_id)
        out[name.lower()] = color
        row = _entity_by_name(conn, world_id, name, timeline_id)
        if not row:
            continue
        out.setdefault((row.get("name") or "").strip().lower(), color)
        for alias in _alias_list(row.get("aliases")):
            out.setdefault(alias.lower(), color)
    return out


def cast_aliases(conn, world_id, timeline_id=None):
    """Alias (lowercased) → canonical cast name, for speaker resolution.

    Only names already on the cast become keys: a location's alias must not make a place name
    read as somebody speaking. Canonical names win any collision.
    """
    by_lower = {name.lower(): name for name in cast(conn, world_id, timeline_id)}
    scope_sql, scope_params = _scope(timeline_id)
    out = {}
    for row in conn.execute(
        "SELECT name, aliases FROM entity WHERE world_id = ?" + scope_sql
        + " ORDER BY kind, name",
        (world_id, *scope_params),
    ).fetchall():
        canonical = by_lower.get((row["name"] or "").strip().lower())
        if not canonical:
            continue
        for alias in _alias_list(row["aliases"]):
            if alias.lower() != canonical.lower():
                out.setdefault(alias.lower(), canonical)
    return out


def font_for(conn, world_id, name, timeline_id=None):
    """The stored voice for a name or alias, case-insensitively. "" when they have none."""
    row = _entity_by_name(conn, world_id, name, timeline_id)
    return normalize_font((row or {}).get("font"))


def cast_fonts(conn, world_id, player="", timeline_id=None):
    """Lowercased name → font key, only for the people who chose one.

    A character with no face of their own is simply absent, so the template's lookup fails and
    the transcript's default applies. Anything that comes back is already a key the stylesheet
    knows, because it went in through `normalize_font`.
    """
    found = {}
    scope_sql, scope_params = _scope(timeline_id)
    for r in conn.execute(
        "SELECT name, aliases, font FROM entity WHERE world_id = ? AND font != ''" + scope_sql,
        (world_id, *scope_params),
    ).fetchall():
        key = normalize_font(r["font"])
        if not key:
            continue
        found[(r["name"] or "").lower()] = key
        for alias in _alias_list(r["aliases"]):
            found.setdefault(alias.lower(), key)
    who = (player or "").strip()
    if who:
        found.setdefault(who.lower(), font_for(conn, world_id, who, timeline_id))
    return {name: key for name, key in found.items() if key}


def entities(conn, world_id, timeline_id=None):
    scope_sql, scope_params = _scope(timeline_id)
    return rows(
        conn.execute(
            "SELECT * FROM entity WHERE world_id = ?" + scope_sql
            + " ORDER BY kind, name",
            (world_id, *scope_params),
        )
    )


# Order kinds in the prompt so the people come first: a cast reads a scene, and the rules
# that govern behaviour next; lore sits last where it is still present but cannot bury them.
KIND_PROMPT_ORDER = {"npc": 0, "rule": 1, "location": 2, "faction": 3, "item": 4, "lore": 5}


def ranked_entities(conn, world_id, timeline_id=None):
    """Every entry, most important first, for a prompt that spends a budget.

    Ties fall back to kind (characters before lore) and then name, so the same world
    assembles the same way twice; an unstable order would make the prompt flicker and any
    caching pointless.
    """
    found = entities(conn, world_id, timeline_id)
    found.sort(
        key=lambda e: (
            rank_importance(e.get("importance")),
            KIND_PROMPT_ORDER.get(e.get("kind") or "", 9),
            e["name"],
        )
    )
    return found


def cast(conn, world_id, timeline_id=None):
    scope_sql, scope_params = _scope(timeline_id)
    return cast_of(
        rows(
            conn.execute(
                "SELECT kind, name FROM entity WHERE world_id = ?" + scope_sql
                + " ORDER BY kind, name",
                (world_id, *scope_params),
            )
        )
    )


def unpinned(conn, world_id, timeline_id=None):
    """Names kept out of the pinned-cast rail, whatever else they are in.

    The rail is built from the names the newest reply's prose uses. A character the player
    never wants pinned — a walk-on, a crowd face — is listed here so the client can drop them
    from those tiles without touching the message's own cast strip.
    """
    scope_sql, scope_params = _scope(timeline_id)
    return [
        row["name"]
        for row in rows(
            conn.execute(
                "SELECT name FROM entity WHERE world_id = ? AND unpinned = 1 "
                "AND name != ''" + scope_sql + " ORDER BY kind, name",
                (world_id, *scope_params),
            )
        )
    ]


def cast_entities(conn, world_id, timeline_id=None):
    """The full rows behind cast(), for a prompt block that needs their fields."""
    scope_sql, scope_params = _scope(timeline_id)
    return rows(
        conn.execute(
            "SELECT * FROM entity WHERE world_id = ? AND kind = 'npc'" + scope_sql
            + " ORDER BY name",
            (world_id, *scope_params),
        )
    )


def looks(conn, world_id, limit=4, timeline_id=None):
    """The `look` lines of the cast, for an image prompt. Only the ones that have one."""
    scope_sql, scope_params = _scope(timeline_id)
    return [
        r["look"]
        for r in conn.execute(
            "SELECT look FROM entity WHERE world_id = ? AND kind = 'npc' AND look != ''"
            + scope_sql + " ORDER BY name LIMIT ?",
            (world_id, *scope_params, limit),
        ).fetchall()
    ]


def entity(conn, entity_id):
    return one(conn.execute("SELECT * FROM entity WHERE id = ?", (entity_id,)))


def avatar_for(conn, world_id, name):
    """The avatar file for a name or alias, case-insensitively. Empty when nobody has one."""
    row = _entity_by_name(conn, world_id, name)
    return (row or {}).get("avatar") or ""


def search(conn, world_id, like, limit=8, timeline_id=None):
    """Free-text lookup over public fields only.

    `like` arrives as a pattern (the caller wraps the term in percentage signs), so a percent
    sign or underscore inside the term would act as a wildcard — a lookup for "50%" or "a_b"
    matched nearly every entry. The clause names a backslash as the escape character so an
    escaped term matches literally; a pattern that carries no backslash is unaffected.
    """
    columns = fields.search_columns()
    clause = " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in columns)
    scope_sql, scope_params = _scope(timeline_id)
    return rows(
        conn.execute(
            f"SELECT * FROM entity WHERE world_id = ? AND ({clause})" + scope_sql + " LIMIT ?",
            (world_id, *([like] * len(columns)), *scope_params, limit),
        )
    )


def _like_escape(term):
    """Escape the LIKE metacharacters in a raw search term.

    `!` is named as the escape character in the clause rather than a backslash, so the
    pattern reads the same through every quoting layer between here and SQLite.
    """
    return term.replace('!', '!!').replace('%', '!%').replace('_', '!_')


def search_ranked(conn, world_id, query, limit=12, kind='', timeline_id=None):
    """Free-text lookup scored for the build agent, best match first.

    search() takes a ready-made LIKE pattern and returns rows in table order, which is right
    for a picker and wrong for an agent: the entry it wants is the one that matched the most
    words, not the oldest one. Here the query arrives as plain text, is split on whitespace,
    and every term must match, so a two-word lookup for "glass archive" cannot drift to
    every entity that only carries "archive". Ordering is by terms matched, then an exact
    name or alias hit, then a name hit, then importance, then kind and name, the same
    tie-break ranked_entities uses, so the same query twice returns the same list.

    `kind` narrows to one entity kind. An empty query lists that kind, or the whole world,
    ordered by that same rank.
    """
    try:
        cap = max(1, min(int(limit or 12), 50))
    except (TypeError, ValueError):
        cap = 12

    terms = [t for t in (query or '').split() if t][:8]
    kind = (kind or '').strip()
    columns = list(fields.search_columns()) + ['aliases']

    where = ['world_id = ?']
    params = [world_id]
    if kind:
        where.append('kind = ?')
        params.append(kind)
    for term in terms:
        pattern = '%' + _like_escape(term) + '%'
        clause = ' OR '.join(field + " LIKE ? ESCAPE '!'" for field in columns)
        where.append('(' + clause + ')')
        params.extend([pattern] * len(columns))

    scope_sql, scope_params = _scope(timeline_id)
    found = rows(
        conn.execute(
            'SELECT * FROM entity WHERE ' + ' AND '.join(where) + scope_sql
            + ' ORDER BY id LIMIT 500',
            (*params, *scope_params),
        )
    )

    low_terms = [term.lower() for term in terms]

    def _score(row):
        haystack = ' '.join(str(row.get(column) or '') for column in columns).lower()
        hits = sum(1 for term in low_terms if term in haystack)
        name = (row.get('name') or '').lower()
        aliases = [alias.lower() for alias in _alias_list(row.get('aliases'))]
        exact = 1 if any(term == name or term in aliases for term in low_terms) else 0
        named = 1 if any(term in name for term in low_terms) else 0
        return (
            -hits,
            -exact,
            -named,
            rank_importance(row.get('importance')),
            row.get('kind') or '',
            name,
        )

    found.sort(key=_score)
    return found[:cap]



def add_entity(conn, world_id, kind, name, keywords="", values=None, color=None,
               importance="normal", font=None, aliases="", unpinned=False, timeline_id=0,
               trigger="always", origin=""):
    values = values or {}
    kind = normalize_kind(kind)
    table = fields.keys(kind)
    columns = (
        ["world_id", "timeline_id", "kind", "name", "keywords", "aliases", "importance"]
        + table
        + ["color", "font", "unpinned", "trigger_mode", "origin"]
    )
    params = [
        world_id,
        int(timeline_id or 0),
        kind,
        name,
        keywords or "",
        aliases or "",
        normalize_importance(importance),
        *[fields.text_value(values.get(key)) for key in table],
        color if color is not None else next_color(conn, world_id),
        normalize_font(font),
        1 if unpinned else 0,
        normalize_trigger(trigger),
        str(origin or "").strip(),
    ]
    placeholders = ", ".join("?" for _ in columns)
    cur = conn.execute(
        f"INSERT INTO entity ({', '.join(columns)}) VALUES ({placeholders})", params
    )
    return cur.lastrowid


def add_entities(conn, world_id, entries):
    """Insert many entries in one pass. Each entry is {kind, name, keywords, values}.

    An entry may also carry `trigger` (always / keywords) and `origin`. Both are optional and
    default to the column defaults, so a caller that knows nothing about triggers keeps the
    old behaviour; an imported worldbook entry uses `trigger` to stay keyword-only the way
    its source did.
    """
    used = _used_colors(conn, world_id)
    ids = []
    for entry in entries:
        kind = normalize_kind(entry.get("kind"))
        color = _pick_color(used)
        used.add(color)
        values = entry.get("values") or {}
        columns = fields.keys(kind)
        cur = conn.execute(
            f"INSERT INTO entity (world_id, kind, name, keywords, aliases, importance, "
            f"{', '.join(columns)}, color, font, trigger_mode, origin) "
            f"VALUES (?, ?, ?, ?, ?, ?, {', '.join('?' for _ in columns)}, ?, ?, ?, ?)",
            (
                world_id,
                kind,
                entry.get("name") or "",
                entry.get("keywords") or "",
                entry.get("aliases") or "",
                normalize_importance(entry.get("importance")),
                *[fields.text_value(values.get(key)) for key in columns],
                color,
                normalize_font(entry.get("font")),
                normalize_trigger(entry.get("trigger")),
                str(entry.get("origin") or "").strip(),
            ),
        )
        ids.append(cur.lastrowid)
    return ids


def update_entity(conn, entity_id, values, keywords, color=None, importance=None, font=None,
                  name=None, aliases=None, unpinned=None, trigger=None):
    """Rewrite an entity against the *current* kind's columns.

    `values` may carry a `kind`; when it does, the row is relabelled and rewritten against the
    new kind instead. A column the new kind does not have is left in place rather than
    blanked, so switching kinds is not a quiet delete.

    `name` is the entity's title. It lives in a column of its own, outside the kind-specific
    fields, so it is updated separately when provided — without it, a rename typed into the
    form would never reach the database.
    """
    values = dict(values or {})
    current = entity(conn, entity_id) or {}
    kind = normalize_kind(values.pop("kind", None) or current.get("kind"))
    table = fields.keys(kind)
    assignments = ["kind = ?", "keywords = ?"] + [f"{key} = ?" for key in table]
    params = [kind, keywords] + [fields.text_value(values.get(key)) for key in table]
    if name is not None and name.strip():
        assignments.append("name = ?")
        params.append(name.strip())
    if aliases is not None:
        assignments.append("aliases = ?")
        params.append(aliases.strip())
    if color is not None:
        assignments.append("color = ?")
        params.append(color)
    if font is not None:
        assignments.append("font = ?")
        params.append(normalize_font(font))
    if importance is not None:
        assignments.append("importance = ?")
        params.append(normalize_importance(importance))
    if unpinned is not None:
        assignments.append("unpinned = ?")
        params.append(1 if unpinned else 0)
    if trigger is not None:
        assignments.append("trigger_mode = ?")
        params.append(normalize_trigger(trigger))
    params.append(entity_id)
    conn.execute(f"UPDATE entity SET {', '.join(assignments)} WHERE id = ?", params)


def set_importance(conn, entity_id, importance):
    conn.execute(
        "UPDATE entity SET importance = ? WHERE id = ?",
        (normalize_importance(importance), entity_id),
    )


def recolor(conn, world_id, entity_id, color):
    conn.execute(
        "UPDATE entity SET color = ? WHERE id = ? AND world_id = ?",
        (color, entity_id, world_id),
    )


def forget_entity_refs(conn, ids):
    """Drop loose references to entities that are about to be deleted.

    `journal.entity_id`, `social_profile.entity_id` and `job.entity_id` are plain INTEGER
    columns with no foreign key (0/NULL means something in each), so deleting a character
    used to leave rows pointing at an id that no longer exists. A writer document keeps its
    words and falls back to the writer's own voice; a social account keeps its posts but
    stops claiming a gone character, and loses the portrait that is about to be unlinked;
    old jobs just lose the link. Quizzes, relations and relation positions already cascade.
    """
    ids = [int(i) for i in dict.fromkeys(int(i) for i in (ids or ()) if str(i).strip().isdigit())]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    changed = conn.execute(
        f"UPDATE journal SET entity_id = NULL WHERE entity_id IN ({marks})", ids
    ).rowcount
    changed += conn.execute(
        f"UPDATE social_profile SET entity_id = 0, origin = 'extra', avatar = '' "
        f"WHERE entity_id IN ({marks})",
        ids,
    ).rowcount
    changed += conn.execute(
        f"UPDATE job SET entity_id = NULL WHERE entity_id IN ({marks})", ids
    ).rowcount
    return changed


def delete_entities(conn, ids):
    ids = [int(i) for i in (ids or ()) if str(i).strip().isdigit()]
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    avatars = [
        r["avatar"]
        for r in rows(
            conn.execute(
                f"SELECT avatar FROM entity WHERE id IN ({marks}) AND avatar != ''", ids
            )
        )
    ]
    forget_entity_refs(conn, ids)
    conn.executemany("DELETE FROM entity WHERE id = ?", [(i,) for i in ids])
    # Unlink the portraits only once the delete has committed — a rollback would otherwise
    # bring the row back pointing at a file that is already gone. A face shared with a
    # surviving row (a branch copy can point at the same file) is left alone.
    for name in avatars:
        # A social account copies its character's portrait (synced in social.ensure_profiles),
        # so a profile in another arc can still point at the file. Treat that as shared too.
        shared = one(
            conn.execute(
                "SELECT id FROM entity WHERE avatar = ? UNION ALL "
                "SELECT id FROM social_profile WHERE avatar = ? LIMIT 1",
                (name, name),
            )
        )
        if not shared:
            drop_thumb_after_commit(conn, name)


def set_thumb(conn, target, row_id, name, prompt=""):
    """Write a picture row. The column pair comes from the target, never from the caller."""
    table = THUMB_TABLES[target]
    name_col, prompt_col = THUMB_COLUMNS.get(target, ("thumb", "thumb_prompt"))
    old = one(conn.execute(f"SELECT {name_col} FROM {table} WHERE id = ?", (row_id,)))
    conn.execute(
        f"UPDATE {table} SET {name_col} = ?, {prompt_col} = ? WHERE id = ?",
        (name, (prompt or "")[:1200], row_id),
    )
    return (old or {}).get(name_col) or ""


def pending_thumb(conn, world_id, target, row_id):
    found = rows(
        conn.execute(
            "SELECT * FROM job WHERE world_id = ? AND kind = 'thumb' AND status = 'running' "
            "ORDER BY id DESC",
            (world_id,),
        )
    )
    for job in found:
        try:
            payload = json.loads(job["payload"] or "{}")
        except json.JSONDecodeError:
            continue
        if payload.get("target") == target and payload.get("id") == row_id:
            return job
    return None


def set_state(conn, scene_id, location, time, agenda, agenda_ai=1, when_at=None):
    scene = one(
        conn.execute("SELECT timeline_id, when_at FROM scene WHERE id = ?", (scene_id,))
    )
    if scene is None:
        return

    clock = str(time or "").strip()
    when = str(when_at or "").strip() or (scene.get("when_at") or "")
    if not same_year(when, clock):
        when = day_of(clock)

    values = (
        str(location or "").strip(),
        clock,
        str(agenda or "").strip(),
        1 if agenda_ai else 0,
    )
    conn.execute(
        "UPDATE scene SET location = ?, time = ?, agenda = ?, agenda_ai = ?, when_at = ?, "
        "state_at = datetime('now') WHERE id = ?",
        values + (when.strip(), scene_id),
    )
    conn.execute(
        "UPDATE timeline SET location = ?, time = ?, agenda = ?, agenda_ai = ? WHERE id = ?",
        values + (scene["timeline_id"],),
    )


def set_scene_opened(conn, scene_id, opened_at):
    opened = str(opened_at or "").strip()
    conn.execute("UPDATE scene SET opened_at = ? WHERE id = ?", (opened, scene_id))
    row = one(conn.execute("SELECT when_at FROM scene WHERE id = ?", (scene_id,)))
    if row is not None and not same_year(row.get("when_at"), opened):
        conn.execute(
            "UPDATE scene SET when_at = ? WHERE id = ?", (day_of(opened), scene_id)
        )


def set_scene_when(conn, scene_id, when_at, stamp=True):
    when = str(when_at or "").strip()
    row = one(conn.execute("SELECT opened_at, time FROM scene WHERE id = ?", (scene_id,)))
    if row is not None and not same_year(row.get("time"), when):
        day = day_of(when)
        conn.execute(
            "UPDATE scene SET opened_at = ?, time = ? WHERE id = ?",
            (move_day(row.get("opened_at"), day), move_day(row.get("time"), day), scene_id),
        )
    conn.execute("UPDATE scene SET when_at = ? WHERE id = ?", (when, scene_id))
    if stamp:
        conn.execute("UPDATE scene SET state_at = datetime('now') WHERE id = ?", (scene_id,))


def set_scene_player_from(conn, scene_id, name):
    """Remember who the player has just stopped speaking for.

    Holds the *outgoing* name (or the `narrating` sentinel when there was nobody), never the
    current one, and is only ever written by the point-of-view switch when the two actually
    differ. `prompt.switch_directive` turns it into the note that hands that character back to
    the model.

    It is sticky: nothing here is spent by a turn. It stays until the next switch overwrites it
    or `clear_scene_player_from` is called from the dismiss button, so a turn can never quietly
    eat a note the reader has not acknowledged.
    """
    conn.execute(
        "UPDATE scene SET player_from = ? WHERE id = ?", ((name or "").strip(), scene_id)
    )


def clear_scene_player_from(conn, scene_id, expected):
    """Dismiss the pending switch note — but only the one that was actually on screen.

    Matching on the stored value keeps a dismiss pressed against a stale page from clearing a
    note that a later switch has already replaced.
    """
    conn.execute(
        "UPDATE scene SET player_from = '' WHERE id = ? AND player_from = ?",
        (scene_id, (expected or "").strip()),
    )


def set_scene_pov(conn, scene_id, pov, narrator):
    """Set the story's POV character and its narrator. Empty string = omniscient."""
    conn.execute(
        "UPDATE scene SET pov = ?, narrator = ? WHERE id = ?",
        ((pov or "").strip(), (narrator or "").strip(), scene_id),
    )


def set_scene_present(conn, scene_id, names):
    """Lock the scene's cast to exactly these characters, or unlock it with an empty list.

    `scene.present` is the scene's own membership list: non-empty means only those people are
    in the scene, and the prompt is filtered to them both in the cast block and in the rule
    that says nobody else walks in. Empty means no lock — the whole cast is available and the
    model may bring on whoever the scene calls for. Names are stored as typed (comma list),
    duplicates and blanks dropped, so a checkbox round-trip is stable.
    """
    cleaned, seen = [], set()
    for raw in names or ():
        for part in str(raw or "").split(","):
            name = part.strip()
            if not name or name.casefold() in seen:
                continue
            seen.add(name.casefold())
            cleaned.append(name)
    conn.execute(
        "UPDATE scene SET present = ? WHERE id = ?", (", ".join(cleaned), scene_id)
    )
    return cleaned


def set_scene_brief(conn, scene_id, brief):
    conn.execute("UPDATE scene SET brief = ? WHERE id = ?", (str(brief or "").strip(), scene_id))


def set_scene_length(conn, scene_id, paragraphs):
    wire = normalize_paragraphs(paragraphs)
    conn.execute("UPDATE scene SET reply_paragraphs = ? WHERE id = ?", (wire, scene_id))
    return wire


def turns_since_state(conn, scene_id, state_at):
    if not state_at:
        row = conn.execute(
            "SELECT COUNT(*) FROM message WHERE scene_id = ? AND role = 'assistant'",
            (scene_id,),
        ).fetchone()
        return row[0]
    row = conn.execute(
        "SELECT COUNT(*) FROM message WHERE scene_id = ? AND role = 'assistant' AND created > ?",
        (scene_id, state_at),
    ).fetchone()
    return row[0]


def create_job(conn, world_id, kind, total, payload=None, timeline_id=None, scene_id=None,
               entity_id=None):
    cur = conn.execute(
        "INSERT INTO job (world_id, timeline_id, scene_id, entity_id, kind, status, total, "
        "done, payload) VALUES (?, ?, ?, ?, ?, 'running', ?, 0, ?)",
        (world_id, timeline_id, scene_id, entity_id, kind, total, json.dumps(payload or {})),
    )
    return cur.lastrowid


def get_job(conn, job_id):
    return one(conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)))


def job_eta(conn, kind, limit=20):
    """Typical wall-clock seconds for a finished job of this kind, from its own history.

    Median rather than mean: one gateway stall or a five-minute retry must not drag the
    estimate for every later turn. Only `done` jobs count - a cancelled or failed run is not
    a duration the next one should expect - and the window is the most recent `limit` runs,
    so an install that switched to a faster model converges instead of averaging over months.

    Returns 0 when there is not yet a usable sample, which the UI reads as "no estimate yet"
    rather than showing a made-up number.
    """
    found = rows(
        conn.execute(
            "SELECT (julianday(finished) - julianday(created)) * 86400.0 AS secs "
            "FROM job WHERE kind = ? AND status = 'done' AND finished != '' "
            "ORDER BY id DESC LIMIT ?",
            (kind, limit),
        )
    )
    secs = sorted(
        v for v in (r.get("secs") for r in found)
        if v is not None and 0.4 <= v <= 900
    )
    if not secs:
        return 0
    mid = len(secs) // 2
    if len(secs) % 2:
        return round(secs[mid], 1)
    return round((secs[mid - 1] + secs[mid]) / 2, 1)


def job_elapsed(conn, job):
    """Seconds since the job was created, by the database's clock.

    Measured in SQL rather than in Python so the two sides of the subtraction come from one
    clock: `created` is written by `datetime('now')` in UTC, and a local-time Python `now()`
    would make every job look hours old.
    """
    row = one(
        conn.execute(
            "SELECT (julianday('now') - julianday(?)) * 86400.0 AS secs",
            ((job or {}).get("created") or "",),
        )
    )
    secs = (row or {}).get("secs")
    if secs is None:
        return 0.0
    return max(0.0, round(secs, 1))


def done_drafts(conn, world_id, limit=5):
    """Finished extractions, newest first, for the resume pointer.

    More than one is fetched because the newest is not necessarily the interesting one: commit
    a preview, extract and abandon another, then extract again and the newest job is a fresh
    banner while the abandoned one is still open. The caller walks back past its own marks.
    """
    return rows(
        conn.execute(
            "SELECT * FROM job WHERE world_id = ? AND kind IN ('text', 'card') "
            "AND status = 'done' ORDER BY id DESC LIMIT ?",
            (world_id, limit),
        )
    )


def mark_committed(conn, job_id, world_id):
    """Flag a finished extraction as written. Same transaction as the rows it describes."""
    row = one(
        conn.execute(
            "SELECT payload FROM job WHERE id = ? AND world_id = ?", (job_id, world_id)
        )
    )
    if row is None:
        return False
    try:
        payload = json.loads(row["payload"] or "{}")
    except json.JSONDecodeError:
        payload = {}
    payload["committed"] = True
    conn.execute("UPDATE job SET payload = ? WHERE id = ?", (json.dumps(payload), job_id))
    return True


def pending_chat(conn, scene_id):
    return one(
        conn.execute(
            "SELECT * FROM job WHERE scene_id = ? AND kind = 'chat' AND status = 'running' "
            "ORDER BY id DESC LIMIT 1",
            (scene_id,),
        )
    )


def running_chat(conn):
    """The one chat turn running anywhere, or None.

    The archive allows a single chat generation at a time (`idx_job_one_chat`). A second
    request finds this row and is refused rather than starting a job whose prompt was frozen
    before the new message existed.
    """
    return one(
        conn.execute(
            "SELECT * FROM job WHERE kind = 'chat' AND status = 'running' "
            "ORDER BY id DESC LIMIT 1"
        )
    )

# --------------------------------------------------------------- world quiz
#
# Multiple-choice questions about the cast, written after a reply lands and answered during
# the next wait. An answer is not scored: the pick is written onto the character as a settled
# fact, which is the point - the quiz is world-building. One question is served per wait;
# new ones are written after the following reply.


def add_quiz(conn, world_id, entity_id, entity_name, question, choices, scene_id=None,
             basis=""):
    cur = conn.execute(
        "INSERT INTO world_quiz (world_id, entity_id, entity_name, question, choices, "
        "basis, scene_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (world_id, entity_id, entity_name, question, json.dumps(list(choices)),
         str(basis or ""), scene_id),
    )
    return cur.lastrowid


def quiz_pending(conn, world_id):
    return rows(
        conn.execute(
            "SELECT * FROM world_quiz WHERE world_id = ? AND status = 'pending' ORDER BY id",
            (world_id,),
        )
    )


def quiz_drop_unimportant(conn, world_id):
    """Close queued questions about entries that are not worth a quiz (low importance).

    A walk-on the AI invented is filed as `low`, and asking the player to settle facts about a
    face that will not come back wastes a wait. Questions already queued for one are closed
    here too, so they cannot sit at the head of the queue and block the real cast.
    """
    cur = conn.execute(
        "UPDATE world_quiz SET status = 'skipped', answered = datetime('now') "
        "WHERE world_id = ? AND status IN ('pending', 'regen') AND entity_id IN "
        "(SELECT id FROM entity WHERE world_id = ? AND importance = 'low')",
        (world_id, world_id),
    )
    return cur.rowcount


def quiz_next(conn, world_id, scene_id=None):
    """The next question to ask in this world.

    A question written for the scene the reader is actually in comes first: a query about the
    character standing in front of them is worth more than a general one, and the point of
    asking during a wait is to settle what this scene is about to need.
    """
    if scene_id:
        row = one(
            conn.execute(
                "SELECT * FROM world_quiz WHERE world_id = ? AND status = 'pending' "
                "AND scene_id = ? AND (entity_id IS NULL OR entity_id NOT IN "
                "(SELECT id FROM entity WHERE importance = 'low')) "
                "ORDER BY id LIMIT 1",
                (world_id, scene_id),
            )
        )
        if row:
            return row
    return one(
        conn.execute(
            "SELECT * FROM world_quiz WHERE world_id = ? AND status = 'pending' "
            "AND (entity_id IS NULL OR entity_id NOT IN "
            "(SELECT id FROM entity WHERE importance = 'low')) "
            "ORDER BY id LIMIT 1",
            (world_id,),
        )
    )


def quiz_regen_pending(conn, world_id):
    """Questions the writer skipped but asked to see again with fresh choices."""
    return rows(
        conn.execute(
            "SELECT id FROM world_quiz WHERE world_id = ? AND status = 'regen' "
            "ORDER BY id",
            (world_id,),
        )
    )


def quiz_skip(conn, quiz_id, regen=False):
    """Skip a question. `regen` keeps the row to be re-asked later; otherwise it is closed."""
    conn.execute(
        "UPDATE world_quiz SET status = ?, answered = datetime('now') WHERE id = ?",
        ("regen" if regen else "skipped", quiz_id),
    )


def quiz_replace(conn, quiz_id, question, choices, basis=""):
    """Give a skipped question a fresh question and fresh choices, back in the queue."""
    conn.execute(
        "UPDATE world_quiz SET question = ?, choices = ?, basis = ?, status = 'pending', "
        "reply = '', answered = '' WHERE id = ?",
        (question, json.dumps(list(choices)), str(basis or ""), quiz_id),
    )


def quiz_asked(conn, world_id, entity_id=None, limit=30):
    """Questions already asked, scoped to one character when `entity_id` is given.

    This list is repeated to the model as "do not ask these again", so it has to be *this
    character's* questions. A world-wide list handed Keli's quiz prompt Raph's and
    Khristina's questions; the model read those premises as hers and wrote questions that
    attributed another character's traits to her. Only the same entry's own past questions
    are repeated back.
    """
    if entity_id:
        found = conn.execute(
            "SELECT question FROM world_quiz WHERE world_id = ? AND entity_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (world_id, entity_id, limit),
        ).fetchall()
    else:
        found = conn.execute(
            "SELECT question FROM world_quiz WHERE world_id = ? ORDER BY id DESC LIMIT ?",
            (world_id, limit),
        ).fetchall()
    return [r["question"] for r in found]


def quiz_take(conn, quiz_id, world_id):
    return one(
        conn.execute(
            "SELECT * FROM world_quiz WHERE id = ? AND world_id = ?", (quiz_id, world_id)
        )
    )


def quiz_answer(conn, quiz_id, reply):
    conn.execute(
        "UPDATE world_quiz SET status = 'answered', reply = ?, answered = datetime('now') "
        "WHERE id = ?",
        (reply, quiz_id),
    )


def quiz_trim(conn, world_id, keep=6):
    """Close the oldest still-pending questions so a world nobody plays cannot pile up."""
    keep_ids = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM world_quiz WHERE world_id = ? AND status = 'pending' "
            "ORDER BY id LIMIT ?",
            (world_id, keep),
        ).fetchall()
    ]
    if not keep_ids:
        return 0
    marks = ", ".join("?" for _ in keep_ids)
    cur = conn.execute(
        f"UPDATE world_quiz SET status = 'skipped' WHERE world_id = ? "
        f"AND status = 'pending' AND id NOT IN ({marks})",
        (world_id, *keep_ids),
    )
    return cur.rowcount


def quiz_counts(conn, world_id):
    """How many questions have been asked about each character: {entity_id: count}."""
    return {
        r["entity_id"]: r["n"]
        for r in conn.execute(
            "SELECT entity_id, COUNT(*) AS n FROM world_quiz WHERE world_id = ? "
            "GROUP BY entity_id",
            (world_id,),
        ).fetchall()
    }


def add_entity_fact(conn, entity_id, line):
    """Append one settled fact to a character's `facts` field. True when it was added."""
    row = one(conn.execute("SELECT facts FROM entity WHERE id = ?", (entity_id,)))
    if row is None:
        return False
    text = str(line or "").strip()
    if not text:
        return False
    current = str(row.get("facts") or "").strip()
    if text in current:
        return False
    joined = (current + "\n" + text) if current else text
    conn.execute("UPDATE entity SET facts = ? WHERE id = ?", (joined, entity_id))
    return True


def remove_entity_text(conn, entity_id, needle):
    """Delete every line of an entry's text fields that contains `needle`.

    The quiz asks the writer to settle what an entry leaves unsaid, so a question can only be
    nonsense if the line it grew out of is nonsense — usually a mis-split import from early
    alpha. Skipping the question left the line in place and the next batch quoted it again.
    Every text field on the entry is searched, not just `facts`, because the model takes its
    quote from whichever field it is reading.

    Matched case-insensitively on the needle with whitespace collapsed, so the model's
    paraphrase of a line still finds it. Lines are removed whole: halfway through a sentence
    there is no smaller edit that leaves the field readable. Returns how many lines went.
    """
    row = entity(conn, entity_id)
    if row is None:
        return 0
    want = " ".join(str(needle or "").split()).casefold()
    if not want:
        return 0
    removed = 0
    for key in fields.ALL_KEYS:
        text = str(row.get(key) or "")
        if not text.strip():
            continue
        lines = text.split("\n")
        keep = [ln for ln in lines if " ".join(ln.split()).casefold().find(want) < 0]
        if len(keep) == len(lines):
            continue
        removed += len(lines) - len(keep)
        cleaned = "\n".join(keep).strip()
        conn.execute(f"UPDATE entity SET {key} = ? WHERE id = ?", (cleaned, entity_id))
    return removed


def quiz_drop_basis(conn, world_id, entity_id, basis, skip_id=None):
    """Close every other still-open question built from the same deleted line.

    Once the text is gone the sibling questions quote a line nobody can read any more, and
    their answers would write a fact onto an entry that no longer supports it.
    """
    want = " ".join(str(basis or "").split()).casefold()
    if not want:
        return 0
    rows_ = conn.execute(
        "SELECT id, basis FROM world_quiz WHERE world_id = ? AND entity_id = ? "
        "AND status IN ('pending', 'regen')",
        (world_id, entity_id),
    ).fetchall()
    count = 0
    for r in rows_:
        if skip_id is not None and r["id"] == skip_id:
            continue
        have = " ".join(str(r["basis"] or "").split()).casefold()
        if not have or (want not in have and have not in want):
            continue
        quiz_skip(conn, r["id"], regen=False)
        count += 1
    return count


def pending_scene(conn, timeline_id):
    return one(
        conn.execute(
            "SELECT * FROM job WHERE timeline_id = ? AND kind = 'scene' AND status = 'running' "
            "ORDER BY id DESC LIMIT 1",
            (timeline_id,),
        )
    )


def pending_split(conn, entity_id):
    return one(
        conn.execute(
            "SELECT * FROM job WHERE entity_id = ? AND kind = 'split' AND status = 'running' "
            "ORDER BY id DESC LIMIT 1",
            (entity_id,),
        )
    )


def bump_job(job_id, done, total):
    with session() as conn:
        conn.execute("UPDATE job SET done = ?, total = ? WHERE id = ?", (done, total, job_id))


def set_job_message(job_id, message_id):
    with session() as conn:
        conn.execute("UPDATE job SET message_id = ? WHERE id = ?", (message_id, job_id))


def set_job_scene(job_id, scene_id):
    with session() as conn:
        conn.execute("UPDATE job SET scene_id = ? WHERE id = ?", (scene_id, job_id))


def stage_job(job_id, text):
    """Say what a running job is doing right now.

    `job.stage` is the plain-English line the wait screens show ("Drawing Mira — attempt
    1 of 3…"), so a long background job stops looking like a hang.
    """
    if not job_id:
        return
    with session() as conn:
        conn.execute(
            "UPDATE job SET stage = ? WHERE id = ? AND status = 'running'",
            (str(text or '')[:200], job_id),
        )


def latest_job(conn, scene_id, kind):
    """The newest job of one kind for a scene, or None."""
    return one(
        conn.execute(
            "SELECT * FROM job WHERE scene_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (scene_id, kind),
        )
    )


def orphaned_jobs(conn, limit=20):
    """Image jobs a restart cut off, worth trying again.

    `init_db` marks every running job as an error on boot, which is right for the record but
    wrong for an avatar or panel that was mid-draw: a dev reload (or a rebuild) killed it, and
    the scene it was drawn for still has no face. These are re-run from their own payload.
    """
    return rows(
        conn.execute(
            "SELECT * FROM job WHERE status = 'error' "
            "AND message = 'Interrupted by a restart.' "
            "AND kind IN ('thumb', 'panel', 'intro') ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    )


def revive_job(conn, job_id):
    """Put an interrupted image job back into the running state before it is re-spawned."""
    conn.execute(
        "UPDATE job SET status = 'running', message = '', stage = '' WHERE id = ?",
        (job_id,),
    )


def running_jobs(conn, world_id):
    """Running background jobs for a world, newest first, with their stage line."""
    return [
        {"id": r["id"], "kind": r["kind"], "stage": r["stage"] or "",
         "done": r["done"], "total": r["total"]}
        for r in rows(
            conn.execute(
                "SELECT id, kind, stage, done, total FROM job "
                "WHERE world_id = ? AND status = 'running' "
                "AND kind IN ('thumb', 'panel', 'intro', 'summary', 'place') ORDER BY id DESC",
                (world_id,),
            )
        )
    ]


def finish_job(job_id, payload):
    with session() as conn:
        conn.execute(
            "UPDATE job SET status = 'done', payload = ?, finished = datetime('now') "
            "WHERE id = ? AND status = 'running'",
            (json.dumps(payload), job_id),
        )


def fail_job(job_id, message):
    with session() as conn:
        conn.execute(
            "UPDATE job SET status = 'error', message = ?, finished = datetime('now') "
            "WHERE id = ?",
            (str(message)[:500], job_id),
        )


def cancel_job(job_id):
    """Flag a running job as stopped. Returns False when it had already closed.

    The `running` guard is the point: a cancel that races the last chunk of a turn must not
    stamp `cancelled` over the `done` the turn has just written, or a job that finished reads
    as one that was stopped. The caller uses the False to drop the id from its in-memory
    cancel set instead of leaving it there for the life of the process.
    """
    with session() as conn:
        cur = conn.execute(
            "UPDATE job SET status = 'cancelled', message = 'Stopped.', "
            "finished = datetime('now') "
            "WHERE id = ? AND status = 'running'",
            (job_id,),
        )
        return cur.rowcount > 0


def add_message(conn, scene_id, role, content="", speaker="", cast_pin=""):
    """Write one turn.

    `speaker` is the character a player message was typed as, frozen on the row. Empty means
    narration — and, on an assistant reply, that it carries its own `[tag]` attribution in the
    prose instead. It is deliberately *not* copied from the scene: the scene's player changes,
    and a past turn was made by whoever held the pen at the time.

    `cast_pin` is the "only these people in the next reply" list a player can tick on the turn
    itself. A comma-joined set of names, frozen on the row that triggers the reply so the
    prompt reads exactly who was allowed on that turn and never on the turns after it.
    """
    cur = conn.execute(
        "INSERT INTO message (scene_id, role, content, speaker, cast_pin) "
        "VALUES (?, ?, ?, ?, ?)",
        (scene_id, role, content, (speaker or "").strip(), (cast_pin or "").strip()),
    )
    return cur.lastrowid


def set_message_content(message_id, content):
    with session() as conn:
        conn.execute("UPDATE message SET content = ? WHERE id = ?", (content, message_id))


def drop_message(message_id):
    with session() as conn:
        conn.execute("DELETE FROM message WHERE id = ? AND content = ''", (message_id,))


def set_message_state(conn, message_id, state):
    """Store the scene's state as it stood when this message was written."""
    conn.execute(
        "UPDATE message SET state_snap = ? WHERE id = ?",
        (json.dumps(state or {}, ensure_ascii=False), message_id),
    )


def set_panel(conn, message_id, name):
    """Write a reply's comic panel. Returns the file name it replaced, for cleanup."""
    old = one(conn.execute("SELECT panel FROM message WHERE id = ?", (message_id,)))
    conn.execute("UPDATE message SET panel = ? WHERE id = ?", (name, message_id))
    return (old or {}).get("panel") or ""


def set_message_introduced(conn, message_id, ids):
    """Remember which characters a reply introduced, as ids on the message row."""
    clean = [str(i) for i in dict.fromkeys(int(i) for i in (ids or ()) if i)]
    conn.execute(
        "UPDATE message SET introduced = ? WHERE id = ?", (",".join(clean), message_id)
    )


def introduced_ids(message):
    """The entity ids a reply introduced, as saved on the message row."""
    out = []
    for part in str((message or {}).get("introduced") or "").split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def cast_message_counts(conn, timeline_id, limit=400):
    """How many replies in this timeline name each cast member. casefolded name -> count.

    Read off the replies themselves — every name the prose uses — now that replies carry no
    cast line. Held names are counted too, so a walk-on the model keeps using still earns its
    entry. Used to hold an automatic avatar back until a new character has persisted for a few
    replies rather than a one-line walk-on burning an image call.
    """
    row = one(conn.execute("SELECT world_id FROM timeline WHERE id = ?", (timeline_id,)))
    if row is None:
        return {}
    world_id = row["world_id"]
    names = list(cast(conn, world_id, timeline_id))
    for held in held_characters(conn, timeline_id):
        held_name = (held.get("name") or "").strip()
        if held_name and held_name not in names:
            names.append(held_name)
    if not names:
        return {}
    aliases = cast_aliases(conn, world_id, timeline_id)
    found = rows(
        conn.execute(
            "SELECT content FROM message m JOIN scene s ON s.id = m.scene_id "
            "WHERE s.timeline_id = ? AND m.role = 'assistant' "
            "ORDER BY m.id DESC LIMIT ?",
            (timeline_id, max(1, int(limit or 400))),
        )
    )
    counts = {}
    for item in found:
        mentioned = mention_counts(item.get("content") or "", names, aliases)
        for name in mentioned:
            key = name.strip().casefold()
            if key:
                counts[key] = counts.get(key, 0) + 1
    return counts


def hold_character(conn, world_id, timeline_id, name, payload=None):
    """Remember a name the model invented, until it has persisted long enough to keep.

    A cast-line walk-on or an `add_character` call lands here first instead of becoming a
    world entry straight away. `payload` carries the fuller description from the tool, so the
    entry can still be written in full once the character has earned it. Returns the id.
    """
    clean = (name or "").strip()
    if not clean:
        return 0
    key = clean.casefold()
    existing = one(
        conn.execute(
            "SELECT * FROM held_character WHERE timeline_id = ? AND key = ?",
            (timeline_id, key),
        )
    )
    blob = json.dumps(payload or {}, ensure_ascii=False)
    if existing:
        # Keep the fuller description if a later turn wrote one. An add_character call gives
        # look and personality where a bare cast line gives nothing.
        merged = dict(_json_or_empty(existing.get("payload")))
        merged.update({k: v for k, v in (payload or {}).items() if str(v or "").strip()})
        conn.execute(
            "UPDATE held_character SET name = ?, payload = ?, updated = datetime('now') "
            "WHERE id = ?",
            (clean, json.dumps(merged, ensure_ascii=False), existing["id"]),
        )
        return existing["id"]
    cur = conn.execute(
        "INSERT INTO held_character (world_id, timeline_id, name, key, payload) "
        "VALUES (?, ?, ?, ?, ?)",
        (world_id, timeline_id, clean, key, blob),
    )
    return cur.lastrowid


def _json_or_empty(text):
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def held_characters(conn, timeline_id):
    return rows(
        conn.execute(
            "SELECT * FROM held_character WHERE timeline_id = ? ORDER BY id", (timeline_id,)
        )
    )


def release_character(conn, held_id):
    conn.execute("DELETE FROM held_character WHERE id = ?", (held_id,))


def held_for_world(conn, world_id):
    """Held characters across a world's timelines, newest first, with their arc title."""
    return rows(
        conn.execute(
            "SELECT h.*, t.title AS timeline_title FROM held_character h "
            "LEFT JOIN timeline t ON t.id = h.timeline_id "
            "WHERE h.world_id = ? ORDER BY h.updated DESC, h.id DESC",
            (world_id,),
        )
    )


def held_by_id(conn, held_id, world_id):
    return one(
        conn.execute(
            "SELECT * FROM held_character WHERE id = ? AND world_id = ?",
            (held_id, world_id),
        )
    )


def promote_character(conn, held, timeline_id=None):
    """Write a held character into the bible as an npc and release the held row.

    Returns `(entity_id, created)`: the entry's id and whether it was newly written. A name
    that already has an entry in this timeline (or world-wide) is reused rather than
    duplicated, and the held row is released either way — a duplicate means the character
    already exists. `(0, False)` when the held row has no name. Callers use `created` to
    decide whether the reply introduced a new face and whether a portrait belongs on it,
    rather than re-running the duplicate lookup themselves and disagreeing with this one.
    """
    name = (held.get("name") or "").strip()
    if not name:
        return 0, False
    existing = _entity_by_name(conn, held.get("world_id"), name, timeline_id)
    if existing:
        release_character(conn, held["id"])
        return existing["id"], False
    payload = held.get("payload")
    if isinstance(payload, str):
        payload = _json_or_empty(payload)
    if not isinstance(payload, dict):
        payload = {}
    values = {
        key: payload.get(key)
        for key in ("look", "personality", "gender", "voice", "wants")
        if str(payload.get(key) or "").strip()
    }
    entity_id = add_entity(
        conn, held.get("world_id"), "npc", name, values=values,
        timeline_id=timeline_id if timeline_id is not None else held.get("timeline_id") or 0,
        importance=normalize_importance(payload.get("importance") or "low"),
        origin="ai",
    )
    release_character(conn, held["id"])
    return entity_id, True


def copy_held(conn, from_timeline, to_timeline):
    """Carry the held (not-yet-earned) characters across a branch.

    A branch copies the story up to the fork, so any invented name that had not yet worked its
    way into the bible should travel with it. Without this the branch meets the same name with
    no description and reinvents them.
    """
    for row in held_characters(conn, from_timeline):
        conn.execute(
            "INSERT OR IGNORE INTO held_character (world_id, timeline_id, name, key, payload) "
            "VALUES (?, ?, ?, ?, ?)",
            (row["world_id"], to_timeline, row["name"], row["key"], row["payload"]),
        )


def pending_panel(conn, world_id, message_id):
    """A running panel job for one message, or None. Reads the payload like pending_thumb."""
    found = rows(
        conn.execute(
            "SELECT * FROM job WHERE world_id = ? AND kind = 'panel' AND status = 'running' "
            "ORDER BY id DESC",
            (world_id,),
        )
    )
    for job in found:
        try:
            payload = json.loads(job["payload"] or "{}")
        except json.JSONDecodeError:
            continue
        if payload.get("message_id") == message_id:
            return job
    return None


def scene_date(row):
    """Parsed (year, month, day) for a scene's own start date, or None.

    The timeline is a record of things that happened, so its events are shown in the order
    they happen rather than the order they were typed. `when_at` is the scene's own day;
    `opened_at` is the fallback. Free-text dates ('Friday, December 18, 2026', 'August
    2010', '2020-01-25') all pass through `fields.date_parts`.
    """
    # Try `when_at`, then `opened_at` — not just when `when_at` is blank. A scene stamped
    # with prose ("Late evening") would otherwise sort after every dated scene even though
    # `opened_at` carries a readable day.
    return (fields.date_parts(row.get("when_at") or "")
            or fields.date_parts(row.get("opened_at") or ""))


def scene_sort_key(row):
    """Chronological key: scenes by their own start date, then position, then id.

    A scene whose date cannot be read at all sorts after every dated one, in creation order,
    so an unparseable stamp never jumps to the front of the record.
    """
    parts = scene_date(row)
    position = int(row.get("position") or 0)
    scene_id = int(row.get("id") or 0)
    if parts:
        year, month, day = parts
        return (0, year or 0, month or 0, day or 0, position, scene_id)
    return (1, 0, 0, 0, position, scene_id)


def scenes(conn, timeline_id):
    found = rows(
        conn.execute("SELECT * FROM scene WHERE timeline_id = ?", (timeline_id,))
    )
    found.sort(key=scene_sort_key)
    return found


def last_used_timeline(conn, world_id):
    """The arc this world was last written in — the one with the newest message in it.

    Quick Play needs somewhere to open a scene, and "where I was last writing" is the arc the
    reader means, branch or not. Timelines with nothing in them yet sort after the ones with
    activity, newest timeline first, so a world that has never been played still resolves to
    its own arc.
    """
    return one(
        conn.execute(
            "SELECT t.id, t.title, MAX(m.created) AS last_at FROM timeline t "
            "LEFT JOIN scene s ON s.timeline_id = t.id "
            "LEFT JOIN message m ON m.scene_id = s.id "
            "WHERE t.world_id = ? "
            "GROUP BY t.id "
            "ORDER BY (MAX(m.created) IS NULL), MAX(m.created) DESC, t.id DESC LIMIT 1",
            (world_id,),
        )
    )


def quick_scene(conn, timeline_id):
    """The blank scene Quick Play opens on: the current scene when it is still untouched,
    else a new one.

    A fresh world's first arc already carries an untouched opening scene; reusing that instead
    of always adding another stops Quick Play from growing a duplicate. An older empty scene
    left behind in a worked-on arc is not reused — the new scene belongs at the end of the
    arc — so reuse is limited to the timeline's own newest scene by date order.

    The scene is stripped of whatever it inherited: no date, no place, no agenda — those are
    worked out from the first turns — and it is marked `quick` so the placement pass knows to
    file it.
    """
    reuse = None
    latest = current_scene(conn, timeline_id)
    if latest is not None:
        busy = conn.execute(
            "SELECT 1 FROM job WHERE scene_id = ? AND status = 'running' LIMIT 1",
            (latest["id"],),
        ).fetchone()
        if not busy and not count_messages(conn, latest["id"]):
            reuse = latest
    scene = reuse if reuse is not None else add_scene(conn, timeline_id)
    conn.execute(
        "UPDATE scene SET quick = '1', when_at = '', opened_at = '', time = '', "
        "location = '', agenda = '', agenda_ai = 0, brief = '', summary = '', "
        "summary_turns = 0, state_at = '' WHERE id = ?",
        (scene["id"],),
    )
    return one(conn.execute("SELECT * FROM scene WHERE id = ?", (scene["id"],)))


def current_scene(conn, timeline_id):
    found = scenes(conn, timeline_id)
    return found[-1] if found else None


def previous_scene(conn, timeline_id, scene_id):
    """The scene before this one on the timeline's date order, or None."""
    found = scenes(conn, timeline_id)
    for index, row in enumerate(found):
        if row["id"] == scene_id:
            return found[index - 1] if index else None
    return None


def _date_key(parts):
    """A comparable (year, month, day) with unknown pieces as 0, so None never sorts."""
    year, month, day = (list(parts or ()) + [None, None, None])[:3]
    return (year or 0, month or 0, day or 0)


def scene_at(conn, timeline_id, when):
    """The scene a new scene dated `when` follows, or None when it precedes them all.

    A scene can be typed into the middle of an arc — dated before scenes that already exist.
    Anchoring that to the newest scene on the timeline (as `current_scene` does) hands the
    planner the wrong neighbour: a scene set 2020-01-20 was planned against one dated
    2020-01-25, and inherited its agenda, which described the meeting the earlier scene was
    supposed to precede. This picks the latest scene strictly before the target day instead,
    and falls back to the newest scene when `when` carries no readable date at all.
    """
    found = scenes(conn, timeline_id)
    if not found:
        return None
    target = fields.date_parts(when or "")
    if not target:
        return found[-1]
    wanted = _date_key(target)
    before = None
    for row in found:
        parts = scene_date(row)
        if not parts:
            continue
        if _date_key(parts) < wanted:
            before = row
    return before


def scenes_before(conn, timeline_id, scene_id):
    """Every scene that happens before this one, in date order.

    Used by branching, which copies the story up to the fork point: "earlier" means earlier
    in the story's own date order, not earlier in creation order.
    """
    found = scenes(conn, timeline_id)
    earlier = []
    for row in found:
        if row["id"] == scene_id:
            break
        earlier.append(row)
    return earlier


def latest_scene(conn, timeline_id):
    return current_scene(conn, timeline_id)


def add_scene(conn, timeline_id, title=None, summary="", mode=None, player=None, when_at=None,
              brief=None, location=None, time=None, agenda=None, opened_at=None, agenda_ai=None,
              present="", preset_id=None, reply_paragraphs=None, player_from=None,
              pov=None, narrator=None):
    position = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM scene WHERE timeline_id = ?", (timeline_id,)
    ).fetchone()[0]

    missing = (
        mode is None or player is None or when_at is None or brief is None
        or location is None or time is None or agenda is None or opened_at is None
        or agenda_ai is None or preset_id is None or reply_paragraphs is None
        or player_from is None or pov is None or narrator is None
    )
    if missing:
        # A scene dated into the middle of an arc inherits from its own predecessor, not the
        # newest scene on the timeline: a 2020-01-20 scene created after a 2020-01-25 one was
        # otherwise handed that later scene's agenda, location and clock as defaults.
        previous = scene_at(conn, timeline_id, when_at) or current_scene(conn, timeline_id)
        if previous is None:
            timeline = one(conn.execute("SELECT * FROM timeline WHERE id = ?", (timeline_id,)))
            timeline = timeline or {}
            if mode is None:
                mode = timeline.get("mode") or "narrator"
            if player is None:
                player = timeline.get("player") or ""
            if pov is None:
                pov = ""
            if narrator is None:
                narrator = ""
            if when_at is None:
                when_at = timeline.get("time") or ""
            if brief is None:
                brief = ""
            if location is None:
                location = timeline.get("location") or ""
            if time is None:
                time = timeline.get("time") or ""
            if agenda is None:
                agenda = timeline.get("agenda") or ""
            if opened_at is None:
                opened_at = time or when_at or ""
            if agenda_ai is None:
                agenda_ai = int(timeline.get("agenda_ai") or 0)
            if preset_id is None:
                preset_id = timeline.get("preset_id")
            if reply_paragraphs is None:
                reply_paragraphs = 2
            # Deliberately NOT inherited. A switch note is about the scene it was made in; a
            # brand-new scene starts clean and says nothing about a pick that predates it.
            if player_from is None:
                player_from = ""
        else:
            if mode is None:
                mode = previous["mode"]
            if player is None:
                player = previous["player"]
            if pov is None:
                pov = previous.get("pov") or ""
            if narrator is None:
                narrator = previous.get("narrator") or ""
            if when_at is None:
                when_at = previous["when_at"]
            if brief is None:
                brief = previous.get("brief") or ""
            if location is None:
                location = previous["location"]
            if time is None:
                time = previous["time"]
            if agenda is None:
                agenda = previous["agenda"]
            if opened_at is None:
                opened_at = previous["opened_at"] or previous["when_at"]
            if agenda_ai is None:
                agenda_ai = int(previous["agenda_ai"] or 0)
            if preset_id is None:
                preset_id = previous.get("preset_id")
            if reply_paragraphs is None:
                reply_paragraphs = previous.get("reply_paragraphs") or 2
            if player_from is None:
                player_from = ""

    if not (when_at or "").strip():
        when_at = date.today().isoformat()
    if not (opened_at or "").strip():
        opened_at = f"{date.today().strftime('%A')} {date.today().isoformat()}"
    if not (time or "").strip():
        time = opened_at

    if not same_year(when_at, opened_at):
        when_at = day_of(opened_at)

    cur = conn.execute(
        "INSERT INTO scene (timeline_id, position, title, summary, brief, mode, player, "
        "player_from, pov, narrator, reply_paragraphs, present, when_at, opened_at, "
        "location, time, agenda, agenda_ai, preset_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (timeline_id, position, clean_title(title, f"Scene {position + 1}"), summary,
         brief or "", normalize_mode(mode), player or "", (player_from or "").strip(),
         (pov or "").strip(), (narrator or "").strip(),
         normalize_paragraphs(reply_paragraphs), str(present or "").strip(),
         when_at.strip(), opened_at.strip(),
         str(location or "").strip(), str(time or "").strip(), str(agenda or "").strip(),
         1 if agenda_ai else 0, preset_id),
    )
    return one(conn.execute("SELECT * FROM scene WHERE id = ?", (cur.lastrowid,)))


def ensure_scene(conn, timeline_id):
    return current_scene(conn, timeline_id) or add_scene(conn, timeline_id)


def set_summary(conn, scene_id, summary, turns=None):
    """Store a scene's running summary, and the turn count it covered when given.

    `summary_turns` is how the next scene switch knows whether the summary has fallen
    behind the transcript. Clearing the summary (rewind, scene reset) clears the count with
    it so the scene reads as unsummarised rather than stale against an old count.

    A legacy `[cast: ...]` line at the top is dropped: older summaries were written off raw
    replies that still carried one, and a header is not part of the recap.
    """
    _, _, summary = take_cast(summary or "")
    if turns is None:
        if not (summary or "").strip():
            conn.execute(
                "UPDATE scene SET summary = '', summary_turns = 0 WHERE id = ?", (scene_id,)
            )
            return
        conn.execute("UPDATE scene SET summary = ? WHERE id = ?", (summary, scene_id))
        return
    conn.execute(
        "UPDATE scene SET summary = ?, summary_turns = ? WHERE id = ?",
        (summary, int(turns or 0), scene_id),
    )


VIEWS = ("chat", "prose")


def normalize_view(value):
    """Which surface a scene is read in: the chat transcript or the prose document."""
    value = (value or "").strip().lower()
    return value if value in VIEWS else "chat"


def set_scene_view(conn, scene_id, view):
    wire = normalize_view(view)
    conn.execute("UPDATE scene SET view = ? WHERE id = ?", (wire, scene_id))
    return wire


def set_scene_prose(conn, scene_id, prose):
    """Store the prose document for the completion surface (never blanked to loss)."""
    conn.execute("UPDATE scene SET prose = ? WHERE id = ?", (prose or "", scene_id))


def set_scene_last_prompt(conn, scene_id, text):
    """Store the exact prompt rendered for the scene's most recent generation."""
    conn.execute(
        "UPDATE scene SET last_prompt = ? WHERE id = ?", (text or "", scene_id)
    )


def set_scene_typed(conn, scene_id, keys):
    conn.execute(
        "UPDATE scene SET typed_fields = ? WHERE id = ?",
        (",".join(sorted({str(k) for k in (keys or []) if k})), scene_id),
    )


def scene_messages(conn, scene_id, limit=40):
    found = rows(
        conn.execute(
            "SELECT role, content, speaker FROM message WHERE scene_id = ? "
            "AND NOT (role = 'assistant' AND trim(content) = '') ORDER BY id",
            (scene_id,),
        )
    )
    return found[-limit:]


def scene_transcripts(conn, scene_ids):
    """Every stored turn for a set of scenes, grouped by scene id and in order.

    Used to carry neighbouring scenes into the prompt as full prose when the context window
    allows it, falling back to their summaries when it does not. Blank assistant placeholders
    are skipped the same way `scene_messages` skips them.
    """
    ids = [int(i) for i in (scene_ids or ()) if str(i).isdigit()]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    found = rows(
        conn.execute(
            "SELECT scene_id, role, content, speaker FROM message "
            f"WHERE scene_id IN ({marks}) "
            "AND NOT (role = 'assistant' AND trim(content) = '') ORDER BY id",
            ids,
        )
    )
    out = {}
    for row in found:
        out.setdefault(row["scene_id"], []).append(row)
    return out


def count_messages(conn, scene_id):
    return conn.execute(
        "SELECT COUNT(*) FROM message WHERE scene_id = ? "
        "AND NOT (role = 'assistant' AND trim(content) = '')",
        (scene_id,),
    ).fetchone()[0]


def last_message(conn, scene_id):
    return one(
        conn.execute(
            "SELECT * FROM message WHERE scene_id = ? ORDER BY id DESC LIMIT 1", (scene_id,)
        )
    )


def delete_messages(conn, where, params=()):
    """Delete the messages a WHERE clause selects, and unlink the comic panels they carried.

    One helper for every message-delete path (rewind, a single beat, a whole scene, a scene
    re-plan). A panel is a file on disk named on the message row; deleting the row and
    leaving the file leaked it, and every branch that carried the beats lost its pictures
    one at a time. Files are queued for unlink only after the commit (see
    drop_thumb_after_commit), so a rollback cannot leave a row pointing at a gone image.
    Returns how many message rows were removed.
    """
    params = tuple(params)
    panels = [
        r["panel"]
        for r in rows(
            conn.execute(
                f"SELECT panel FROM message WHERE panel != '' AND ({where})", params
            )
        )
    ]
    cur = conn.execute(f"DELETE FROM message WHERE {where}", params)
    for name in panels:
        drop_thumb_after_commit(conn, name)
    return cur.rowcount


def rewind(conn, scene_id, message_id, keep=False):
    """Drop a scene's tail, either from the message or from just after it.

    `keep` is what the "retry from here" button sends: the beat it was pressed on survives and
    only the turns behind it go, so retrying can never eat the message being reacted to
    "Cut to here" leaves it off and takes the clicked beat with the rest.
    """
    comparison = ">" if keep else ">="
    return delete_messages(
        conn, f"scene_id = ? AND id {comparison} ?", (scene_id, message_id)
    )


def branch_timeline_from_scene(conn, world_id, timeline, scene, message_id):
    title = (
        f"{clean_title(timeline['title'], f'Timeline {timeline["id"]}')} → "
        f"{clean_title(scene['title'], f'Scene {scene["id"]}')} (branch)"
    )[:120]
    cur = conn.execute(
        "INSERT INTO timeline (world_id, parent_id, title, location, time, agenda, agenda_ai, "
        "mode, player, state_at, preset_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            world_id,
            timeline["id"],
            title,
            scene["location"],
            scene["time"],
            scene["agenda"],
            int(scene.get("agenda_ai") or 0),
            timeline["mode"],
            timeline["player"],
            scene.get("state_at") or "",
            timeline.get("preset_id"),
        ),
    )
    new_timeline = cur.lastrowid

    for earlier in scenes_before(conn, timeline["id"], scene["id"]):
        if earlier["id"] == scene["id"]:
            continue
        copy = add_scene(
            conn, new_timeline, earlier["title"], earlier["summary"],
            mode=earlier["mode"], player=earlier["player"], when_at=earlier["when_at"],
            brief=earlier.get("brief") or "", location=earlier["location"],
            time=earlier["time"], agenda=earlier["agenda"],
            opened_at=earlier["opened_at"], agenda_ai=earlier["agenda_ai"],
            present=earlier.get("present") or "",
            preset_id=earlier.get("preset_id"),
            reply_paragraphs=earlier.get("reply_paragraphs"),
            player_from=earlier.get("player_from"),
            pov=earlier.get("pov") or "",
            narrator=earlier.get("narrator") or "",
        )
        conn.execute(
            "INSERT INTO message (scene_id, role, content, speaker, created) "
            "SELECT ?, role, content, speaker, created FROM message WHERE scene_id = ? "
            "ORDER BY id",
            (copy["id"], earlier["id"]),
        )

    fork = add_scene(
        conn, new_timeline, scene["title"], scene["summary"],
        mode=scene["mode"], player=scene["player"], when_at=scene["when_at"],
        brief=scene.get("brief") or "", location=scene["location"],
        time=scene["time"], agenda=scene["agenda"],
        opened_at=scene["opened_at"], agenda_ai=scene["agenda_ai"],
        present=scene.get("present") or "",
        preset_id=scene.get("preset_id"),
        reply_paragraphs=scene.get("reply_paragraphs"),
        player_from=scene.get("player_from"),
        pov=scene.get("pov") or "",
        narrator=scene.get("narrator") or "",
    )
    conn.execute(
        "INSERT INTO message (scene_id, role, content, speaker, created) "
        "SELECT ?, role, content, speaker, created FROM message WHERE scene_id = ? AND id < ? "
        "ORDER BY id",
        (fork["id"], scene["id"], message_id or (1 << 62)),
    )
    copy_held(conn, timeline["id"], new_timeline)
    return new_timeline, fork["id"]


def branch_timeline(conn, world_id, timeline):
    title = (clean_title(timeline["title"], f"Timeline {timeline['id']}") + " (branch)")[:100]
    cur = conn.execute(
        "INSERT INTO timeline (world_id, parent_id, title, location, time, agenda, agenda_ai, "
        "mode, player, state_at, preset_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            world_id,
            timeline["id"],
            title,
            timeline["location"],
            timeline["time"],
            timeline["agenda"],
            int(timeline.get("agenda_ai") or 0),
            timeline["mode"],
            timeline["player"],
            timeline.get("state_at") or "",
            timeline.get("preset_id"),
        ),
    )
    new_id = cur.lastrowid
    for scene in scenes(conn, timeline["id"]):
        copy = add_scene(
            conn, new_id, scene["title"], scene["summary"],
            mode=scene["mode"], player=scene["player"], when_at=scene["when_at"],
            brief=scene.get("brief") or "", location=scene["location"],
            time=scene["time"], agenda=scene["agenda"],
            opened_at=scene["opened_at"], agenda_ai=scene["agenda_ai"],
            present=scene.get("present") or "",
            preset_id=scene.get("preset_id"),
            reply_paragraphs=scene.get("reply_paragraphs"),
            player_from=scene.get("player_from"),
            pov=scene.get("pov") or "",
            narrator=scene.get("narrator") or "",
        )
        conn.execute(
            "INSERT INTO message (scene_id, role, content, speaker, created) "
            "SELECT ?, role, content, speaker, created FROM message WHERE scene_id = ? "
            "ORDER BY id",
            (copy["id"], scene["id"]),
        )
    if not scenes(conn, new_id):
        add_scene(conn, new_id, "Scene 1")
    copy_held(conn, timeline["id"], new_id)
    return new_id


# ---------- relationships ----------


def relations_with_names(conn, world_id, timeline_id=None):
    """Merged relations with entity names, NPCs only.

    Only relationships between characters (NPCs) are returned — the map is for people, not
    places or items. Timeline overrides world for the same pair. The result is one list with
    no duplicates, ready for the prompt block and the tree builder.
    """
    merged = {}

    for r in conn.execute(
        "SELECT r.*, p.name AS parent_name, c.name AS child_name "
        "FROM relation r JOIN entity p ON p.id = r.parent_id "
        "JOIN entity c ON c.id = r.child_id "
        "WHERE r.world_id = ? AND r.timeline_id IS NULL "
        "AND p.kind = 'npc' AND c.kind = 'npc' "
        "ORDER BY r.id",
        (world_id,),
    ).fetchall():
        merged[(r["parent_id"], r["child_id"])] = dict(r)

    if timeline_id is not None:
        for r in conn.execute(
            "SELECT r.*, p.name AS parent_name, c.name AS child_name "
            "FROM relation r JOIN entity p ON p.id = r.parent_id "
            "JOIN entity c ON c.id = r.child_id "
            "WHERE r.world_id = ? AND r.timeline_id = ? "
            "AND p.kind = 'npc' AND c.kind = 'npc' "
            "ORDER BY r.id",
            (world_id, timeline_id),
        ).fetchall():
            merged[(r["parent_id"], r["child_id"])] = dict(r)

    return list(merged.values())


def add_relation(conn, world_id, timeline_id, parent_id, child_id, kind="parent", notes=""):
    """Insert one relationship. `timeline_id` is None for world-level.

    `parent_id` and `child_id` are the two parties. The names are historical — the relationship
    may be anything from parent-child to friendship to enmity — but the pair is ordered so a
    directed edge (mentor → apprentice, for instance) is still expressible.
    """
    cur = conn.execute(
        "INSERT INTO relation (world_id, timeline_id, parent_id, child_id, kind, notes) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            world_id,
            timeline_id,
            parent_id,
            child_id,
            normalize_relation_kind(kind),
            fields.text_value(notes)[:500],
        ),
    )
    return cur.lastrowid


def delete_relation(conn, relation_id, world_id):
    """Remove one relationship, scoped to the world for safety."""
    conn.execute(
        "DELETE FROM relation WHERE id = ? AND world_id = ?", (relation_id, world_id)
    )


def delete_timeline_relation(conn, relation_id, world_id, timeline_id):
    """Remove one relationship, scoped to its world *and* timeline.

    The timeline routes carry a `timeline_id` in the URL but used to delete by world alone,
    so a timeline URL could remove a world-level relation, or one belonging to another arc in
    the same world. Matching all three keeps the delete inside the scope the URL names.
    """
    conn.execute(
        "DELETE FROM relation WHERE id = ? AND world_id = ? AND timeline_id = ?",
        (relation_id, world_id, timeline_id),
    )


def relation_count(conn, world_id):
    """Count of NPC-to-NPC relationships at world level."""
    return conn.execute(
        "SELECT COUNT(*) FROM relation r "
        "JOIN entity p ON p.id = r.parent_id "
        "JOIN entity c ON c.id = r.child_id "
        "WHERE r.world_id = ? AND r.timeline_id IS NULL "
        "AND p.kind = 'npc' AND c.kind = 'npc'",
        (world_id,),
    ).fetchone()[0]


def timeline_relation_count(conn, world_id, timeline_id):
    """Count of NPC-to-NPC relationships at timeline level."""
    return conn.execute(
        "SELECT COUNT(*) FROM relation r "
        "JOIN entity p ON p.id = r.parent_id "
        "JOIN entity c ON c.id = r.child_id "
        "WHERE r.world_id = ? AND r.timeline_id = ? "
        "AND p.kind = 'npc' AND c.kind = 'npc'",
        (world_id, timeline_id),
    ).fetchone()[0]


def build_family_tree(relations):
    """Build a nested tree from a flat list of relations with names.

    Roots are parents who are never children. Each node carries its name and a list of
    children, built recursively. A visited set per branch prevents infinite loops if
    someone accidentally creates a cycle.
    """
    children_map = {}
    all_children = set()

    for r in relations:
        parent = r["parent_name"]
        child = r["child_name"]
        children_map.setdefault(parent, []).append(child)
        all_children.add(child)

    def build_node(name, visited):
        if name in visited:
            return {"name": name, "children": []}
        visited = visited | {name}
        kids = children_map.get(name, [])
        return {
            "name": name,
            "children": [build_node(c, visited) for c in kids],
        }

    roots = sorted(n for n in children_map if n not in all_children)
    return [build_node(root, set()) for root in roots]


def node_positions(conn, world_id, timeline_id=None):
    """Saved positions of tree nodes for a scope (world or timeline)."""
    if timeline_id is None:
        found = conn.execute(
            "SELECT entity_id, x, y FROM relation_position "
            "WHERE world_id = ? AND timeline_id IS NULL",
            (world_id,),
        ).fetchall()
    else:
        found = conn.execute(
            "SELECT entity_id, x, y FROM relation_position "
            "WHERE world_id = ? AND timeline_id = ?",
            (world_id, timeline_id),
        ).fetchall()
    return {r["entity_id"]: {"x": r["x"], "y": r["y"]} for r in found}


def save_node_position(conn, world_id, timeline_id, entity_id, x, y):
    """Save or update a node's position. Replaces any existing position for the same scope."""
    conn.execute(
        "DELETE FROM relation_position WHERE world_id = ? AND "
        "COALESCE(timeline_id, -1) = COALESCE(?, -1) AND entity_id = ?",
        (world_id, timeline_id, entity_id),
    )
    conn.execute(
        "INSERT INTO relation_position (world_id, timeline_id, entity_id, x, y) "
        "VALUES (?, ?, ?, ?, ?)",
        (world_id, timeline_id, entity_id, x, y),
    )


def scene_goals(conn, scene_id):
    """Short-term inner thoughts the player set for characters in this scene."""
    return rows(
        conn.execute(
            "SELECT name, goal FROM scene_goal WHERE scene_id = ? "
            "ORDER BY name COLLATE NOCASE",
            (scene_id,),
        )
    )


def set_scene_goal(conn, scene_id, name, goal):
    """Set or clear one character's short-term objective for this scene."""
    name = (name or "").strip()
    goal = (goal or "").strip()
    if not name:
        return
    conn.execute(
        "DELETE FROM scene_goal WHERE scene_id = ? AND lower(name) = lower(?)",
        (scene_id, name),
    )
    if goal:
        conn.execute(
            "INSERT INTO scene_goal (scene_id, name, goal) VALUES (?, ?, ?)",
            (scene_id, name, goal),
        )


# ------------------------------------------------------- TVA archive helpers

def set_scene_status(conn, scene_id, status):
    """Set one event's status. Used by the prune and file actions."""
    conn.execute(
        "UPDATE scene SET status = ? WHERE id = ?",
        (normalize_scene_status(status), scene_id),
    )


def set_world_overlay(conn, timeline_id, on):
    conn.execute(
        "UPDATE timeline SET world_overlay = ? WHERE id = ?",
        (1 if on else 0, timeline_id),
    )


def context_entries(conn, timeline_id):
    """A timeline's context entries, each carrying its development order when it has one.

    Context entries are `preset_extra` rows with scope 'timeline' — the same rows the prompt
    assembler already appends for the arc — so typing and development orders attach to rows
    that already exist rather than to a parallel table that would drift from them.
    """
    found = rows(
        conn.execute(
            "SELECT * FROM preset_extra WHERE scope = 'timeline' AND owner_id = ? "
            "ORDER BY position, id",
            (timeline_id,),
        )
    )
    orders = dev_orders_for(conn, [e["id"] for e in found])
    for e in found:
        e["type"] = ((e.get("type") or "NOTE") or "NOTE").upper()
        e["dev"] = orders.get(e["id"])
    return found


def dev_order(conn, extra_id):
    return one(
        conn.execute(
            "SELECT * FROM dev_order WHERE extra_id = ? ORDER BY id LIMIT 1", (extra_id,)
        )
    )


def ensure_dev_order(conn, extra_id):
    """The one development order for a context entry, created on first use."""
    found = dev_order(conn, extra_id)
    if found:
        return found
    conn.execute("INSERT INTO dev_order (extra_id) VALUES (?)", (extra_id,))
    return dev_order(conn, extra_id)


def dev_orders_for(conn, extra_ids):
    """extra_id -> order dict, each with its tasks and open/done counts.

    One query pair for a whole world: the archive draws a badge per arc and cannot afford a
    query per entry. `is_open` is what the arc's "to develop" badge counts — an order stops
    being open when its status reaches FILED.
    """
    ids = [int(i) for i in (extra_ids or ()) if i]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    orders = rows(
        conn.execute(
            f"SELECT * FROM dev_order WHERE extra_id IN ({marks}) ORDER BY id", ids
        )
    )
    by_extra, by_id = {}, {}
    for o in orders:
        o["tasks"] = []
        o["open_tasks"] = 0
        o["done_tasks"] = 0
        o["is_open"] = (o.get("status") or "") != "filed"
        by_extra.setdefault(o["extra_id"], o)
        by_id[o["id"]] = o
    if by_id:
        omarks = ",".join("?" for _ in by_id)
        for t in rows(
            conn.execute(
                f"SELECT * FROM dev_task WHERE order_id IN ({omarks}) ORDER BY position, id",
                list(by_id),
            )
        ):
            o = by_id[t["order_id"]]
            o["tasks"].append(t)
            if t["done"]:
                o["done_tasks"] += 1
            else:
                o["open_tasks"] += 1
    return by_extra


def set_dev_status(conn, order_id, status):
    conn.execute(
        "UPDATE dev_order SET status = ? WHERE id = ?",
        (normalize_dev_status(status), order_id),
    )


def add_dev_task(conn, order_id, text):
    text = (text or "").strip()[:400]
    if not text:
        return None
    pos = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM dev_task WHERE order_id = ?",
        (order_id,),
    ).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO dev_task (order_id, position, text) VALUES (?, ?, ?)",
        (order_id, pos, text),
    )
    return cur.lastrowid


def set_dev_task(conn, task_id, done=None, text=None):
    if done is not None:
        conn.execute(
            "UPDATE dev_task SET done = ? WHERE id = ?", (1 if done else 0, task_id)
        )
    if text is not None:
        conn.execute(
            "UPDATE dev_task SET text = ? WHERE id = ?", ((text or "").strip()[:400], task_id)
        )


def drop_dev_task(conn, task_id):
    conn.execute("DELETE FROM dev_task WHERE id = ?", (task_id,))


def drop_dev_order(conn, order_id):
    conn.execute("DELETE FROM dev_order WHERE id = ?", (order_id,))


# ---------- writer (journal documents) ----------

JOURNAL_KINDS = ("journal", "letter", "memoir", "dream", "note")
JOURNAL_KIND_LABEL = {
    "journal": "Journal",
    "letter": "Letter",
    "memoir": "Memoir",
    "dream": "Dream",
    "note": "Note",
}
JOURNAL_MODES = ("inline", "suggest")
JOURNAL_MODE_LABEL = {"inline": "Inline", "suggest": "Suggest"}


def normalize_journal_kind(value):
    kind = str(value or "").strip().lower()
    return kind if kind in JOURNAL_KINDS else "journal"


def normalize_journal_mode(value):
    mode = str(value or "").strip().lower()
    return mode if mode in JOURNAL_MODES else "inline"


def journal_rows(conn, world_id, entity_id=None, limit=200):
    """The world's writer documents, most recently touched first.

    `entity_id` narrows to one character's book; None means the whole world. Newest first so
    the writer list lands on what was last worked on, whatever the sort the page does after.
    """
    sql = (
        "SELECT j.*, COALESCE(e.name, '') AS entity_name FROM journal j "
        "LEFT JOIN entity e ON e.id = j.entity_id WHERE j.world_id = ?"
    )
    params = [world_id]
    if entity_id is not None:
        sql += " AND j.entity_id = ?"
        params.append(entity_id)
    sql += " ORDER BY j.updated DESC, j.id DESC LIMIT ?"
    params.append(int(limit))
    return rows(conn.execute(sql, params))


def journal(conn, entry_id):
    return one(
        conn.execute(
            "SELECT j.*, COALESCE(e.name, '') AS entity_name FROM journal j "
            "LEFT JOIN entity e ON e.id = j.entity_id WHERE j.id = ?",
            (entry_id,),
        )
    )


def add_journal(conn, world_id, entity_id=None, title="", kind="journal", body="",
                style="", mode="inline", paragraphs=2):
    """Create a document. Empty body + no title is fine — the editor fills both in place."""
    cur = conn.execute(
        "INSERT INTO journal (world_id, entity_id, title, kind, body, style, mode, "
        "paragraphs, undo, gen_from) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', -1)",
        (
            world_id,
            int(entity_id) if entity_id else None,
            clean_title(title, "Untitled entry", limit=120),
            normalize_journal_kind(kind),
            body or "",
            (style or "").strip(),
            normalize_journal_mode(mode),
            normalize_paragraphs(paragraphs),
        ),
    )
    return cur.lastrowid


def update_journal(conn, entry_id, **values):
    """Patch any editable column on a document, touching `updated` only when it changed.

    Whitelisted keys only: a caller passing a stray name cannot reach an SQL column it was
    never meant to set, and `None` means 'leave alone' rather than 'blank it'.
    """
    allowed = {"title", "kind", "body", "style", "mode", "paragraphs", "entity_id"}
    sets, params = [], []
    # A manual edit to the prose voids the last continuation's undo snapshot: restoring it
    # would silently throw away everything typed since. Read the stored body once so a save
    # that only changed the title (or re-posted the same prose) leaves the snapshot alone.
    current_body = None
    if values.get("body") is not None:
        row = one(conn.execute("SELECT body FROM journal WHERE id = ?", (entry_id,)))
        current_body = (row or {}).get("body") or ""
    for key, value in values.items():
        if key not in allowed:
            continue
        if key == "body":
            if value is None:
                continue
            value = value or ""
            if current_body is not None and value != current_body:
                sets.append("undo = ''")
                sets.append("gen_from = -1")
        elif key == "entity_id":
            # The one column a blank value is allowed to *clear*: unpicking a character in the
            # editor has to reach the row, so '' and None both mean "no character" here rather
            # than the "leave alone" that every other None means.
            text = str(value or "").strip()
            value = int(text) if text.isdigit() else None
        elif value is None:
            continue
        elif key == "title":
            # A journal title is allowed to be blank while it is being written — the page
            # falls back to "Untitled entry" for display, and forcing the fallback into the
            # column would put words in the writer's title box after a reload.
            value = str(value or "").strip()[:120]
        elif key == "kind":
            value = normalize_journal_kind(value)
        elif key == "mode":
            value = normalize_journal_mode(value)
        elif key == "paragraphs":
            value = normalize_paragraphs(value)
        elif key == "style":
            value = (value or "").strip()
        sets.append(f"{key} = ?")
        params.append(value)
    if not sets:
        return False
    sets.append("updated = datetime('now')")
    params.append(entry_id)
    conn.execute(f"UPDATE journal SET {', '.join(sets)} WHERE id = ?", params)
    return True


def set_journal_body(conn, entry_id, body, touch=True):
    """Write the document's prose. `touch` updates the sort stamp (typing, AI splice).

    A body that differs from what is stored voids the last continuation's undo snapshot —
    restoring it would silently discard anything typed since. Posting the same prose (the
    Continue route re-posts the editor's body before generating) leaves the snapshot alone.
    """
    stamp = ", updated = datetime('now')" if touch else ""
    new_body = body or ""
    row = one(conn.execute("SELECT body FROM journal WHERE id = ?", (entry_id,)))
    if row is not None and new_body != (row.get("body") or ""):
        conn.execute(
            f"UPDATE journal SET body = ?, undo = '', gen_from = -1{stamp} WHERE id = ?",
            (new_body, entry_id),
        )
        return
    conn.execute(
        f"UPDATE journal SET body = ?{stamp} WHERE id = ?", (new_body, entry_id)
    )


def set_journal_gen(conn, entry_id, body, gen_from, undo):
    """Commit a continuation: new body, where it was spliced in, and the undo snapshot.

    `undo` holds the body as it stood before this continuation, so Undo is a single restore
    rather than a re-derivation. `gen_from` is the character offset the AI text starts at —
    the client needs it to mark, accept or trim exactly what the model wrote.
    """
    conn.execute(
        "UPDATE journal SET body = ?, gen_from = ?, undo = ?, pending = '', "
        "updated = datetime('now') WHERE id = ?",
        (body or "", int(gen_from), undo or "", entry_id),
    )


def undo_journal(conn, entry_id):
    """Roll the document back to before its last continuation. Returns the body restored."""
    row = one(conn.execute("SELECT undo, body FROM journal WHERE id = ?", (entry_id,)))
    if not row or not row.get("undo"):
        return None
    restored = row["undo"]
    conn.execute(
        "UPDATE journal SET body = ?, undo = '', gen_from = -1, updated = datetime('now') "
        "WHERE id = ?",
        (restored, entry_id),
    )
    return restored


def clear_journal_undo(conn, entry_id):
    conn.execute(
        "UPDATE journal SET undo = '', gen_from = -1 WHERE id = ?", (entry_id,)
    )


def set_journal_pending(conn, entry_id, text, at=None):
    """Hold a continuation as a suggestion (Suggest mode) until accepted or dropped.

    Nothing in the body moves yet. `gen_from` records the offset the text would be spliced
    at, so accepting puts it exactly where the writer was when they pressed Continue — even
    if they typed a little more while the model was writing.
    """
    row = one(conn.execute("SELECT body FROM journal WHERE id = ?", (entry_id,)))
    if row is None:
        return
    body = row.get("body") or ""
    start = len(body) if at is None else max(0, min(len(body), int(at)))
    conn.execute(
        "UPDATE journal SET pending = ?, gen_from = ?, updated = datetime('now') "
        "WHERE id = ?",
        ((text or "").strip("\n"), start, entry_id),
    )


def splice_journal(body, text, at=None):
    """Insert a continuation into a body at `at` (default: the end).

    Returns (merged, start) where `start` is the offset the inserted text begins at in the
    merged body. Paragraph breaks are added at the joins so a continuation never runs onto
    the same line as what the writer typed. Shared by the inline continuation commit and by
    Suggest mode's Accept so both put the text in exactly the same place.
    """
    body = body or ""
    text = (text or "").strip("\n")
    if not text:
        return body, len(body)
    pos = len(body) if at is None else max(0, min(len(body), int(at)))
    before, after = body[:pos], body[pos:]
    sep = ""
    if before and not before.endswith("\n\n"):
        sep = "\n" if before.endswith("\n") else "\n\n"
    tail = ""
    if after and not after.startswith("\n"):
        tail = "\n\n"
    merged = before + sep + text + tail + after
    return merged, pos + len(sep)


def accept_journal_pending(conn, entry_id):
    """Merge the pending suggestion into the body. Returns the new body, or None.

    The pre-suggestion body is kept in `undo` exactly as an inline continuation would be, so
    Accept and Undo behave the same whichever mode produced the text.
    """
    row = one(
        conn.execute(
            "SELECT body, pending, gen_from FROM journal WHERE id = ?", (entry_id,)
        )
    )
    if not row or not (row.get("pending") or "").strip():
        return None
    body = row.get("body") or ""
    start = row.get("gen_from")
    if start is None or int(start) < 0 or int(start) > len(body):
        start = len(body)
    merged, at = splice_journal(body, row["pending"], at=int(start))
    conn.execute(
        "UPDATE journal SET body = ?, undo = ?, gen_from = ?, pending = '', "
        "updated = datetime('now') WHERE id = ?",
        (merged, body, at, entry_id),
    )
    return merged


def discard_journal_pending(conn, entry_id):
    """Throw a suggestion away without touching the body."""
    conn.execute(
        "UPDATE journal SET pending = '', gen_from = -1 WHERE id = ?", (entry_id,)
    )


def drop_journal(conn, entry_id):
    conn.execute("DELETE FROM journal WHERE id = ?", (entry_id,))


def journal_count(conn, world_id):
    return conn.execute(
        "SELECT COUNT(*) FROM journal WHERE world_id = ?", (world_id,)
    ).fetchone()[0]


# ---------- world builder (bible-editing conversation) ----------

BUILD_HISTORY_LIMIT = 40


def build_history(conn, world_id, limit=BUILD_HISTORY_LIMIT):
    """The builder conversation for one world, oldest first.

    Newest `limit` turns only: an agent conversation grows without bound, and the oldest
    reaches are the least useful context for a change being asked for now. The newest turns
    come back in the order they were written, so `build.respond` can hand them straight to
    the model.
    """
    try:
        cap = max(1, min(int(limit or BUILD_HISTORY_LIMIT), 200))
    except (TypeError, ValueError):
        cap = BUILD_HISTORY_LIMIT
    found = rows(
        conn.execute(
            "SELECT * FROM build_message WHERE world_id = ? ORDER BY id DESC LIMIT ?",
            (world_id, cap),
        )
    )
    found.reverse()
    return found


def add_build_message(conn, world_id, role, content):
    cur = conn.execute(
        "INSERT INTO build_message (world_id, role, content) VALUES (?, ?, ?)",
        (world_id, role, content or ""),
    )
    return cur.lastrowid


def clear_build(conn, world_id):
    """Drop the whole builder conversation. Returns how many rows went."""
    return conn.execute(
        "DELETE FROM build_message WHERE world_id = ?", (world_id,)
    ).rowcount


def build_count(conn, world_id):
    return conn.execute(
        "SELECT COUNT(*) FROM build_message WHERE world_id = ?", (world_id,)
    ).fetchone()[0]


def pending_build(conn, world_id):
    """The builder turn running for this world, or None.

    One build turn per world at a time, enforced by `idx_job_one_build`. A second request
    that arrives while one is running attaches to it rather than queueing a second turn whose
    prompt was frozen before the new message existed.
    """
    return one(
        conn.execute(
            "SELECT * FROM job WHERE world_id = ? AND kind = 'build' "
            "AND status = 'running' ORDER BY id DESC LIMIT 1",
            (world_id,),
        )
    )

