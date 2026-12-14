"""Find duplicate and dead world entries, then merge or drop them.

Lexical and reviewable: nothing is deleted until the review page is committed. Two sweeps:

  1. Duplicates. Names are compared on their comma-stemmed core, bodies on a similarity
     floor, and qualifying pairs are grouped with union-find. Inside one kind the body floor
     is lenient. Across kinds it is nearly identical-only, which is what catches one
     character saved twice as both `npc` and `lore` without gluing an NPC to a place that
     merely shares a name.
  2. Debris. Empty bodies, bodies that only restate the name, and one-character names.

The survivor keeps its row, kind, name and colour. Absorbed rows are deleted, their keywords
always fold in, and their bodies fold in too under union mode.
"""

import re
from difflib import SequenceMatcher

from . import db

NOISE = re.compile(r"[^a-z0-9 ]+")
SPACES = re.compile(r"\s+")
SENTENCE = re.compile(r"(?<=[.!?])\s+")

NAME_FLOOR = 0.86
CONTENT_FLOOR = 0.6
CROSS_FLOOR = 0.93
COVER_FLOOR = 0.85
MAX_GROUP = 12
MIN_NAME = 2


def normalize(text) -> str:
    return SPACES.sub(" ", NOISE.sub(" ", (text or "").lower())).strip()


def core(name) -> str:
    """Drop the trailing qualifier so "Kaelen, the smith" meets "Kaelen"."""
    return normalize(name).split(",")[0].strip()


def ratio(a, b) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def covers(a, b) -> bool:
    """True when one text is essentially the other plus extra words."""
    short, long_ = sorted((a, b), key=len)
    return bool(short) and short in long_ and len(short) / len(long_) > 0.6


def sentences(text) -> list:
    return [p.strip() for p in SENTENCE.split((text or "").strip()) if p.strip()]


def union_text(base, extra, sep="\n") -> str:
    """base plus the sentences of extra it does not already carry."""
    have = sentences(base)
    keep = []
    for line in sentences(extra):
        probe = normalize(line)
        if any(ratio(probe, normalize(h)) >= COVER_FLOOR for h in have + keep):
            continue
        keep.append(line)
    if not keep:
        return base
    return (base or "").rstrip() + sep + sep.join(keep)


def union_keywords(base, extra) -> str:
    held = [k.strip() for k in (base or "").split(",") if k.strip()]
    lowered = {k.lower() for k in held}
    for k in (extra or "").split(","):
        k = k.strip()
        if k and k.lower() not in lowered:
            lowered.add(k.lower())
            held.append(k)
    return ", ".join(held)


def absorb(held, entry):
    """Fold a duplicate into the entry already held under the same name."""
    held["content"] = union_text(held.get("content") or "", entry.get("content") or "")
    held["keywords"] = union_keywords(held.get("keywords") or "", entry.get("keywords") or "")


def compare(a, b):
    """Score two entries, or None when they are not the same thing."""
    name = ratio(core(a["name"]), core(b["name"]))
    if name < NAME_FLOOR:
        return None
    body = ratio(normalize(a["content"]), normalize(b["content"]))
    if a["kind"] == b["kind"]:
        if body >= CONTENT_FLOOR or covers(normalize(a["content"]), normalize(b["content"])):
            return round((name + body) / 2, 3)
        return None
    # Different kinds: only near-identical bodies, so kind is the thing being corrected.
    if body >= CROSS_FLOOR:
        return round((name + body) / 2, 3)
    return None


def groups(entities) -> list:
    """Cluster entries that look like the same thing. Strongest overlap first."""
    found = []
    parent = {e["id"]: e["id"] for e in entities}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    scores = {}
    items = list(entities)
    for i, a in enumerate(items):
        for b in items[i + 1:]:
            score = compare(a, b)
            if score is None:
                continue
            scores[(a["id"], b["id"])] = score
            ra, rb = find(a["id"]), find(b["id"])
            if ra != rb:
                parent[rb] = ra

    clusters = {}
    for e in items:
        clusters.setdefault(find(e["id"]), []).append(e)

    for members in clusters.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda e: len(e["content"]), reverse=True)
        members = members[:MAX_GROUP]
        ids = {e["id"] for e in members}
        pair = [s for (x, y), s in scores.items() if x in ids and y in ids]
        survivor = members[0]
        found.append({
            "members": members,
            "survivor": survivor,
            "score": round(sum(pair) / max(1, len(pair)), 3),
            "cross": len({m["kind"] for m in members}) > 1,
        })

    found.sort(key=lambda g: (-g["score"], g["survivor"]["name"].lower()))
    return found


def dead(entities) -> list:
    """Entries worth dropping outright: no body, or a body that only restates the name."""
    out = []
    for e in entities:
        body = normalize(e["content"])
        name = core(e["name"])
        if not body:
            out.append({"entry": e, "why": "empty body"})
        elif body == name or body == normalize(e["name"]):
            out.append({"entry": e, "why": "body only restates the name"})
        elif len(name) < MIN_NAME:
            out.append({"entry": e, "why": "name is a single character"})
    out.sort(key=lambda d: d["entry"]["name"].lower())
    return out


def apply(conn, survivor_id, ids, mode="longest") -> bool:
    """Merge ids into survivor_id. Returns False when there is nothing to do."""
    survivor = db.entity(conn, survivor_id)
    if survivor is None:
        return False
    ids = [i for i in dict.fromkeys(ids) if i != survivor_id]
    others = [o for o in (db.entity(conn, i) for i in ids) if o is not None]
    if not others:
        return False

    keywords = survivor["keywords"]
    content = survivor["content"]
    color = survivor["color"]
    for other in others:
        keywords = union_keywords(keywords, other["keywords"])
        if not color and other["color"]:
            color = other["color"]
        if mode == "union":
            content = union_text(content, other["content"])

    db.update_entity(conn, survivor_id, content, keywords, color or None)
    db.delete_entities(conn, [o["id"] for o in others])
    return True
