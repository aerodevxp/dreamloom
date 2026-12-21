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
MAX_ROUNDS = 4
CHUNK_SIZE = 4000
MAX_CHUNKS = 60
RETRIES = 3
BACKOFF = 1.5
BACKOFF_CAP = 15.0

# How many times a reply may be sent back for a missing cast line before it is taken as it is.
# Each pass is a whole model call, and the common case never needs one at all — the line is
# derived in code from who the prose names — so this is the floor under a reply that names
# nobody while people are talking. One settles it; a model that cannot answer "who is in this"
# with its own text in front of it is not going to on a second try.
_RETAG_PASSES = 1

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
    global BASE_URL, API_KEY, MODEL, MAX_ROUNDS, CHUNK_SIZE, MAX_CHUNKS
    global RETRIES, BACKOFF, BACKOFF_CAP, IMAGE_BASE_URL, IMAGE_MODEL, IMAGE_SIZE

    BASE_URL = (settings.value("LLM_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
    API_KEY = settings.value("LLM_API_KEY") or "none"
    MODEL = settings.value("LLM_MODEL") or "local-model"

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


def retag_passes():
    return _number("RETAG_PASSES", _RETAG_PASSES, 0, 5)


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
                    "agenda": {"type": "string", "description": "What is currently being pursued."},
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
                "agenda": {"type": "string", "description": "What is meant to happen."},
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
    f"- {kind}: {', '.join(fields.keys(kind))}"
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
    "You keep the running notes of a roleplay. Summarise the scene in 2 to 4 sentences of "
    "plain prose: who is present, where, when, and what changed or was decided. Fold in the "
    "previous summary if one is given. No dialogue, no second person, no commentary. Every "
    "player turn arrives labelled: `Guide:` while they were steering, or a character's name "
    "while they were playing them. The label is not spoken aloud; read it as attribution for "
    "that turn only, and never carry it into the summary. A `Guide:` turn is an instruction "
    "about what should happen rather than prose — summarise what it caused, not the wording of "
    "the request."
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
    "`agenda` is what is meant to happen in it. All three are consistent with the previous "
    "scene and free to move on from it, and all three serve a handwritten brief and timeframe "
    "when there are any.\n"
    "A handwritten brief is the scene's purpose, so the agenda is that brief's own pressure: "
    "the same intention, said as a thing about to happen, not a second idea of your own. A "
    "handwritten timeframe is the scene's day, so `opened_at` carries that date — never a day "
    "before or after it, and never a different year.\n"
    "`opened_at` always carries a weekday, a date and a clock time, at or after the previous "
    "scene's clock. `when` and `opened_at` are one moment at two grains and must carry the "
    "same date and year; `when` is the coarser of the two. The agenda is the scene's pressure, "
    "not a recap. The title is two to five concrete words. The brief is one sentence naming "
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
# The cast line is asked for here for the same reason it is asked for anywhere: the beat goes
# on the page when it merges, and a beat with no line on it loses its faces. `main.run_chat`
# derives one from the prose if this call forgets, so it is the good path rather than the only
# one.
STAGE_SYSTEM = (
    "You are writing one beat of an ongoing roleplay. The player is the guide: their turn is "
    "an instruction about what should happen next, not prose, and this beat is that "
    "instruction carried out.\n"
    "Write only the beat. Do not answer it, do not comment on it, do not restate or quote it "
    "back — the reply that follows picks up from where this stops, so stop on the moment the "
    "beat has landed rather than on a resolution or a question.\n"
    "Name the people involved in the prose, so it is clear who acts and who speaks. One "
    "movement only: what happens, who moves, what is said. Two or three short paragraphs at "
    "most. If the instruction names nobody, play whoever the situation is about.\n"
    "Open with a [cast: ...] line naming everyone who speaks in the beat or is physically "
    "present in it, and nobody else. A beat with nobody in it opens with the bare word [cast]. "
    "Write in present tense and keep it consistent with the place and the moment you are given."
)

# The repair brief, and it is now a very small job: one line, at the top, naming people.
#
# It used to be a whole re-issue of the reply with a tag forced onto every quote, which is why
# it needed forbidding from rewriting and still drifted. Asking for one header line means the
# prose is never touched by design rather than by instruction, and the model has an easy
# question to answer even when it forgot the harder one.
#
# The fallbacks are stated because the failing case is a reply that names nobody in its prose —
# bare quotes with the speakers only in the model's head. "Being answered" and "the paragraph's
# subject" catch almost all of those; `[cast]` is the honest last resort rather than a guess.
REPAIR_RULES = (
    "You are giving a reply that has already been written its cast line. Change nothing else: "
    "no word of prose, no quote marks, no line breaks, no order, no formatting.\n"
    "The line is the very first thing in the reply, on its own, and names everyone who speaks "
    "in it or is physically present in it. Use a name from this cast and nothing else: {cast}. "
    "Write it exactly like this:\n\n"
    "[cast: Name, Name]\n\n"
    "A reply that is only description, with nobody named in it, carries the bare word [cast] "
    "instead. Keep anyone the reply already names against a quote — that is the speaker. Where "
    "a bare quote names nobody, the speaker is whoever the paragraph is about or whoever is "
    "plainly being answered. Do not add anyone who neither speaks nor appears.\n"
    "Answer with the whole reply and nothing else — no preamble, no fence, no commentary."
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


def _resolve(name, args, raw, lookup, state):
    if name == "set_state":
        return state(args)
    return lookup(args.get("query") or raw)


def _append_result(messages, call_id, result):
    messages.append({"role": "tool", "tool_call_id": call_id, "content": result})


def _parse(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


async def _plain_round(client, messages):
    _log_llm("plain_round", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages)
    resp = await _post(
        client, f"{BASE_URL}/chat/completions", headers=headers(),
        json={"model": MODEL, "messages": messages},
    )
    content = resp.json()["choices"][0]["message"].get("content") or ""
    _log_llm("plain_round-result", content=content)
    return content


async def _stream_once(client, messages, on_delta):
    content = ""
    calls = []
    payload = {
        "model": MODEL,
        "messages": messages,
        "tools": TOOLS,
        "tool_choice": "auto",
        "stream": True,
    }
    _log_llm("stream_once", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, tools=TOOLS)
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


async def _stream_round(client, messages, on_delta):
    attempt = 0
    written = False

    while True:
        attempt += 1

        def emit(piece):
            nonlocal written
            written = True
            on_delta(piece)

        try:
            return await _stream_once(client, messages, emit)
        except httpx.HTTPStatusError as exc:
            if written or attempt >= RETRIES:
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


async def generate(messages, lookup, state):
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
                result = _resolve(name, _parse(raw), raw, lookup, state)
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
    is genuinely on the page. `main.merge_staged` joins the two under one cast line and the
    turn's direction note is swapped for the continuation note, so the reply's job is "carry on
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
        lines.append(f"What is meant to happen: {scene['agenda'].strip()}")

    names = [c.strip() for c in cast or () if c and c.strip()]
    if names:
        lines.append("Who is here: " + ", ".join(names))

    described = []
    for row in cast_rows or ():
        body = fields.render(row, fields.prompt_keys(row["kind"])).strip()
        if body:
            described.append(f"{row['name']}: {body[:200]}")
    if described:
        lines += ["", "For describing them — do not print this as a list:"]
        lines += [f"- {item}" for item in described]

    lines += ["", "The guide's instruction:", (instruction or "").strip()]
    lines += ["", "Write the beat that instruction asks for."]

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


async def retag(messages, draft, cast, problems):
    """Send a finished reply back for the cast line it is missing, and nothing else.

    `problems` is what `speech.unattributed` found: either no cast line at all, or cast names
    who speak in the reply and were left off one. The draft goes back in front of the model as
    its own turn, so this is a repair of a text it can see rather than a second generation that
    would compete with the first — which is why `REPAIR_RULES` is about one line and not about
    a rewrite.

    The conversation up to and including the tool results is carried over as the context, so
    the repair has the same world, scene and cast in view as the reply did; the standing system
    prompt is kept and the repair rules are appended to it rather than replacing it, because
    the cast grammar lives there.

    The replacement call is plain — no tools. A second tool round here would mean the repair
    could also decide to update the scene state, and the state was already recorded.
    """
    from . import speech

    names = [c.strip() for c in cast or () if c.strip()]
    system = (messages[0].get("content") or "") if messages else ""
    rules = REPAIR_RULES.replace("{cast}", ", ".join(names) or "the cast")

    asked = []
    if speech.NO_HEADER in problems:
        asked.append("It has no [cast: ...] line at all, so add one.")
    missing = [p for p in problems if p != speech.NO_HEADER]
    if missing:
        asked.append(
            "These characters speak or appear in it and are missing from its line: "
            + ", ".join(missing) + "."
        )

    body = [{"role": "system", "content": (system + "\n\n" + rules).strip()}]
    body.extend(messages[1:])
    body.append({"role": "assistant", "content": draft})
    body.append(
        {
            "role": "user",
            "content": (
                "Give this reply its cast line. " + " ".join(asked)
                + "\n\nRewrite the whole reply exactly as it stands, with the line at the very "
                "top and the prose untouched."
            ),
        }
    )

    _log_llm("retag", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=body, draft=draft, cast=cast, problems=problems)

    async with httpx.AsyncClient(timeout=300) as client:
        content = await _plain_round(client, body)
        _log_llm("retag-result", content=content)
        return content


async def generate_stream(messages, lookup, state, on_delta):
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
                result = _resolve(name, _parse(raw), raw, lookup, state)
                _log_llm(f"generate_stream-round{round_num}-tool", name=name,
                         arguments=raw, result=result)
                _append_result(messages, call["id"], result)

        content = await _plain_round(client, messages)
        if content:
            on_delta(content)
        _log_llm("generate_stream-final-fallback", content=content)
        return content


async def summarize(title, previous, messages):
    """The scene's running summary.

    Each turn is named by its speaker where one is recorded, so a summariser is not left
    guessing which of two voices in a transcript is the player's and which is the character
    they were playing. A guide turn is stamped with nobody, so it falls back to its role —
    which is what `SUMMARY_SYSTEM` is told to read as an instruction rather than speech.
    """
    lines = "\n\n".join(
        f"{(m.get('speaker') or m.get('role') or '')}: {m.get('content') or ''}"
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
    _log_llm("summarize", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=body, title=title, previous=previous)

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": MODEL,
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
    _log_llm("propose_merges", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, catalogue=catalogue, used=used, total=total)
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": MODEL,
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
    _log_llm("propose_relations", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, cast_count=len(cast))
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": MODEL,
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


async def split_entity(entity) -> dict:
    """Split one entity's prose into its typed fields. Returns a raw field map.

    One forced tool call; a server without tool support gets a plain JSON retry. Failure
    returns {} and the caller leaves the row alone, because a half-split is worse than none.
    """
    kind = entity["kind"]
    wanted = [key for key in fields.keys(kind) if key != "content"] or ["content"]
    prompt = (
        f"Kind: {kind}\nName: {entity['name']}\n"
        f"Fields to fill: {', '.join(wanted)}\n\nProse:\n{fields.body_of(entity)}"
    )
    messages = [
        {"role": "system", "content": SPLIT_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    _log_llm("split_entity", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, entity=dict(entity), wanted=wanted)
    async with httpx.AsyncClient(timeout=180) as client:
        try:
            resp = await _post(
                client,
                f"{BASE_URL}/chat/completions",
                headers=headers(),
                json={
                    "model": MODEL,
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
                    "model": MODEL,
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


def _picked(data, want):
    if not isinstance(data, dict):
        return {}
    got = {}
    for key in want:
        value = str(data.get(key) or "").strip()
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


async def plan_scene(world, timeline, previous, cast, want, given=None):
    """Plan the parts of a new scene that were left blank, inside the parts that were typed.

    `given` carries the hand-typed title, timeframe and brief. They are stated back at the
    model as fixed on their own lines rather than being left implicit in `want`, so a small
    model can see them as constraints: the agenda has to be the brief's pressure rather than a
    new idea, `where` has to be where the brief happens, and the opening stamp has to land on
    the typed timeframe's date. Without them the model read the previous scene's summary and
    invented a scene of its own, and the brief only arrived afterwards as a caption on it.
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
            "The agenda is the pressure inside that brief, said plainly as what is meant to "
            "happen here. It must be readable out of the brief, not a new idea."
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
    _log_llm("draft_image_prompt", model=MODEL, url=f"{BASE_URL}/chat/completions",
             messages=messages, target=target, typed=typed, row=dict(row))

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await _post(
            client,
            f"{BASE_URL}/chat/completions",
            headers=headers(),
            json={
                "model": MODEL,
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


def _merge(result, data, index):
    for field in ("description", "tone", "rules"):
        value = (data.get(field) or "").strip()
        if value and not result[field]:
            result[field] = value
    for entry in data.get("entries") or []:
        name = (entry.get("name") or "").strip()
        kind = db.normalize_kind(entry.get("kind"))
        values = fields.values_from(kind, entry)
        if not name or not any(values.values()):
            continue
        fresh = {
            "kind": kind,
            "name": name,
            "keywords": (entry.get("keywords") or "").strip(),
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
    _log_llm(f"extract_chunk-{index + 1}-of-{total}", model=MODEL,
             url=f"{BASE_URL}/chat/completions", messages=messages, chunk=chunk, hint=hint)
    resp = await _post(
        client,
        f"{BASE_URL}/chat/completions",
        headers=headers(),
        json={
            "model": MODEL,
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
