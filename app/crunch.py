"""Find duplicate and dead world entries, then merge or drop them.

Reviewable by default: nothing is deleted until the review page is committed. `sweep()` is the
exception — it is the same work minus the asking, for the post-import path.

Entries are typed now, so sameness is judged on two things: the name, and the joined bodies of
every field the kind has. A merge unions field by field, so a look from one row and a
personality from another survive together instead of one blob winning outright.
"""

import re
from difflib import SequenceMatcher

from . import db, fields

NOISE = re.compile(r"[^a-z0-9 ]+")
SPACES = re.compile(r"\s+")
SENTENCE = re.compile(r"(?<=[.!?])\s+")
PARENS = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")
QUOTED = re.compile(r"[\"'“”‘’`]([^\"'“”‘’`]{2,})[\"'“”‘’`]")
SPLIT = re.compile(
    r"\s*(?:/|\||;|·|–|—|,|\baka\b|\ba\.k\.a\.?\b|\bknown as\b|\bor\b)\s*", re.I
)
LEADING_THE = re.compile(r"^the\s+", re.I)

NAME_FLOOR = 0.86
CONTENT_FLOOR = 0.6
ALIAS_BODY = 0.3
CROSS_FLOOR = 0.99
COVER_FLOOR = 0.85
MAX_GROUP = 12
MIN_NAME = 2
MIN_ALIAS = 2
BLOCK = 2
BODY_CAP = 900

SNIPPET = 110
CATALOGUE_LIMIT = 400

DEAD_EMPTY = "empty"
DEAD_RESTATES = "restates"
DEAD_SHORT = "short"


def normalize(text) -> str:
    return SPACES.sub(" ", NOISE.sub(" ", (text or "").lower())).strip()


def headline(text) -> str:
    return normalize(text)[:BODY_CAP]


def body(entity) -> str:
    return fields.body_of(entity)


def core(name) -> str:
    return normalize(name).split(",")[0].strip()


def ratio(a, b) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def covers(a, b) -> bool:
    short, long_ = sorted((a, b), key=len)
    return bool(short) and short in long_ and len(short) / len(long_) > 0.6


def variants(x, y) -> bool:
    if not x or not y:
        return False
    short, long_ = sorted((x, y), key=len)
    return len(short) >= MIN_ALIAS and long_.startswith(short)


def _split_aliases(text) -> set:
    out = set()
    for piece in SPLIT.split(text or ""):
        piece = normalize(piece)
        if piece:
            out.add(piece)
    return out


def identities(name) -> tuple:
    name = (name or "").strip()
    strong, weak = set(), set()
    if not name:
        return strong, weak

    for inner in PARENS.findall(name):
        strong |= _split_aliases(inner)
    for quoted in QUOTED.findall(name):
        strong |= _split_aliases(quoted)

    parts = name.split(",")
    strong |= _split_aliases(PARENS.sub(" ", parts[0]))
    for extra in parts[1:]:
        weak |= _split_aliases(LEADING_THE.sub("", extra.strip()))

    whole = normalize(name)
    if whole:
        strong.add(whole)
    return strong, weak


def _name_match(a, b) -> tuple:
    sa, wa = identities(a)
    sb, wb = identities(b)
    best, strong = 0.0, False

    pairs = [(x, y, True) for x in sa for y in sb]
    pairs += [(x, y, False) for x in sa for y in wb]
    pairs += [(x, y, False) for x in wa for y in sb]
    pairs += [(x, y, False) for x in wa for y in wb]

    for x, y, is_strong in pairs:
        if x == y:
            if is_strong:
                return 1.0, True
            best = max(best, 0.9)
            continue
        if variants(x, y):
            if is_strong:
                best, strong = max(best, 0.97), True
            else:
                best = max(best, 0.9)
            continue
        if is_strong:
            scored = ratio(x, y)
            if scored >= NAME_FLOOR and scored > best:
                best, strong = scored, True

    return best, strong


def sentences(text) -> list:
    return [p.strip() for p in SENTENCE.split((text or "").strip()) if p.strip()]


def union_text(base, extra, sep="\n") -> str:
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
    """Fold a duplicate into the entry already held under the same name, field by field."""
    held_values = held.setdefault("values", {})
    for key, value in (entry.get("values") or {}).items():
        held_values[key] = union_text(held_values.get(key) or "", value or "")
    held["keywords"] = union_keywords(held.get("keywords") or "", entry.get("keywords") or "")


def compare(a, b):
    name, strong = _name_match(a["name"], b["name"])
    if not name:
        return None

    body_a, body_b = headline(body(a)), headline(body(b))
    scored_body = ratio(body_a, body_b)

    if a["kind"] == b["kind"]:
        floor = ALIAS_BODY if strong else CONTENT_FLOOR
        if scored_body >= floor or covers(body_a, body_b):
            return round((name + scored_body) / 2, 3), strong, scored_body
        return None

    # Cross-kind only merges on a near-identical body: the kind was a guess, not a subject.
    if scored_body >= CROSS_FLOOR:
        return round((name + scored_body) / 2, 3), strong, scored_body
    return None


def groups(entities) -> list:
    items = list(entities)
    by_id = {e["id"]: e for e in items}

    buckets = {}
    for e in items:
        strong, weak = identities(e["name"])
        for alias in strong | weak:
            key = alias[:BLOCK] if len(alias) >= BLOCK else alias
            if key:
                buckets.setdefault(key, set()).add(e["id"])

    seen = set()
    scores = {}
    for ids in buckets.values():
        ids = sorted(ids)
        for i, x in enumerate(ids):
            for y in ids[i + 1:]:
                if (x, y) in seen:
                    continue
                seen.add((x, y))
                result = compare(by_id[x], by_id[y])
                if result is not None:
                    scores[(x, y)] = result

    parent = {e["id"]: e["id"] for e in items}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for x, y in scores:
        ra, rb = find(x), find(y)
        if ra != rb:
            parent[rb] = ra

    clusters = {}
    for e in items:
        clusters.setdefault(find(e["id"]), []).append(e)

    found = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda e: (len(e["name"]), len(body(e))), reverse=True)
        members = members[:MAX_GROUP]
        ids = {e["id"] for e in members}
        pair = [
            (s, st) for (x, y), (s, st, _b) in scores.items() if x in ids and y in ids
        ]
        if not pair:
            continue
        found.append({
            "members": members,
            "survivor": members[0],
            "score": round(sum(s for s, _ in pair) / len(pair), 3),
            "cross": len({m["kind"] for m in members}) > 1,
            "alias": any(st for _, st in pair),
            "source": "lexical",
            "reason": "",
        })

    found.sort(key=lambda g: (-g["score"], g["survivor"]["name"].lower()))
    return found


def build_catalogue(entities) -> tuple:
    items = sorted(entities, key=lambda e: (e["kind"], e["name"].lower()))
    total = len(items)
    used = items[:CATALOGUE_LIMIT]
    lines = []
    for e in used:
        snippet = " ".join(body(e).split())[:SNIPPET]
        lines.append(f"{e['id']} | {e['kind']} | {e['name']} | {snippet}")
    return "\n".join(lines), len(used), total


def hydrate(groups, entities, taken=()) -> list:
    by_id = {e["id"]: e for e in entities}
    taken = set(taken)
    out = []

    for group in groups or []:
        if not isinstance(group, dict):
            continue
        ids = []
        for raw in group.get("ids") or []:
            try:
                found = int(raw)
            except (TypeError, ValueError):
                continue
            if found in by_id and found not in taken and found not in ids:
                ids.append(found)
        if len(ids) < 2:
            continue

        members = [by_id[i] for i in ids]
        members.sort(key=lambda e: (len(e["name"]), len(body(e))), reverse=True)
        members = members[:MAX_GROUP]
        taken.update(e["id"] for e in members)

        out.append({
            "members": members,
            "survivor": members[0],
            "score": None,
            "cross": len({m["kind"] for m in members}) > 1,
            "alias": False,
            "source": "model",
            "reason": str(group.get("reason") or "").strip(),
        })

    return out


def dead(entities) -> list:
    out = []
    for e in entities:
        stored = normalize(body(e))
        strong, weak = identities(e["name"])
        names = strong | weak
        if not stored:
            out.append({"entry": e, "code": DEAD_EMPTY, "why": "nothing stored"})
        elif stored in names:
            out.append({
                "entry": e, "code": DEAD_RESTATES, "why": "body only restates the name",
            })
        elif len(core(e["name"])) < MIN_NAME:
            out.append({"entry": e, "code": DEAD_SHORT, "why": "name is a single character"})
    out.sort(key=lambda d: d["entry"]["name"].lower())
    return out


def sweep(conn, world_id, only=None) -> tuple:
    merged = 0
    for group in groups(db.entities(conn, world_id)):
        survivor = group["survivor"]
        keep = [survivor]
        for member in group["members"]:
            if member["id"] == survivor["id"]:
                continue
            if _name_match(member["name"], survivor["name"])[1]:
                keep.append(member)
        if len(keep) < 2:
            continue
        if apply(conn, survivor["id"], [m["id"] for m in keep], "union"):
            merged += 1

    doomed = [
        d["entry"]["id"]
        for d in dead(db.entities(conn, world_id))
        if d["code"] == DEAD_EMPTY and (only is None or d["entry"]["id"] in only)
    ]
    if doomed:
        db.delete_entities(conn, doomed)

    return merged, len(doomed)


def apply(conn, survivor_id, ids, mode="longest") -> bool:
    """Merge ids into survivor_id. Returns False when there is nothing to do.

    Per column, never per row: the survivor keeps its own text under `mode="longest"` and
    gains the others' under `mode="union"`, but keywords, the others' names as lookup terms
    and any colour always fold in, because those are index rather than prose.

    Only the survivor's own kind's columns are written, so a cross-kind merge cannot leave a
    field the survivor has no space for.
    """
    survivor = db.entity(conn, survivor_id)
    if survivor is None:
        return False
    ids = [i for i in dict.fromkeys(ids) if i != survivor_id]
    others = [o for o in (db.entity(conn, i) for i in ids) if o is not None]
    if not others:
        return False

    keywords = survivor["keywords"]
    color = survivor["color"]
    values = {key: survivor.get(key) or "" for key in fields.keys(survivor["kind"])}

    for other in others:
        keywords = union_keywords(keywords, other["keywords"])
        keywords = union_keywords(keywords, other["name"])
        if not color and other["color"]:
            color = other["color"]
        if mode == "union":
            for key in values:
                values[key] = union_text(values[key], other.get(key) or "")

    # Trigger mode: an always-on entry folded into a keyword-only survivor must not be
    # silently demoted to "when mentioned" — always wins the merge. The reverse (a
    # keyword-only duplicate joining an always-on survivor) needs no change.
    survivor_trigger = (survivor.get("trigger_mode") or "always").lower()
    merged_trigger = "always" if (
        survivor_trigger != "keywords"
        or any((o.get("trigger_mode") or "always").lower() != "keywords" for o in others)
    ) else "keywords"
    db.update_entity(
        conn, survivor_id, values, keywords, color or None, trigger=merged_trigger
    )
    # A merge should keep the one thing text unioning cannot recreate: a face. If the
    # survivor has no portrait, adopt the first loser's before the rows go, so the shared
    # filename survives the delete (delete_entities skips a file still referenced elsewhere).
    if not (survivor.get("avatar") or "").strip():
        donor = next((o for o in others if (o.get("avatar") or "").strip()), None)
        if donor:
            db.set_thumb(
                conn, "entity", survivor_id, donor["avatar"], donor.get("avatar_prompt") or ""
            )
    db.delete_entities(conn, [o["id"] for o in others])
    return True
