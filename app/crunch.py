"""Find near-duplicate world entries and merge them.

Lexical only: names are compared on their comma-stemmed core, bodies on a similarity floor,
and qualifying pairs are grouped with union-find inside one kind. Nothing is deleted until
the review page is committed.
"""

import re
from difflib import SequenceMatcher

from . import db

NOISE = re.compile(r"[^a-z0-9 ]+")
SPACES = re.compile(r"\s+")
SENTENCE = re.compile(r"(?<=[.!?])\s+")

NAME_FLOOR = 0.86
CONTENT_FLOOR = 0.6
COVER_FLOOR = 0.85
MAX_GROUP = 12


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
    name = ratio(core(a["name"]), core(b["name"]))
    if name < NAME_FLOOR:
        return None
    body = ratio(normalize(a["content"]), normalize(b["content"]))
    if body >= CONTENT_FLOOR or covers(normalize(a["content"]), normalize(b["content"])):
        return round((name + body) / 2, 3)
    return None


def groups(entities) -> list:
    """Cluster entries that look like the same thing. Biggest overlap first."""
    found = []
    by_kind = {}
    for e in entities:
        by_kind.setdefault(e["kind"], []).append(e)

    for bucket in by_kind.values():
        parent = {e["id"]: e["id"] for e in bucket}

        def find(x, parent=parent):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        scores = {}
        for i, a in enumerate(bucket):
            for b in bucket[i + 1:]:
                score = compare(a, b)
                if score is None:
                    continue
                scores[(a["id"], b["id"])] = score
                ra, rb = find(a["id"]), find(b["id"])
                if ra != rb:
                    parent[rb] = ra

        clusters = {}
        for e in bucket:
            clusters.setdefault(find(e["id"]), []).append(e)

        for members in clusters.values():
            if len(members) < 2:
                continue
            members.sort(key=lambda e: len(e["content"]), reverse=True)
            members = members[:MAX_GROUP]
            ids = {e["id"] for e in members}
            pair = [s for (x, y), s in scores.items() if x in ids and y in ids]
            found.append({
                "members": members,
                "survivor": members[0],
                "score": round(sum(pair) / max(1, len(pair)), 3),
            })

    found.sort(key=lambda g: (-g["score"], g["survivor"]["name"].lower()))
    return found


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
    for other in others:
        keywords = union_keywords(keywords, other["keywords"])
        if mode == "union":
            content = union_text(content, other["content"])

    db.update_entity(conn, survivor_id, content, keywords)
    db.delete_entities(conn, [o["id"] for o in others])
    return True
