"""Prompt presets: named, ordered, re-orderable prompt sections, inherited down the tree.

A preset is a prompt you can keep. It replaces the old per-world `prompt_section` rows
outright — one mechanism instead of two — and the migration below wraps every world's
existing sections into a private preset named after it, so nothing anyone wrote is lost.

**The chain.** A scene may name a preset; so may its timeline; so may its world. The nearest
name wins, then the app default, then the built-in sections that ship with the app. Unset is a
real value: it means "follow the level above", not "no prompt". That is why the default is the
root of the chain rather than a special case — editing the default *does* change worlds that
never named one, and that is the point of having a default at all.

**Extras.** Overriding a whole preset to change one line forks a twenty-section copy that then
drifts. So each of the three scopes can also append local extra sections, rendered after the
preset's own. World extras apply everywhere in the world, timeline extras to that arc, scene
extras to that scene. They are additive only, in that order.

**The built-in is not a row.** It is the constant tuple below, so a fresh install with an empty
table still has a working prompt and deleting every preset cannot leave the app mute.
"""

import logging

from . import db

log = logging.getLogger("uvicorn.error")

TABLES = """
CREATE TABLE IF NOT EXISTS prompt_preset (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    blurb TEXT NOT NULL DEFAULT '',
    is_default INTEGER NOT NULL DEFAULT 0,
    world_id INTEGER REFERENCES world(id) ON DELETE CASCADE,
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS preset_section (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    preset_id INTEGER NOT NULL REFERENCES prompt_preset(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1
);

-- Local extras. No foreign key to world/timeline/scene because one table serves all three and
-- SQLite has no polymorphic references; the delete paths clear their own rows.
CREATE TABLE IF NOT EXISTS preset_extra (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1
);
"""

SCOPES = {"world": "world", "timeline": "timeline", "scene": "scene"}

BUILTIN = [
    ("Role",
     "You are the world engine and narrator of {{world_name}}. "
     "You run the world, not the player's character. Write in present tense, "
     "second person for the player, and stay consistent with established canon."),
    ("World", "{{world_description}}"),
    ("Tone", "{{world_tone}}"),
    ("Rules", "{{world_rules}}"),
    ("Current scene",
     "Scene: {{scene_title}}\n"
     "Location: {{scene_location}}\n"
     "Timeframe: {{scene_when}}\n"
     "Opened: {{scene_opened}}\n"
     "Brief: {{scene_brief}}\n"
     "Time: {{scene_time}}\n"
     "Active agenda: {{scene_agenda}}"),
    ("Continuity", "{{story_before}}\n\n{{story_after}}"),
    ("World state",
     "You own this scene's state: the timeframe, the location, the time of day and the "
     "active agenda. Keep all of it accurate without being asked, and do not wait for "
     "something dramatic to happen — restate every field every two or three of your turns "
     "even if only the clock has moved, and at once whenever the party relocates, the "
     "agenda changes or the scene jumps in time. Short, factual, present tense. The state "
     "belongs to this scene alone: a later scene gets its own copy and neither overwrites "
     "the other. The player may override any of it by hand; if they do, honour the override."),
    ("Retrieval discipline",
     "Before inventing names, places, factions or history, call lookup_world to check "
     "what already exists. Prefer established canon over invention. If nothing is found, "
     "invent sparingly and keep it plausible."),
    ("Style",
     "Prose, not bullet lists. Concrete sensory detail. End turns at a decision point. "
     "Never narrate the player's choices for them."),
]


def builtin_sections():
    """The shipped prompt, in renderable shape. Used when no preset resolves at all."""
    return [
        {"id": f"builtin-{i}", "title": title, "content": content, "enabled": 1, "position": i}
        for i, (title, content) in enumerate(BUILTIN)
    ]


def all_of(conn):
    """Every preset, the default first, then by name."""
    return db.rows(
        conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM preset_section s WHERE s.preset_id = p.id) "
            "AS section_count FROM prompt_preset p ORDER BY p.is_default DESC, p.name"
        )
    )


def get(conn, preset_id):
    return db.one(conn.execute("SELECT * FROM prompt_preset WHERE id = ?", (preset_id,)))


def sections(conn, preset_id):
    return db.rows(
        conn.execute(
            "SELECT * FROM preset_section WHERE preset_id = ? ORDER BY position, id",
            (preset_id,),
        )
    )


def default(conn):
    return db.one(
        conn.execute("SELECT * FROM prompt_preset WHERE is_default = 1 ORDER BY id LIMIT 1")
    )


def resolve(conn, world=None, timeline=None, scene=None):
    """(preset, scope) for the nearest named preset, or (None, "builtin").

    Walks scene → timeline → world → default. A named id that no longer exists (deleted while
    still assigned) is treated as unset rather than as an error, so a stale pointer cannot
    take the prompt away.

    `world`, `timeline` and `scene` are row dicts; any may be None, so a caller that only knows
    the world still gets the world level and the default.
    """
    for scope, row in (("scene", scene), ("timeline", timeline), ("world", world)):
        if not row:
            continue
        found = get(conn, row.get("preset_id") or 0)
        if found:
            return found, scope
    found = default(conn)
    if found:
        return found, "default"
    return None, "builtin"


def assign(conn, scope, owner_id, preset_id):
    """Point one scope at a preset, or back at the level above when `preset_id` is falsy."""
    table = SCOPES.get(scope)
    if table is None:
        return
    conn.execute(
        f"UPDATE {table} SET preset_id = ? WHERE id = ?", (preset_id or None, owner_id)
    )


def extras(conn, scope, owner_id):
    return db.rows(
        conn.execute(
            "SELECT * FROM preset_extra WHERE scope = ? AND owner_id = ? ORDER BY position, id",
            (scope, owner_id),
        )
    )


def effective_extras(conn, world_id, timeline_id=None, scene_id=None):
    """Local extras for a scene's whole chain, outermost first, rendered last."""
    found = list(extras(conn, "world", world_id))
    if timeline_id:
        found += extras(conn, "timeline", timeline_id)
    if scene_id:
        found += extras(conn, "scene", scene_id)
    return [e for e in found if e["enabled"]]


def update_extra(conn, extra_id, title=None, content=None, type=None):
    """Rewrite an existing extra section in place. Returns False when the row is gone."""
    row = db.one(conn.execute("SELECT * FROM preset_extra WHERE id = ?", (extra_id,)))
    if not row:
        return False
    new_title = (title if title is not None else row.get("title") or "").strip()[:80]
    new_content = (content if content is not None else row.get("content") or "").strip()
    new_type = db.normalize_entry_type(type if type is not None else row.get("type") or "NOTE")
    conn.execute(
        "UPDATE preset_extra SET title = ?, content = ?, type = ? WHERE id = ?",
        (new_title, new_content, new_type, extra_id),
    )
    return True


def add_extra(conn, scope, owner_id, title, content, type="NOTE"):
    if scope not in SCOPES or not (title or "").strip():
        return
    position = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM preset_extra "
        "WHERE scope = ? AND owner_id = ?",
        (scope, owner_id),
    ).fetchone()[0]
    entry_type = db.normalize_entry_type(type)
    conn.execute(
        "INSERT INTO preset_extra (scope, owner_id, position, title, content, type) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (scope, owner_id, position, title.strip()[:80], (content or "").strip(), entry_type),
    )


def drop_extras(conn, scope, owner_id):
    conn.execute(
        "DELETE FROM preset_extra WHERE scope = ? AND owner_id = ?", (scope, owner_id)
    )


def create(conn, name, sections=(), world_id=None):
    name = (name or "").strip()[:80] or "Untitled preset"
    cur = conn.execute(
        "INSERT INTO prompt_preset (name, world_id) VALUES (?, ?)", (name, world_id)
    )
    preset_id = cur.lastrowid
    for position, (title, content) in enumerate(sections):
        conn.execute(
            "INSERT INTO preset_section (preset_id, position, title, content, enabled) "
            "VALUES (?, ?, ?, ?, 1)",
            (preset_id, position, title, content),
        )
    return preset_id


def clone(conn, preset_id, name):
    """Copy a preset and its sections. Extras are local to a scope and stay behind."""
    source = get(conn, preset_id)
    if source is None:
        return None
    return create(
        conn,
        name or f"{source['name']} copy",
        [(s["title"], s["content"]) for s in sections(conn, preset_id)],
        source["world_id"],
    )


def delete(conn, preset_id):
    """Remove a preset. Anything pointed at it falls back down the chain.

    The pointer columns (`world.preset_id`, `timeline.preset_id`, `scene.preset_id`) are
    plain integers with no foreign key, so clearing them is this function's job. Left in
    place they still *resolve* safely (resolve() treats an unknown id as unset), but the
    assignment UI would keep showing a preset that no longer exists, and a later preset that
    reused the id would silently inherit every scope that pointed at the old one.
    """
    for table in SCOPES.values():
        conn.execute(f"UPDATE {table} SET preset_id = NULL WHERE preset_id = ?", (preset_id,))
    conn.execute("DELETE FROM prompt_preset WHERE id = ?", (preset_id,))


def repair_pointers(conn):
    """Clear scope pointers naming a preset that no longer exists.

    `world.preset_id`, `timeline.preset_id` and `scene.preset_id` are plain integers with no
    foreign key. A world's private presets cascade away when the world is deleted (which
    does not go through `delete`), so a scope elsewhere that was assigned one keeps a dead
    id. resolve() already ignores an unknown id, but the assignment UI would keep showing a
    preset that no longer exists and a later preset reusing the id would silently inherit
    every scope that pointed at the old one.
    """
    fixed = 0
    for table in SCOPES.values():
        fixed += conn.execute(
            f"UPDATE {table} SET preset_id = NULL WHERE preset_id IS NOT NULL "
            "AND preset_id NOT IN (SELECT id FROM prompt_preset)"
        ).rowcount
    if fixed:
        log.info("cleared %d scope preset pointer(s) naming a missing preset", fixed)
    return fixed


def make_default(conn, preset_id):
    conn.execute("UPDATE prompt_preset SET is_default = 0")
    conn.execute("UPDATE prompt_preset SET is_default = 1 WHERE id = ?", (preset_id,))


def save_sections(conn, preset_id, form, order=None):
    """Write a preset's sections: update in place, append new ones, delete dropped or missing.

    `order` is the submitted id list and it *is* the ordering — positions are rewritten from
    it, so a reorder is one integer per row rather than a swap dance. A section is deleted in
    three cases: it carries a `drop_<id>` tick, it is stored but absent from `order`, or it
    arrived as a `new-` placeholder that was submitted empty.

    The drop tick matters because every rendered section also posts an `order` input, so
    "missing from order" alone can never remove anything by itself.
    """
    held = {str(s["id"]): s for s in sections(conn, preset_id)}
    order = [str(i) for i in (order or [])]
    kept = 0
    for raw_id in order:
        if form.get(f"drop_{raw_id}"):
            row = held.pop(raw_id, None)
            if row is not None:
                conn.execute("DELETE FROM preset_section WHERE id = ?", (row["id"],))
            continue
        if raw_id.startswith("new-"):
            title = (form.get(f"title_{raw_id}") or "").strip()
            content = form.get(f"content_{raw_id}") or ""
            if not title and not content.strip():
                continue
            conn.execute(
                "INSERT INTO preset_section (preset_id, position, title, content, enabled) "
                "VALUES (?, ?, ?, ?, ?)",
                (preset_id, kept, title[:80] or "Section", content,
                 1 if form.get(f"enabled_{raw_id}") else 0),
            )
            kept += 1
            continue
        row = held.get(raw_id)
        if row is None:
            continue
        conn.execute(
            "UPDATE preset_section SET position = ?, title = ?, content = ?, enabled = ? "
            "WHERE id = ?",
            (
                kept,
                (form.get(f"title_{raw_id}") or row["title"])[:80],
                form.get(f"content_{raw_id}", row["content"]),
                1 if form.get(f"enabled_{raw_id}") else 0,
                row["id"],
            ),
        )
        kept += 1
    for raw_id, row in held.items():
        if raw_id not in order:
            conn.execute("DELETE FROM preset_section WHERE id = ?", (row["id"],))


def add_section(conn, preset_id, title="", content=""):
    position = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 FROM preset_section WHERE preset_id = ?",
        (preset_id,),
    ).fetchone()[0]
    cur = conn.execute(
        "INSERT INTO preset_section (preset_id, position, title, content, enabled) "
        "VALUES (?, ?, ?, ?, 1)",
        (preset_id, position, title or "Section", content),
    )
    return cur.lastrowid


def migrate(conn):
    """One-time: wrap each world's old `prompt_section` rows into a private preset.

    Guarded on the old table existing at all and on the world not already naming a preset. A
    world with no sections is left unassigned so it follows the default, which is now the
    correct answer for it.
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(prompt_section)")}
    if not cols:
        return

    moved = 0
    for world in db.rows(conn.execute("SELECT id, name, preset_id FROM world")):
        if world["preset_id"]:
            continue
        rows = db.rows(
            conn.execute(
                "SELECT title, content, enabled FROM prompt_section WHERE world_id = ? "
                "ORDER BY position, id",
                (world["id"],),
            )
        )
        if not rows:
            continue
        cur = conn.execute(
            "INSERT INTO prompt_preset (name, blurb, world_id) VALUES (?, ?, ?)",
            (f"{world['name']} (imported)",
             "Carried over from the old section editor.", world["id"]),
        )
        preset_id = cur.lastrowid
        for position, row in enumerate(rows):
            conn.execute(
                "INSERT INTO preset_section (preset_id, position, title, content, enabled) "
                "VALUES (?, ?, ?, ?, ?)",
                (preset_id, position, row["title"], row["content"], row["enabled"]),
            )
        conn.execute("UPDATE world SET preset_id = ? WHERE id = ?", (preset_id, world["id"]))
        moved += 1
    if moved:
        log.info("migrated prompt sections for %d world(s) into private presets", moved)


def init(conn):
    if not db.one(conn.execute("SELECT id FROM prompt_preset LIMIT 1")):
        preset_id = create(conn, "App default", BUILTIN)
        make_default(conn, preset_id)
        log.info("seeded the default prompt preset")
