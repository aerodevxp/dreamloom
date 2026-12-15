import json
import logging
import os
import sqlite3
import zlib
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from .speech import cast_of

log = logging.getLogger("uvicorn.error")

DB_PATH = os.environ.get("DB_PATH", "data/worlds.db")

KINDS = ["location", "faction", "npc", "item", "lore", "rule"]

# Title of the timeline a world is created with. "Opening" read like a scene name — and it
# was the first scene's name too, so the timeline and its only scene were both "Opening".
FIRST_TIMELINE = "Timeline1"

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
    "note": "lore",
}

MODES = ("narrator", "character")

# Speaker colours. Legible on the dark surface, distinct from each other, and fixed per
# world: an entity keeps its colour for the life of the row so a character never changes
# hue between turns. Assigned on creation, backfilled for anything older.
PALETTE = [
    "#a78bfa",
    "#7fd1ae",
    "#f2a65a",
    "#6fb6f2",
    "#e88fb4",
    "#c3d95c",
    "#9f8ce0",
    "#5fc9c0",
    "#f08f7a",
    "#8fc7e8",
    "#d3a4f0",
    "#b9c47a",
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
    when_at TEXT NOT NULL DEFAULT '',
    opened_at TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    time TEXT NOT NULL DEFAULT '',
    agenda TEXT NOT NULL DEFAULT '',
    agenda_ai INTEGER NOT NULL DEFAULT 0,
    state_at TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS world (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    tone TEXT NOT NULL DEFAULT '',
    rules TEXT NOT NULL DEFAULT '',
    raw_prompt TEXT NOT NULL DEFAULT '',
    use_raw_prompt INTEGER NOT NULL DEFAULT 0,
    source_text TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS entity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'lore',
    name TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT ''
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
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

SCHEMA += SCENE_TABLE + """
CREATE TABLE IF NOT EXISTS message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_id INTEGER NOT NULL REFERENCES scene(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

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
    message_id INTEGER REFERENCES message(id) ON DELETE SET NULL,
    kind TEXT NOT NULL DEFAULT 'text',
    status TEXT NOT NULL DEFAULT 'running',
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

DEFAULT_SECTIONS = [
    ("Role", (
        "You are the narrator and world engine of {{world_name}}. "
        "You run the world, not the player's character. Write in present tense, "
        "second person for the player, and stay consistent with established canon."
    )),
    ("World", "{{world_description}}"),
    ("Tone", "{{world_tone}}"),
    ("Rules", "{{world_rules}}"),
    ("Current scene", (
        "Scene: {{scene_title}}\n"
        "Location: {{scene_location}}\n"
        "Timeframe: {{scene_when}}\n"
        "Opened: {{scene_opened}}\n"
        "Brief: {{scene_brief}}\n"
        "Time: {{scene_time}}\n"
        "Active agenda: {{scene_agenda}}"
    )),
    ("Continuity", "{{story_before}}\n\n{{story_after}}"),
    ("World state", (
        "You own this scene's state: the timeframe, the location, the time of day and the "
        "active agenda. Keep all of it accurate without being asked, and do not wait for "
        "something dramatic to happen — restate every field every two or three of your turns "
        "even if only the clock has moved, and at once whenever the party relocates, the "
        "agenda changes or the scene jumps in time. Short, factual, present tense. The state "
        "belongs to this scene alone: a later scene gets its own copy and neither overwrites "
        "the other. The player may override any of it by hand; if they do, honour the override."
    )),
    ("Retrieval discipline", (
        "Before inventing names, places, factions or history, call lookup_world to check "
        "what already exists. Prefer established canon over invention. If nothing is found, "
        "invent sparingly and keep it plausible."
    )),
    ("Style", (
        "Prose, not bullet lists. Concrete sensory detail. End turns at a decision point. "
        "Never narrate the player's choices for them."
    )),
]


def normalize_kind(kind):
    kind = (kind or "").strip().lower()
    if kind in KINDS:
        return kind
    return KIND_ALIASES.get(kind, "lore")


def normalize_mode(mode):
    mode = (mode or "").strip().lower()
    return mode if mode in MODES else "narrator"


def connect():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def session():
    """Connection that commits on success, rolls back on error, and always closes."""
    conn = connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _migrate_legacy(conn):
    """Fold the pre-timeline layout (world → scene → message) into world → timeline → scene."""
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
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _rebuild_message():
    """Rewrite `message` into the canonical shape, dropping the dead `timeline_id`.

    The scene→timeline rename left `timeline_id` behind as NOT NULL while every insert since
    has supplied only `scene_id`, so any migrated database rejects new turns. Row ids are kept
    and foreign keys are off for the swap, so `job.message_id` pointers survive untouched.
    Returns True only on the run that actually rebuilt.
    """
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
            + """
INSERT INTO message_new (id, scene_id, role, content, created)
    SELECT id, scene_id, role, content, created FROM message;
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


def init_db():
    with session() as conn:
        _migrate_legacy(conn)
        conn.executescript(SCHEMA)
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
        _ensure_column(conn, "message", "scene_id", "INTEGER")
        _ensure_column(conn, "job", "timeline_id", "INTEGER")
        _ensure_column(conn, "job", "scene_id", "INTEGER")
        _ensure_column(conn, "job", "message_id", "INTEGER")
        _ensure_column(conn, "entity", "color", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "scene", "agenda_ai", "INTEGER NOT NULL DEFAULT 0")

        # Point of view moved from the timeline onto the scene. Backfill once, from the
        # timeline each scene belongs to, so existing chats keep the POV they ran under.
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

        # Every scene carries the moment it happens, so unlike the other state fields it must
        # never be blank. Backfill once — the timeline's clock where one was written,
        # otherwise the day the scene was created — so an old chat is readable and the agent
        # only has to refine it, never invent it from nothing.
        if _ensure_column(conn, "scene", "when_at", "TEXT NOT NULL DEFAULT ''"):
            conn.execute(
                "UPDATE scene SET when_at = COALESCE(("
                "SELECT NULLIF(t.time, '') FROM timeline t WHERE t.id = scene.timeline_id), "
                "'around ' || date(scene.created))"
            )

        # The opening stamp is a separate, immutable fact from the timeframe: the timeframe
        # says when the scene happens, the stamp is the moment it opens and the clock the
        # scene then runs on begins there. Backfill from whatever the timeframe already says —
        # the best known anchor for an older scene — so nothing has to be invented.
        if _ensure_column(conn, "scene", "opened_at", "TEXT NOT NULL DEFAULT ''"):
            conn.execute("UPDATE scene SET opened_at = when_at WHERE opened_at = ''")

        # The rest of the state moved onto the scene too, because it is a function of time:
        # two scenes at different moments cannot share a location, a clock or an agenda, and
        # a scene jumped back to must not be overwritten by the one after it. Backfilled once
        # from the timeline each scene belongs to; after this the prompt reads the scene only
        # and the timeline's copy is just a mirror for the list views.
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

        conn.execute("CREATE INDEX IF NOT EXISTS idx_scene_timeline ON scene(timeline_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_message_scene ON message(scene_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_world ON entity(world_id)")
        conn.execute("UPDATE job SET status = 'error', message = 'Interrupted by a restart.' "
                     "WHERE status = 'running'")
        conn.execute("DELETE FROM job WHERE created < datetime('now', '-2 days')")

    _rebuild_message()


def check_writable():
    """Confirm the database accepts writes. Reads succeed on a read-only mount."""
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


def seed_sections(conn, world_id):
    for pos, (title, content) in enumerate(DEFAULT_SECTIONS):
        conn.execute(
            "INSERT INTO prompt_section (world_id, position, title, content, enabled) "
            "VALUES (?, ?, ?, ?, 1)",
            (world_id, pos, title, content),
        )


def _pick_color(used, offset=0):
    """First palette entry not already spoken for, scanning on from `offset`."""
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
    """A free speaker colour for a new entity."""
    return _pick_color(_used_colors(conn, world_id))


def color_for(conn, world_id, name):
    """Stable colour for one speaker name, allocating and storing it on first ask.

    A name with no entity row (the player, typed by hand into the POV box) has nowhere to
    store a colour, so it is derived from the name itself — still stable, still distinct.
    """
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
    """Lowercased speaker name → colour for a whole world, including the player."""
    names = cast(conn, world_id)
    who = (player or "").strip()
    if who and who.lower() not in {n.lower() for n in names}:
        names.append(who)
    return {name.lower(): color_for(conn, world_id, name) for name in names}


def entities(conn, world_id):
    return rows(
        conn.execute(
            "SELECT * FROM entity WHERE world_id = ? ORDER BY kind, name", (world_id,)
        )
    )


def cast(conn, world_id):
    """The speaker list for a world: its NPCs, or every named entity when it has none.

    The picker, the tag parser and the colour map all read from here, so "who can speak" has
    exactly one definition and cannot drift between them.

    It is deliberately forgiving about kinds. An entity's kind is a label the importer or the
    Add form guessed at, not something enforced: anything filed as "character" before the
    alias map existed, or saved while the kind select sat on its first option, is not `npc`
    and would otherwise be invisible. Falling back to every name keeps such a world playable
    instead of silently offering nobody; preferring NPCs keeps one with a real cast narrow.
    """
    return cast_of(
        rows(
            conn.execute(
                "SELECT kind, name FROM entity WHERE world_id = ? ORDER BY kind, name",
                (world_id,),
            )
        )
    )


def entity(conn, entity_id):
    return one(conn.execute("SELECT * FROM entity WHERE id = ?", (entity_id,)))


def add_entity(conn, world_id, kind, name, keywords="", content="", color=None):
    cur = conn.execute(
        "INSERT INTO entity (world_id, kind, name, keywords, content, color) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            world_id,
            normalize_kind(kind),
            name,
            keywords or "",
            content or "",
            color if color is not None else next_color(conn, world_id),
        ),
    )
    return cur.lastrowid


def add_entities(conn, world_id, entries):
    """Insert many entries in one pass and return their ids.

    add_entity() re-reads every colour in use for each row, so an import of a few hundred
    entries fires a few hundred full scans — all of them inside the commit transaction, which
    is exactly the window we are trying to keep short. Here the used-colour set is read once
    and grown as colours are handed out. `entries` is (kind, name, keywords, content) tuples.
    """
    used = _used_colors(conn, world_id)
    ids = []
    for kind, name, keywords, content in entries:
        color = _pick_color(used)
        used.add(color)
        cur = conn.execute(
            "INSERT INTO entity (world_id, kind, name, keywords, content, color) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (world_id, normalize_kind(kind), name, keywords or "", content or "", color),
        )
        ids.append(cur.lastrowid)
    return ids


def update_entity(conn, entity_id, content, keywords, color=None):
    """Rewrite an entity's body. `color` is left alone when not supplied."""
    if color is None:
        conn.execute(
            "UPDATE entity SET content = ?, keywords = ? WHERE id = ?",
            (content, keywords, entity_id),
        )
        return
    conn.execute(
        "UPDATE entity SET content = ?, keywords = ?, color = ? WHERE id = ?",
        (content, keywords, color, entity_id),
    )


def delete_entities(conn, ids):
    conn.executemany("DELETE FROM entity WHERE id = ?", [(i,) for i in ids])


def set_state(conn, scene_id, location, time, agenda, agenda_ai=1):
    """Write one scene's state and stamp when it happened.

    The state lives on the scene, not the timeline, because it is a function of time: a scene
    three days on cannot share a location or a clock with the one before it, and a scene you
    jump back to must keep its own. The stamp is what turns "keep the state current" into a
    cadence the model can be held to, because turns_since_state() measures against it. Both
    the model (mid-generation) and the player (by hand) go through here, so a manual override
    resets the clock instead of being immediately overwritten.

    `agenda_ai` marks the agenda as the model's guess rather than the player's instruction.
    The agenda is what is *meant* to happen, so a generated one is spoilery and the UI blurs
    it; the flag rides with the value so it cannot drift away from it. Model calls default to
    True, a hand edit passes False.

    The `time` written here is the live clock and may widen into a span once a scene runs
    long. `opened_at` is not touched — see set_scene_opened.

    The timeline row also gets a copy of whatever was written last. That copy is a display
    mirror for the list views and the seed for the next scene — the prompt reads the scene —
    so a stale mirror costs a misleading line on a card, while a stale scene would cost prose.
    """
    scene = one(conn.execute("SELECT timeline_id FROM scene WHERE id = ?", (scene_id,)))
    if scene is None:
        return
    values = (
        str(location or "").strip(),
        str(time or "").strip(),
        str(agenda or "").strip(),
        1 if agenda_ai else 0,
    )
    conn.execute(
        "UPDATE scene SET location = ?, time = ?, agenda = ?, agenda_ai = ?, "
        "state_at = datetime('now') WHERE id = ?",
        values + (scene_id,),
    )
    conn.execute(
        "UPDATE timeline SET location = ?, time = ?, agenda = ?, agenda_ai = ? WHERE id = ?",
        values + (scene["timeline_id"],),
    )


def set_scene_opened(conn, scene_id, opened_at):
    """Write a scene's opening stamp. It is the one state field that is not a moving target.

    The scene's clock begins here and `time` drifts away from it, so this is only ever written
    on creation and by a hand correction — never by the model mid-scene.
    """
    conn.execute(
        "UPDATE scene SET opened_at = ? WHERE id = ?", (str(opened_at or "").strip(), scene_id)
    )


def set_scene_when(conn, scene_id, when_at, stamp=True):
    """Write one scene's timeframe.

    The timeframe is part of the same scene state the model is held to a cadence on, so by
    default this also restamps the scene — otherwise the very turn after you typed a date by
    hand would be told the state is overdue. `stamp=False` is for the model, which is already
    inside a turn that stamped the scene when it moved the rest of the state.
    """
    conn.execute(
        "UPDATE scene SET when_at = ? WHERE id = ?", (str(when_at or "").strip(), scene_id)
    )
    if stamp:
        conn.execute("UPDATE scene SET state_at = datetime('now') WHERE id = ?", (scene_id,))


def set_scene_brief(conn, scene_id, brief):
    """Write a scene's brief — what the scene is meant to cover. Free text, may be empty."""
    conn.execute("UPDATE scene SET brief = ? WHERE id = ?", (str(brief or "").strip(), scene_id))


def turns_since_state(conn, scene_id, state_at):
    """Assistant turns written in this scene since its state was last stored.

    An empty stamp means the scene has never recorded state, so every assistant turn in it
    counts and the directive asks for one straight away.
    """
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


def create_job(conn, world_id, kind, total, payload=None, timeline_id=None, scene_id=None):
    cur = conn.execute(
        "INSERT INTO job (world_id, timeline_id, scene_id, kind, status, total, done, payload) "
        "VALUES (?, ?, ?, ?, 'running', ?, 0, ?)",
        (world_id, timeline_id, scene_id, kind, total, json.dumps(payload or {})),
    )
    return cur.lastrowid


def get_job(conn, job_id):
    return one(conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)))


def pending_chat(conn, scene_id):
    return one(
        conn.execute(
            "SELECT * FROM job WHERE scene_id = ? AND kind = 'chat' AND status = 'running' "
            "ORDER BY id DESC LIMIT 1",
            (scene_id,),
        )
    )


def pending_scene(conn, timeline_id):
    """The timeline's running scene-drafting job, if one is in flight.

    Drafting costs a model round-trip, so a second click on "new scene" has to follow the job
    already running rather than spend another.
    """
    return one(
        conn.execute(
            "SELECT * FROM job WHERE timeline_id = ? AND kind = 'scene' AND status = 'running' "
            "ORDER BY id DESC LIMIT 1",
            (timeline_id,),
        )
    )


def bump_job(job_id, done, total):
    with session() as conn:
        conn.execute("UPDATE job SET done = ?, total = ? WHERE id = ?", (done, total, job_id))


def set_job_message(job_id, message_id):
    with session() as conn:
        conn.execute("UPDATE job SET message_id = ? WHERE id = ?", (message_id, job_id))


def set_job_scene(job_id, scene_id):
    """Point a job at the scene it made, so the waiting page can bounce into it."""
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
    with session() as conn:
        conn.execute(
            "UPDATE job SET status = 'cancelled', message = 'Stopped.' WHERE id = ?",
            (job_id,),
        )


def add_message(conn, scene_id, role, content=""):
    cur = conn.execute(
        "INSERT INTO message (scene_id, role, content) VALUES (?, ?, ?)",
        (scene_id, role, content),
    )
    return cur.lastrowid


def set_message_content(message_id, content):
    with session() as conn:
        conn.execute("UPDATE message SET content = ? WHERE id = ?", (content, message_id))


def drop_message(message_id):
    """Delete the assistant stub if it never received any prose."""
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
    """The most recent scene, for list views that need a POV to display."""
    return current_scene(conn, timeline_id)


def add_scene(conn, timeline_id, title=None, summary="", mode=None, player=None, when_at=None,
              brief=None, location=None, time=None, agenda=None, opened_at=None, agenda_ai=None):
    """Append a scene, inheriting point of view, timeframe, brief, state and opening when blank.

    A scene has to know when it happens, so an unspecified timeframe is carried over from the
    scene before it — continuing an arc is the common case and copying is the sane default —
    falling back to the timeline's clock and then to today. That way no creation path, not
    even a bare POST, can leave the required field blank.

    An unspecified opening stamp is carried over the same way, but a caller that got a real
    one out of the model passes it in and it wins. It is a fixed fact once written; the clock
    in `time` is seeded from it and moves on from there.

    The state is inherited too, from the scene before it and then from the timeline's mirror.
    A new scene starts where the last one left off rather than at "nowhere, no time": it is a
    continuation, and the model refines the copy on its first turn. Callers with a planned
    opening state pass it in instead.

    The brief is inherited too rather than defaulted to empty: the next scene of an arc
    usually wants the same thing to keep happening, and a blank box is one keystroke to clear
    if it does not.

    `agenda_ai` follows the agenda it describes: inherited or typed means visible, freshly
    planned by the model means spoilered.
    """
    position = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM scene WHERE timeline_id = ?", (timeline_id,)
    ).fetchone()[0]

    missing = (
        mode is None or player is None or when_at is None or brief is None
        or location is None or time is None or agenda is None or opened_at is None
        or agenda_ai is None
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

    if not (when_at or "").strip():
        when_at = date.today().isoformat()
    if not (opened_at or "").strip():
        opened_at = f"{date.today().strftime('%A')} {date.today().isoformat()}"
    if not (time or "").strip():
        time = opened_at

    cur = conn.execute(
        "INSERT INTO scene (timeline_id, position, title, summary, brief, mode, player, when_at, "
        "opened_at, location, time, agenda, agenda_ai) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (timeline_id, position, title or f"Scene {position + 1}", summary, brief or "",
         normalize_mode(mode), player or "", when_at.strip(), opened_at.strip(),
         str(location or "").strip(), str(time or "").strip(), str(agenda or "").strip(),
         1 if agenda_ai else 0),
    )
    return one(conn.execute("SELECT * FROM scene WHERE id = ?", (cur.lastrowid,)))


def ensure_scene(conn, timeline_id):
    """The newest scene, or a fresh one. Not used on delete any more — a timeline is allowed
    to stand empty so that deleting its last scene is visibly a deletion — but kept for
    callers that need a scene to exist before they can render one."""
    return current_scene(conn, timeline_id) or add_scene(conn, timeline_id)


def set_summary(conn, scene_id, summary):
    conn.execute("UPDATE scene SET summary = ? WHERE id = ?", (summary, scene_id))


def scene_messages(conn, scene_id, limit=40):
    found = rows(
        conn.execute(
            "SELECT role, content FROM message WHERE scene_id = ? ORDER BY id", (scene_id,)
        )
    )
    return found[-limit:]


def count_messages(conn, scene_id):
    """How many turns a scene holds, for the summary checkpoint."""
    return conn.execute(
        "SELECT COUNT(*) FROM message WHERE scene_id = ?", (scene_id,)
    ).fetchone()[0]


def last_message(conn, scene_id):
    return one(
        conn.execute(
            "SELECT * FROM message WHERE scene_id = ? ORDER BY id DESC LIMIT 1", (scene_id,)
        )
    )


def rewind(conn, scene_id, message_id):
    """Drop message_id and everything after it in this scene. Returns how many rows went."""
    cur = conn.execute(
        "DELETE FROM message WHERE scene_id = ? AND id >= ?", (scene_id, message_id)
    )
    return cur.rowcount


def branch_timeline_from_scene(conn, world_id, timeline, scene, message_id):
    """Fork a whole new timeline at a message inside one of its scenes.

    Everything before this scene comes along in full; the scene itself is copied only up to
    the branch point. Later scenes stay behind with the original. Each scene carries its own
    point of view, timeframe, brief, opening, state and agenda provenance, so the fork reads
    as the same arc that took a different turn.
    """
    cur = conn.execute(
        "INSERT INTO timeline (world_id, parent_id, title, location, time, agenda, agenda_ai, "
        "mode, player, state_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            world_id,
            timeline["id"],
            f"{timeline['title']} → {scene['title']} (branch)",
            scene["location"],
            scene["time"],
            scene["agenda"],
            int(scene.get("agenda_ai") or 0),
            timeline["mode"],
            timeline["player"],
            scene.get("state_at") or "",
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
            earlier["opened_at"], earlier["agenda_ai"],
        )
        conn.execute(
            "INSERT INTO message (scene_id, role, content, created) "
            "SELECT ?, role, content, created FROM message WHERE scene_id = ? ORDER BY id",
            (copy["id"], earlier["id"]),
        )

    fork = add_scene(
        conn, new_timeline, scene["title"], scene["summary"], scene["mode"], scene["player"],
        scene["when_at"], scene.get("brief") or "", scene["location"], scene["time"],
        scene["agenda"], scene["opened_at"], scene["agenda_ai"],
    )
    conn.execute(
        "INSERT INTO message (scene_id, role, content, created) "
        "SELECT ?, role, content, created FROM message WHERE scene_id = ? AND id < ? ORDER BY id",
        (fork["id"], scene["id"], message_id or (1 << 62)),
    )
    return new_timeline, fork["id"]


def branch_timeline(conn, world_id, timeline):
    """Fork a whole timeline: every transcript, point of view, opening and scene state copied."""
    cur = conn.execute(
        "INSERT INTO timeline (world_id, parent_id, title, location, time, agenda, agenda_ai, "
        "mode, player, state_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            world_id,
            timeline["id"],
            f"{timeline['title']} (branch)",
            timeline["location"],
            timeline["time"],
            timeline["agenda"],
            int(timeline.get("agenda_ai") or 0),
            timeline["mode"],
            timeline["player"],
            timeline.get("state_at") or "",
        ),
    )
    new_id = cur.lastrowid
    for scene in scenes(conn, timeline["id"]):
        copy = add_scene(
            conn, new_id, scene["title"], scene["summary"], scene["mode"], scene["player"],
            scene["when_at"], scene.get("brief") or "", scene["location"], scene["time"],
            scene["agenda"], scene["opened_at"], scene["agenda_ai"],
        )
        conn.execute(
            "INSERT INTO message (scene_id, role, content, created) "
            "SELECT ?, role, content, created FROM message WHERE scene_id = ? ORDER BY id",
            (copy["id"], scene["id"]),
        )
    if not scenes(conn, new_id):
        add_scene(conn, new_id, "Scene 1")
    return new_id
