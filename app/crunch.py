"""Find duplicate and dead world entries, then merge or drop them.

Reviewable by default: nothing is deleted until the review page is committed. `sweep()` is the
exception — it is the same work minus the asking, for the post-import path.

Duplicates come from two passes over the same catalogue:

  1. Lexical. Names are matched on identity, not on an identical string. A name is exploded
     into every alias it declares — "Raph (Raphael)" yields both "raph" and "raphael" — and an
     alias that is a prefix of another counts as the same subject ("Raph"/"Raphael",
     "Ann"/"Anna"). Descriptors after the first comma ("Kaelen, the smith" → "smith") are
     held as weak aliases so two entries sharing only a job title do not glue together.
     Comparison is blocked on the first two characters of each alias, so a large world does
     not compare every pair with SequenceMatcher.
  2. Model. The catalogue is handed to the LLM and it names the groups itself. This is the
     only pass that catches two entries with unrelated names or with nothing lexically in
     common, which is most real duplication. Its groups are hydrated against the entries and
     subtracted from whatever the lexical pass already claimed.

Dead entries are a separate sweep: empty bodies, bodies that only restate one of the entry's
own names, and one-character names.

The survivor keeps its row, kind and colour, defaults to the most complete name, and inherits
a colour when it has none. Absorbed rows are deleted, their names and keywords always fold
into the survivor, and their bodies fold in too under union mode.
"""

import re
from difflib import SequenceMatcher

from . import db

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
CROSS_FLOOR = 0.93
COVER_FLOOR = 0.85
MAX_GROUP = 12
MIN_NAME = 2
MIN_ALIAS = 2
BLOCK = 2
BODY_CAP = 600

# What the model is shown per entry, and how many entries it is shown at all.
SNIPPET = 110
CATALOGUE_LIMIT = 400

# Debris codes. `sweep()` drops only `empty`; a body that merely restates the name can still
# be a name worth keeping ("X", "The Vault") and a one-character name is often deliberate, so
# both wait for a human instead of being auto-removed.
DEAD_EMPTY = "empty"
DEAD_RESTATES = "restates"
DEAD_SHORT = "short"


def normalize(text) -> str:
    return SPACES.sub(" ", NOISE.sub(" ", (text or "").lower())).strip()


def headline(text) -> str:
    """Normalized body, capped. Six hundred characters is plenty to judge sameness."""
    return normalize(text)[:BODY_CAP]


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


def variants(x, y) -> bool:
    """True when one alias is a truncation of the other: Raph / Raphael, Ann / Anna."""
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
    """(strong, weak) alias sets for a name. Strong ones identify the subject itself."""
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
    """(score, strong) for two names. Zero score means unrelated."""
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
    """(score, strong_alias, body) or None when the two entries are not the same thing."""
    name, strong = _name_match(a["name"], b["name"])
    if not name:
        return None

    body = ratio(headline(a["content"]), headline(b["content"]))
    both = (headline(a["content"]), headline(b["content"]))

    if a["kind"] == b["kind"]:
        floor = ALIAS_BODY if strong else CONTENT_FLOOR
        if body >= floor or covers(*both):
            return round((name + body) / 2, 3), strong, body
        return None

    # Different kinds: only near-identical bodies, so kind is the thing being corrected.
    if body >= CROSS_FLOOR:
        return round((name + body) / 2, 3), strong, body
    return None


def groups(entities) -> list:
    """Cluster entries that look like the same thing. Strongest overlap first."""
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
        # Most complete name first, then the longest body: "Raph (Raphael)" beats "Raph".
        members.sort(key=lambda e: (len(e["name"]), len(e["content"])), reverse=True)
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
    """The listing the model is asked about: (text, used, total).

    One line per entry, id first so the answer can come back as bare numbers. Entries are
    sorted by kind then name to keep related material near each other, and the body is cut to
    a snippet — enough to tell two entries apart, small enough to fit many in one call.
    """
    items = sorted(entities, key=lambda e: (e["kind"], e["name"].lower()))
    total = len(items)
    used = items[:CATALOGUE_LIMIT]
    lines = []
    for e in used:
        snippet = " ".join((e["content"] or "").split())[:SNIPPET]
        lines.append(f"{e['id']} | {e['kind']} | {e['name']} | {snippet}")
    return "\n".join(lines), len(used), total


def hydrate(groups, entities, taken=()) -> list:
    """Turn the model's id groups into the same shape the lexical pass returns.

    Ids the model invented, repeated, or already covered by a lexical group are dropped; a
    group that falls below two members goes with them. Accepted ids are added to `taken` so an
    entry can only appear in one proposal.
    """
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
        members.sort(key=lambda e: (len(e["name"]), len(e["content"])), reverse=True)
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
    """Entries worth dropping outright: no body, or a body that only restates a name."""
    out = []
    for e in entities:
        body = normalize(e["content"])
        strong, weak = identities(e["name"])
        names = strong | weak
        if not body:
            out.append({"entry": e, "code": DEAD_EMPTY, "why": "empty body"})
        elif body in names:
            out.append({
                "entry": e, "code": DEAD_RESTATES, "why": "body only restates the name",
            })
        elif len(core(e["name"])) < MIN_NAME:
            out.append({"entry": e, "code": DEAD_SHORT, "why": "name is a single character"})
    out.sort(key=lambda d: d["entry"]["name"].lower())
    return out


def sweep(conn, world_id, only=None) -> tuple:
    """Merge the certain duplicates and drop the certain debris. No review step.

    Called straight after an import commits, so a freshly imported world arrives already
    tidied instead of needing a detour through the review page.

    Conservative on purpose. A group is only auto-merged when each member's name is a strong
    alias of the survivor's — one name is a form of the other — because that is the case a
    careful editor would not hesitate over. Fuzzy-name groups and cross-kind pairs are left
    for review. Merges union the bodies, so no sentence is lost either way.

    **Deletion is scoped by `only`** — the ids the caller just inserted. Merging can safely
    run world-wide because it never takes prose away; *dropping* is what an author notices,
    and a row typed by hand must not vanish because an unrelated import ran a day later.
    Callers with no fresh rows pass `only=None` to sweep the whole world.

    Only empty bodies are dropped even then. A body that restates the name, or a
    one-character name, reads as deliberate as often as it reads as debris, and every
    auto-deletion is a row the author cannot get back — the review page lists both instead.

    Empty bodies are recomputed after the merges, since a survivor can end up empty once its
    duplicates fold into it. Returns (merged, dropped).
    """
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
        # Keep the absorbed names as lookup terms so "Raphael" still finds the "Raph" row.
        keywords = union_keywords(keywords, other["name"])
        if not color and other["color"]:
            color = other["color"]
        if mode == "union":
            content = union_text(content, other["content"])

    db.update_entity(conn, survivor_id, content, keywords, color or None)
    db.delete_entities(conn, [o["id"] for o in others])
    return True
