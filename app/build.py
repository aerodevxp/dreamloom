"""The world-building agent: a chat that edits the bible.

A separate conversation from any scene — its own table — where the reader tells the
assistant what they want and the assistant has full tools over this world's entries and
relationships: create, edit, delete, look up. It asks questions when a thing is ambiguous and
writes the answer into the entry the same way the wait-quiz settles facts.

Everything it does goes through the same db helpers the entity editor uses, so an edit made
here is indistinguishable from one made by hand.
"""

import json
import logging

import httpx

from . import db, fields, llm, speech

log = logging.getLogger("uvicorn.error")

SYSTEM = (
    "You are the world-building assistant for a roleplaying setting in Dreamloom. You help "
    "the writer fill in, fix up and extend their world bible: characters (npc), places "
    "(location), factions, items, lore and rules.\n\n"
    "You have full tools over the world's entries and relationships: search and read them, "
    "create new ones, edit existing ones, delete ones the writer asks to remove, and link or "
    "unlink relationships between characters. Use them freely — making the change the writer "
    "asked for is the job, and doing it is better than describing what you would do.\n\n"
    "Before editing or deleting, look the entry up first so you change the right one and keep "
    "what the writer has already written. Change only what they asked for; leave the rest.\n\n"
    "When something is genuinely ambiguous — a detail that could go two ways, a name that "
    "matches more than one entry, a decision only the writer can make — ask them a short, "
    "specific question instead of guessing. When they answer, write that answer into the "
    "entry as canon, and carry on. Do not ask about things you can work out from what is "
    "already written.\n\n"
    "Keep replies short and plain: say what you changed, and ask your next question if you "
    "have one. Never paste whole entries back unless the writer asks to see one."
)

# Every typed field the extractor can fill, offered the same way to the editor.
_FIELD_PROPS = {}
for _key in fields.ALL_KEYS:
    _FIELD_PROPS[_key] = {
        "type": "string",
        "description": "The `%s` field — only for the kinds that have it." % _key,
    }

EDIT_PROPS = {
    "kind": {"type": "string", "enum": list(fields.FIELD_SPEC)},
    "name": {"type": "string"},
    "keywords": {"type": "string", "description": "Comma-separated lookup terms."},
    "aliases": {"type": "string", "description": "Other names the entry answers to."},
    "importance": {"type": "string", "enum": list(db.IMPORTANCE)},
}
EDIT_PROPS.update(_FIELD_PROPS)

BUILD_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_entries",
            "description": "Search this world's entries by name, alias, keyword or text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "kind": {"type": "string", "enum": list(fields.FIELD_SPEC)},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_entry",
            "description": "Read one entry in full, including its secrets and notes.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_entry",
            "description": "Create a new entry in the world bible.",
            "parameters": {
                "type": "object",
                "properties": EDIT_PROPS,
                "required": ["kind", "name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_entry",
            "description": (
                "Edit an existing entry. Give the entry's current name and only the fields "
                "to change; everything else is left as it is. To rename it, add rename_to "
                "with the new name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    **EDIT_PROPS,
                    "rename_to": {
                        "type": "string",
                        "description": "A new name for the entry, when renaming it.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_entry",
            "description": "Delete one entry from the world bible.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_relation",
            "description": "Link two characters with a relationship (parent, mentor, rival…).",
            "parameters": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "description": "The first character's name."},
                    "to": {"type": "string", "description": "The second character's name."},
                    "kind": {"type": "string", "description": "e.g. parent, spouse, mentor, rival, ally"},
                    "notes": {"type": "string"},
                },
                "required": ["from", "to"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_relation",
            "description": "Remove the relationship between two characters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "from": {"type": "string", "description": "The first character's name."},
                    "to": {"type": "string", "description": "The second character's name."},
                },
                "required": ["from", "to"],
            },
        },
    },
]


def _find(conn, world_id, name):
    return db._entity_by_name(conn, world_id, name)


def _describe(row):
    body = fields.render(row, as_of="")
    return "%s [%s]\n%s" % (row.get("name"), row.get("kind"), body or "(no fields yet)")


def run_tool(world_id, name, args):
    """One tool call against this world. Returns text for the model."""
    args = args if isinstance(args, dict) else {}
    with db.session() as conn:
        if name == "search_entries":
            found = db.search_ranked(
                conn, world_id, args.get("query") or "", limit=12, kind=args.get("kind") or ""
            )
            if not found:
                return "No entries matched."
            return "\n\n".join(_describe(r) for r in found)

        if name == "read_entry":
            row = _find(conn, world_id, args.get("name"))
            if not row:
                return "No entry by that name."
            return _describe(row)

        if name == "create_entry":
            title = (args.get("name") or "").strip()
            if not title:
                return "A new entry needs a name."
            if _find(conn, world_id, title):
                return "An entry by that name already exists — use update_entry to change it."
            kind = db.normalize_kind(args.get("kind"))
            values = {k: args.get(k) for k in fields.keys(kind) if k in args}
            entity_id = db.add_entity(
                conn, world_id, kind, title,
                keywords=(args.get("keywords") or "").strip(),
                values=values,
                importance=args.get("importance") or "normal",
                aliases=(args.get("aliases") or "").strip(),
            )
            log.info("build: created %s entry %s (%s)", kind, title, entity_id)
            return "Created %s entry '%s'." % (kind, title)

        if name == "update_entry":
            row = _find(conn, world_id, args.get("name"))
            if not row:
                return "No entry by that name."
            values = dict(row)
            for k in fields.ALL_KEYS:
                if k in args and args[k] is not None:
                    values[k] = args[k]
            new_kind = db.normalize_kind(args.get("kind")) if args.get("kind") else row.get("kind")
            values["kind"] = new_kind
            keywords = (
                args.get("keywords") if args.get("keywords") is not None
                else row.get("keywords") or ""
            )
            aliases = (
                args.get("aliases") if args.get("aliases") is not None
                else row.get("aliases") or ""
            )
            old_name = (row.get("name") or "").strip()
            # `name` is the lookup key — the entry's current name. A rename is asked for
            # separately with `rename_to`, because reusing `name` for both meant the agent
            # could never express a rename at all: the lookup always matched the old name
            # and then wrote that same old name straight back.
            new_name = (args.get("rename_to") or old_name).strip() or old_name
            db.update_entity(
                conn, row["id"], values, keywords,
                name=new_name or old_name,
                aliases=aliases,
                importance=args.get("importance") or None,
            )
            # A rename has to carry across the world the same way the entity editor's does:
            # stored prose, `message.speaker` and `scene.player` all resolve by name, so
            # without this the transcript kept pointing at somebody who no longer existed.
            if old_name and new_name and old_name.casefold() != new_name.casefold():
                touched = speech.rewrite_name(conn, world_id, old_name, new_name)
                log.info("build: renamed entry %s %r -> %r, %d message(s) retagged",
                         row["id"], old_name, new_name, touched)
            log.info("build: updated entry %s (%s)", row["id"], new_name or old_name)
            return "Updated '%s'." % (new_name or old_name,)

        if name == "delete_entry":
            row = _find(conn, world_id, args.get("name"))
            if not row:
                return "No entry by that name."
            # Same cleanup as the entity page and the entries-room delete: refs clear, the row
            # goes, the name is retired from stored prose/stamps/players, and the portrait is
            # unlinked after the commit (unless another row shares the file) by delete_entities.
            db.delete_entities(conn, [row["id"]])
            speech.retire_name(conn, world_id, row.get("name") or "")
            log.info("build: deleted entry %s (%s)", row["id"], row.get("name"))
            return "Deleted '%s'." % (row.get("name"),)

        if name == "add_relation":
            a = _find(conn, world_id, args.get("from"))
            b = _find(conn, world_id, args.get("to"))
            if not a or not b:
                return "Both characters must already exist."
            db.add_relation(
                conn, world_id, None, a["id"], b["id"],
                kind=args.get("kind") or "ally",
                notes=args.get("notes") or "",
            )
            return "Linked %s -> %s." % (a["name"], b["name"])

        if name == "remove_relation":
            a = _find(conn, world_id, args.get("from"))
            b = _find(conn, world_id, args.get("to"))
            if not a or not b:
                return "Both characters must already exist."
            # Both directions, world-level only: the builder writes relations with
            # timeline_id NULL, so that is the scope it can unlink. A timeline's own override
            # belongs to that timeline and is left alone.
            cur = conn.execute(
                "DELETE FROM relation WHERE world_id = ? AND timeline_id IS NULL "
                "AND ((parent_id = ? AND child_id = ?) OR (parent_id = ? AND child_id = ?))",
                (world_id, a["id"], b["id"], b["id"], a["id"]),
            )
            if not cur.rowcount:
                return "No relationship between %s and %s." % (a["name"], b["name"])
            log.info("build: removed %d relation(s) between %s and %s",
                     cur.rowcount, a["name"], b["name"])
            return "Removed the relationship between %s and %s." % (a["name"], b["name"])

    return "Unknown tool: %s" % name


async def respond(world_id, history):
    """Run one assistant turn over the stored history. Returns reply text."""
    with db.session() as conn:
        world = db.one(conn.execute("SELECT * FROM world WHERE id = ?", (world_id,)))
        count = conn.execute(
            "SELECT COUNT(*) FROM entity WHERE world_id = ?", (world_id,)
        ).fetchone()[0]

    intro = "\n\nWorld: %s\n" % ((world or {}).get("name") or "Untitled")
    if (world or {}).get("description"):
        intro += "Description: %s\n" % world["description"][:600]
    if (world or {}).get("tone"):
        intro += "Tone: %s\n" % world["tone"][:200]
    intro += "Entries on file: %d.\n" % count

    messages = [{"role": "system", "content": SYSTEM + intro}]
    messages.extend(history)

    async with httpx.AsyncClient(timeout=300) as client:
        for _round in range(max(1, llm.MAX_ROUNDS)):
            resp = await llm._post(
                client,
                "%s/chat/completions" % llm.BASE_URL,
                headers=llm.headers(),
                json={
                    "model": llm.MODEL,
                    "messages": messages,
                    "tools": BUILD_TOOLS,
                    "tool_choice": "auto",
                },
            )
            msg = resp.json()["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            if not calls:
                return (msg.get("content") or "").strip()
            messages.append(msg)
            for call in calls:
                fn = call["function"].get("name")
                raw = call["function"].get("arguments") or "{}"
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    args = {}
                try:
                    result = run_tool(world_id, fn, args)
                except Exception as exc:
                    log.exception("build tool %s failed", fn)
                    result = "Tool failed: %s" % exc
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id") or "",
                    "content": result,
                })

        # Out of rounds: ask for a plain answer with no more tools.
        resp = await llm._post(
            client,
            "%s/chat/completions" % llm.BASE_URL,
            headers=llm.headers(),
            json={"model": llm.MODEL, "messages": messages},
        )
        return ((resp.json()["choices"][0]["message"].get("content")) or "").strip()
