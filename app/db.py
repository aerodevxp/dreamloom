import json
import logging
import os
import re
import sqlite3
import zlib
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from . import fields
from .speech import cast_of
from .thumbs import drop as drop_thumb

log = logging.getLogger("uvicorn.error")

DB_PATH = os.environ.get("DB_PATH", "data/worlds.db")

KINDS = ["location", "faction", "npc", "item", "lore", "rule"]

# How much an entry matters to every turn. `always` is pinned into the prompt in full and
# outranks the transcript; the rest are ranked against each other so the budget is spent on
# what matters most. Anything unrecognised reads as `normal`.
IMPORTANCE = ("always", "high", "normal", "low")
IMPORTANCE_RANK = {"always": 0, "high": 1, "normal": 2, "low": 3}

# Title of the timeline a world is created with. "Opening" read like a scene name — and it
# was the first scene's name too, so the timeline and its only scene were both "Opening".
FIRST_TIMELINE = "Timeline1"

# How long a job row outlives its usefulness. Ordinary rows are noise after two days, but a
# finished extraction still holds a reviewed preview nobody has committed, so those are kept
# far longer — the preview URL is job-id based and is meant to survive a refresh or a
# bookmark. An orphaned row still dies with its world through the cascade.
JOB_DAYS = 2
DRAFT_DAYS = 14
DRAFT_KINDS = ("text", "card")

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
    reply_paragraphs INTEGER NOT NULL DEFAULT 2,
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
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

ENTITY_COLS = ",\n    ".join(f"{key} TEXT NOT NULL DEFAULT ''" for key in fields.ALL_KEYS)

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
    kind TEXT NOT NULL DEFAULT 'lore',
    name TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    importance TEXT NOT NULL DEFAULT 'normal',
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
    payload TEXT NOT NULL DEFAULT '{}',
    created TEXT NOT NULL DEFAULT (datetime('now'))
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


def day_of(value):
    text = " ".join(str(value or "").split())
    day = text.split(",", 1)[0].strip() or text
    return day[:80]


def move_day(stamp, day):
    _, _, clock = str(stamp or "").partition(",")
    clock = clock.strip()
    return f"{day}, {clock}" if clock else day


def connect():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def session():
    conn = connect()
    try:
        with conn:
            yield conn
    finally:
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


def drop_timeline(conn, timeline_id):
    thumbs = [
        r["thumb"]
        for r in conn.execute(
            "SELECT thumb FROM timeline WHERE id = ? UNION ALL "
            "SELECT thumb FROM scene WHERE timeline_id = ?",
            (timeline_id, timeline_id),
        ).fetchall()
        if r["thumb"]
    ]
    extras_for(conn, "timeline", timeline_id)
    conn.execute(
        "DELETE FROM job WHERE timeline_id = ? OR scene_id IN "
        "(SELECT id FROM scene WHERE timeline_id = ?)",
        (timeline_id, timeline_id),
    )
    conn.execute(
        "DELETE FROM message WHERE scene_id IN (SELECT id FROM scene WHERE timeline_id = ?)",
        (timeline_id,),
    )
    for row in conn.execute(
        "SELECT id FROM scene WHERE timeline_id = ?", (timeline_id,)
    ).fetchall():
        extras_for(conn, "scene", row["id"])
    conn.execute("DELETE FROM scene WHERE timeline_id = ?", (timeline_id,))
    conn.execute("DELETE FROM timeline WHERE id = ?", (timeline_id,))
    for name in thumbs:
        drop_thumb(name)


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
            if not _timeline_turns(conn, row["id"]):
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


def init_db():
    from . import presets

    with session() as conn:
        assert set(fields.FIELD_SPEC) <= set(KINDS), "a field spec exists for every kind"
        _migrate_legacy(conn)
        conn.executescript(SCHEMA)
        conn.executescript(presets.TABLES)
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
        _ensure_column(conn, "message", "scene_id", "INTEGER")
        _ensure_column(conn, "job", "timeline_id", "INTEGER")
        _ensure_column(conn, "job", "scene_id", "INTEGER")
        _ensure_column(conn, "job", "message_id", "INTEGER")
        _ensure_column(conn, "job", "entity_id", "INTEGER")
        _ensure_column(conn, "entity", "color", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "entity", "font", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "entity", "importance", "TEXT NOT NULL DEFAULT 'normal'")
        _ensure_column(conn, "scene", "agenda_ai", "INTEGER NOT NULL DEFAULT 0")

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
        presets.init(conn)
        presets.migrate(conn)

        conn.execute("CREATE INDEX IF NOT EXISTS idx_scene_timeline ON scene(timeline_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_message_scene ON message(scene_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_world ON entity(world_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_extra_scope ON preset_extra(scope, owner_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_relation_world ON relation(world_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_relation_timeline ON relation(timeline_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_relation_position "
                     "ON relation_position(world_id, COALESCE(timeline_id, -1), entity_id)")
        conn.execute("UPDATE job SET status = 'error', message = 'Interrupted by a restart.' "
                     "WHERE status = 'running'")
        conn.execute(
            f"DELETE FROM job WHERE created < datetime('now', '-{JOB_DAYS} days') "
            f"AND (kind NOT IN {DRAFT_KINDS} "
            f"OR created < datetime('now', '-{DRAFT_DAYS} days'))"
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


def color_for(conn, world_id, name):
    name = (name or "").strip()
    if not name:
        return ""
    row = one(
        conn.execute(
            "SELECT id, color FROM entity WHERE world_id = ? AND lower(name) = lower(?) "
            "ORDER BY id LIMIT 1",
            (world_id, name),
        )
    )
    used = _used_colors(conn, world_id)
    if row is None:
        offset = zlib.crc32(name.lower().encode("utf-8")) % len(PALETTE)
        return _pick_color(used, offset)
    if row["color"]:
        return row["color"]
    color = _pick_color(used)
    conn.execute("UPDATE entity SET color = ? WHERE id = ?", (color, row["id"]))
    return color


def cast_colors(conn, world_id, player=""):
    names = cast(conn, world_id)
    who = (player or "").strip()
    if who and who.lower() not in {n.lower() for n in names}:
        names.append(who)
    return {name.lower(): color_for(conn, world_id, name) for name in names}


def font_for(conn, world_id, name):
    """The stored voice for a name, case-insensitively. "" when they have none."""
    name = (name or "").strip()
    if not name:
        return ""
    row = one(
        conn.execute(
            "SELECT font FROM entity WHERE world_id = ? AND lower(name) = lower(?) "
            "ORDER BY id LIMIT 1",
            (world_id, name),
        )
    )
    return normalize_font((row or {}).get("font"))


def cast_fonts(conn, world_id, player=""):
    """Lowercased name → font key, only for the people who chose one.

    A character with no face of their own is simply absent, so the template's lookup fails and
    the transcript's default applies. Anything that comes back is already a key the stylesheet
    knows, because it went in through `normalize_font`.
    """
    found = {
        (r["name"] or "").lower(): normalize_font(r["font"])
        for r in conn.execute(
            "SELECT name, font FROM entity WHERE world_id = ? AND font != ''", (world_id,)
        ).fetchall()
    }
    who = (player or "").strip()
    if who:
        found.setdefault(who.lower(), font_for(conn, world_id, who))
    return {name: key for name, key in found.items() if key}


def entities(conn, world_id):
    return rows(
        conn.execute(
            "SELECT * FROM entity WHERE world_id = ? ORDER BY kind, name", (world_id,)
        )
    )


def ranked_entities(conn, world_id):
    """Every entry, most important first, for a prompt that spends a budget.

    Ties fall back to kind and name so the same world assembles the same way twice; an
    unstable order would make the prompt flicker and any caching pointless.
    """
    found = entities(conn, world_id)
    found.sort(key=lambda e: (rank_importance(e.get("importance")), e["kind"], e["name"]))
    return found


def cast(conn, world_id):
    return cast_of(
        rows(
            conn.execute(
                "SELECT kind, name FROM entity WHERE world_id = ? ORDER BY kind, name",
                (world_id,),
            )
        )
    )


def cast_entities(conn, world_id):
    """The full rows behind cast(), for a prompt block that needs their fields."""
    return rows(
        conn.execute(
            "SELECT * FROM entity WHERE world_id = ? AND kind = 'npc' ORDER BY name",
            (world_id,),
        )
    )


def looks(conn, world_id, limit=4):
    """The `look` lines of the cast, for an image prompt. Only the ones that have one."""
    return [
        r["look"]
        for r in conn.execute(
            "SELECT look FROM entity WHERE world_id = ? AND kind = 'npc' AND look != '' "
            "ORDER BY name LIMIT ?",
            (world_id, limit),
        ).fetchall()
    ]


def entity(conn, entity_id):
    return one(conn.execute("SELECT * FROM entity WHERE id = ?", (entity_id,)))


def avatar_for(conn, world_id, name):
    """The avatar file for a name, case-insensitively. Empty when nobody has one."""
    name = (name or "").strip()
    if not name:
        return ""
    row = one(
        conn.execute(
            "SELECT avatar FROM entity WHERE world_id = ? AND lower(name) = lower(?) "
            "AND avatar != '' ORDER BY id LIMIT 1",
            (world_id, name),
        )
    )
    return (row or {}).get("avatar") or ""


def search(conn, world_id, like, limit=8):
    """Free-text lookup over public fields only."""
    columns = fields.search_columns()
    clause = " OR ".join(f"{column} LIKE ?" for column in columns)
    return rows(
        conn.execute(
            f"SELECT * FROM entity WHERE world_id = ? AND ({clause}) LIMIT ?",
            (world_id, *([like] * len(columns)), limit),
        )
    )


def add_entity(conn, world_id, kind, name, keywords="", values=None, color=None,
               importance="normal", font=None):
    values = values or {}
    kind = normalize_kind(kind)
    table = fields.keys(kind)
    columns = ["world_id", "kind", "name", "keywords", "importance"] + table + ["color", "font"]
    params = [
        world_id,
        kind,
        name,
        keywords or "",
        normalize_importance(importance),
        *[str(values.get(key) or "").strip() for key in table],
        color if color is not None else next_color(conn, world_id),
        normalize_font(font),
    ]
    placeholders = ", ".join("?" for _ in columns)
    cur = conn.execute(
        f"INSERT INTO entity ({', '.join(columns)}) VALUES ({placeholders})", params
    )
    return cur.lastrowid


def add_entities(conn, world_id, entries):
    """Insert many entries in one pass. Each entry is {kind, name, keywords, values}."""
    used = _used_colors(conn, world_id)
    ids = []
    for entry in entries:
        kind = normalize_kind(entry.get("kind"))
        color = _pick_color(used)
        used.add(color)
        values = entry.get("values") or {}
        columns = fields.keys(kind)
        cur = conn.execute(
            f"INSERT INTO entity (world_id, kind, name, keywords, importance, "
            f"{', '.join(columns)}, color, font) "
            f"VALUES (?, ?, ?, ?, ?, {', '.join('?' for _ in columns)}, ?, ?)",
            (
                world_id,
                kind,
                entry.get("name") or "",
                entry.get("keywords") or "",
                normalize_importance(entry.get("importance")),
                *[str(values.get(key) or "").strip() for key in columns],
                color,
                normalize_font(entry.get("font")),
            ),
        )
        ids.append(cur.lastrowid)
    return ids


def update_entity(conn, entity_id, values, keywords, color=None, importance=None, font=None,
                  name=None):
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
    params = [kind, keywords] + [str(values.get(key) or "").strip() for key in table]
    if name is not None and name.strip():
        assignments.append("name = ?")
        params.append(name.strip())
    if color is not None:
        assignments.append("color = ?")
        params.append(color)
    if font is not None:
        assignments.append("font = ?")
        params.append(normalize_font(font))
    if importance is not None:
        assignments.append("importance = ?")
        params.append(normalize_importance(importance))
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


def delete_entities(conn, ids):
    conn.executemany("DELETE FROM entity WHERE id = ?", [(i,) for i in ids])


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


def finish_job(job_id, payload):
    with session() as conn:
        conn.execute(
            "UPDATE job SET status = 'done', payload = ? WHERE id = ?",
            (json.dumps(payload), job_id),
        )


def fail_job(job_id, message):
    with session() as conn:
        conn.execute(
            "UPDATE job SET status = 'error', message = ? WHERE id = ?",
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
            "UPDATE job SET status = 'cancelled', message = 'Stopped.' "
            "WHERE id = ? AND status = 'running'",
            (job_id,),
        )
        return cur.rowcount > 0


def add_message(conn, scene_id, role, content="", speaker=""):
    """Write one turn.

    `speaker` is the character a player message was typed as, frozen on the row. Empty means
    narration — and, on an assistant reply, that it carries its own `[tag]` attribution in the
    prose instead. It is deliberately *not* copied from the scene: the scene's player changes,
    and a past turn was made by whoever held the pen at the time.
    """
    cur = conn.execute(
        "INSERT INTO message (scene_id, role, content, speaker) VALUES (?, ?, ?, ?)",
        (scene_id, role, content, (speaker or "").strip()),
    )
    return cur.lastrowid


def set_message_content(message_id, content):
    with session() as conn:
        conn.execute("UPDATE message SET content = ? WHERE id = ?", (content, message_id))


def drop_message(message_id):
    with session() as conn:
        conn.execute("DELETE FROM message WHERE id = ? AND content = ''", (message_id,))


def scenes(conn, timeline_id):
    return rows(
        conn.execute(
            "SELECT * FROM scene WHERE timeline_id = ? ORDER BY position, id", (timeline_id,)
        )
    )


def current_scene(conn, timeline_id):
    return one(
        conn.execute(
            "SELECT * FROM scene WHERE timeline_id = ? ORDER BY position DESC, id DESC LIMIT 1",
            (timeline_id,),
        )
    )


def latest_scene(conn, timeline_id):
    return current_scene(conn, timeline_id)


def add_scene(conn, timeline_id, title=None, summary="", mode=None, player=None, when_at=None,
              brief=None, location=None, time=None, agenda=None, opened_at=None, agenda_ai=None,
              preset_id=None, reply_paragraphs=None, player_from=None):
    position = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM scene WHERE timeline_id = ?", (timeline_id,)
    ).fetchone()[0]

    missing = (
        mode is None or player is None or when_at is None or brief is None
        or location is None or time is None or agenda is None or opened_at is None
        or agenda_ai is None or preset_id is None or reply_paragraphs is None
        or player_from is None
    )
    if missing:
        previous = current_scene(conn, timeline_id)
        if previous is None:
            timeline = one(conn.execute("SELECT * FROM timeline WHERE id = ?", (timeline_id,)))
            timeline = timeline or {}
            if mode is None:
                mode = timeline.get("mode") or "narrator"
            if player is None:
                player = timeline.get("player") or ""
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
        "player_from, reply_paragraphs, when_at, opened_at, location, time, agenda, agenda_ai, "
        "preset_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (timeline_id, position, clean_title(title, f"Scene {position + 1}"), summary,
         brief or "", normalize_mode(mode), player or "", (player_from or "").strip(),
         normalize_paragraphs(reply_paragraphs), when_at.strip(), opened_at.strip(),
         str(location or "").strip(), str(time or "").strip(), str(agenda or "").strip(),
         1 if agenda_ai else 0, preset_id),
    )
    return one(conn.execute("SELECT * FROM scene WHERE id = ?", (cur.lastrowid,)))


def ensure_scene(conn, timeline_id):
    return current_scene(conn, timeline_id) or add_scene(conn, timeline_id)


def set_summary(conn, scene_id, summary):
    conn.execute("UPDATE scene SET summary = ? WHERE id = ?", (summary, scene_id))


def scene_messages(conn, scene_id, limit=40):
    found = rows(
        conn.execute(
            "SELECT role, content, speaker FROM message WHERE scene_id = ? ORDER BY id",
            (scene_id,),
        )
    )
    return found[-limit:]


def count_messages(conn, scene_id):
    return conn.execute(
        "SELECT COUNT(*) FROM message WHERE scene_id = ?", (scene_id,)
    ).fetchone()[0]


def last_message(conn, scene_id):
    return one(
        conn.execute(
            "SELECT * FROM message WHERE scene_id = ? ORDER BY id DESC LIMIT 1", (scene_id,)
        )
    )


def rewind(conn, scene_id, message_id, keep=False):
    """Drop a scene's tail, either from the message or from just after it.

    `keep` is what the "retry from here" button sends: the beat it was pressed on survives and
    only the turns behind it go, so retrying can never eat the message being reacted to
    "Cut to here" leaves it off and takes the clicked beat with the rest.
    """
    comparison = ">" if keep else ">="
    cur = conn.execute(
        f"DELETE FROM message WHERE scene_id = ? AND id {comparison} ?", (scene_id, message_id)
    )
    return cur.rowcount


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

    for earlier in scenes(conn, timeline["id"]):
        if earlier["id"] == scene["id"] or earlier["position"] > scene["position"]:
            continue
        copy = add_scene(
            conn, new_timeline, earlier["title"], earlier["summary"],
            earlier["mode"], earlier["player"], earlier["when_at"],
            earlier.get("brief") or "", earlier["location"], earlier["time"], earlier["agenda"],
            earlier["opened_at"], earlier["agenda_ai"], earlier.get("preset_id"),
            earlier.get("reply_paragraphs"), earlier.get("player_from"),
        )
        conn.execute(
            "INSERT INTO message (scene_id, role, content, speaker, created) "
            "SELECT ?, role, content, speaker, created FROM message WHERE scene_id = ? "
            "ORDER BY id",
            (copy["id"], earlier["id"]),
        )

    fork = add_scene(
        conn, new_timeline, scene["title"], scene["summary"], scene["mode"], scene["player"],
        scene["when_at"], scene.get("brief") or "", scene["location"], scene["time"],
        scene["agenda"], scene["opened_at"], scene["agenda_ai"], scene.get("preset_id"),
        scene.get("reply_paragraphs"), scene.get("player_from"),
    )
    conn.execute(
        "INSERT INTO message (scene_id, role, content, speaker, created) "
        "SELECT ?, role, content, speaker, created FROM message WHERE scene_id = ? AND id < ? "
        "ORDER BY id",
        (fork["id"], scene["id"], message_id or (1 << 62)),
    )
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
            conn, new_id, scene["title"], scene["summary"], scene["mode"], scene["player"],
            scene["when_at"], scene.get("brief") or "", scene["location"], scene["time"],
            scene["agenda"], scene["opened_at"], scene["agenda_ai"], scene.get("preset_id"),
            scene.get("reply_paragraphs"), scene.get("player_from"),
        )
        conn.execute(
            "INSERT INTO message (scene_id, role, content, speaker, created) "
            "SELECT ?, role, content, speaker, created FROM message WHERE scene_id = ? "
            "ORDER BY id",
            (copy["id"], scene["id"]),
        )
    if not scenes(conn, new_id):
        add_scene(conn, new_id, "Scene 1")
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
            (notes or "").strip()[:500],
        ),
    )
    return cur.lastrowid


def delete_relation(conn, relation_id, world_id):
    """Remove one relationship, scoped to the world for safety."""
    conn.execute(
        "DELETE FROM relation WHERE id = ? AND world_id = ?", (relation_id, world_id)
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
