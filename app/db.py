import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("uvicorn.error")

DB_PATH = os.environ.get("DB_PATH", "data/worlds.db")

KINDS = ["location", "faction", "npc", "item", "lore", "rule"]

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
    content TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS scene (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES scene(id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT 'New scene',
    location TEXT NOT NULL DEFAULT '',
    time TEXT NOT NULL DEFAULT '',
    agenda TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'narrator',
    player TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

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
    scene_id INTEGER REFERENCES scene(id) ON DELETE CASCADE,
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
        "Location: {{scene_location}}\n"
        "Time: {{scene_time}}\n"
        "Active agenda: {{scene_agenda}}"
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


def _ensure_column(conn, table, column, decl):
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_db():
    with session() as conn:
        conn.executescript(SCHEMA)
        _ensure_column(conn, "world", "source_text", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "job", "scene_id", "INTEGER")
        _ensure_column(conn, "scene", "mode", "TEXT NOT NULL DEFAULT 'narrator'")
        _ensure_column(conn, "scene", "player", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "scene", "parent_id", "INTEGER")
        conn.execute("UPDATE job SET status = 'error', message = 'Interrupted by a restart.' "
                     "WHERE status = 'running'")
        conn.execute("DELETE FROM job WHERE created < datetime('now', '-2 days')")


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


def create_job(conn, world_id, kind, total, payload=None, scene_id=None):
    cur = conn.execute(
        "INSERT INTO job (world_id, scene_id, kind, status, total, done, payload) "
        "VALUES (?, ?, ?, 'running', ?, 0, ?)",
        (world_id, scene_id, kind, total, json.dumps(payload or {})),
    )
    return cur.lastrowid


def get_job(conn, job_id):
    return one(conn.execute("SELECT * FROM job WHERE id = ?", (job_id,)))


def pending_job(conn, scene_id):
    return one(
        conn.execute(
            "SELECT * FROM job WHERE scene_id = ? AND kind = 'chat' AND status = 'running' "
            "ORDER BY id DESC LIMIT 1",
            (scene_id,),
        )
    )


def bump_job(job_id, done, total):
    with session() as conn:
        conn.execute("UPDATE job SET done = ?, total = ? WHERE id = ?", (done, total, job_id))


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


def last_message(conn, scene_id):
    return one(
        conn.execute(
            "SELECT * FROM message WHERE scene_id = ? ORDER BY id DESC LIMIT 1", (scene_id,)
        )
    )


def rewind(conn, scene_id, message_id):
    """Drop message_id and everything after it. Returns how many rows went."""
    cur = conn.execute(
        "DELETE FROM message WHERE scene_id = ? AND id >= ?", (scene_id, message_id)
    )
    return cur.rowcount


def copy_messages(conn, dest_scene_id, source_scene_id, before_id):
    """Copy the transcript prefix of one scene into another."""
    conn.execute(
        "INSERT INTO message (scene_id, role, content, created) "
        "SELECT ?, role, content, created FROM message WHERE scene_id = ? AND id < ? ORDER BY id",
        (dest_scene_id, source_scene_id, before_id),
    )
