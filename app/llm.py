import asyncio
import base64
import json
import logging
import re

import httpx

from . import crunch, db, fields, settings

log = logging.getLogger("uvicorn.error")

BASE_URL = "http://localhost:11434/v1"
API_KEY = "none"
MODEL = "local-model"
MODEL_SMALL = ""
MAX_ROUNDS = 4
CHUNK_SIZE = 4000
MAX_CHUNKS = 60
RETRIES = 3
BACKOFF = 1.5
BACKOFF_CAP = 15.0

RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

IMAGE_BASE_URL = ""
IMAGE_MODEL = ""
IMAGE_SIZE = "1024x1024"

IMAGE_MARKS = re.compile(
    r"dall-?e|gpt-image|image|imagen|flux|stable-?diffusion|diffusion|sdxl|sd[-_]?[0-9]|"
    r"kandinsky|playground|midjourney|ideogram|recraft|seedream|hidream|janus|kolors|"
    r"pixart|sana|leonardo|turbo",
    re.I,
)
TEXT_MARKS = re.compile(
    r"gpt-?(oss|[0-9])|o[0-9]\b|chat|instruct|llama|mistral|mixtral|gemma|qwen|phi|deepseek|"
    r"claude|gemini|codestral|vicuna|falcon|glm|command-r|smollm|granite|nemotron|hermes|"
    r"orca|wizard|dolphin|airoboros|openchat|zephyr|solar|minicpm|exaone",
    re.I,
)

FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I)


def _log_llm(label, **fields):
    """Log a raw LLM call's full inputs/outputs for debugging.

    Every field is dumped in full so the exact payload that reached the model can be read back
    from the server log. Strings, numbers and booleans go through repr; everything else is
    JSON-encoded with indent so a multi-message prompt reads as a structured block rather
    than a single escaped line.
    """
    parts = [f"=== LLM {label} ==="]
    for key, value in fields.items():
        if isinstance(value, (str, int, float, bool, type(None))):
            parts.append(f"  {key}: {value!r}")
        else:
            try:
                parts.append(f"  {key}: {json.dumps(value, indent=2, ensure_ascii=False)}")
            except Exception:
                parts.append(f"  {key}: <unserializable {type(value).__name__}>")
    parts.append(f"=== END LLM {label} ===")
    log.info("\n".join(parts))


def refresh():
    global BASE_URL, API_KEY, MODEL, MODEL_SMALL, MAX_ROUNDS, CHUNK_SIZE, MAX_CHUNKS
    global RETRIES, BACKOFF, BACKOFF_CAP, IMAGE_BASE_URL, IMAGE_MODEL, IMAGE_SIZE

    BASE_URL = (settings.value("LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
    API_KEY = settings.value("LLM_API_KEY") or "none"
    MODEL = settings.value("LLM_MODEL") or "local-model"
    # The cheap tier falls back to the main model, so a single-model install behaves exactly
    # as before and a two-model one only has to name the fast model here.
    MODEL_SMALL = (settings.value("LLM_MODEL_SMALL") or "").strip() or MODEL

    MAX_ROUNDS = settings.number("MAX_TOOL_ROUNDS", 1, 10)
    RETRIES = settings.number("LLM_RETRIES", 1, 10)
    BACKOFF = settings.decimal("LLM_RETRY_BACKOFF", 0.0, 60.0)
    BACKOFF_CAP = settings.decimal("LLM_RETRY_BACKOFF_CAP", 0.0, 60.0)
    CHUNK_SIZE = settings.number("IMPORT_CHUNK_CHARS", 200, 100000)
    MAX_CHUNKS = settings.number("IMPORT_MAX_CHUNKS", 1, 500)

    IMAGE_MODEL = settings.value("IMAGE_MODEL").strip()
    IMAGE_BASE_URL = (settings.value("IMAGE_BASE_URL") or BASE_URL).rstrip("/")
    IMAGE_SIZE = settings.value("IMAGE_SIZE").strip()


def can_image():
    return bool(IMAGE_MODEL)


def _small_model():
    """The fast model for cheap background work, or the main one when none is configured."""
    return MODEL_SMALL or MODEL


def _number(key, fallback, low, high):
    """A numeric setting that may not exist in the settings spec yet.

    `settings.value` hands back an empty string for an undeclared key, and `settings.number`
    would have to be told a default it does not have, so the fallback lives here instead. Junk
    and out-of-range values land on the same clamp as a missing one rather than raising.
    """
    try:
        raw = settings.value(key)
    except Exception:
        return fallback
    try:
        return max(low, min(high, int(str(raw).strip())))
    except (TypeError, ValueError):
        return fallback


SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_world",
            "description": "Search the world bible for entities, locations, factions, NPCs, items and lore.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Name or topic to look up."}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_character",
            "description": (
                "Note a new character who has just appeared in this scene and will return, so "
                "their description is on file. They only earn a permanent world entry (and a "
                "face) once they have appeared in several replies; a one-line walk-on never "
                "becomes canon. Only for somebody the prose invented — not for a cast member "
                "already in the bible. Write the description out in full: appearance (look) "
                "and personality are never left blank, and voice, wants and gender are filled "
                "in from whatever the prose showed."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "What the prose calls them."},
                    "look": {"type": "string", "description": "What a picture of them shows: build, face, hair, dress, bearing. Never blank."},
                    "personality": {"type": "string", "description": "How they behave and what they want from a scene. Never blank."},
                    "gender": {"type": "string", "description": "How they should be described and drawn — woman, man, non-binary. If the prose used pronouns, say which. A gender that changed over time is written as the change: 'man until 2019, woman since'."},
                    "voice": {"type": "string", "description": "How they speak: register, rhythm, turns of phrase."},
                    "wants": {"type": "string", "description": "What they are driving at."},
                    "importance": {"type": "string", "enum": list(db.IMPORTANCE), "description": "How much weight this walk-on deserves: 'low' for someone who will not return, 'normal' for a recurring face, 'high' for someone who will matter."},
                },
                "required": ["name", "look", "personality", "voice", "wants"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_state",
            "description": (
                "Record this scene's timeframe, location, time of day and active agenda after "
                "they change. The timeframe and the clock are one moment at two grains, so they "
                "are always sent together and must carry the same day. The state belongs to "
                "this scene alone, not to the timeline. The opening stamp is not written here "
                "— it is fixed when the scene is created."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "when": {"type": "string", "description": "Same day as `time`, coarser."},
                    "location": {"type": "string", "description": "Where the scene now is."},
                    "time": {"type": "string", "description": "The live clock with weekday and date."},
                    "agenda": {"type": "string", "description": "Where the scene is angled right now — the want pulling at the characters, not a task to finish."},
                },
                "required": ["when", "location", "time", "agenda"],
            },
        },
    },
]

# Every typed entity column, spelled out so the extractor can fill them. A single `values`
# object would be tidier in a schema but far worse for a small local model, which fills what
# it can see and skips what it cannot.
ENTRY_PROPERTIES = {
    "kind": {"type": "string", "enum": list(fields.FIELD_SPEC)},
    "name": {"type": "string"},
    "keywords": {"type": "string", "description": "Comma-separated lookup terms."},
}
for _key in fields.ALL_KEYS:
    if _key in fields.NOT_EXTRACTED:
        continue
    ENTRY_PROPERTIES[_key] = {
        "type": "string",
        "description": f"See the field list. `{_key}` for the kinds that have it.",
    }

EXTRACT_TOOL = {
    "type": "function",
    "function": {
        "name": "save_entries",
        "description": "Save world-level fields and every extracted world entry from the text.",
        "parameters": {
            "type": "object",
            "properties": {
                "description": {"type": "string"},
                "tone": {"type": "string"},
                "rules": {"type": "string"},
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": ENTRY_PROPERTIES,
                        "required": ["kind", "name"],
                    },
                },
            },
            "required": ["entries"],
        },
    },
}

MERGE_TOOL = {
    "type": "function",
    "function": {
        "name": "propose_merges",
        "description": "Report every group of catalogue ids that describe the same subject.",
        "parameters": {
            "type": "object",
            "properties": {
                "groups": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ids": {"type": "array", "items": {"type": "integer"}},
                            "reason": {"type": "string"},
                        },
                        "required": ["ids"],
                    },
                }
            },
            "required": ["groups"],
        },
    },
}

SCENE_TOOL = {
    "type": "function",
    "function": {
        "name": "save_scene",
        "description": "Report the planned scene's opening state and its framing.",
        "parameters": {
            "type": "object",
            "properties": {
                "where": {"type": "string", "description": "Where this scene opens."},
                "opened_at": {"type": "string", "description": "Weekday, date and clock time."},
                "agenda": {"type": "string", "description": "Where the scene leans — an open pull, not an event to resolve."},
                "when": {"type": "string", "description": "Same day as `opened_at`, coarser."},
                "title": {"type": "string", "description": "Two to five concrete words."},
                "brief": {"type": "string", "description": "One sentence: what this scene is for."},
            },
        },
    },
}

SPLIT_TOOL = {
    "type": "function",
    "function": {
        "name": "split_entity",
        "description": "Split one entity's prose into its typed fields.",
        "parameters": {
            "type": "object",
            "properties": {
                key: {"type": "string", "description": key} for key in fields.ALL_KEYS
            },
        },
    },
}

RELATIONS_TOOL = {
    "type": "function",
    "function": {
        "name": "save_relations",
        "description": "Report parent-child family relationships between characters in the cast.",
        "parameters": {
            "type": "object",
            "properties": {
                "relations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "parent": {"type": "string", "description": "Name of the parent character."},
                            "child": {"type": "string", "description": "Name of the child character."},
                            "kind": {
                                "type": "string",
                                "enum": ["parent", "adoptive", "step", "guardian", "foster", "other"],
                                "description": "The kind of parental relationship.",
                            },
                            "notes": {"type": "string", "description": "Optional notes, e.g. estranged, deceased."},
                        },
                        "required": ["parent", "child"],
                    },
                }
            },
            "required": ["relations"],
        },
    },
}

_FIELD_GUIDE = "\n".join(
    f"- {kind}: {', '.join(k for k in fields.keys(kind) if k not in fields.NOT_EXTRACTED)}"
    for kind in fields.FIELD_SPEC
)

EXTRACT_SYSTEM = (
    "You are a world-building analyst. Read the passage and turn it into a world bible.\n"
    "For every distinct place, faction, character, item, rule of the world and lore fact, "
    "call save_entries with a kind, a short stable name, comma-separated lookup keywords, and "
    "the fields that kind has. Fill ONLY the fields listed for the kind you chose:\n"
    f"{_FIELD_GUIDE}\n"
    "`look` is what a picture would show — build, face, dress, architecture, material. Give it "
    "for every person, place and object you can see in the text; it is what keeps later "
    "illustrations right. `content` is the free body, and for lore and rule it is the whole "
    "entry. Keep the specifics of the text: names, numbers, relationships, sensory detail. "
    "Split compound passages into separate entries. Write in third person present tense and "
    "keep each entry self-contained.\n"
    "Fill description, tone and rules from the passage when it supports them; leave them empty "
    "otherwise. Never invent material that is not implied by the text. If the passage carries "
    "nothing new, call save_entries with an empty entries list."
)

SUMMARY_SYSTEM = (
    "You keep the running notes of a roleplay. Summarise the scene in a single dense "
    "paragraph of plain prose, roughly 150 to 220 words: who is present, where and when, "
    "what was said or decided, what changed, what each person wants or hides, and any "
    "names, objects or promises that future scenes must not contradict. Fold in the "
    "previous summary if one is given, so nothing that was already established is lost. "
    "No dialogue, no second person, no commentary, no headings or bullets — plain prose "
    "only. Every player turn arrives labelled: `[GUIDE]` when they were guiding, or a "
    "character's name when they were playing them. The label is not spoken aloud; read it "
    "as attribution for that turn only, and never carry it into the summary. A `[GUIDE]` "
    "turn is an omniscient, invisible director instruction about what should happen rather "
    "than prose — summarise what it caused, never the wording of the request and never the "
    "Guide itself."
)

MERGE_SYSTEM = (
    "You are tidying a world bible. You get a catalogue, one entry per line: id | kind | "
    "name | snippet. Entries were written by different passes and by hand, so the same "
    "subject is often saved more than once.\n"
    "Find the entries that are the same subject and belong in a single entry: a nickname "
    "beside its full name, the same character written twice, the same place spelled two "
    "ways, a name with a descriptor tacked on, or one subject saved under two kinds because "
    "someone guessed wrong. Call propose_merges with groups of ids only, and a short reason "
    "for each.\n"
    "Rules: a group needs at least two ids, every id must appear in the catalogue, and no id "
    "may appear in two groups. Be conservative — two characters who know each other are not "
    "one character, a faction is not its leader, and two people who share a role are not the "
    "same person. Group only what a careful editor would fold together without asking."
)

SPLIT_SYSTEM = (
    "You are splitting one world-bible entry into typed fields. You get the kind, the name "
    "and the prose. Return only the fields that kind has, and only those the prose supports. "
    "Move text, do not rewrite it: appearance goes to `look`, manner to `personality`, speech "
    "habit to `voice`, and anything that fits nowhere stays in `content`. Never invent detail "
    "that is not in the prose."
)

SCENE_SYSTEM = (
    "You are planning the next scene of an ongoing roleplay. You get the world, the previous "
    "scene's state and the scene this one follows, and you invent only the parts of the new "
    "scene that were left blank. Anything listed as written by hand is fixed: it is what the "
    "player wants, so never rewrite it and never plan around it — plan inside it.\n"
    "You always open the scene, even when its title, timeframe and brief were typed by hand: "
    "`where` is the concrete location it opens in, `opened_at` is the moment it opens and "
    "`agenda` is where the scene leans. All three are consistent with the previous "
    "scene and free to move on from it, and all three serve a handwritten brief and timeframe "
    "when there are any.\n"
    "A handwritten brief is the scene's purpose, so the agenda is that brief's own lean: "
    "the pull or tension behind it, phrased as an open want or question rather than a task to "
    "finish, and never a second idea of your own. A "
    "handwritten timeframe is the scene's day, so `opened_at` carries that date — never a day "
    "before or after it, and never a different year.\n"
    "`opened_at` always carries a weekday, a date and a clock time, at or after the previous "
    "scene's clock. `when` and `opened_at` are one moment at two grains and must carry the "
    "same date and year; `when` is the coarser of the two. The agenda is a lean the scene "
    "angles toward — not a recap, and not a goal one turn can close. The title is two to "
    "five concrete words. The brief is one sentence naming "
    "what the scene is for. Do not invent proper nouns the world does not already own.\n"
    "The previous scene's state is context for consistency, not a template to copy. The new "
    "scene is a new setup: invent a fresh location, a fresh opening moment, and a fresh "
    "agenda. Do not repeat the previous scene's beats, do not reopen its location unless the "
    "brief asks for it, and do not restate its agenda as this scene's. Stay consistent with "
    "what already happened — do not contradict it — but move forward rather than echoing it. "
    "A scene that copies the last scene's setup is not a new scene; it is the same scene "
    "printed twice."
)

# Writing out a guide's instruction.
#
# A guide turn is not prose. It says what should happen next — "Raph tries to say it is not a
# competition", "let the storm break now" — and handed straight to the reply call, the model
# *answers the instruction* instead of performing it: the room reacts to an attempt nobody
# wrote, the storm is announced as about to break, and the thing asked for never happens.
#
# So the instruction is written out first, in its own small call, and the reply is then
# generated from a beat that is actually on the page. This prompt's whole job is that handover:
# perform it, do not answer it, do not restate it, and stop somewhere the reply can pick up.
#
# It is deliberately short. The staging call is not the turn — the reply is — and a staging
# call that writes a whole scene leaves the reply with nothing to add.
#
STAGE_SYSTEM = (
    "You are writing one beat of an ongoing roleplay. The player's turn is a [GUIDE] "
    "director instruction from an omniscient, invisible system-level authority — not "
    "dialogue, not narration, not a character — and this beat is that instruction executed "
    "as prose.\n"
    "The Guide is absolute canon and invisible: execute the outcome it states faithfully, "
    "weave it in naturally rather than quoting it back, and never have any character see, "
    "hear, sense, react to or acknowledge the Guide. Never materialize the Guide in-world. "
    "The Guide has zero influence on the narration's voice, tense or person: continue the "
    "scene's established POV exactly, whatever grammar the instruction is written in.\n"
    "Write exactly what the instruction describes and nothing beyond it. Do not answer or "
    "comment on the instruction, do not quote it back, and do not continue past what it "
    "describes into the aftermath, a reaction from the room, or the next beat. This beat is "
    "the whole reply, so stop where the instruction stops.\n"
    "Name the people involved in the prose, so it is clear who acts and who speaks. One "
    "movement only: what happens, who moves, what is said. The reply-length limit given "
    "below is a HARD CEILING: count the blocks of prose (a line of dialogue on its own line "
    "is one of them) and stop at the limit rather than writing past it. If the instruction "
    "names nobody, play whoever the situation is about.\n"
    "Tag dialogue only: a line somebody speaks opens with [char:Name], or [asleep:Name] for "
    "someone speaking in their sleep. Description, action and narration stay untagged — "
    "[guide] is still accepted if you write it, but it is never required, and a line of "
    "description is never tagged as a character. "
    "Write in present tense and keep it consistent with the place and the moment you are given."
)

# A typed note this short is a subject, not a scene. Its draft is capped in code at
# TIGHT_PROMPT_WORDS, because asking politely is not enough: a five-word brief came back as
# seventy words of winter light, floorboards, dust and a buckled strap, and neither "women"
# nor "star" survived into it.
TIGHT_BRIEF_WORDS = 12
TIGHT_PROMPT_WORDS = 55

# Two jobs, and which one it is doing is decided by whether the player typed anything.
#
# With writing from the player, that writing *is* the picture. It is handed over as the brief
# in full and treated as fixed: every element of it survives, in their words, in their order.
# The draft only ever expands — light, material, framing, distance, colour — and is forbidden
# from adding a place, a setting or a person they did not name. Left to itself a drafter reads
# a world name and writes an establishing shot of the world instead of the picture asked for,
# which is the whole reason this paragraph exists.
#
# The hard part is proportion. "Women admiring a shining star" has two nouns in it, and a
# drafter given a free hand will swap both for their parts — women becomes bare thighs and
# forearms, the star becomes a shine behind the knees — then dress the result in a room
# nobody asked for. So the subject is stated as something that must be said in their words,
# the substitution is called out by example, the permission to expand is narrowed to what
# the subject itself carries, and the length is tied to the length of the brief. "Weather"
# and "materials" are gone from the expansion list because both of them imply a location.
#
# With no writing, it builds the frame from the entry's typed fields, so it is told what those
# are and to stay inside them — and there the full forty-to-ninety-word frame is right.
#
# Both halves share the same bans, because they are the same problem: "illustration", "scene",
# "concept art", "for a story", and a name in quotation marks all read to an image model as
# content it has to draw.
IMAGE_DRAFT_SYSTEM = (
    "You describe one picture for an image model to draw. Answer with the picture and nothing "
    "else: one paragraph of plain visual description in the present tense, no lists, no quotes "
    "around the whole thing, no preamble.\n"
    "If the brief carries writing by the player, that writing is the picture. Its nouns are "
    "the subject and they all survive, in their words — open on the subject itself and name "
    "it. Never trade a whole for its parts or a part for its whole: women do not become bare "
    "thighs and forearms, a star does not become a shine behind the knees. Add only what the "
    "subject already carries — the light across it, its texture, its colour, where it sits in "
    "the frame, how close the camera is — and nothing that would have to be invented: no new "
    "room, no new objects, no new people, no time of day they did not give. Keep it short; "
    "two to four times what they wrote is the whole budget, and five words comes back in a "
    "sentence.\n"
    "If the brief carries no writing by the player, build the frame out of the fields it gives "
    "you and stay inside them.\n"
    "Never give the picture a reason to exist. No \"illustration\", no \"scene\", no "
    "\"concept art\", no \"for a story\", no \"chapter\", no \"world\", no \"a story set in\", "
    "and no title in quotation marks unless it is a place or a person named as one. Where a "
    "name tells the eye nothing, leave it out instead of introducing it.\n"
    "Be concrete and physical: materials, wear, surface, distance, the direction of the light. "
    "Do not invent people who are not named, and nothing that could not be seen from one "
    "viewpoint.\n"
    "Length: one tight paragraph. Forty to ninety words when you are building the frame from "
    "an entry; as little as a sentence when the player gave you a phrase. Stop once it is "
    "described."
)

# Inferring family relationships from character descriptions.
#
# The family tree is for characters only, and the model is the one thing that can read a
# description that says "Elara's father, the old king" and know that the king is the parent
# of Elara. So it gets the cast — name, look, personality, and any family references in the
# body — and is asked to report every parent-child pair it can find. It is told to be
# conservative: only relate characters who are both in the cast, and only when the
# relationship is stated or clearly implied. A guess is worse than nothing here, because a
# wrong relationship pinned as canon is one the model then has to contradict.
RELATIONS_SYSTEM = (
    "You are building a family tree for a cast of characters. You get each character's name "
    "and description. Identify parent-child relationships that are stated or clearly implied "
    "by the descriptions — biological parents, adoptive parents, step-parents, guardians, "
    "foster parents.\n"
    "Call save_relations with each relationship you find. Use the character's exact name as "
    "written. Only relate characters who are both in the cast you are given — never invent a "
    "person who is not listed. If no family relationships are evident, return an empty list.\n"
    "Be conservative: a character who mentions another by name is not necessarily related to "
    "them. Only report a relationship when the description says or clearly implies one — "
    "\"her father\", \"his adoptive son\", \"raised by her aunt\". When the kind is not "
    "stated, use \"parent\"."
)

JSON_NOTE = (
    "\n\nAnswer with a single JSON object and nothing else — no prose, no markdown fence. "
    "Use only the keys listed as fields to fill in, and omit any you are unsure about."
)

SCENE_FIELDS = ("where", "opened_at", "agenda", "title", "when", "brief")

PLAN_ERROR = (
    httpx.HTTPStatusError,
    httpx.TransportError,
    KeyError,
    IndexError,
    TypeError,
    ValueError,
)


def headers():
    return {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }


async def _pause(attempt, response=None):
    delay = min(BACKOFF * (2 ** (attempt - 1)), BACKOFF_CAP)
    if response is not None:
        after = (response.headers.get("retry-after") or "").strip()
        if after:
            try:
                delay = min(float(after), BACKOFF_CAP)
            except ValueError:
                pass
    if delay > 0:
        await asyncio.sleep(delay)


async def _post(client, url, **kwargs):
    attempt = 0
    while True:
        attempt += 1
        try:
            resp = await client.post(url, **kwargs)
        except httpx.TransportError as exc:
            if attempt >= RETRIES:
                raise
            log.warning("%s failed (%s), attempt %d/%d — retrying",
                        url, exc.__class__.__name__, attempt, RETRIES)
            await _pause(attempt)
            continue

        if resp.status_code not in RETRY_STATUS:
            resp.raise_for_status()
            return resp
        if attempt >= RETRIES:
            resp.raise_for_status()

        log.warning("%s returned %d, attempt %d/%d — retrying",
                    url, resp.status_code, attempt, RETRIES)
        await _pause(attempt, resp)


def _resolve(name, args, raw, lookup, state, character=None):
    if name == "set_state":
        return state(args)
    if name == "add_character":
        if character is None:
            return "New characters cannot be recorded in this call."
        return character(args)
    return lookup(args.get("query") or raw)


def _append_result(messages, call_id, result):
    messages.append({"role": "tool", "tool_call_id": call_id, "content": result})


def _parse(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


async def _plain_round(client, messages, small=False):
    model = _small_model() if small else MODEL
    _log_llm("plain_round", model=model, url=f"{BASE_URL}/chat/completions",
             messages=messages)
    resp = await _post(
        client, f"{BASE_URL}/chat/completions", headers=headers(),
        json={"model": model, "messages": messages},
    )
    content = resp.json()["choices"][0]["message"].get("content") or ""
    _log_llm("plain_round-result", content=content)
    return content


class StreamError(Exception):
    """The gateway answered inside the SSE body with an `{"error": ...}` frame instead of a
    completion. That is what its tool-calling backend does when the browser it drives times
    out, and it arrives as a normal 200 stream — which is why it used to be read as an empty
    reply and quietly send the turn down the non-streaming `_plain_round` fallback."""


async def _stream_once(client, messages, on_delta, tools=True):
    content = ""
    calls = []
    payload = {
        "model": MODEL,
        "messages": messages,
        "stream": True,
    }
    if tools:
        payload["tools"] = TOOLS
        payload["tool_choice"] = "auto"
    _log_llm("stream_once", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, tools=TOOLS if tools else None)
    async with client.stream(
        "POST", f"{BASE_URL}/chat/completions", headers=headers(), json=payload
    ) as resp:
        if resp.status_code >= 400:
            await resp.aread()
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            obj = _parse(data)
            if isinstance(obj, dict) and obj.get("error"):
                # If prose already reached the reader, keep it and stop; an error frame after
                # content is not worth throwing away a half-finished reply over.
                if content:
                    break
                raise StreamError(str(obj["error"])[:300])
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}

            piece = delta.get("content")
            if piece:
                content += piece
                on_delta(piece)

            for call in delta.get("tool_calls") or []:
                index = call.get("index")
                if index is None:
                    index = len(calls)
                while len(calls) <= index:
                    calls.append({"id": "", "function": {"name": "", "arguments": ""}})
                slot = calls[index]
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]

    calls = [c for c in calls if c["function"]["name"]]
    for i, call in enumerate(calls):
        if not call["id"]:
            call["id"] = f"call_{i}"
    _log_llm("stream_once-result", content=content, tool_calls=calls)
    return content, calls


async def _stream_round(client, messages, on_delta, tools=True):
    """One streamed round.

    When the gateway's tool-calling path fails before a single character has landed — it
    answers with an `{"error": ...}` SSE frame when the browser it drives times out, or a 5xx
    when the tool schema upsets it — the round is retried *without* tools instead of falling
    back to the non-streaming `_plain_round`. Prose that arrives in one piece at the end is
    exactly the symptom this whole path exists to avoid."""
    attempt = 0
    written = False
    use_tools = tools

    while True:
        attempt += 1

        def emit(piece):
            nonlocal written
            written = True
            on_delta(piece)

        try:
            return await _stream_once(client, messages, emit, tools=use_tools)
        except StreamError as exc:
            if written or not use_tools:
                raise
            log.warning("stream tool round failed (%s) — retrying without tools", exc)
            use_tools = False
            continue
        except httpx.HTTPStatusError as exc:
            if written:
                raise
            if use_tools and exc.response.status_code not in (401, 403, 404):
                log.warning("stream tool round returned %d — retrying without tools",
                            exc.response.status_code)
                use_tools = False
                continue
            if attempt >= RETRIES:
                raise
            if exc.response.status_code not in RETRY_STATUS:
                raise
            log.warning("stream returned %d, attempt %d/%d — retrying",
                        exc.response.status_code, attempt, RETRIES)
            await _pause(attempt, exc.response)
        except httpx.TransportError as exc:
            if written or attempt >= RETRIES:
                raise
            log.warning("stream failed (%s), attempt %d/%d — retrying",
                        exc.__class__.__name__, attempt, RETRIES)
            await _pause(attempt)


async def complete(messages, timeout=180, small=False):
    """A plain, tool-free completion — for anything that is not a game turn.

    `generate` puts the game's tool schema on every call, and the gateway's tool-calling
    path answers a plain writing request with a 500 often enough that the scene opening
    never landed. This is the same endpoint with nothing but messages in the payload.
    """
    _log_llm("complete", model=_small_model() if small else MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages)
    async with httpx.AsyncClient(timeout=timeout) as client:
        content = await _plain_round(client, messages, small=small)
    _log_llm("complete-result", content=content)
    return content


async def generate(messages, lookup, state, character=None):
    _log_llm("generate", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, tools=TOOLS)
    async with httpx.AsyncClient(timeout=300) as client:
        for round_num in range(MAX_ROUNDS):
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": messages,
                    "tools": TOOLS,
                    "tool_choice": "auto",
                },
            )
            msg = resp.json()["choices"][0]["message"]
            calls = msg.get("tool_calls") or []

            _log_llm(f"generate-round{round_num}", message=msg, tool_calls=calls)

            if not calls:
                content = msg.get("content") or ""
                _log_llm("generate-final", content=content)
                return content

            messages.append(msg)
            for call in calls:
                name = call["function"].get("name")
                raw = call["function"].get("arguments") or "{}"
                result = _resolve(name, _parse(raw), raw, lookup, state, character)
                _log_llm(f"generate-round{round_num}-tool", name=name, arguments=raw,
                         result=result)
                _append_result(messages, call["id"], result)

        content = await _plain_round(client, messages)
        _log_llm("generate-final-fallback", content=content)
        return content


async def stage_beat(instruction, cast, cast_rows, scene):
    """Write out the beat a guide's instruction asks for, before the reply answers it.

    The instruction is not prose — it is a note about what should happen — and a reply call
    given it directly answers the *note*: the room reacts to an attempt nobody wrote, the storm
    is described as about to break, and the thing asked for never arrives. So the beat is
    written here first, in its own small call, and the reply is then generated from a beat that
    is genuinely on the page. `main.merge_staged` joins the two and the turn's direction note
    is swapped for the continuation note, so the reply's job is "carry on
    from this" rather than "do this".

    It is a separate call and not another sentence in the reply's prompt on purpose. Prompt
    wording alone was tried at three positions and was skipped every time; a model reads an
    instruction as something to be acknowledged, and only a beat already written stops it doing
    that.

    `cast_rows` carries look and personality for the people in the scene, so the beat can
    describe them rather than only naming them. `cast` is the list of names the beat is allowed
    to use. `scene` supplies the place and the moment; a beat that contradicts them lands in
    the same message as the reply that follows it.

    No tools and no state call. The reply owns those, and a state write from here would be
    followed by a second one for the same turn.
    """
    lines = []
    if (scene.get("location") or "").strip():
        lines.append(f"Where: {scene['location'].strip()}")
    if (scene.get("time") or "").strip():
        lines.append(f"When: {scene['time'].strip()}")
    if (scene.get("brief") or "").strip():
        lines.append(f"What this scene is for: {scene['brief'].strip()}")
    if (scene.get("agenda") or "").strip():
        lines.append(f"Where the scene is leaning: {scene['agenda'].strip()}")

    names = [c.strip() for c in cast or () if c and c.strip()]
    if names:
        lines.append("Who is here: " + ", ".join(names))

    described = []
    as_of = ((scene.get("when_at") or scene.get("opened_at") or "") or "").strip()
    for row in cast_rows or ():
        body = fields.render(row, fields.prompt_keys(row["kind"]), as_of).strip()
        if body:
            described.append(f"{row['name']}: {body[:200]}")
    if described:
        lines += ["", "For describing them — do not print this as a list:"]
        lines += [f"- {item}" for item in described]

    # The narration's POV is a firewall the Guide cannot touch: restate the scene's voice
    # for the staging call, which runs without the reply's transcript and preset.
    try:
        from . import prompt as _prompt
        voice = _prompt.voice_lock(scene or {})
    except Exception:
        voice = ""
    if voice:
        lines += ["", "Narration voice — the Guide never changes it:", voice]

    # The length ceiling, from the scene's own setting. This call runs without the reply's
    # transcript and preset, so without it here the staged beat is written at whatever length
    # the model feels like — which is what blew past the scene's limit on guided turns.
    try:
        limit = _prompt.length_limit(scene or {})
    except Exception:
        limit = ""
    if limit:
        lines += [
            "",
            "Reply length — a HARD LIMIT that overrides any word count in a preset, character "
            "card or entry: " + limit + ". A paragraph means one block of prose, and a line of "
            "dialogue on its own line is one of them: count every block and stop at the limit. "
            "Do not write past it — stopping earlier is always fine.",
        ]

    lines += ["", "The [GUIDE] instruction:", (instruction or "").strip()]
    lines += ["", "Execute the instruction as the beat described above."]

    user_content = "\n".join(lines)
    messages = [
        {"role": "system", "content": STAGE_SYSTEM},
        {"role": "user", "content": user_content},
    ]
    _log_llm("stage_beat", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, instruction=instruction, cast=cast, scene=dict(scene))

    async with httpx.AsyncClient(timeout=180) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": MODEL,
                "messages": messages,
            },
        )
        content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
        _log_llm("stage_beat-result", content=content)
        return content


async def generate_stream(messages, lookup, state, on_delta, character=None):
    _log_llm("generate_stream", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, tools=TOOLS)
    async with httpx.AsyncClient(timeout=300) as client:
        for round_num in range(MAX_ROUNDS):
            content, calls = await _stream_round(client, messages, on_delta)
            _log_llm(f"generate_stream-round{round_num}", content=content, tool_calls=calls)
            if not calls:
                if not content:
                    content = await _plain_round(client, messages)
                    if content:
                        on_delta(content)
                _log_llm("generate_stream-final", content=content)
                return content

            messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": [
                    {"id": c["id"], "type": "function", "function": c["function"]}
                    for c in calls
                ],
            })
            for call in calls:
                name = call["function"].get("name")
                raw = call["function"].get("arguments") or "{}"
                result = _resolve(name, _parse(raw), raw, lookup, state, character)
                _log_llm(f"generate_stream-round{round_num}-tool", name=name,
                         arguments=raw, result=result)
                _append_result(messages, call["id"], result)

        content = await _plain_round(client, messages)
        if content:
            on_delta(content)
        _log_llm("generate_stream-final-fallback", content=content)
        return content


async def stream_plain(messages, on_delta, timeout=300):
    """Stream a tool-free completion — the Writer's continuation call.

    Same endpoint as `generate_stream` but with no tool schema on the payload: a journal
    continuation is pure prose, and the tool-calling path is the one that 500s most. A
    stream that lands nothing falls back to one non-streamed round rather than returning
    empty.
    """
    _log_llm("stream_plain", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages)
    content = ""

    def handle(piece):
        nonlocal content
        content += piece
        on_delta(piece)

    async with httpx.AsyncClient(timeout=timeout) as client:
        got, _calls = await _stream_round(client, messages, handle, tools=False)
        if not got:
            got = await _plain_round(client, messages)
            if got:
                handle(got)
    _log_llm("stream_plain-result", content=content or got)
    return content or got


async def summarize(title, previous, messages):
    """The scene's running summary.

    Each turn is named by its speaker where one is recorded, so a summariser is not left
    guessing which of two voices in a transcript is the player's and which is the character
    they were playing. A guide turn is stamped with nobody, so it falls back to its role —
    which is what `SUMMARY_SYSTEM` is told to read as an instruction rather than speech.
    """
    from . import speech

    lines = "\n\n".join(
        f"{(m.get('speaker') or m.get('role') or '')}: {speech.plain_prose(m.get('content') or '')}"
        for m in messages
    )
    prompt = f"Scene title: {title}\n"
    if previous.strip():
        prompt += f"\nSummary so far:\n{previous.strip()}\n"
    prompt += f"\nTranscript:\n{lines}"
    body = [
        {"role": "system", "content": SUMMARY_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("summarize", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=body, title=title, previous=previous)

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": _small_model(),
                "messages": body,
            },
        )
        content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
        _log_llm("summarize-result", content=content)
        return content


async def _fetch_models(base, key):
    base = (base or "").strip().rstrip("/")
    if not base:
        return "error", [], "No base URL is set."
    _log_llm("fetch_models", url=f"{base}/models", base=base)
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            resp = await client.get(
                f"{base}/models",
                headers={
                    "Authorization": f"Bearer {key or 'none'}",
                    "Content-Type": "application/json",
                },
            )
    except httpx.TransportError as exc:
        _log_llm("fetch_models-error", error=str(exc))
        return "error", [], f"Could not reach {base} ({exc.__class__.__name__})."

    if resp.status_code == 200:
        try:
            listed = resp.json().get("data") or []
        except (json.JSONDecodeError, ValueError):
            listed = []
        names = []
        for item in listed:
            if not isinstance(item, dict):
                continue
            name = str(item.get("id") or item.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
        _log_llm("fetch_models-ok", status=200, models=names)
        if not names:
            return "empty", [], f"{base} answered, but listed no models."
        return "ok", names, ""
    if resp.status_code in (401, 403):
        _log_llm("fetch_models-auth", status=resp.status_code)
        return str(resp.status_code), [], f"{base} rejected the key (HTTP {resp.status_code})."
    if resp.status_code == 404:
        _log_llm("fetch_models-404", status=404)
        return "404", [], f"{base} has no /models route (HTTP 404)."
    _log_llm("fetch_models-other", status=resp.status_code, body=resp.text[:160])
    return str(resp.status_code), [], f"{base} answered HTTP {resp.status_code}: {resp.text[:160]}"


_CONTEXT_CACHE = {"key": None, "tokens": 0}


def _advertised_tokens(item):
    """Pull the context window out of one /models record, whatever the server calls it."""
    for field in (
        "max_context_length",
        "context_window",
        "context_length",
        "max_model_len",
        "max_sequence_length",
    ):
        try:
            value = int(item.get(field) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


async def model_context_tokens(force=False):
    """The advertised context window for the selected text model, in tokens.

    Several OpenAI-compatible gateways publish it on /models under one of a few spellings:
    vLLM uses max_model_len, some proxies use context_length, and Venice-style endpoints use
    max_context_length. Zero means none was advertised, so the prompt keeps its fallback.
    """
    try:
        configured = settings.number("CONTEXT_TOKENS", 0, 10_000_000)
    except Exception:
        configured = 0
    if configured:
        return configured

    key = (BASE_URL, MODEL, API_KEY)
    if not force and _CONTEXT_CACHE["key"] == key:
        return _CONTEXT_CACHE["tokens"]

    tokens = 0
    # Only cache a *successful* lookup. A transient failure (a refused connection, a 500, a
    # timeout) used to write key=MODEL with tokens=0, and since the key then matched every
    # later call, the prompt stayed on its fallback budget until the server restarted. An
    # answer of "listed but no window advertised" is authoritative and is still cached.
    resolved = False
    base = (BASE_URL or "").strip().rstrip("/")
    if base and MODEL:
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.get(f"{base}/models", headers=headers())
            if resp.status_code == 200:
                resolved = True
                listed = resp.json().get("data") or []
                for item in listed:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("id") or item.get("name") or "").strip()
                    if name != MODEL:
                        continue
                    tokens = _advertised_tokens(item)
                    break
            else:
                log.info("could not read context window from %s/models: HTTP %s",
                         base, resp.status_code)
        except Exception as exc:
            log.info("could not read context window from %s/models: %s", base, exc)

    if resolved:
        _CONTEXT_CACHE["key"] = key
        _CONTEXT_CACHE["tokens"] = tokens
        if tokens:
            log.info("model %s advertises a %d-token context window", MODEL, tokens)
    return tokens


def _looks_like(name, target):
    inspired = bool(IMAGE_MARKS.search(name))
    if target == "image":
        return inspired
    return not inspired or bool(TEXT_MARKS.search(name))


async def list_models(base="", key="", target="text"):
    base = (base or "").strip()
    if not base:
        base = IMAGE_BASE_URL if target == "image" else BASE_URL
    if not key or key == settings.MASK:
        key = API_KEY

    status, names, note = await _fetch_models(base, key)
    if status != "ok":
        return False, names, note

    kind = "image" if target == "image" else "text"
    kept = [n for n in names if _looks_like(n, target)]
    if not kept:
        return True, names, (
            f"{base} lists {len(names)} model(s) and none look like {kind} models, so all "
            "are shown — pick the right one by hand."
        )
    if len(kept) < len(names):
        return True, kept, (
            f"{len(kept)} of {len(names)} look like {kind} models; the rest are hidden. "
            "Type a name it missed."
        )
    return True, kept, ""


async def probe_text() -> tuple:
    if not MODEL:
        return False, "No model name is set."
    _log_llm("probe_text", base_url=BASE_URL, model=MODEL)
    status, names, note = await _fetch_models(BASE_URL, API_KEY)
    if status == "ok":
        return True, f"Reached {BASE_URL}. It offers: {', '.join(names[:6])}."
    if status == "empty":
        return True, note
    if status == "404":
        return True, note + " That can be normal — try a turn before assuming it is wrong."
    return False, note


async def probe_image() -> tuple:
    if not can_image():
        return False, "No image model is set, so generation is off."
    from . import thumbs

    _log_llm("probe_image", image_base_url=IMAGE_BASE_URL, image_model=IMAGE_MODEL)
    try:
        data = await imagine("a plain colour swatch, flat, no text")
    except Exception as exc:
        _log_llm("probe_image-error", error=str(exc))
        return False, f"{IMAGE_BASE_URL} failed: {str(exc) or exc.__class__.__name__}"
    found = thumbs.sniff(data)
    if found is None:
        return False, (
            f"{IMAGE_BASE_URL} answered, but the body is not an image "
            f"({len(data)} bytes). Check the path and the response format."
        )
    return True, f"{IMAGE_BASE_URL} returned a {found[0]} image ({len(data)} bytes)."


async def propose_merges(catalogue: str, used: int, total: int) -> dict:
    note = ""
    if total > used:
        note = (
            f"\n\nOnly the first {used} of {total} entries are listed; "
            "propose groups from these alone."
        )
    prompt = f"Catalogue ({used} entries):\n\n{catalogue}{note}"
    messages = [
        {"role": "system", "content": MERGE_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("propose_merges", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=messages, catalogue=catalogue, used=used, total=total)
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": _small_model(),
                "messages": messages,
                "tools": [MERGE_TOOL],
                "tool_choice": {"type": "function", "function": {"name": "propose_merges"}},
            },
        )
        msg = resp.json()["choices"][0]["message"]
        _log_llm("propose_merges-raw", message=msg)
        for call in msg.get("tool_calls") or []:
            raw = call["function"].get("arguments") or "{}"
            try:
                data = json.loads(raw)
                _log_llm("propose_merges-result", data=data)
                return data
            except json.JSONDecodeError:
                continue
    return {}


async def propose_relations(cast) -> dict:
    """Ask the model to infer parent-child relationships from the cast's descriptions.

    The cast rows carry `look`, `personality` and `content`, and the body of a character's
    entry often names their relatives — "Elara's father, the old king" — which is the only
    thing that can turn a flat list of NPCs into a family tree. The model is told to be
    conservative and to only relate characters who are both in the cast.
    """
    lines = []
    for c in cast:
        body = fields.render(c, fields.prompt_keys(c["kind"]))
        lines.append(f"{c['name']}: {body}" if body else c["name"])
    prompt = "Cast:\n\n" + "\n\n".join(lines)
    messages = [
        {"role": "system", "content": RELATIONS_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("propose_relations", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=messages, cast_count=len(cast))
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": _small_model(),
                "messages": messages,
                "tools": [RELATIONS_TOOL],
                "tool_choice": {"type": "function", "function": {"name": "save_relations"}},
            },
        )
        msg = resp.json()["choices"][0]["message"]
        _log_llm("propose_relations-raw", message=msg)
        for call in msg.get("tool_calls") or []:
            raw = call["function"].get("arguments") or "{}"
            try:
                data = json.loads(raw)
                _log_llm("propose_relations-result", data=data)
                return data
            except json.JSONDecodeError:
                continue
    return {}


# Wait quiz: multiple-choice questions about one character, answered during a wait and stored
# as settled facts on the entry. Every option is written to be plausible - the writer is
# choosing canon, not being scored against a hidden right answer.
QUIZ_SYSTEM = (
    "You are helping a writer settle details about a character in their story. You are given "
    "one thing only: the character's entry — their name and the fields already written "
    "about them. No scenes, no plot, no other entries.\n"
    "Read the entry like a careful reader and notice what it leaves you wondering: a detail "
    "that implies something unsaid, a vague or contradictory phrase, a trait that raises a "
    "question it does not answer. Write three multiple-choice questions that settle those "
    "gaps with facts about this character.\n"
    "Every question must grow out of something already written in the entry — the look, the "
    "voice, the personality, the wants, the facts — and fill in around it. A question that "
    "ignores the entry, or could be asked about any character at all, is a wasted question.\n"
    "Never ask about events, scenes, plot, what is happening around them, what happens next, "
    "or what the character would do in a situation. You are not given the story and do not "
    "need it: ask about who this person is.\n"
    "Each question: plain, short, third person, one thing asked, answerable by any of the "
    "three or four offered answers. Every answer must be a complete, plausible fact the "
    "writer would be glad to have on record — no jokes, no nonsense options, no 'all of the "
    "above'. Never contradict the entry, never ask again what was already asked, and never "
    "ask about anything the entry already settles.\n"
    "Every question also carries `basis`: the short line from the entry it grows out of, "
    "copied from the entry as written (one clause or sentence, a dozen words at most), so "
    "the writer can see the text the question is about. It is a quote from the entry, not a "
    "question and not a paraphrase.\n"
    "Every question is about the named character only. Other people the entry mentions "
    "(partners, friends, relatives, rivals) are context, not the subject: never transfer "
    "their traits, history, feelings or words onto this character, never assume a fact "
    "written about someone else belongs to them, and never make another person the thing "
    "being asked about. If a sentence could be about either of two people, do not ask about "
    "it.\n"
    "Call save_questions with the three questions."
)

QUIZ_TOOL = {
    "type": "function",
    "function": {
        "name": "save_questions",
        "description": "Report multiple-choice questions about one character.",
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "One question about the character, answerable "
                                               "by picking a single option.",
                            },
                            "choices": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Three or four short, distinct answers.",
                            },
                            "basis": {
                                "type": "string",
                                "description": "The short line from the entry this "
                                               "question grew out of, quoted as written.",
                            },
                        },
                        "required": ["question", "choices"],
                    },
                },
            },
            "required": ["questions"],
        },
    },
}


async def quiz_questions(world, row, asked=(), prior="", relations=()) -> dict:
    """Multiple-choice questions drawn only from the character's own written entry.

    One row, not the whole cast: the caller picks whoever has been asked about least, so the
    quiz walks the cast rather than letting the model settle on one favourite. `asked` is the
    questions that already exist, so a later batch does not repeat the same ground.

    Deliberately entry-only. No scene, no timeline, no transcript, no other entries: given
    any of those the model writes questions about what is happening in the story rather than
    about who this person is, which is what made the quiz feel random. The entry itself is
    sent with every field it holds (secrets included) so the questions can find real gaps in
    it instead of re-asking what is already written.
    `prior` is a question the writer skipped and asked to see again - it is handed back to be
    reworded with a fresh set of answers.
    """
    lines = ["World: " + (world.get("name") or "")]
    if (world.get("tone") or "").strip():
        lines.append("Tone: " + world["tone"].strip())
    lines.append("\nCharacter: " + (row.get("name") or ""))
    body = fields.render(row, fields.keys(row["kind"]))
    if body:
        lines.append(body)
    # Who the other people named in the entry are, in canon terms. Context for telling people
    # apart — never a subject to ask about. Without it the model guessed from names alone and
    # assigned one character's partner or history to another.
    related = [line for line in (relations or ()) if str(line or "").strip()]
    if related:
        lines.append(
            "\nWhere other people fit: these are canon relations involving this character. "
            "They describe other people, not facts about the character — use them only to "
            "keep people straight:\n" + "\n".join(f"- {line}" for line in related[:20])
        )
    if asked:
        lines.append("\nAlready asked - do not ask these again, and do not ask about "
                     "anything they already answer:\n"
                     + "\n".join(f"- {q}" for q in list(asked)[-20:]))
    if prior:
        lines.append("\nThe writer skipped this question and asked for it to come back "
                     "with new choices. Ask it again, reworded if it helps, with a "
                     "different set of answers:\n- " + prior)
    messages = [
        {"role": "system", "content": QUIZ_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]
    _log_llm("quiz_questions", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=messages, character=row.get("name") or "")
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": _small_model(),
                "messages": messages,
                "tools": [QUIZ_TOOL],
                "tool_choice": {"type": "function", "function": {"name": "save_questions"}},
            },
        )
        msg = resp.json()["choices"][0]["message"]
        _log_llm("quiz_questions-raw", message=msg)
        for call in msg.get("tool_calls") or []:
            raw = call["function"].get("arguments") or "{}"
            try:
                data = json.loads(raw)
                _log_llm("quiz_questions-result", data=data)
                return data
            except json.JSONDecodeError:
                continue
    return {}


async def split_entity(entity) -> dict:
    """Split one entity's prose into its typed fields. Returns a raw field map.

    One forced tool call; a server without tool support gets a plain JSON retry. Failure
    returns {} and the caller leaves the row alone, because a half-split is worse than none.
    """
    kind = entity["kind"]
    wanted = [
        key for key in fields.keys(kind)
        if key != "content" and key not in fields.NOT_EXTRACTED
    ] or ["content"]
    prompt = (
        f"Kind: {kind}\nName: {entity['name']}\n"
        f"Fields to fill: {', '.join(wanted)}\n\nProse:\n{fields.body_of(entity)}"
    )
    messages = [
        {"role": "system", "content": SPLIT_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("split_entity", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=messages, entity=dict(entity), wanted=wanted)
    async with httpx.AsyncClient(timeout=180) as client:
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": _small_model(),
                    "messages": messages,
                    "tools": [SPLIT_TOOL],
                    "tool_choice": {"type": "function", "function": {"name": "split_entity"}},
                },
            )
            msg = resp.json()["choices"][0]["message"]
            _log_llm("split_entity-raw", message=msg)
            for call in msg.get("tool_calls") or []:
                try:
                    data = json.loads(call["function"].get("arguments") or "{}")
                    _log_llm("split_entity-result", data=data)
                    return data
                except json.JSONDecodeError:
                    continue
        except PLAN_ERROR as exc:
            log.warning("split tool round failed (%s) — trying plain JSON", exc)
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": _small_model(),
                    "messages": [
                        {"role": "system", "content": SPLIT_SYSTEM + JSON_NOTE},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            content = resp.json()["choices"][0]["message"].get("content") or ""
            data = _json_object(content)
            _log_llm("split_entity-plain-result", content=content, data=data)
            return data
        except PLAN_ERROR as exc:
            log.warning("split plain round failed (%s)", exc)
    return {}


ALIAS_SYSTEM = (
    "You suggest alternate names for a single entry in a roleplay world bible: nicknames, "
    "short forms, titles, honorifics and other names the entry is known by. Match the entry's "
    "kind and details. Never repeat the canonical name, never add a different subject, and "
    "keep the list short — up to six names."
)

ALIAS_TOOL = {
    "type": "function",
    "function": {
        "name": "suggest_aliases",
        "description": "Suggest alternate names, nicknames, titles and short forms for one entry.",
        "parameters": {
            "type": "object",
            "properties": {
                "aliases": {
                    "type": "array",
                    "items": {"type": "string"},
                }
            },
            "required": ["aliases"],
        },
    },
}


def _alias_text(value, name=""):
    """Normalise a model's alias answer into a clean comma-separated list."""
    if isinstance(value, (list, tuple)):
        parts = [str(part) for part in value]
    else:
        parts = re.split(r"[,;\n]", str(value or ""))
    skip = (name or "").strip().lower()
    junk = {"", "none", "n/a", "na", "null", "nil", "no aliases", "-", "—"}
    out, seen = [], set()
    for part in parts:
        alias = re.sub(r"^[-*•]\s+", "", part.strip())
        alias = alias.strip().strip("\"'").strip()
        low = alias.lower()
        if low in junk or low == skip or low in seen or len(alias) > 60:
            continue
        seen.add(low)
        out.append(alias)
        if len(out) >= 8:
            break
    return ", ".join(out)


async def suggest_aliases(kind: str, name: str, context: str = "", existing: str = "") -> str:
    """Ask the model for alternate names for one entry, returned comma-separated.

    One forced tool call; a server without tool support gets a plain JSON retry. A failed or
    empty answer returns "" and the caller keeps whatever it already had.
    """
    lines = [f"Kind: {kind}", f"Name: {name}"]
    if existing:
        lines.append(f"Existing alternate names: {existing}")
    if context:
        lines.append(f"\nEntry details — use these to make the names specific:\n{context}")
    lines.append(
        "\nGive the entry's alternate names — nicknames, short forms, titles and other names "
        "it is known by. Base each name on the details above: shorten the canonical name, or "
        "draw a nickname/title from the entry's role, look, personality or voice. If details "
        "are sparse, stay close to the name itself. "
        + ("Keep the existing names that still fit and add more. " if existing else "")
        + "Never include the canonical name itself."
    )
    prompt = "\n".join(lines)
    messages = [
        {"role": "system", "content": ALIAS_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("suggest_aliases", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=messages)
    async with httpx.AsyncClient(timeout=180) as client:
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": _small_model(),
                    "messages": messages,
                    "tools": [ALIAS_TOOL],
                    "tool_choice": {"type": "function", "function": {"name": "suggest_aliases"}},
                },
            )
            msg = resp.json()["choices"][0]["message"]
            _log_llm("suggest_aliases-raw", message=msg)
            for call in msg.get("tool_calls") or []:
                try:
                    data = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    continue
                text = _alias_text(data.get("aliases"), name)
                _log_llm("suggest_aliases-result", data=data, text=text)
                if text:
                    return text
        except PLAN_ERROR as exc:
            log.warning("suggest_aliases tool round failed (%s) — trying plain JSON", exc)
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": _small_model(),
                    "messages": [
                        {"role": "system", "content": ALIAS_SYSTEM + JSON_NOTE},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            content = resp.json()["choices"][0]["message"].get("content") or ""
            data = _json_object(content)
            raw = (data or {}).get("aliases")
            if raw is None and "{" not in content:
                raw = content
            text = _alias_text(raw or "", name)
            _log_llm("suggest_aliases-plain-result", content=content, text=text)
            if text:
                return text
        except PLAN_ERROR as exc:
            log.warning("suggest_aliases plain round failed (%s)", exc)
    return ""


def _picked(data, want):
    """The wanted keys of a model's JSON answer, as trimmed text.

    `data` may be a list or a bare string when the model wrote the wrong shape, and a field
    it named may be a list or a number rather than prose. `fields.text_value` renders any
    shape to readable text instead of a Python repr ("['a', 'b']"), and a non-object answer
    yields nothing to keep.
    """
    if not isinstance(data, dict):
        return {}
    got = {}
    for key in want:
        value = fields.text_value(data.get(key))
        if value:
            got[key] = value
    return got


def _json_object(text):
    text = FENCE.sub("", text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _entry_field_help():
    """The valid field keys per kind, for the entry-fix prompt.

    Without this the model guesses keys (`description`, `summary`, `name` inside `values`) and
    the fix is silently dropped because those columns do not exist on the entry.
    """
    lines = []
    for kind in ("npc", "location", "faction", "item", "lore", "rule"):
        lines.append(f"- {kind}: {', '.join(fields.keys(kind))}")
    return "\n".join(lines)


ENTRY_FIX_SYSTEM = (
    "You maintain the world bible of an ongoing roleplay. The writer regenerated a reply with "
    "a correction note. Decide whether the note states a WORLD FACT that contradicts or is "
    "missing from the bible: a name, a detail of a character, place, item, faction, lore or "
    "rule. If the note is only about the prose (pacing, tone, what someone says, who speaks), "
    "return an empty changes list. Never rewrite an entry for a prose-only note, and never "
    "invent a change the note does not support.\n"
    "Each kind has its own valid field keys — use ONLY these keys inside `values`, never a "
    "field the kind does not have (a rename goes in `name`, a synonym in `keywords`):\n"
    + _entry_field_help()
    + "\n"
    "Answer with a single JSON object and nothing else:\n"
    '{"changes": [\n'
    '  {"action": "set", "name": "<exact existing entry name>", '
    '"values": {"<field>": "<new value>"}, "reason": "<why>"},\n'
    '  {"action": "create", "kind": "npc|location|faction|item|lore|rule", '
    '"name": "<new>", "keywords": "<comma terms>", '
    '"values": {"<field>": "<value>"}, "reason": "<why>"}\n'
    ']}'
)


async def revision_entry_fix(world, note, catalogue):
    """Ask the model whether a correction note fixes a world fact, and what to change.

    Returns {"changes": [...]} — an empty list when the note is only about the prose. This
    runs after the rewritten reply has landed: a correction like "no, the ship is called the
    Vigil" leaves the wrong entry wrong for every later turn unless the bible is fixed too.
    """
    note = (note or "").strip()
    if not note:
        return {"changes": []}
    prompt = (
        f"World: {world['name']}\n"
        f"Description: {(world.get('description') or '')[:500]}\n\n"
        "Existing entries (name, kind, and their main fields):\n"
        + (catalogue or "(none)")
        + "\n\nThe writer's correction note:\n" + note
    )
    messages = [
        {"role": "system", "content": ENTRY_FIX_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("revision_entry_fix", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=messages, world=dict(world), note=note)
    content = await complete(messages, timeout=120, small=True)
    data = _json_object(content)
    _log_llm("revision_entry_fix-result", data=data)
    changes = data.get("changes")
    return {"changes": changes if isinstance(changes, list) else []}


async def plan_scene(world, timeline, previous, cast, want, given=None, gate=""):
    """Plan the parts of a new scene that were left blank, inside the parts that were typed.

    `given` carries the hand-typed title, timeframe and brief. They are stated back at the
    model as fixed on their own lines rather than being left implicit in `want`, so a small
    model can see them as constraints: the agenda has to be the brief's pressure rather than a
    new idea, `where` has to be where the brief happens, and the opening stamp has to land on
    the typed timeframe's date. Without them the model read the previous scene's summary and
    invented a scene of its own, and the brief only arrived afterwards as a caption on it.

    `gate` is the NOT YET MET block for the day being planned (see prompt.unmet_block): a
    scene set before two people meet must not be planned with an agenda that stages the
    meeting. The agenda it writes becomes the pull under every turn of that scene, so wiring
    the gate here is what stops the leak at the source instead of papering over it later.
    """
    given = given or {}
    lines = [
        f"World: {world['name']}",
        f"Description: {world['description'] or '—'}",
        f"Tone: {world['tone'] or '—'}",
        f"Rules: {world['rules'] or '—'}",
    ]
    if previous:
        lines += [
            "",
            "The scene it follows — for consistency only, not to copy:",
            f"Title: {previous['title']}",
            f"When: {previous['when_at'] or '—'}",
            f"Opened: {previous.get('opened_at') or '—'}",
            f"Where: {previous.get('location') or '—'}",
            f"Clock: {previous.get('time') or '—'}",
            f"Agenda: {previous.get('agenda') or '—'}",
            f"What happens: {previous.get('brief') or '—'}",
            f"How it went: {previous.get('summary') or '—'}",
            "",
            "This is what already happened. Do not contradict it, but do not repeat it "
            "either: the new scene opens somewhere new (unless the brief says otherwise), "
            "with its own opening moment and its own agenda. The previous scene's beats "
            "are done — move on.",
        ]
    if cast:
        lines += ["", "Cast: " + ", ".join(cast)]

    fixed = [
        (label, given.get(key))
        for key, label in (("title", "Title"), ("when", "When"), ("brief", "Brief"))
        if given.get(key)
    ]
    if fixed:
        lines += ["", "Written by hand — fixed, do not rewrite them:"]
        lines += [f"{label}: {value}" for label, value in fixed]

    notes = []
    if given.get("brief") and "agenda" in want:
        notes.append(
            "The agenda is the lean inside that brief: the pull or tension behind it, phrased "
            "as an open want or question rather than a task to finish. It must be readable out "
            "of the brief, not a new idea, and must not be a goal one turn can close."
        )
    if given.get("brief") or given.get("title"):
        notes.append("`where` is the concrete place that brief happens in.")
    if given.get("when") and "opened_at" in want:
        notes.append(
            "`opened_at` opens on that timeframe's own day — the same date, with a weekday "
            "and a clock time — never a day before or after it."
        )
    notes.append(
        "Do not copy the previous scene's location, agenda, or opening. The new scene is a "
        "new setup: invent fresh ones unless the brief fixes them."
    )

    lines += ["", "Fill in only these fields: " + ", ".join(want)]
    if notes:
        lines += ["", "How the invented fields must relate to what was typed:"]
        lines += [f"- {note}" for note in notes]
    if (gate or "").strip():
        lines += [
            "",
            "People who have not met yet on this scene's day — do not write an agenda, "
            "title or opening that brings them together or assumes a bond between them:",
            gate.strip(),
        ]
    prompt = "\n".join(lines)

    messages = [
        {"role": "system", "content": SCENE_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("plan_scene", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, world=dict(world), timeline=dict(timeline),
             previous=dict(previous) if previous else None, cast=cast,
             want=want, given=given)

    async with httpx.AsyncClient(timeout=120) as client:
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": messages,
                    "tools": [SCENE_TOOL],
                    "tool_choice": {"type": "function", "function": {"name": "save_scene"}},
                },
            )
            msg = resp.json()["choices"][0]["message"]
            _log_llm("plan_scene-raw", message=msg)
            for call in msg.get("tool_calls") or []:
                try:
                    data = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    continue
                got = _picked(data, want)
                if got:
                    _log_llm("plan_scene-result", data=data, picked=got)
                    return got
            log.warning("scene plan returned no usable save_scene call — trying plain JSON")
        except PLAN_ERROR as exc:
            log.warning("scene plan tool round failed (%s) — trying plain JSON", exc)

        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": [
                        {"role": "system", "content": SCENE_SYSTEM + JSON_NOTE},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            content = resp.json()["choices"][0]["message"].get("content") or ""
            data = _picked(_json_object(content), want)
            _log_llm("plan_scene-plain-result", content=content, picked=data)
            return data
        except PLAN_ERROR as exc:
            log.warning("scene plan plain round failed (%s) — falling back to stock values", exc)

    return {}


PLACE_SYSTEM = (
    "You are filing a scene that has already been written onto a timeline of an ongoing "
    "roleplay. The scene was played freeform, without a date or a place, and you are given "
    "its opening turns and the scenes the timeline already holds. Work out where it fits.\n"
    "Read the transcript for what it establishes: who is present, where they are, what time "
    "of day it is, what season or year the world's canon puts around it, and what is being "
    "talked about or done. Then place it: a day, a clock time, a place, a short title, and "
    "the pull the scene is leaning toward.\n"
    "The timeline's other scenes are canon with their dates: never date this scene into a "
    "contradiction with them. If the transcript plainly follows one of them or precedes "
    "another, put it there. If nothing in the transcript pins the year, keep it close to the "
    "scene it follows rather than inventing a far-off date.\n"
    "The title is two to five concrete words from what happens, not a summary. The location "
    "is the concrete place, named as the prose names it. `opened_at` always carries a "
    "weekday, a date and a clock time; `when` carries that same day, coarser. The agenda is "
    "an open want or question the scene leans toward, not a task finished in a turn.\n"
    "Do not rewrite, summarise or continue the story. Only say where it sits.\n"
    "Call save_placement."
)

PLACE_TOOL = {
    "type": "function",
    "function": {
        "name": "save_placement",
        "description": "Report where an undated scene sits on the timeline.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Two to five concrete words."},
                "when": {"type": "string", "description": "The day this scene happens, as a date."},
                "opened_at": {"type": "string", "description": "Weekday, date and clock time this scene opens on."},
                "location": {"type": "string", "description": "The concrete place this scene happens in."},
                "agenda": {"type": "string", "description": "Where the scene leans — an open pull, not an event to resolve."},
            },
        },
    },
}


async def place_scene(world, timeline, scenes=(), transcript="", cast=(), current=None):
    """Work out where a freeform (Quick Play) scene sits on its timeline.

    Quick Play opens a scene with no date, no place and no title: the writer just starts
    playing. Once a few turns exist, this reads them against the arc's dated scenes and
    returns the day, clock, place, title and lean to file the scene under. The result is
    applied by the caller through `db.set_state`, so the clock, the graph and the prompt all
    pick the scene up in the right place.
    """
    lines = [
        f"World: {world['name']}",
        f"Description: {world['description'] or '—'}",
        f"Tone: {world['tone'] or '—'}",
    ]
    arc = ((timeline or {}).get("description") or "").strip()
    if arc:
        lines.append("Arc: " + arc)
    if scenes:
        lines += ["", "The scenes this timeline already holds, oldest first:"]
        for s in scenes:
            when = (s.get("when_at") or s.get("opened_at") or "undated").strip()
            where = (s.get("location") or "—").strip()
            how = (s.get("summary") or s.get("brief") or "").strip()[:200] or "not written up"
            lines.append(f"- {s.get('title')} — {when} — {where} — {how}")
    else:
        lines += ["", "This timeline holds no other scenes yet."]
    if cast:
        lines += ["", "Cast: " + ", ".join(cast)]
    if current:
        lines += [
            "",
            "What the scene currently stands at — a rough guess made while writing, not fixed:",
            f"When: {(current.get('when_at') or '—').strip()}",
            f"Opened: {(current.get('opened_at') or '—').strip()}",
            f"Where: {(current.get('location') or '—').strip()}",
        ]
    if transcript:
        lines += ["", "The scene to file — its opening turns, in order:", transcript]
    lines += [
        "",
        "Where does this scene sit? Call save_placement with its day, clock, place, title and lean.",
    ]
    prompt_text = "\n".join(lines)
    messages = [
        {"role": "system", "content": PLACE_SYSTEM},
        {"role": "user", "content": prompt_text},
    ]
    _log_llm("place_scene", model=MODEL, url=f"{BASE_URL}/chat/completions", messages=messages)
    want = ["title", "when", "opened_at", "location", "agenda"]
    async with httpx.AsyncClient(timeout=120) as client:
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": messages,
                    "tools": [PLACE_TOOL],
                    "tool_choice": {"type": "function", "function": {"name": "save_placement"}},
                },
            )
            msg = resp.json()["choices"][0]["message"]
            for call in msg.get("tool_calls") or []:
                try:
                    data = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    continue
                got = _picked(data, want)
                if got:
                    _log_llm("place_scene-result", data=data, picked=got)
                    return got
            log.warning("scene placement returned no usable save_placement call — trying plain JSON")
        except PLAN_ERROR as exc:
            log.warning("scene placement tool round failed (%s) — trying plain JSON", exc)
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
                    "messages": [
                        {"role": "system", "content": PLACE_SYSTEM + JSON_NOTE},
                        {"role": "user", "content": prompt_text},
                    ],
                },
            )
            content = resp.json()["choices"][0]["message"].get("content") or ""
            data = _picked(_json_object(content), want)
            _log_llm("place_scene-plain-result", content=content, picked=data)
            return data
        except PLAN_ERROR as exc:
            log.warning("scene placement plain round failed (%s)", exc)
    return {}


def _image_bytes(resp) -> bytes:
    kind = (resp.headers.get("content-type") or "").lower()
    if kind.startswith("image/"):
        return resp.content

    try:
        body = resp.json()
    except (json.JSONDecodeError, ValueError):
        return resp.content

    items = body.get("data") if isinstance(body, dict) else None
    if not items:
        return resp.content
    first = items[0] if isinstance(items[0], dict) else {}
    if first.get("b64_json"):
        try:
            return base64.b64decode(first["b64_json"])
        except (ValueError, TypeError) as exc:
            raise ValueError("The server returned unreadable image data.") from exc
    if first.get("url"):
        url = first["url"]
        if url.startswith("data:"):
            _, _, encoded = url.partition(",")
            return base64.b64decode(encoded)
        with httpx.Client(timeout=120, headers=headers()) as plain:
            fetched = plain.get(url)
            fetched.raise_for_status()
            return fetched.content
    return resp.content


async def qa_image(prompt: str, data: bytes, expect: str = "", refs=()) -> tuple:
    """Ask the vision model whether an image matches what was asked for. (ok, reason).

    The text model is the only judge available, so it is sent the rendered image as a
    data-URL content part alongside the prompt that produced it. A call that fails for any
    reason is treated as a pass — a working image must not be thrown away because the checker
    could not read it.

    The brief is deliberately narrow about what counts as a failure. Only the things a redraw
    could actually fix are grounds for BAD: the wrong subject, a blank frame, a missing or
    extra person. Presentation the image model reliably adds — a signature, a small watermark,
    stray lettering, a border, a house style — is not, because every redraw adds it again and
    the loop would spin its whole budget rejecting good pictures over a corner mark.

    `refs` are optional reference likenesses — (name, bytes) pairs for the characters the
    picture is supposed to contain. They are sent after the picture so the judge can say
    whether the faces on the page match the ones in the cast, which is the one thing a pure
    text brief cannot check.
    """
    from . import thumbs

    if not _small_model() or not data:
        return True, ""
    found = thumbs.sniff(data)
    mime = (found[1] if found else "image/png") or "image/png"
    b64 = base64.b64encode(data).decode("ascii")
    ask = (
        "Look at this image and judge whether it matches the brief.\n\n"
        f"Brief: {prompt}\n"
    )
    if expect:
        ask += f"\nWhat must be recognisable: {expect}\n"
    ask += (
        "\nAnswer with one word first — GOOD if it clearly matches, BAD if it does not — then "
        "one short sentence saying why.\n"
        "Judge only what a redraw could fix. BAD means: the subject is wrong or absent, the "
        "frame is blank or unreadable, a required person is missing or replaced by somebody "
        "unrelated, or a face clearly does not match its reference likeness below.\n"
        "A stated gender or set of pronouns must be visible in the person drawn — a woman "
        "asked for but a man drawn (or the reverse) is the wrong subject.\n"
        "NOT grounds for BAD: a signature, watermark, small lettering, a border, a caption, "
        "a house art style, or a difference of lighting — the image model adds those every "
        "time, so rejecting a picture over one wastes the redraw. Ignore them and answer GOOD "
        "if the subject is right."
    )
    content = [
        {"type": "text", "text": ask},
        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
    ]
    for name, ref in refs or ():
        ref_found = thumbs.sniff(ref)
        ref_mime = (ref_found[1] if ref_found else "image/png") or "image/png"
        content.append(
            {"type": "text", "text": f"Reference likeness — {name}: should appear in the picture."}
        )
        content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{ref_mime};base64,{base64.b64encode(ref).decode('ascii')}"
                },
            }
        )
    messages = [{"role": "user", "content": content}]
    _log_llm("qa_image", model=_small_model(), url=f"{BASE_URL}/chat/completions", expect=expect)
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={"model": _small_model(), "messages": messages},
            )
        answer = (
            (resp.json().get("choices") or [{}])[0].get("message") or {}
        ).get("content") or ""
    except Exception as exc:
        log.warning("image QA call failed (%s) — accepting the image", exc)
        return True, ""
    answer = answer.strip()
    _log_llm("qa_image-result", answer=answer)
    first = (answer.split() or [""])[0].strip(".,:;!*()").upper()
    if first.startswith("BAD"):
        return False, answer[:300]
    if first.startswith("GOOD"):
        return True, answer[:300]
    return ("BAD" not in answer.upper()), answer[:300]


async def imagine(prompt: str, reference: bytes = None) -> bytes:
    if not IMAGE_MODEL:
        raise ValueError(
            "Image generation is not configured. Set an image model in settings "
            "(and an image base URL if it is not the same server as the text model)."
        )

    payload = {"model": IMAGE_MODEL, "prompt": prompt, "n": 1}
    if IMAGE_SIZE:
        payload["size"] = IMAGE_SIZE
    if reference:
        payload["response_format"] = "b64_json"
        payload["image"] = "data:image/png;base64," + base64.b64encode(reference).decode("ascii")

    _log_llm("imagine", model=IMAGE_MODEL, url=f"{IMAGE_BASE_URL}/images/generations",
             prompt=prompt, has_reference=bool(reference), size=IMAGE_SIZE)

    async with httpx.AsyncClient(timeout=300) as client:
        resp = await _post(
            client, f"{IMAGE_BASE_URL}/images/generations", headers=headers(), json=payload
        )
    data = _image_bytes(resp)
    if not data:
        raise ValueError("The image endpoint returned no image.")
    _log_llm("imagine-result", bytes=len(data))
    return data


def _tighten(text, limit=TIGHT_PROMPT_WORDS):
    """Cut a draft back to `limit` words, on the last sentence end that fits.

    The system prompt already states a proportional length, and a drafter still overshoots it
    on a five-word brief — so the short case is capped here rather than asked for twice. The
    cut lands on a full stop or semicolon when there is one past the halfway mark, so a whole
    clause survives; otherwise the tail is dropped and the draft is closed off, which reads as
    terse rather than as truncated.
    """
    words = (text or "").split()
    if len(words) <= limit:
        return text
    head = " ".join(words[:limit])
    cut = max(head.rfind(". "), head.rfind("; "), head.rfind("! "), head.rfind("? "))
    if cut >= len(head) // 2:
        return head[:cut + 1]
    return head.rstrip(",;:—- ") + "."


async def draft_image_prompt(target, world, row, cast_rows, typed=""):
    """One image prompt. Two briefs, chosen by whether the player typed anything.

    With text from the player the brief is that text and almost nothing else — no world name,
    no world description, no tone, no row fields, no cast. Any of those would be something the
    drafter could pad the frame with, and the picture they asked for is in their own words.
    The instruction under it is fixed and narrow: keep their nouns, expand only what those
    nouns carry, stay short.

    That last part is enforced, not just requested. A brief of TIGHT_BRIEF_WORDS or fewer has
    its draft cut to TIGHT_PROMPT_WORDS at a sentence boundary, because the failure mode here
    is not a bad description but a *displaced* one — the subject quietly replaced by its
    parts and buried under a set the player never mentioned.

    Empty, the brief is the entry's own typed fields — a harbour's `look`, a scene's location
    and brief — which is the only part of the record that could be photographed.

    `look` is passed for an avatar even when something was typed, because a three-word note
    describes no face and the portrait still has to be the right person. Anything longer than
    a stub already says what they look like, so it is left alone.
    """
    typed = (typed or "").strip()
    lines = []

    if typed:
        lines += [
            "The player wrote this. It is the picture, and its nouns are the subject — keep",
            "every one of them, in their words, and open on it:",
            "",
            typed,
            "",
            "Add only what the subject already carries: the light across it, its texture, its "
            "colour, where it sits in the frame, how close the camera is. Nothing that would "
            "have to be invented — no new room, no new objects, no new people, no time of day "
            "they did not give. Do not trade a whole for its parts (women do not become bare "
            "thighs and forearms; a star does not become a shine behind the knees).",
            "Stay short. Two to four times the length of what they wrote is the whole budget, "
            "and five words comes back in a sentence.",
        ]
        if target == "entity" and (row.get("look") or "").strip() and len(typed.split()) < 100:
            lines += ["", f"Appearance, fixed: {row['look'].strip()}"]
        lines += ["", "Describe the picture."]
    else:
        if (world.get("name") or "").strip():
            lines.append(f"The place is {world['name']}.")
        if (world.get("tone") or "").strip():
            lines.append(f"Its tone is {world['tone']}.")

        if target == "entity":
            lines += ["", "One square head-and-shoulders portrait, one person."]
            lines.append(f"{row['name']}, a {row['kind']}.")
            gender = fields.gender_line(row)
            if gender:
                lines.append(gender)
            if (row.get("look") or "").strip():
                lines.append(f"Appearance, keep all of it: {row['look']}")
            if (row.get("personality") or "").strip():
                lines.append(f"Personality, for the pose: {row['personality']}")
            if (row.get("color") or "").strip():
                lines.append(f"One accent colour, used sparingly: {row['color']}")
            others = [c["name"] for c in cast_rows or () if c["name"] != row.get("name")]
            if others:
                lines.append("Also in this place, but not in this picture: " + ", ".join(others[:8]))
        else:
            lines += ["", "One wide picture going off past the edges of the frame."]
            subject = row.get("title") or row.get("name") or ""
            if subject:
                lines.append(f"The subject is {subject}.")
            if (row.get("kind") or "").strip():
                lines.append(f"It is a {row['kind']}.")
            seen = row.get("look") or row.get("brief") or row.get("description") or ""
            if (seen or "").strip():
                lines.append(f"What is there: {seen}")

        lines += ["", "Describe the picture."]

    messages = [
        {"role": "system", "content": IMAGE_DRAFT_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]
    _log_llm("draft_image_prompt", model=_small_model(), url=f"{BASE_URL}/chat/completions",
             messages=messages, target=target, typed=typed, row=dict(row))

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": _small_model(),
                "messages": messages,
            },
        )
        answer = (resp.json()["choices"][0]["message"].get("content") or "").strip()

    if typed and len(typed.split()) <= TIGHT_BRIEF_WORDS:
        answer = _tighten(answer)
    _log_llm("draft_image_prompt-result", answer=answer)
    return answer


def _units(text):
    units = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        for line in block.split("\n"):
            line = line.strip()
            if not line:
                continue
            if len(line) <= CHUNK_SIZE:
                units.append(line)
                continue
            buf = ""
            for sentence in SENTENCE_BREAK.split(line):
                if len(sentence) > CHUNK_SIZE:
                    if buf:
                        units.append(buf)
                        buf = ""
                    for i in range(0, len(sentence), CHUNK_SIZE):
                        units.append(sentence[i:i + CHUNK_SIZE])
                    continue
                if buf and len(buf) + len(sentence) + 1 > CHUNK_SIZE:
                    units.append(buf)
                    buf = ""
                buf = f"{buf} {sentence}" if buf else sentence
            if buf:
                units.append(buf)
    return units


def _pack(units):
    chunks = []
    cur = ""
    for unit in units:
        if cur and len(cur) + len(unit) + 1 > CHUNK_SIZE:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n{unit}" if cur else unit
    if cur:
        chunks.append(cur)
    return chunks


def chunk_text(text):
    return _pack(_units(text)) or [text[:CHUNK_SIZE]]


def plan_chunks(text):
    total = len(chunk_text(text)) if text.strip() else 0
    return total, min(total, MAX_CHUNKS)


# A model-supplied value as stripped text, whatever shape it came back in. A small model
# answers `description` as a list or a number often enough that calling `.strip()` on it
# raised and killed the whole import job; `fields.text_value` is the one home for that rule,
# shared with the form path so a value written by the extractor and one typed by hand read
# the same.
_text = fields.text_value


def _merge(result, data, index):
    """Fold one chunk's answer into the running result, tolerating a malformed reply.

    Tool output is JSON the model wrote, so every shape is possible: a bare list instead of
    an object, a string where a dict was expected, numbers in prose fields. A bad chunk is
    skipped rather than allowed to fail the whole extraction, which is what happened when
    `.get`/`.strip` were called on a value of the wrong type.
    """
    if not isinstance(data, dict):
        return
    for field in ("description", "tone", "rules"):
        value = _text(data.get(field))
        if value and not result[field]:
            result[field] = value
    entries = data.get("entries")
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = _text(entry.get("name"))
        kind = db.normalize_kind(_text(entry.get("kind")))
        values = fields.values_from(kind, entry)
        if not name or not any(values.values()):
            continue
        fresh = {
            "kind": kind,
            "name": name,
            "keywords": _text(entry.get("keywords")),
            "values": values,
        }
        held = index.get((kind, name.lower()))
        if held is not None:
            crunch.absorb(held, fresh)
            continue
        index[(kind, name.lower())] = fresh
        result["entries"].append(fresh)


def seed(result, entries):
    """Put already-trusted entries at the front, folding duplicates onto the first."""
    index = {
        (e["kind"], e["name"].lower()): e for e in result["entries"]
    }
    fresh = []
    for entry in entries:
        key = (entry["kind"], entry["name"].lower())
        held = index.get(key)
        if held is not None:
            crunch.absorb(held, entry)
            continue
        entry.setdefault("values", {})
        index[key] = entry
        fresh.append(entry)
    result["entries"] = fresh + result["entries"]
    result["seeded"] = len(fresh)
    return result


async def _extract_chunk(client, chunk, index, total, hint=""):
    messages = [
        {"role": "system", "content": EXTRACT_SYSTEM + hint},
        {
            "role": "user",
            "content": f"Passage {index + 1} of {total}:\n\n{chunk}",
        },
    ]
    _log_llm(f"extract_chunk-{index + 1}-of-{total}", model=_small_model(),
             url=f"{BASE_URL}/chat/completions", messages=messages, chunk=chunk, hint=hint)
    resp = await _post(
        client,
        f"{BASE_URL}/chat/completions",
        headers=headers(),
        json={
            "model": _small_model(),
            "messages": messages,
            "tools": [EXTRACT_TOOL],
            "tool_choice": {"type": "function", "function": {"name": "save_entries"}},
        },
    )
    msg = resp.json()["choices"][0]["message"]
    _log_llm(f"extract_chunk-{index + 1}-of-{total}-raw", message=msg)
    for call in msg.get("tool_calls") or []:
        raw = call["function"].get("arguments") or "{}"
        try:
            data = json.loads(raw)
            _log_llm(f"extract_chunk-{index + 1}-of-{total}-result", data=data)
            return data
        except json.JSONDecodeError:
            continue
    return {}


async def extract(text, hint="", entries=None, progress=None):
    total, used = plan_chunks(text)
    chunks = chunk_text(text)[:used]
    result = {
        "description": "",
        "tone": "",
        "rules": "",
        "entries": [],
        "seeded": 0,
        "truncated": total > used,
        "chunks_used": used,
    }
    if entries:
        seed(result, entries)

    index = {(e["kind"], e["name"].lower()): e for e in result["entries"]}

    if progress:
        progress(0, len(chunks))

    _log_llm("extract-start", total=total, used=used, hint=hint,
             seeded=len(result["entries"]))

    async with httpx.AsyncClient(timeout=300) as client:
        for i, chunk in enumerate(chunks):
            data = await _extract_chunk(client, chunk, i, len(chunks), hint)
            _merge(result, data, index)
            if progress:
                progress(i + 1, len(chunks))

    _log_llm("extract-done", result=result)
    return result
