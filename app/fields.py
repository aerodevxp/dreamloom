"""Per-kind entity schema: which fields a kind has, and what each field is for.

Hardcoded rather than data-driven. The editor, the extractor, the lookup, the merge rules and
the image prompt all have to know a field's *shape* — a single line or a paragraph, does it
reach the prompt or only the picture — and a `field` table would only move that knowledge
somewhere it cannot be checked at import time or typed in the template.

Every kind has a NAME and KEYWORDS outside this table. What differs is the body: an NPC is
looked at, a rule is read. So each field carries a `use`:

  * "prompt" — carried into the prompt whenever the entity is in the cast, and when the
    lookup returns it.
  * "brief"  — a one-line hint carried into the prompt, but only from the lookup. It is
    support, not the subject, so it never pads the cast block.
  * "body"   — the kind's own main text. Only lore and rule have one.
  * "hidden" — never reaches the prompt on its own. Secrets, notes.

`pick` marks what an image prompt may read. That is the whole reason `look` exists, and the
reason personality must stay out of it: a picture of a guarded, funny person is still a
picture of a person.

Anything not listed for a kind is simply not stored for it, so a location cannot grow a
`personality` by accident.

**No import of db here.** db imports this module at its own top, before it has defined KINDS,
so `from .db import KINDS` would land on a half-built module. Nothing below needs it: unknown
kinds fall back to lore on their own. The kind/field agreement is asserted in db.init_db,
which runs once the cycle is long done.
"""

TEXT = "text"
PARA = "para"

PROMPT = "prompt"
BRIEF = "brief"
BODY = "body"
HIDDEN = "hidden"

FIELD_SPEC = {
    "npc": (
        ("look", "Look", TEXT, PROMPT, True,
         "Build, face, hair, dress and bearing — what a picture of them would show."),
        ("personality", "Personality", PARA, PROMPT, False,
         "How they behave, what they want from a scene, and how they push."),
        ("voice", "Voice", TEXT, PROMPT, False,
         "How they speak: register, rhythm, favourite turns of phrase."),
        ("wants", "Wants", PARA, BRIEF, False,
         "What they are driving at, and what they will trade for it."),
        ("secrets", "Secrets", PARA, HIDDEN, False,
         "What they are hiding. Kept out of the prompt unless fetched."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Anything that does not fit above."),
    ),
    "location": (
        ("look", "Look", TEXT, PROMPT, True,
         "What is seen on arrival: architecture, ground, light, weather."),
        ("mood", "Mood", TEXT, PROMPT, False,
         "The feeling the place gives off, in a few words."),
        ("features", "Features", PARA, PROMPT, False,
         "Notable fixtures, hazards, and the ways in and out."),
        ("secrets", "Secrets", PARA, HIDDEN, False,
         "What is not obvious from standing in it."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Administrative detail that does not fit above."),
    ),
    "faction": (
        ("look", "Look", TEXT, PROMPT, True,
         "Colours, dress, heraldry, architecture, the marks they leave."),
        ("goal", "Goal", PARA, PROMPT, False,
         "What the faction is for and what it is after."),
        ("members", "Members", PARA, PROMPT, False,
         "Named people, ranks, and how it is actually structured."),
        ("secrets", "Secrets", PARA, HIDDEN, False,
         "What members are not told."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Anything that does not fit above."),
    ),
    "item": (
        ("look", "Look", TEXT, PROMPT, True,
         "Material, make, size, wear and finish."),
        ("function", "Function", PARA, PROMPT, False,
         "What it does and how it is used."),
        ("history", "History", PARA, PROMPT, False,
         "Where it came from and who has carried it."),
        ("content", "Notes", PARA, HIDDEN, False,
         "Anything that does not fit above."),
    ),
    "lore": (
        ("content", "Content", PARA, BODY, False,
         "The fact itself, stated plainly enough to be read on its own."),
        ("hooks", "Hooks", PARA, BRIEF, False,
         "What this fact sets up, threatens or explains."),
    ),
    "rule": (
        ("content", "Rule", PARA, BODY, False,
         "The rule, stated plainly."),
        ("exception", "Exception", PARA, BRIEF, False,
         "How it can be bent, and at what price."),
    ),
}

# The columns the entity table needs, unioned across every kind. db.py creates these; nothing
# else should guess at them.
ALL_KEYS = tuple(dict.fromkeys(key for spec_row in FIELD_SPEC.values() for key, *_ in spec_row))


def spec(kind):
    """The field table for a kind, falling back to lore for anything unknown."""
    return FIELD_SPEC.get(kind) or FIELD_SPEC["lore"]


def keys(kind):
    return [field[0] for field in spec(kind)]


def labels_for(kind):
    """The editor's shape for one kind: ordered dicts the template renders as controls."""
    return [
        {"key": key, "label": label, "kind": control, "help": help_text, "pick": pick}
        for key, label, control, _use, pick, help_text in spec(kind)
    ]


def labels():
    """Every field label, keyed by column, for a template that must render many kinds."""
    out = {}
    for fields in FIELD_SPEC.values():
        for key, label, control, _use, _pick, _help in fields:
            out.setdefault(key, {"label": label, "kind": control})
    return out


def keys_by_kind():
    return {kind: keys(kind) for kind in FIELD_SPEC}


def prompt_keys(kind):
    """Fields that travel with the entity whenever it is in the cast."""
    return [field[0] for field in spec(kind) if field[3] == PROMPT]


def lookup_keys(kind):
    """Fields a lookup returns. Public prompt fields plus the one-line hint."""
    return [field[0] for field in spec(kind) if field[3] in (PROMPT, BRIEF)]


def pick_keys(kind):
    return [field[0] for field in spec(kind) if field[4]]


def search_columns():
    """Columns a free-text lookup matches on: anything public, never a secret."""
    out = ["name", "keywords"]
    for kind, fields in FIELD_SPEC.items():
        out += [field[0] for field in fields if field[3] in (PROMPT, BRIEF, BODY)]
    return list(dict.fromkeys(out))


def values_from(kind, source, prefix=""):
    """A trimmed {column: value} for the kind's own fields, read off a form or a dict."""
    out = {}
    for key in keys(kind):
        raw = source.get(f"{prefix}{key}") if prefix else source.get(key)
        out[key] = str(raw or "").strip()
    return out


def body_of(entity):
    """Every stored field joined, for sameness scoring and empty checks."""
    return "\n\n".join(
        str(entity.get(key) or "").strip()
        for key in ALL_KEYS
        if str(entity.get(key) or "").strip()
    )


def render(entity, wanted=None):
    """The entity as labelled prose: only the wanted columns, only when they hold something.

    Used by the lookup result and by the cast block, so the model reads `Look: …` rather than
    a bare paragraph it cannot place.
    """
    kind = entity.get("kind") or "lore"
    chosen = wanted if wanted is not None else lookup_keys(kind)
    lines = []
    for key in chosen:
        value = str(entity.get(key) or "").strip()
        if not value:
            continue
        label = next((f[1] for f in spec(kind) if f[0] == key), key.title())
        lines.append(f"{label}: {value}")
    return "\n".join(lines)


def describe(entity):
    """One line naming an entity and what it looks like, for lists."""
    look = str(entity.get("look") or "").strip()
    return look or str(entity.get("content") or "").strip()


def label_of(kind, key):
    return next((field[1] for field in spec(kind) if field[0] == key), key.title())
