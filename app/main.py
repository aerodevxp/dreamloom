import asyncio
import base64
import hmac
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import MutableHeaders

from . import cards, crunch, db, fields, llm, presets, prompt, settings, speech, thumbs
from .prompt import (
    MODE_LABELS,
    assemble,
    normalize_mode,
    opened_on,
    suggest_brief,
    suggest_opened,
    suggest_when,
)

BASE = Path(__file__).parent
BUILD = "2026-12-19-stage2"

KINDS = db.KINDS

log = logging.getLogger("uvicorn.error")

REALM = "Dreamloom"

HEX = re.compile(r"#[0-9a-fA-F]{6}")
# The picker posts channels, and that is the shape normally seen here. Hex is still read because
# the palette, the automatic colour and every row stored before the picker changed are hex — a
# shade already on a row is never rewritten just to match a new control.
RGB = re.compile(r"rgb\(\s*(\d{1,3})[\s,]+(\d{1,3})[\s,]+(\d{1,3})\s*\)", re.I)

_realm_serial = 0
_logout_at = 0.0
LOGOUT_WINDOW = 60.0

_loop = None
_tasks = set()

# Jobs flagged for Stop, and the monotonic moment they were flagged. A dict rather than a set
# because the flag can outlive the turn it names: the route writes it and the worker pops it in
# a `finally`, but a cancel that lands a hair after that pop would otherwise leave the id
# behind for the life of the process. Job ids are never reused, so a stale one is only a leak —
# `_prune_cancel` clears anything older than a turn can possibly run.
_cancel = {}

# How often a running call is asked whether it has been stopped. Short enough that Stop feels
# immediate, long enough that the check is not a spin.
CANCEL_POLL = 0.1

CANCEL_TTL = 3600.0

MAX_FILES = 200
MAX_FIELDS = 40000
MAX_CARDS = 20
MAX_IMPORT_BYTES = 24 * 1024 * 1024


def reason(exc):
    return str(exc) or exc.__class__.__name__


def _prune_cancel():
    """Drop flags older than any turn could still be running."""
    if not _cancel:
        return
    cutoff = time.monotonic() - CANCEL_TTL
    for job_id, at in list(_cancel.items()):
        if at < cutoff:
            _cancel.pop(job_id, None)


async def _race(job_id, call, partial=None):
    """Await one model call, and stop it the moment the job is flagged for Stop.

    Returns `(value, stopped)`. `partial` is read after an abort so prose the call had already
    produced is kept rather than thrown away; a call with nothing to keep passes none.

    The inner task is cancelled, not merely abandoned. A cancelled `httpx` request tears its
    connection down, and that is what actually stops the model — leaving the task to run on and
    ignoring its answer only freed the *page*, while the turn went on holding a connection and
    the scene's one chat slot (`db.pending_chat`) until the 300-second timeout expired. Because
    that slot is what every later send re-attaches to, a cancel that "did not take" was never
    just slow: it wedged the scene until the model gave up.

    A server that ignores the closed socket and generates on is not a problem: the wait has
    already ended, so it costs nothing but its own electricity from here.
    """
    task = asyncio.ensure_future(call)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL)
            if task in done:
                return task.result(), False
            if job_id in _cancel:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    # A half-read response routinely raises once its socket closes. The stop is
                    # what matters here, so the abort is allowed to end in noise.
                    log.exception("chat job %s: aborted call raised", job_id)
                return (partial() if partial else ""), True
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
        raise


def day_of_when(text):
    """The day a handwritten timeframe names, kept whole.

    `db.day_of` truncates at the first comma because it feeds a stamp that is already half
    built; a typed timeframe is often "the festival, 12 May", where both halves belong to the
    day and neither should be dropped when a stamp is re-anchored onto it.
    """
    return " ".join((text or "").split())[:80] or "today"


def back_to(back, world_id, default):
    """Where a small edit returns to: the caller's own URL, when it points inside this world.

    Renaming and removing extras can both be started from several places — a list, an arc, a
    scene, an assembly page — and only the caller knows which. Anything that does not start
    inside this world falls back rather than redirecting off-site.
    """
    return back if back.startswith(f"/worlds/{world_id}") else default


def spawn(coro):
    if _loop is None:
        raise RuntimeError("Event loop not captured — lifespan has not started.")
    future = asyncio.run_coroutine_threadsafe(coro, _loop)
    _tasks.add(future)

    def _done(f):
        _tasks.discard(f)
        try:
            f.result()
        except Exception:
            log.exception("background job crashed")

    future.add_done_callback(_done)
    return future


@asynccontextmanager
async def lifespan(app):
    global _loop
    _loop = asyncio.get_running_loop()

    try:
        db.init_db()
    except Exception:
        log.exception(
            "\n"
            "=============================================================\n"
            " Database init failed at %s — the process stays up so you\n"
            " can read this, but every request will fail until fixed.\n"
            "=============================================================",
            db.DB_PATH,
        )
    else:
        if not db.check_writable():
            log.warning("the database at %s is NOT writable — reads work, writes 500", db.DB_PATH)
        try:
            thumbs.THUMB_DIR.mkdir(parents=True, exist_ok=True)
            probe = thumbs.THUMB_DIR / ".probe"
            probe.write_bytes(b"")
            probe.unlink()
        except OSError:
            log.warning("the thumb directory at %s is not writable — uploads will 500",
                        thumbs.THUMB_DIR)

    if _loop is not None:
        try:
            llm.refresh()
            prompt.refresh()
        except Exception:
            log.exception("could not load settings — running on the environment and defaults")

    if current_password() == "changeme":
        log.warning("the password is still the default 'changeme' — change it in settings")
    if not llm.can_image():
        log.info("no image model is set — thumbnails can be uploaded but not generated")

    try:
        yield
    finally:
        pending = list(_tasks)
        if pending:
            log.info("waiting on %d background job(s) before shutdown", len(pending))
            try:
                await asyncio.wait([asyncio.wrap_future(f) for f in pending], timeout=10)
            except Exception:
                log.exception("background drain failed")


app = FastAPI(title="Dreamloom", lifespan=lifespan)
templates = Jinja2Templates(directory=str(BASE / "templates"), auto_reload=True)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
templates.env.filters["kind"] = db.normalize_kind
templates.env.filters["mode"] = lambda m: MODE_LABELS[normalize_mode(m)]
templates.env.filters["speech"] = speech.parse_message
templates.env.globals["build"] = BUILD


def current_user():
    return (settings.value("APP_USER") or "admin").strip() or "admin"


def current_password():
    return (settings.value("APP_PASSWORD") or "changeme").strip() or "changeme"


def _realm():
    return REALM if not _realm_serial else f"{REALM}-{_realm_serial}"


def _credentials(scope):
    raw = b""
    for key, value in scope["headers"]:
        if key.lower() == b"authorization":
            raw = value
            break
    if not raw:
        return None, None
    try:
        scheme, _, encoded = raw.partition(b" ")
        if scheme.lower() != b"basic":
            return None, None
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None, None
    user, sep, password = decoded.partition(":")
    if not sep:
        return None, None
    return user, password


def _matches(user, password):
    if user is None or password is None:
        return False
    user_ok = hmac.compare_digest(user.encode("utf-8"), current_user().encode("utf-8"))
    pass_ok = hmac.compare_digest(password.encode("utf-8"), current_password().encode("utf-8"))
    return user_ok and pass_ok


def _challenge_headers():
    return {
        "WWW-Authenticate": f'Basic realm="{_realm()}", charset="UTF-8"',
        "Cache-Control": "no-store",
    }


class BasicAuth:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"].startswith("/static"):
            return await self.app(scope, receive, send)

        user, password = _credentials(scope)
        if _matches(user, password):
            return await self.app(scope, receive, send)

        body = b"Authentication required.\n"
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (k.lower().encode("ascii"), v.encode("ascii"))
                    for k, v in _challenge_headers().items()
                ]
                + [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class NoCache:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"].startswith("/thumbs/") or scope["path"].startswith("/avatars"):
            return await self.app(scope, receive, send)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(BasicAuth)
app.add_middleware(NoCache)


def page(request, name, **ctx):
    return templates.TemplateResponse(request, name, ctx)


def import_page_ctx(request, world, **ctx):
    total, used = llm.plan_chunks(world["source_text"])
    return page(
        request,
        "import.html",
        world=world,
        kinds=KINDS,
        chunks_total=total,
        chunks_used=used,
        field_labels=fields.labels(),
        keys_by_kind=fields.keys_by_kind(),
        **ctx,
    )


def world_or_404(conn, world_id):
    world = db.one(conn.execute("SELECT * FROM world WHERE id = ?", (world_id,)))
    if not world:
        raise HTTPException(404)
    return world


def timeline_or_404(conn, world_id, timeline_id):
    timeline = db.one(
        conn.execute(
            "SELECT * FROM timeline WHERE id = ? AND world_id = ?", (timeline_id, world_id)
        )
    )
    if not timeline:
        raise HTTPException(404)
    return timeline


def scene_or_404(conn, timeline_id, scene_id):
    scene = db.one(
        conn.execute(
            "SELECT * FROM scene WHERE id = ? AND timeline_id = ?", (scene_id, timeline_id)
        )
    )
    if not scene:
        raise HTTPException(404)
    return scene


def message_or_404(conn, scene_id, message_id):
    message = db.one(
        conn.execute(
            "SELECT * FROM message WHERE id = ? AND scene_id = ?", (message_id, scene_id)
        )
    )
    if not message:
        raise HTTPException(404)
    return message


def entity_or_404(conn, world_id, entity_id):
    entity = db.one(
        conn.execute(
            "SELECT * FROM entity WHERE id = ? AND world_id = ?", (entity_id, world_id)
        )
    )
    if not entity:
        raise HTTPException(404)
    return entity


def job_or_404(conn, job_id):
    job = db.get_job(conn, job_id)
    if not job:
        raise HTTPException(404)
    return job


def preset_or_404(conn, preset_id):
    preset = presets.get(conn, preset_id)
    if not preset:
        raise HTTPException(404)
    return preset


def label_timeline(timeline):
    timeline["title"] = db.clean_title(timeline["title"], f"Timeline {timeline['id']}")
    return timeline


def label_scene(scene):
    scene["title"] = db.clean_title(scene["title"], f"Scene {scene.get('position', 0) + 1}")
    return scene


def _channel(value, base=10):
    try:
        number = int(value, base)
    except (TypeError, ValueError):
        return 0
    return max(0, min(255, number))


def parse_color(value):
    """Normalise a submitted colour to `rgb(r, g, b)`, or None for "no opinion".

    The picker posts three channels, so that is the shape normally seen here. A `#rrggbb` is
    still accepted and converted, because the automatic colour, the palette and every row
    written before the picker changed are hex, and a stored shade is not rewritten just to suit
    a new control.

    Anything else returns None, which the db layer already reads as *leave it alone* on update
    and *pick one for me* on insert — so a browser that submits nothing, or a hand-edited junk
    value, can never blank a colour.
    """
    text = (value or "").strip()
    match = HEX.fullmatch(text)
    if match:
        body = text[1:]
        return "rgb({}, {}, {})".format(*(_channel(body[i:i + 2], 16) for i in (0, 2, 4)))
    match = RGB.fullmatch(text)
    if match:
        return "rgb({}, {}, {})".format(*(_channel(part) for part in match.groups()))
    return None


def resolve_color(conn, world_id, value, auto):
    """The colour to store for an entry.

    `auto` takes the next free shade off the palette. Anything the picker submits is normalised
    by `parse_color` first, so one column holds one shape whatever the browser sends.
    """
    if auto:
        return db.next_color(conn, world_id)
    return parse_color(value)


def cast_font_css(conn, world_id, player=""):
    """Lowercased name → CSS family, only for the people who chose a voice.

    The key is what is stored; the family is looked up here, so the template and the streaming
    script both receive something `font-family` will accept and neither has to know the table.
    A character without a choice is absent and falls through to the transcript's default.
    """
    return {
        name: db.FONT_STACKS[key]
        for name, key in db.cast_fonts(conn, world_id, player).items()
        if key in db.FONT_STACKS
    }


def merge_staged(staged, reply, cast):
    """Join a staged opening beat onto the reply that answers it.

    A narrated turn is staged in its own call before the reply is generated, so that what gets
    answered is a beat actually on the page rather than a summary of one. Two pieces of prose
    come back from that and they are one message: the beat, then the reaction to it.

    Each carries its own cast line, so the second one would print as a literal `[cast: …]`
    mid-message if the two were simply concatenated — `speech.take_cast` only ever consumes the
    leading one. They are merged instead: the union of both lines, first spelling winning,
    written once at the top by `speech.set_cast`.

    Either half may be missing. A staging call that failed leaves only the reply, and a reply
    that produced nothing leaves only the beat — neither loses what did arrive.
    """
    staged = (staged or "").strip()
    reply = (reply or "").strip()
    if not staged:
        return reply
    if not reply:
        return staged

    names, _, left = speech.take_cast(staged)
    more, _, right = speech.take_cast(reply)
    seen = {n.lower() for n in names}
    for name in more:
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        names.append(name)

    return speech.set_cast(left.strip("\n") + "\n\n" + right.strip("\n"), names, cast)


def world_timelines(conn, world_id):
    found = db.rows(
        conn.execute(
            "SELECT t.*, (SELECT COUNT(*) FROM scene s WHERE s.timeline_id = t.id) AS scene_count, "
            "(SELECT COUNT(*) FROM message m JOIN scene s ON s.id = m.scene_id "
            " WHERE s.timeline_id = t.id) AS turn_count "
            "FROM timeline t WHERE t.world_id = ? ORDER BY t.created DESC",
            (world_id,),
        )
    )
    for t in found:
        label_timeline(t)
        t["scenes"] = db.rows(
            conn.execute(
                "SELECT s.id, s.title, s.position, s.mode, s.player, s.summary, s.brief, "
                "s.when_at, s.opened_at, s.location, s.time, s.agenda, s.agenda_ai, s.thumb, "
                "s.created, "
                "(SELECT COUNT(*) FROM message m WHERE m.scene_id = s.id) AS turn_count "
                "FROM scene s WHERE s.timeline_id = ? ORDER BY s.position, s.id",
                (t["id"],),
            )
        )
        for s in t["scenes"]:
            label_scene(s)
        t["latest_id"] = t["scenes"][-1]["id"] if t["scenes"] else None
    return found


def running_import(conn, world_id):
    return db.one(
        conn.execute(
            "SELECT * FROM job WHERE world_id = ? AND kind IN ('text', 'card') "
            "AND status = 'running' ORDER BY id DESC LIMIT 1",
            (world_id,),
        )
    )


def open_draft(conn, world_id):
    """The newest finished extraction nobody has committed yet.

    The preview lives at a job id, so it survives a refresh on its own — but only if you can
    still get to it. Without this, walking back to the world (or the nav) stranded the reviewed
    rows at a URL you had to remember.

    Newest-first alone is not enough: commit one preview, extract and abandon a second, then
    extract a third and the pointer is on the third while the second is still open. So every
    candidate is checked and a committed one is skipped rather than returned. A job drops out
    the moment `import_commit` marks it, so a stale preview never shadows a fresh one.
    """
    for job in db.done_drafts(conn, world_id):
        try:
            payload = json.loads(job["payload"] or "{}")
        except json.JSONDecodeError:
            continue
        if payload.get("committed") or not payload.get("entries"):
            continue
        return job
    return None


def make_lookup(world_id):
    """Lookup callable that opens its own connection and returns only public fields."""

    def lookup(query: str):
        like = f"%{query.strip()}%"
        with db.session() as conn:
            found = db.search(conn, world_id, like)
        if not found:
            return "No matching world entries."
        return "\n\n".join(
            f"[{e['kind']}] {e['name']}\n{fields.render(e)}" for e in found
        )

    return lookup


def make_state(scene_id):
    def apply(args):
        with db.session() as conn:
            db.set_state(
                conn,
                scene_id,
                args.get("location"),
                args.get("time"),
                args.get("agenda"),
                when_at=args.get("when"),
            )
        return "Scene state recorded."

    return apply


# ---------- thumbnails ----------


def _thumb_row(conn, target, ids, row_id=None):
    """The row a picture target names.

    `ids` is (world, timeline, scene), already validated by the route that handed it over.
    `row_id` is the row actually being written and is always the authoritative one for a scene
    or an entity. From a route the two agree, so entity and scene callers pass their id; a
    background job only carries the row id and no timeline, so it reads back by id alone rather
    than through an ids tuple it cannot fill.
    """
    if target == "world":
        return world_or_404(conn, ids[0])
    if target == "timeline":
        return timeline_or_404(conn, ids[0], ids[1])
    if target == "entity":
        return entity_or_404(conn, ids[0], row_id if row_id is not None else ids[1])
    if row_id is not None:
        scene = db.one(conn.execute("SELECT * FROM scene WHERE id = ?", (row_id,)))
        if not scene:
            raise HTTPException(404)
        return scene
    return scene_or_404(conn, ids[1], ids[2])


def _with(url, key, value):
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}{key}={quote(str(value)[:300])}"


async def _image_prompt(world, target, row, cast_rows, looks, typed):
    """The prompt an image model is actually given, from whatever the form supplied.

    A prompt the player typed is the picture, and drafting only ever expands it. The drafter
    is handed that text and nothing else — not the world's name, not its description, not the
    tone, not the cast — because anything else is something it could pad the frame with, and
    the thing they asked for is already in their own words. Whatever they chose to name is
    named there too.

    Only a genuinely finished description goes through untouched: at that length a draft could
    only paraphrase, and paraphrasing is how a detail gets lost. An empty box invents a picture
    this place could hold rather than a caption for the entry. Every drafting branch can fail,
    so the fallback chain runs drafted → typed → a suggestion built from the entry's typed
    fields: a dead text endpoint still draws something rather than failing the job.

    `looks` is passed in rather than read here: the caller already holds an open session for
    the row and the cast, and opening a second one for four strings would be silly. It is only
    used on the empty-box path — a typed prompt already says who is in it.
    """
    typed = (typed or "").strip()
    if typed and prompt.is_full(typed):
        return typed

    drafted = ""
    if llm.can_image():
        try:
            drafted = await llm.draft_image_prompt(target, world, row, cast_rows, typed)
        except Exception:
            log.exception("prompt draft failed for %s %s", target, row.get("id"))

    return drafted.strip() or typed or thumbs.suggest(target, row, world, looks)


async def _avatar_prompt(world, entity, cast_rows, typed):
    """The prompt for a character portrait.

    Same shape as `_image_prompt`, and the same rule about typing: what was written is the
    picture and the drafter gets only that. The one thing that survives unconditionally is the
    `look` line, and only while the note is still a stub — "her, angry" describes no face, so
    the entry's own appearance has to go with it verbatim, even when drafting fails and the raw
    text stands in. Past the stub the note is presumably saying what she looks like already, so
    appending `look` would only be a second opinion.

    The tail carries no labels. "Appearance:" and "Accent colour: #a78bfa" are a heading and a
    hex code — neither is visible — so the look is appended bare and the colour is dropped.
    What is left is description and one line of framing.
    """
    typed = (typed or "").strip()
    if typed and prompt.is_full(typed):
        return f"{typed}\n\nHead and shoulders, square frame, no text."

    drafted = ""
    if llm.can_image():
        try:
            drafted = await llm.draft_image_prompt("entity", world, entity, cast_rows, typed)
        except Exception:
            log.exception("avatar prompt draft failed for entity %s", entity.get("id"))

    core = drafted.strip() or typed or f"{entity['name']}, a {entity['kind']}"
    bits = [core]

    appearance = (entity.get("look") or "").strip()
    if appearance and (not typed or prompt.is_short(typed)):
        bits.append(appearance)

    bits.append("Head and shoulders, square frame, no text.")
    return "\n\n".join(bits)


async def make_thumb(world_id, target, row_id, prompt_text=""):
    """Draw and store one picture for any target.

    An avatar is drafted from a different brief than a card thumbnail, so the prompt branches
    before anything is sent — but the storage, the reference image and the job plumbing are
    shared. The world's own thumb is offered as a style reference for arcs, scenes and
    portraits alike, and never for the world itself.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        row = _thumb_row(conn, target, (world_id, row_id, row_id), row_id)
        looks = db.looks(conn, world_id)
        cast_rows = db.cast_entities(conn, world_id)

    typed = (prompt_text or "").strip()
    if target == "entity":
        prompt_text = await _avatar_prompt(world, row, cast_rows, typed)
    else:
        prompt_text = await _image_prompt(world, target, row, cast_rows, looks, typed)

    reference = thumbs.read(world["thumb"]) if target != "world" else None
    data = await llm.imagine(prompt_text, reference)
    name = thumbs.store(data)
    with db.session() as conn:
        old = db.set_thumb(conn, target, row_id, name, prompt_text)
    thumbs.drop(old)
    return name


async def run_thumb(job_id, world_id, target, row_id, next_url, prompt_text=""):
    try:
        name = await make_thumb(world_id, target, row_id, prompt_text)
    except Exception as exc:
        log.exception("thumb job %s failed (world=%s %s=%s)", job_id, world_id, target, row_id)
        db.fail_job(job_id, reason(exc))
        return
    log.info("thumb job %s drew %s for %s %s", job_id, name, target, row_id)
    db.finish_job(job_id, {"target": target, "id": row_id, "next": next_url})


async def queue_thumb(world_id, target, row_id, next_url, prompt_text=""):
    with db.session() as conn:
        running = db.pending_thumb(conn, world_id, target, row_id)
        if running:
            return running["id"], True
        job_id = db.create_job(
            conn,
            world_id,
            "thumb",
            1,
            payload={
                "target": target,
                "id": row_id,
                "next": next_url,
                "prompt": prompt_text,
            },
        )
    spawn(run_thumb(job_id, world_id, target, row_id, next_url, prompt_text))
    return job_id, False


async def _upload_thumb(target, ids, next_url, world_id, file, row_id=None):
    if file is None or not file.filename:
        return RedirectResponse(_with(next_url, "thumb_error", "No file was chosen."), 303)
    data = await file.read()
    try:
        name = await asyncio.to_thread(thumbs.store, data)
    except thumbs.ThumbError as exc:
        return RedirectResponse(_with(next_url, "thumb_error", str(exc)), 303)

    with db.session() as conn:
        row = _thumb_row(conn, target, ids, row_id)
        old = db.set_thumb(
            conn, target, row["id"], name, row.get("thumb_prompt") or row.get("avatar_prompt") or ""
        )
    thumbs.drop(old)
    return RedirectResponse(next_url, 303)


async def _generate_thumb(target, ids, next_url, world_id, prompt_text, row_id=None):
    with db.session() as conn:
        row = _thumb_row(conn, target, ids, row_id)
    job_id, running = await queue_thumb(world_id, target, row["id"], next_url, prompt_text)
    if running:
        return RedirectResponse(_with(next_url, "thumb_job", job_id), 303)
    return RedirectResponse(f"/thumbs-draft/{job_id}", 303)


def _remove_thumb(target, ids, next_url, row_id=None):
    with db.session() as conn:
        row = _thumb_row(conn, target, ids, row_id)
        old = db.set_thumb(
            conn, target, row["id"], "", row.get("thumb_prompt") or row.get("avatar_prompt") or ""
        )
    thumbs.drop(old)
    return RedirectResponse(next_url, 303)


@app.get("/thumbs/{name}")
def serve_thumb(name: str):
    target = thumbs.path(name)
    if target is None or not target.is_file():
        raise HTTPException(404)
    return FileResponse(
        target,
        media_type=thumbs.media(name),
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/avatars/{world_id}")
def serve_avatar(world_id: int, name: str = ""):
    """A character's face, resolved by name at request time.

    Name rather than entity id because that is what a rendered beat already holds: the chat
    template and the streaming script both have a speaker name and the world id, and neither
    can be relied on to carry an avatar filename. Resolving here means replacing a picture
    shows up on the next load with no context change anywhere — so this route is revalidated
    rather than cached immutably like `/thumbs`.
    """
    with db.session() as conn:
        world_or_404(conn, world_id)
        found = db.avatar_for(conn, world_id, name)

    path = thumbs.path(found) if found else None
    if path is None or not path.is_file():
        raise HTTPException(404)

    return FileResponse(
        path,
        media_type=thumbs.media(found),
        headers={"Cache-Control": "private, max-age=0, must-revalidate"},
    )


@app.get("/thumbs-draft/{job_id}")
def thumb_wait(request: Request, job_id: int):
    with db.session() as conn:
        job = job_or_404(conn, job_id)
        world = world_or_404(conn, job["world_id"])

    try:
        payload = json.loads(job["payload"] or "{}")
    except json.JSONDecodeError:
        payload = {}
    next_url = payload.get("next") or f"/worlds/{world['id']}"

    if job["kind"] != "thumb" or not payload.get("target"):
        raise HTTPException(404)

    if job["status"] == "done":
        return RedirectResponse(_with(next_url, "thumb_job", job["id"]), 303)
    if job["status"] in ("error", "cancelled"):
        return RedirectResponse(
            _with(next_url, "thumb_error", job["message"] or "The image failed."), 303
        )

    return page(request, "thumb_wait.html", world=world, job=job, next_url=next_url)


@app.post("/worlds/{world_id}/thumb")
async def upload_world_thumb(world_id: int, file: UploadFile = File(None)):
    return await _upload_thumb("world", (world_id,), f"/worlds/{world_id}", world_id, file)


@app.post("/worlds/{world_id}/thumb/generate")
async def generate_world_thumb(world_id: int, prompt: str = Form("")):
    return await _generate_thumb(
        "world", (world_id,), f"/worlds/{world_id}", world_id, prompt
    )


@app.post("/worlds/{world_id}/thumb/remove")
def remove_world_thumb(world_id: int):
    return _remove_thumb("world", (world_id,), f"/worlds/{world_id}")


@app.post("/worlds/{world_id}/timelines/{timeline_id}/thumb")
async def upload_timeline_thumb(
    world_id: int, timeline_id: int, file: UploadFile = File(None)
):
    return await _upload_thumb(
        "timeline",
        (world_id, timeline_id),
        f"/worlds/{world_id}/timelines/{timeline_id}",
        world_id,
        file,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/thumb/generate")
async def generate_timeline_thumb(
    world_id: int, timeline_id: int, prompt: str = Form("")
):
    return await _generate_thumb(
        "timeline",
        (world_id, timeline_id),
        f"/worlds/{world_id}/timelines/{timeline_id}",
        world_id,
        prompt,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/thumb/remove")
def remove_timeline_thumb(world_id: int, timeline_id: int):
    return _remove_thumb(
        "timeline", (world_id, timeline_id), f"/worlds/{world_id}/timelines/{timeline_id}"
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb")
async def upload_scene_thumb(
    world_id: int, timeline_id: int, scene_id: int, file: UploadFile = File(None)
):
    return await _upload_thumb(
        "scene",
        (world_id, timeline_id, scene_id),
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}",
        world_id,
        file,
        scene_id,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb/generate")
async def generate_scene_thumb(
    world_id: int, timeline_id: int, scene_id: int, prompt: str = Form("")
):
    return await _generate_thumb(
        "scene",
        (world_id, timeline_id, scene_id),
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}",
        world_id,
        prompt,
        scene_id,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb/remove")
def remove_scene_thumb(world_id: int, timeline_id: int, scene_id: int):
    return _remove_thumb(
        "scene",
        (world_id, timeline_id, scene_id),
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}",
        scene_id,
    )


@app.post("/worlds/{world_id}/entities/{entity_id}/avatar")
async def upload_entity_avatar(
    world_id: int, entity_id: int, file: UploadFile = File(None)
):
    return await _upload_thumb(
        "entity",
        (world_id, entity_id),
        f"/worlds/{world_id}/entities/{entity_id}",
        world_id,
        file,
        entity_id,
    )


@app.post("/worlds/{world_id}/entities/{entity_id}/avatar/generate")
async def generate_entity_avatar(
    world_id: int, entity_id: int, prompt: str = Form("")
):
    return await _generate_thumb(
        "entity",
        (world_id, entity_id),
        f"/worlds/{world_id}/entities/{entity_id}",
        world_id,
        prompt,
        entity_id,
    )


@app.post("/worlds/{world_id}/entities/{entity_id}/avatar/remove")
def remove_entity_avatar(world_id: int, entity_id: int):
    return _remove_thumb(
        "entity", (world_id, entity_id), f"/worlds/{world_id}/entities/{entity_id}", entity_id
    )


# ---------- settings ----------


@app.get("/settings/models")
async def settings_models(base: str = "", key: str = "", target: str = "text"):
    if target not in ("text", "image"):
        target = "text"
    ok, models, note = await llm.list_models(base, key, target)
    return JSONResponse({"ok": ok, "models": models, "note": note[:300]})


@app.get("/settings")
def settings_page(
    request: Request,
    saved: int = 0,
    reset: int = 0,
    probe: str = "",
    probe_ok: int = 0,
    probe_note: str = "",
    error: str = "",
):
    return page(
        request,
        "settings.html",
        groups=settings.groups(),
        saved=saved,
        reset=reset,
        probe=probe,
        probe_ok=probe_ok,
        probe_note=probe_note[:400],
        error=error[:300],
        build=BUILD,
        db_path=db.DB_PATH,
        thumb_dir=str(thumbs.THUMB_DIR),
    )


@app.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    with db.session() as conn:
        changed = settings.save(conn, form)
    llm.refresh()
    prompt.refresh()
    log.info("settings saved: %d value(s) changed", changed)
    return RedirectResponse(f"/settings?saved={changed}", status_code=303)


@app.post("/settings/reset")
def reset_settings():
    with db.session() as conn:
        count = settings.reset(conn)
    llm.refresh()
    prompt.refresh()
    log.info("settings reset: %d override(s) cleared", count)
    return RedirectResponse(f"/settings?reset={count}", status_code=303)


@app.post("/settings/test")
async def test_settings(target: str = Form("text")):
    if target == "image":
        ok, note = await llm.probe_image()
    else:
        ok, note = await llm.probe_text()
    return RedirectResponse(
        f"/settings?probe={quote(target)}&probe_ok={1 if ok else 0}"
        f"&probe_note={quote(note[:380])}",
        status_code=303,
    )


# ---------- presets ----------


@app.get("/presets")
def preset_list(request: Request, saved: int = 0, error: str = ""):
    with db.session() as conn:
        found = presets.all_of(conn)
        active = presets.default(conn)
    return page(request, "presets.html", preset=None, presets=found, active=active,
                sections=[], worlds=[], error=error, saved=saved)


@app.post("/presets")
def preset_create(name: str = Form("")):
    with db.session() as conn:
        preset_id = presets.create(conn, name, presets.BUILTIN)
    return RedirectResponse(f"/presets/{preset_id}", status_code=303)


@app.get("/presets/{preset_id}")
def preset_edit(request: Request, preset_id: int, saved: int = 0, error: str = ""):
    """The editor. One preset at a time, ordered, with its scope assignments underneath.

    Ordering is done with move buttons rather than drag alone: a drag needs JS for the only
    thing the page is for, and buttons work from the keyboard.
    """
    with db.session() as conn:
        preset = preset_or_404(conn, preset_id)
        found = presets.all_of(conn)
        active = presets.default(conn)
        rows = presets.sections(conn, preset_id)
        worlds = db.rows(conn.execute("SELECT id, name, preset_id FROM world ORDER BY name"))
    return page(request, "presets.html", preset=preset, presets=found, active=active,
                sections=rows, worlds=worlds, error=error, saved=saved)


@app.post("/presets/{preset_id}")
async def preset_save(request: Request, preset_id: int):
    """Save section text, titles, enabled flags, drops and order in one transaction."""
    form = await request.form()
    with db.session() as conn:
        preset_or_404(conn, preset_id)
        name = (form.get("name") or "").strip()
        if name:
            conn.execute(
                "UPDATE prompt_preset SET name = ?, blurb = ? WHERE id = ?",
                (name[:80], (form.get("blurb") or "").strip()[:200], preset_id),
            )
        presets.save_sections(conn, preset_id, form, form.getlist("order"))
    return RedirectResponse(f"/presets/{preset_id}?saved=1", status_code=303)


@app.post("/presets/{preset_id}/add")
async def preset_add_section(request: Request, preset_id: int):
    """Add a blank section, saving what is on the page first.

    The button shares the form, so a plain POST here would drop every edit made before it was
    clicked. Saving first makes it additive instead of destructive.
    """
    form = await request.form()
    with db.session() as conn:
        preset_or_404(conn, preset_id)
        presets.save_sections(conn, preset_id, form, form.getlist("order"))
        presets.add_section(conn, preset_id)
    return RedirectResponse(f"/presets/{preset_id}?saved=1", status_code=303)


@app.post("/presets/{preset_id}/clone")
def preset_clone(preset_id: int, name: str = Form("")):
    with db.session() as conn:
        preset_or_404(conn, preset_id)
        new_id = presets.clone(conn, preset_id, name)
    if not new_id:
        raise HTTPException(404)
    return RedirectResponse(f"/presets/{new_id}", status_code=303)


@app.post("/presets/{preset_id}/default")
def preset_default(preset_id: int):
    with db.session() as conn:
        preset_or_404(conn, preset_id)
        presets.make_default(conn, preset_id)
    return RedirectResponse(f"/presets/{preset_id}", status_code=303)


@app.post("/presets/{preset_id}/delete")
def preset_delete(preset_id: int):
    with db.session() as conn:
        preset = preset_or_404(conn, preset_id)
        if preset["is_default"]:
            return RedirectResponse(f"/presets/{preset_id}?error=default", status_code=303)
        presets.delete(conn, preset_id)
    return RedirectResponse("/presets", status_code=303)


@app.post("/presets/{preset_id}/assign/world/{world_id}")
def preset_assign_world(preset_id: int, world_id: int):
    with db.session() as conn:
        world_or_404(conn, world_id)
        presets.assign(conn, "world", world_id, preset_id or None)
    return RedirectResponse(f"/presets/{preset_id}", status_code=303)


# ---------- background work ----------


async def refresh_summary(scene_id):
    try:
        with db.session() as conn:
            scene = db.one(conn.execute("SELECT * FROM scene WHERE id = ?", (scene_id,)))
            if scene is None:
                return
            world = db.one(
                conn.execute(
                    "SELECT w.* FROM world w JOIN timeline t ON t.world_id = w.id "
                    "WHERE t.id = ?",
                    (scene["timeline_id"],),
                )
            )
            messages = db.scene_messages(conn, scene_id)
        if not messages:
            return
        summary = await llm.summarize(scene["title"], scene["summary"], messages)
        if summary:
            with db.session() as conn:
                db.set_summary(conn, scene_id, summary)
        if summary and world and not scene["thumb"] and llm.can_image():
            try:
                await make_thumb(world["id"], "scene", scene_id)
            except Exception:
                log.exception("thumb for scene %s failed — the summary stands", scene_id)
    except Exception:
        log.exception("summary failed for scene %s", scene_id)


async def summarize_if_due(scene_id):
    try:
        with db.session() as conn:
            count = db.count_messages(conn, scene_id)
        if count and count % settings.number("SUMMARY_EVERY_MESSAGES", 1, 200) == 0:
            await refresh_summary(scene_id)
    except Exception:
        log.exception("due summary failed for scene %s", scene_id)


async def run_job(job_id, text, hint="", entries=None):
    def progress(done, total):
        db.bump_job(job_id, done, total)

    try:
        drafts = await llm.extract(text, hint, entries, progress=progress)
    except Exception as exc:
        log.exception("extract job %s failed", job_id)
        db.fail_job(job_id, reason(exc))
        return

    if not drafts["entries"]:
        db.fail_job(job_id, "The model returned no entries for this text.")
        return

    db.finish_job(job_id, drafts)


def _sweep(world_id, written):
    with db.session() as conn:
        return crunch.sweep(conn, world_id, written)


async def run_cleanup(job_id, world_id, written):
    try:
        merged, dropped = await asyncio.to_thread(_sweep, world_id, set(written))
        db.finish_job(job_id, {"merged": merged, "dropped": dropped})
    except Exception as exc:
        log.exception("cleanup job %s failed (world=%s)", job_id, world_id)
        db.fail_job(job_id, reason(exc))


async def run_proposal(job_id, world_id):
    try:
        with db.session() as conn:
            found = db.entities(conn, world_id)
        catalogue, used, total = crunch.build_catalogue(found)
        if not catalogue:
            db.fail_job(job_id, "This world has no entries to compare.")
            return
        data = await llm.propose_merges(catalogue, used, total)
        groups = data.get("groups") if isinstance(data, dict) else None
        db.finish_job(job_id, {"groups": groups or [], "used": used, "total": total})
    except Exception as exc:
        log.exception("crunch job %s failed (world=%s)", job_id, world_id)
        db.fail_job(job_id, reason(exc))


async def run_relation_proposal(job_id, world_id, timeline_id=None):
    """Ask the model to infer family relationships from the cast's descriptions.

    The cast's descriptions often name relatives — "Elara's father, the old king" — and the
    model is the one thing that can read that and know the king is the parent of Elara. It
    gets the full NPC rows, proposes relationships by name, and the names are resolved back
    to entity ids here before anything is written. Duplicates are skipped, so re-running
    auto-generation on a tree that already has some relationships only adds the missing ones.
    """
    try:
        with db.session() as conn:
            cast = db.cast_entities(conn, world_id)
        if len(cast) < 2:
            db.fail_job(job_id, "Need at least two characters to propose relationships.")
            return
        data = await llm.propose_relations(cast)
        relations = data.get("relations") if isinstance(data, dict) else None
        if not relations:
            db.finish_job(job_id, {"relations": 0})
            return
        name_to_id = {c["name"].lower(): c["id"] for c in cast}
        added = 0
        with db.session() as conn:
            for rel in relations:
                parent_name = (rel.get("parent") or "").strip()
                child_name = (rel.get("child") or "").strip()
                parent_id = name_to_id.get(parent_name.lower())
                child_id = name_to_id.get(child_name.lower())
                if not parent_id or not child_id or parent_id == child_id:
                    continue
                existing = conn.execute(
                    "SELECT id FROM relation WHERE world_id = ? AND "
                    "COALESCE(timeline_id, -1) = COALESCE(?, -1) AND "
                    "parent_id = ? AND child_id = ?",
                    (world_id, timeline_id, parent_id, child_id),
                ).fetchone()
                if existing:
                    continue
                db.add_relation(
                    conn, world_id, timeline_id, parent_id, child_id,
                    rel.get("kind", "parent"), rel.get("notes", ""),
                )
                added += 1
        db.finish_job(job_id, {"relations": added})
        log.info("relation proposal job %s added %d relationship(s) (world=%s)",
                 job_id, added, world_id)
    except Exception as exc:
        log.exception("relation proposal job %s failed (world=%s)", job_id, world_id)
        db.fail_job(job_id, reason(exc))


async def run_split(job_id, entity_id):
    try:
        with db.session() as conn:
            entity = db.entity(conn, entity_id)
        if entity is None:
            db.fail_job(job_id, "The entry vanished.")
            return
        data = await llm.split_entity(entity)
        wanted = llm._picked(data, fields.keys(entity["kind"]))
        if not wanted:
            db.fail_job(job_id, "The model returned nothing usable to split.")
            return
        db.finish_job(job_id, {"values": wanted})
        log.info("split job %s produced %d field(s) for entity %s",
                 job_id, len(wanted), entity_id)
    except Exception as exc:
        log.exception("split job %s failed (entity=%s)", job_id, entity_id)
        db.fail_job(job_id, reason(exc))


async def run_scene(job_id, world_id, timeline_id, title, when, brief):
    """Plan and open a scene inside whatever the form already settled.

    Every field the form already carried is passed to the model as fixed, and the fields it is
    asked to invent are framed against them: the agenda has to be the brief's own pressure and
    the opening stamp has to land on the typed timeframe's day. Without that the model planned
    a scene purely from the previous scene's summary, and the brief arrived as a caption on a
    scene nobody had asked for.

    The same rules are enforced here rather than trusted to the model. A urlencoded form's
    `when` can be in any year the prose likes, and `db.add_scene` resolves a year disagreement
    by overwriting the *timeframe* with the opening stamp's day — so a typed timeframe is
    re-anchored onto the stamp first and the disagreement never arises.
    """
    typed_when = (when or "").strip()
    typed_brief = (brief or "").strip()
    want = ["where", "opened_at", "agenda"]
    for name, value in (("title", title), ("when", typed_when), ("brief", typed_brief)):
        if not value:
            want.append(name)
    given = {"title": (title or "").strip(), "when": typed_when, "brief": typed_brief}

    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            previous = db.current_scene(conn, timeline_id)
            cast = db.cast(conn, world_id)

        if previous is not None:
            await refresh_summary(previous["id"])

        plan = await llm.plan_scene(world, timeline, previous, cast, want, given)

        title = (title or plan.get("title") or "").strip()[:80]
        when = (typed_when or plan.get("when") or "").strip()[:80]
        brief = (typed_brief or plan.get("brief") or "").strip()[:400]
        where = (plan.get("where") or "").strip()[:120]
        opened = (plan.get("opened_at") or "").strip()[:120]
        agenda = (plan.get("agenda") or "").strip()[:200]

        # A brief the player typed already says what the scene is for, so it stands in for an
        # agenda the model declined to give — and an agenda taken from their own words is not
        # invented spoiler, so it is not blurred.
        from_model = bool(agenda)
        if not agenda and typed_brief:
            agenda = typed_brief

        if not when:
            when = suggest_when(previous["when_at"] if previous else timeline["time"])
        if not brief:
            brief = suggest_brief()
        if typed_when:
            if not opened:
                opened = opened_on(when)
            elif db.day_of(opened).lower() != day_of_when(when).lower():
                # The clock time stays the model's; the day belongs to the handwriting.
                opened = db.move_day(opened, day_of_when(when))
        elif not opened:
            opened = suggest_opened(previous["opened_at"] if previous else when)

        with db.session() as conn:
            scene = db.add_scene(
                conn,
                timeline_id,
                title or None,
                when_at=when,
                brief=brief,
                location=where or None,
                opened_at=opened,
                time=opened,
                agenda=agenda or None,
                agenda_ai=(1 if from_model else 0) if agenda else None,
            )
            db.set_state(
                conn, scene["id"], scene["location"], scene["time"], scene["agenda"],
                agenda_ai=scene["agenda_ai"],
            )
        db.set_job_scene(job_id, scene["id"])
        db.finish_job(job_id, {"scene_id": scene["id"], "timeline_id": timeline_id})
        log.info("scene job %s created scene %s on timeline %s", job_id, scene["id"], timeline_id)
    except Exception as exc:
        log.exception("scene job %s failed (world=%s timeline=%s)",
                      job_id, world_id, timeline_id)
        db.fail_job(job_id, reason(exc))


async def repair_speakers(messages, reply, cast, job_id):
    """Send a reply back for the cast line it is missing, and try again if any problem remains.

    The line is normally derived in code (`speech.normalize_reply`, called after this), so this
    only fires for the case code cannot answer: a reply with speech in it that names nobody at
    all in its prose. The people are only in the model's head, and the model is the one thing
    that can still say who they were — its own reply in front of it, asked one easy question.

    Failure at any point is swallowed: the draft as it stands is still a valid reply. A Stop
    pressed during the repair takes effect at once and the draft stands, because a repair is
    never worth holding a stopped turn open for.
    """
    for attempt in range(1, llm.retag_passes() + 1):
        problems = speech.unattributed(reply, cast)
        if not problems:
            return reply
        if job_id in _cancel:
            return reply
        log.info(
            "chat job %s: cast line problem (%d item(s)), repair pass %d", job_id,
            len(problems), attempt,
        )
        try:
            fixed, hit = await _race(job_id, llm.retag(messages, reply, cast, problems))
        except Exception:
            log.exception("retag pass %d failed for job %s — keeping the draft", attempt, job_id)
            return reply
        if hit:
            return fixed.strip() or reply
        if not fixed.strip():
            return reply
        reply = fixed

    left = speech.unattributed(reply, cast)
    if left:
        log.info("chat job %s: cast line still incomplete after repair", job_id)
    return reply


async def run_chat(job_id, world_id, timeline_id, scene_id):
    """Ask for the whole reply in one call, and write it only once it has finished.

    Nothing is streamed to the page. The turn is held as a placeholder and the whole reply
    lands in one piece, so the reader never watches a half-written paragraph grow. The job's
    message row is created empty up front so the page has something to hold the placeholder in;
    it is filled once, here, at the end.

    **Stop is a cancellation, not a dropped page.** The flag is read before the staging call,
    before the reply and after it, and every model call is raced against it by `_race` — so a
    Stop pressed mid-call cancels the request itself rather than waiting for it to finish on its
    own. The model call streams internally even though the page does not, because that is what
    leaves prose behind to keep: the delta buffer *is* the reply if the call is aborted. A
    stopped turn is therefore a short reply rather than a lost one, and only an empty one is
    dropped.

    **A narrated beat is performed first.** A player turn in narrator mode that names somebody
    and says nothing in quotes is direction — "Raph tries to say it is not a competition" — and
    the reply used to open on the room reacting to an attempt that was never written. Prompt
    wording alone was tried three times at three positions and was skipped every time. So
    `prompt.needs_staging` gates it and `llm.stage_beat` writes the beat in its own small call;
    the result is appended as an assistant turn and the reply is generated *from* it. The two
    halves are then joined under one cast line by `merge_staged`, so what is stored is the beat
    and the answer to it as a single message.

    The trigger is narrow on purpose: narrator mode, the player's turn, no quote marks, at
    least one cast name. Scenery ("the lamp gutters") names nobody and keeps its single call.
    Staging failure is absorbed — the reply runs without it and the direction note that
    `assemble` stamps on the turn carries the same instruction as prose.

    Attribution gets a second pass before the reply is stored, but only for the case code
    cannot reach: a reply with speech in it and nobody named.

    The preset is resolved here, inside the job, so a selector change between the POST and the
    turn is honoured. The world's entries are loaded ranked by importance and handed to the
    assembler, which spends the context budget on them before it spends a character on history.

    History is read with each player turn's own `speaker` so the assembler can label it. The
    scene's current player is only a fallback for rows written before the column existed.

    A point-of-view switch note (`scene.player_from`) is *not* spent here. It rides every turn
    until it is dismissed by hand on the chat page, so a turn that was stopped, retried or
    abandoned can never quietly eat a note the reader has not acknowledged — and the note
    itself stays visible at the top of the transcript for as long as it is in the prompt.

    Family relationships are loaded here and passed to the assembler, which pins them as canon
    right after the cast block. The model gets confused about who is related to whom when they
    are only implied by the prose, so they are stated on every turn: never contradict, never
    invent, never forget.

    The flag is popped in a `finally` rather than at each read, so a turn that ends in an
    exception cannot leave the scene looking permanently stopped.
    """
    message_id = None

    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            scene = scene_or_404(conn, timeline_id, scene_id)
            scenes = db.scenes(conn, timeline_id)
            cast = db.cast(conn, world_id)
            cast_rows = db.cast_entities(conn, world_id)
            entries = db.ranked_entities(conn, world_id)
            relations = db.relations_with_names(conn, world_id, timeline_id)
            preset, _scope = presets.resolve(conn, world, timeline, scene)
            sections = presets.sections(conn, preset["id"]) if preset else presets.builtin_sections()
            extras = presets.effective_extras(conn, world_id, timeline_id, scene_id)
            history = db.rows(
                conn.execute(
                    "SELECT role, content, speaker FROM message WHERE scene_id = ? ORDER BY id",
                    (scene_id,),
                )
            )
            since_state = db.turns_since_state(conn, scene_id, scene.get("state_at") or "")
            messages = assemble(
                world, timeline, scenes, scene, sections, history, cast,
                turns_since_state=since_state, extras=extras, cast_rows=cast_rows,
                entries=entries, relations=relations,
            )
            message_id = db.add_message(conn, scene_id, "assistant")

        db.set_job_message(job_id, message_id)

        lookup = make_lookup(world_id)
        state = make_state(scene_id)

        buffer = []

        def keep(piece):
            buffer.append(piece)

        reply = ""
        staged = ""
        stopped = job_id in _cancel

        if not stopped and prompt.needs_staging(scene, history, cast):
            try:
                staged, hit = await _race(
                    job_id,
                    llm.stage_beat(
                        (history[-1].get("content") or "").strip(), cast, cast_rows, scene
                    ),
                )
            except Exception:
                log.exception("staging failed for job %s — replying in one call", job_id)
                staged, hit = "", False
            stopped = stopped or hit
            staged = staged.strip()
            if staged:
                staged = speech.normalize_reply(staged, cast)
                messages.append({"role": "assistant", "content": staged})
                # The turn now leads into a written beat rather than an unwritten one, so its
                # note is swapped for the continuation note instead of stacking a second one.
                messages[-2] = {
                    "role": "user",
                    "content": prompt.without_direction(messages[-2].get("content") or "").rstrip()
                    + prompt.staging_note(cast, history),
                }
                log.info("chat job %s staged %d chars before the reply", job_id, len(staged))

        stopped = stopped or job_id in _cancel
        if not stopped:
            try:
                reply, hit = await _race(
                    job_id,
                    llm.generate_stream(messages, lookup, state, keep),
                    partial=lambda: "".join(buffer),
                )
            except Exception:
                # Prose that had already arrived is worth more than the error is, so it is kept
                # and the turn is filed as stopped instead of failed.
                if not buffer:
                    raise
                log.exception("chat job %s: the reply call failed, keeping %d chars",
                              job_id, len(buffer))
                reply, hit = "".join(buffer), True
            stopped = stopped or hit
        else:
            reply = ""

        if reply.strip() and not stopped:
            reply = await repair_speakers(messages, reply, cast, job_id)

        stopped = stopped or job_id in _cancel

        final = merge_staged(staged, reply, cast)
        if not staged:
            final = speech.normalize_reply(reply, cast)

        if stopped:
            if final.strip():
                db.set_message_content(message_id, final)
            else:
                db.drop_message(message_id)
            db.cancel_job(job_id)
            log.info("chat job %s stopped with %d chars kept", job_id, len(final))
            return

        db.set_message_content(message_id, final)
        log.info("chat job %s wrote %d chars into message %s", job_id, len(final), message_id)
    except Exception as exc:
        log.exception(
            "chat job %s failed (world=%s timeline=%s scene=%s)",
            job_id, world_id, timeline_id, scene_id,
        )
        if message_id is not None:
            try:
                with db.session() as conn:
                    row = db.one(
                        conn.execute("SELECT content FROM message WHERE id = ?", (message_id,))
                    )
                    if not ((row or {}).get("content") or "").strip():
                        db.drop_message(message_id)
            except Exception:
                log.exception("could not clear empty message %s", message_id)
        db.fail_job(job_id, reason(exc))
        return
    finally:
        # Popped here rather than at each read: a cancel that arrives while the turn is unwinding
        # would otherwise leave the flag behind, and a turn that raises would never reach a
        # discard at all.
        _cancel.pop(job_id, None)

    db.finish_job(job_id, {"scene_id": scene_id, "message_id": message_id})
    spawn(summarize_if_due(scene_id))


def start_chat(world_id, timeline_id, scene_id):
    with db.session() as conn:
        if db.pending_chat(conn, scene_id):
            return None
        job_id = db.create_job(
            conn, world_id, "chat", 1, timeline_id=timeline_id, scene_id=scene_id
        )
    spawn(run_chat(job_id, world_id, timeline_id, scene_id))
    return job_id


def resume_chat(world_id, timeline_id, scene_id):
    """Start a turn, or hand back the one already running.

    Two sends in a row are one turn: the second would only be a second assistant message
    answering half a transcript, so it re-attaches to the job that is already running and the
    page follows that instead.
    """
    job_id = start_chat(world_id, timeline_id, scene_id)
    if job_id is None:
        with db.session() as conn:
            running = db.pending_chat(conn, scene_id)
        job_id = running["id"] if running else None
    return job_id


def scene_url(world_id, timeline_id, scene_id, job_id=None):
    url = f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}"
    return f"{url}?job={job_id}" if job_id else url


@app.get("/login")
def login_alias():
    return RedirectResponse("/", status_code=303)


@app.get("/logout")
def logout(request: Request):
    global _realm_serial, _logout_at
    now = time.monotonic()

    if _logout_at and now - _logout_at < LOGOUT_WINDOW:
        _logout_at = 0.0
        return RedirectResponse("/", status_code=303)

    _realm_serial += 1
    _logout_at = now
    return templates.TemplateResponse(
        request, "logout.html", {}, status_code=401, headers=_challenge_headers()
    )


@app.get("/import")
def import_alias():
    return RedirectResponse("/worlds/import", status_code=303)


@app.get("/")
def index(request: Request):
    with db.session() as conn:
        worlds = db.rows(
            conn.execute(
                "SELECT w.*, (SELECT COUNT(*) FROM entity WHERE world_id = w.id) AS entity_count "
                "FROM world w ORDER BY w.created DESC"
            )
        )
        recent = db.rows(
            conn.execute(
                "SELECT s.*, t.title AS timeline_title, t.world_id AS world_id, "
                "w.name AS world_name FROM scene s "
                "JOIN timeline t ON t.id = s.timeline_id JOIN world w ON w.id = t.world_id "
                "WHERE EXISTS (SELECT 1 FROM message m WHERE m.scene_id = s.id) "
                "ORDER BY s.created DESC LIMIT 5"
            )
        )
    for s in recent:
        label_scene(s)
        s["timeline_title"] = db.clean_title(s["timeline_title"], f"Timeline {s['timeline_id']}")
    return page(request, "worlds.html", worlds=worlds, recent=recent, error=None)


@app.post("/worlds")
def create_world(
    name: str = Form("Untitled"),
    description: str = Form(""),
    tone: str = Form(""),
    rules: str = Form(""),
):
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO world (name, description, tone, rules) VALUES (?, ?, ?, ?)",
            (name, description, tone, rules),
        )
        world_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
            (world_id, db.clean_title(db.FIRST_TIMELINE, "Timeline1")),
        )
        timeline_id = cur.lastrowid
        scene = db.add_scene(conn, timeline_id, "Scene 1")
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene['id']}", status_code=303
    )


@app.post("/worlds/{world_id}/delete")
def delete_world(world_id: int, confirm: str = Form("")):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        typed = confirm.strip()[:120]
        if typed.casefold() != world["name"].strip().casefold():
            return RedirectResponse(
                f"/worlds/{world_id}?delete=mismatch&typed={quote(typed)}", status_code=303
            )
        doomed = [
            r["thumb"]
            for r in conn.execute(
                "SELECT thumb FROM world WHERE id = ? UNION ALL "
                "SELECT thumb FROM timeline WHERE world_id = ? UNION ALL "
                "SELECT s.thumb FROM scene s JOIN timeline t ON t.id = s.timeline_id "
                "WHERE t.world_id = ? UNION ALL "
                "SELECT avatar FROM entity WHERE world_id = ? AND avatar != ''",
                (world_id, world_id, world_id, world_id),
            ).fetchall()
            if r["thumb"]
        ]
        db.extras_for(conn, "world", world_id)
        for row in conn.execute(
            "SELECT id FROM timeline WHERE world_id = ?", (world_id,)
        ).fetchall():
            db.extras_for(conn, "timeline", row["id"])
        for row in conn.execute(
            "SELECT s.id FROM scene s JOIN timeline t ON t.id = s.timeline_id "
            "WHERE t.world_id = ?",
            (world_id,),
        ).fetchall():
            db.extras_for(conn, "scene", row["id"])
        conn.execute("DELETE FROM world WHERE id = ?", (world_id,))
    for name in doomed:
        thumbs.drop(name)
    log.info("world %s (%s) deleted, %d picture(s) removed", world_id, world["name"], len(doomed))
    return RedirectResponse("/", status_code=303)


@app.get("/worlds/import")
def import_form(request: Request):
    return page(request, "import_new.html", error=None)


def _merge(payloads):
    """Fold several built cards into the one payload a world insert needs.

    Descriptions, tones and rules are joined without repeats — two cards usually share a
    sentence or a rule, and repeating it just pads the world. Every seed entry is carried
    through in order, so the pre-filled preview still holds all of them.

    A card with no name of its own becomes `Imported card`; two of those would otherwise land
    as identically named rows, so each one is numbered. Real names are left alone even when two
    cards share one, because that collision is for the crunch page to resolve, not this fold.
    """
    def gather(key):
        seen = []
        for p in payloads:
            value = (p.get(key) or "").strip()
            if value and value not in seen:
                seen.append(value)
        return "\n\n".join(seen)

    seeds = []
    for p in payloads:
        seeds.extend(p.get("seed_entries") or [])

    placed = 0
    for seed in seeds:
        if seed.get("name") == cards.FALLBACK_NAME:
            placed += 1
            seed["name"] = f"{cards.FALLBACK_NAME} {placed}"

    return {
        "name": payloads[0]["name"],
        "description": gather("description"),
        "tone": gather("tone"),
        "rules": gather("rules"),
        "source_text": "\n\n".join(
            p["source_text"].strip() for p in payloads if (p.get("source_text") or "").strip()
        ),
        "seed_entries": seeds,
    }


@app.post("/worlds/import")
async def import_world(
    request: Request,
    name: str = Form(""),
    text: str = Form(""),
    files: list[UploadFile] = File(None),
):
    """One world from one text, one card, or a batch of cards.

    A batch is merged into a single world: the cards' fields are folded together, their text
    becomes one extraction source, and their pre-filled entries ride along to the same preview.
    Plain text in the batch is appended as extra source rather than rejected, so a lore file can
    travel with the cards it describes. A batch with no card at all falls through to the plain
    text import unchanged.

    Both caps are checked before anything is built: the file count first, then the combined
    byte size, because twenty files under the per-card 4 MB ceiling can still be a large
    payload to hold in memory at once.
    """
    picked = [f for f in (files or []) if f is not None and f.filename]
    if len(picked) > MAX_CARDS:
        return page(
            request,
            "import_new.html",
            error=f"{len(picked)} files at once is over the {MAX_CARDS}-file limit.",
        )

    payloads = [(Path(f.filename).stem, await f.read()) for f in picked]
    if text.strip():
        payloads.append(("", text.encode("utf-8", "replace")))
    payloads = [(stem, data) for stem, data in payloads if data.strip()]

    if not payloads:
        return page(request, "import_new.html", error="Nothing to import.")

    size = sum(len(data) for _, data in payloads)
    if size > MAX_IMPORT_BYTES:
        mb = (size + 1048575) // 1048576
        return page(
            request,
            "import_new.html",
            error=(
                f"That batch is about {mb} MB; the cap is "
                f"{MAX_IMPORT_BYTES // 1048576} MB. Split it into two imports."
            ),
        )

    built = []
    extra = []
    problems = []

    for stem, data in payloads:
        if not cards.looks_like_card(data):
            extra.append(data.decode("utf-8", "replace"))
            continue
        try:
            built.append(cards.build_world(cards.load(data), stem))
        except cards.CardError as exc:
            problems.append(f"{stem or 'pasted card'}: {exc}")

    if problems:
        return page(request, "import_new.html", error=" · ".join(problems)[:400])

    if not built:
        raw = "\n\n".join(extra)
        stem = Path(picked[0].filename).stem if picked else ""
        label = name.strip() or stem or "Imported world"
        with db.session() as conn:
            cur = conn.execute(
                "INSERT INTO world (name, source_text) VALUES (?, ?)", (label, raw)
            )
            world_id = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
                (world_id, db.clean_title(db.FIRST_TIMELINE, "Timeline1")),
            )
            db.add_scene(conn, cur.lastrowid, "Scene 1")
        return RedirectResponse(f"/worlds/{world_id}/import", status_code=303)

    merged = _merge(built)
    if extra:
        merged["source_text"] = "\n\n".join(
            part for part in [merged["source_text"], *extra] if part.strip()
        )

    given = name.strip()
    if given:
        label = given
    elif len(built) > 1:
        label = f"{built[0]['name']} + {len(built) - 1} more"
    else:
        label = merged["name"]
    label = label[:120] or "Imported world"

    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO world (name, description, tone, rules, source_text) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                label,
                merged["description"],
                merged["tone"],
                merged["rules"],
                merged["source_text"],
            ),
        )
        world_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
            (world_id, db.clean_title(db.FIRST_TIMELINE, "Timeline1")),
        )
        db.add_scene(conn, cur.lastrowid, "Scene 1")
        _, used = llm.plan_chunks(merged["source_text"])
        job_id = db.create_job(conn, world_id, "card", used)

    if len(built) > 1:
        log.info("merged %d cards into world %s (%s)", len(built), world_id, label)
    spawn(run_job(job_id, merged["source_text"], cards.CARD_HINT, merged["seed_entries"]))
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/worlds/{world_id}/import")
def import_page(request: Request, world_id: int):
    """The source editor, plus a pointer back to any finished preview.

    The preview is a separate URL that survives a refresh; this card is what makes it findable
    again after you have wandered off, without taking the editor away from you.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        job = running_import(conn, world_id)
        draft = open_draft(conn, world_id)
    return import_page_ctx(request, world, drafts=None, error=None, job=job, draft=draft)


@app.post("/worlds/{world_id}/import/source")
def save_source(world_id: int, text: str = Form("")):
    with db.session() as conn:
        world_or_404(conn, world_id)
        conn.execute("UPDATE world SET source_text = ? WHERE id = ?", (text, world_id))
    return RedirectResponse(f"/worlds/{world_id}/import", status_code=303)


@app.post("/worlds/{world_id}/import/extract")
async def import_extract(request: Request, world_id: int):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        source = world["source_text"]
        running = running_import(conn, world_id)

    if running:
        return RedirectResponse(f"/jobs/{running['id']}", status_code=303)
    if not source.strip():
        return import_page_ctx(request, world, drafts=None, error="Source text is empty.")

    _, used = llm.plan_chunks(source)
    with db.session() as conn:
        job_id = db.create_job(conn, world_id, "text", used)

    spawn(run_job(job_id, source))
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.get("/jobs/{job_id}")
def job_page(request: Request, job_id: int):
    with db.session() as conn:
        job = job_or_404(conn, job_id)
        world = world_or_404(conn, job["world_id"])
    return page(request, "progress.html", job=job, world=world)


@app.get("/jobs/{job_id}/status")
def job_status(job_id: int):
    with db.session() as conn:
        job = job_or_404(conn, job_id)
    return JSONResponse(
        {
            "id": job["id"],
            "kind": job["kind"],
            "status": job["status"],
            "done": job["done"],
            "total": job["total"],
            "message": job["message"],
            "message_id": job["message_id"],
            "scene_id": job["scene_id"],
            "entity_id": job["entity_id"],
            "created": job["created"],
        }
    )


@app.get("/jobs/{job_id}/stream")
async def job_stream(job_id: int, cursor: int = 0):
    async def events():
        last = ""
        while True:
            with db.session() as conn:
                job = db.get_job(conn, job_id)
                if job is None:
                    yield "event: error\ndata: " + json.dumps({"message": "Job vanished."}) + "\n\n"
                    return
                status = job["status"]
                message = job["message"]
                message_id = job["message_id"]
                cast = db.cast(conn, job["world_id"])
                text = ""
                speaker = ""
                if message_id:
                    row = db.one(
                        conn.execute(
                            "SELECT content, speaker FROM message WHERE id = ?", (message_id,)
                        )
                    )
                    text = (row or {}).get("content") or ""
                    speaker = (row or {}).get("speaker") or ""

            if text != last:
                last = text
                yield "event: segments\ndata: " + json.dumps(
                    {"segments": speech.parse_message(text, cast, speaker)}
                ) + "\n\n"

            if status in ("done", "cancelled"):
                yield "event: done\ndata: {}\n\n"
                return
            if status == "error":
                yield "event: error\ndata: " + json.dumps({"message": message}) + "\n\n"
                return

            await asyncio.sleep(0.12)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/worlds/{world_id}/import/draft/{job_id}")
def draft_page(request: Request, world_id: int, job_id: int):
    """The reviewed preview. Stable at its job id, so a refresh or a bookmark lands here again.

    A committed job still renders — the rows are worth re-reading — but the page says so, since
    committing twice writes a second copy of every entry.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        job = job_or_404(conn, job_id)

    if job["world_id"] != world_id or job["kind"] not in ("text", "card"):
        raise HTTPException(404)
    if job["status"] != "done":
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    try:
        drafts = json.loads(job["payload"] or "{}")
    except json.JSONDecodeError:
        drafts = {}
    if not drafts.get("entries"):
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    committed = bool(drafts.pop("committed", False))
    return import_page_ctx(
        request, world, drafts=drafts, error=None, draft_job=job_id, committed=committed
    )


@app.post("/worlds/{world_id}/import/commit")
async def import_commit(request: Request, world_id: int, job_id: int = Form(0)):
    """Write the reviewed entries, then hand cleanup to a job.

    Each row posts a `kind_N` and the typed columns for that row's kind. Only the kind's own
    columns are read, so a location cannot gain a personality from a stray form key.

    The originating job is marked committed in the same transaction as the writes, so the
    world's import page stops offering it the moment the rows exist.

    After the entries are written and the cleanup is queued, a family-tree generation job is
    spawned too: the cast's descriptions often name relatives, and the model is the one thing
    that can read "Elara's father, the old king" and know the king is the parent of Elara. The
    tree is built from the cast alone, so it runs as soon as the entries exist.
    """
    try:
        count = int(request.query_params.get("count", 0))
    except ValueError:
        count = 0

    try:
        form = await request.form(max_files=MAX_FILES, max_fields=MAX_FIELDS)
    except TypeError:
        form = await request.form()

    try:
        count = int(form.get("count", count))
    except ValueError:
        pass

    entries = []
    with db.session() as conn:
        world_or_404(conn, world_id)
        conn.execute(
            "UPDATE world SET description = ?, tone = ?, rules = ? WHERE id = ?",
            (
                form.get("description", ""),
                form.get("tone", ""),
                form.get("rules", ""),
                world_id,
            ),
        )
        for i in range(count):
            if form.get(f"remove_{i}"):
                continue
            name = (form.get(f"name_{i}") or "").strip()
            kind = db.normalize_kind(form.get(f"kind_{i}"))
            values = {
                key: (form.get(f"{key}_{i}") or "").strip() for key in fields.keys(kind)
            }
            if not name or not any(values.values()):
                continue
            entries.append({
                "kind": kind,
                "name": name,
                "keywords": (form.get(f"keywords_{i}") or "").strip(),
                "importance": form.get(f"importance_{i}") or "normal",
                "font": db.normalize_font(form.get(f"font_{i}")),
                "values": values,
            })
        written = set(db.add_entities(conn, world_id, entries)) if entries else set()

        if job_id and written:
            db.mark_committed(conn, job_id, world_id)

    if not written:
        return RedirectResponse(f"/worlds/{world_id}", status_code=303)

    try:
        with db.session() as conn:
            clean_id = db.create_job(conn, world_id, "cleanup", len(written))
        spawn(run_cleanup(clean_id, world_id, written))
    except Exception:
        log.exception("could not queue cleanup for world %s", world_id)
        return RedirectResponse(f"/worlds/{world_id}", status_code=303)

    # Auto-generate the family tree from the cast. The descriptions often name relatives, and
    # the model is the one thing that can read them. Runs in the background alongside the
    # cleanup; duplicates are skipped, so a cleanup that merges entities does not cost the
    # tree anything it already wrote.
    try:
        with db.session() as conn:
            rel_id = db.create_job(conn, world_id, "relations", 1)
        spawn(run_relation_proposal(rel_id, world_id))
    except Exception:
        log.exception("could not queue relation generation for world %s", world_id)

    return RedirectResponse(f"/worlds/{world_id}/cleanup/{clean_id}", status_code=303)


@app.get("/worlds/{world_id}/cleanup/{job_id}")
def cleanup_page(request: Request, world_id: int, job_id: int):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        job = job_or_404(conn, job_id)

    if job["world_id"] != world_id or job["kind"] != "cleanup":
        raise HTTPException(404)
    if job["status"] in ("done", "error"):
        return RedirectResponse(f"/worlds/{world_id}?cleanup={job_id}", status_code=303)

    return page(request, "cleanup.html", world=world, job=job)


@app.post("/worlds/{world_id}/crunch/ask")
def crunch_ask(world_id: int):
    with db.session() as conn:
        world_or_404(conn, world_id)
        total = conn.execute(
            "SELECT COUNT(*) FROM entity WHERE world_id = ?", (world_id,)
        ).fetchone()[0]
        job_id = db.create_job(conn, world_id, "crunch", total)
    spawn(run_proposal(job_id, world_id))
    return RedirectResponse(f"/worlds/{world_id}/crunch?job={job_id}", status_code=303)


@app.get("/worlds/{world_id}/crunch")
def crunch_page(request: Request, world_id: int, merged: int = 0, dropped: int = 0, job: int = 0):
    pending = None
    failure = ""
    finished = None

    with db.session() as conn:
        world = world_or_404(conn, world_id)
        found = db.entities(conn, world_id)
        proposals = crunch.groups(found)
        debris = crunch.dead(found)

        if job:
            record = db.get_job(conn, job)
            if record and record["world_id"] == world_id and record["kind"] == "crunch":
                if record["status"] == "running":
                    pending = record
                elif record["status"] == "error":
                    failure = record["message"] or "The model call failed."
                elif record["status"] == "done":
                    finished = record

    if finished is not None:
        try:
            answered = json.loads(finished["payload"] or "{}")
        except json.JSONDecodeError:
            answered = {}
        taken = {m["id"] for g in proposals for m in g["members"]}
        proposals += crunch.hydrate(answered.get("groups"), found, taken)

        if answered.get("total") and answered.get("used") < answered.get("total"):
            failure = (
                f"Only the first {answered['used']} of {answered['total']} entries were sent "
                "to the model; clean up in passes."
            )

    return page(
        request,
        "crunch.html",
        world=world,
        proposals=proposals,
        debris=debris,
        scanned=len(found),
        merged=merged,
        dropped=dropped,
        pending=pending,
        failure=failure,
        job=job if finished is not None else 0,
        field_labels=fields.labels(),
        keys_by_kind=fields.keys_by_kind(),
    )


@app.post("/worlds/{world_id}/crunch")
async def crunch_commit(request: Request, world_id: int):
    try:
        form = await request.form(max_files=MAX_FILES, max_fields=MAX_FIELDS)
    except TypeError:
        form = await request.form()

    indices = sorted({
        int(key.rsplit("_", 1)[1])
        for key in form.keys()
        if key.startswith("group_") and key.rsplit("_", 1)[1].isdigit()
    })

    mode = "union" if form.get("mode") == "union" else "longest"
    merged = 0
    dropped = 0

    with db.session() as conn:
        world_or_404(conn, world_id)

        for i in indices:
            if form.get(f"skip_{i}"):
                continue
            ids = [int(x) for x in form.getlist(f"group_{i}") if str(x).strip().isdigit()]
            if len(ids) < 2:
                continue
            try:
                keep = int(form.get(f"keep_{i}") or 0)
            except (TypeError, ValueError):
                keep = 0
            if keep not in ids:
                keep = ids[0]

            # Importance rides the merge: a group holding anything pinned stays pinned, so
            # tidying a world can never quietly demote the facts it depends on.
            held = conn.execute(
                f"SELECT importance FROM entity WHERE id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
            best = min((db.rank_importance(r["importance"]) for r in held), default=2)

            if crunch.apply(conn, keep, ids, mode):
                merged += 1
                survivor = db.entity(conn, keep)
                if survivor and db.rank_importance(survivor["importance"]) > best:
                    db.set_importance(conn, keep, db.IMPORTANCE[best])

        dead_ids = [int(x) for x in form.getlist("dead") if str(x).strip().isdigit()]
        if dead_ids:
            db.delete_entities(conn, dead_ids)
            dropped = len(dead_ids)

    log.info("crunch on world %s merged %d group(s), dropped %d entr(ies)",
             world_id, merged, dropped)
    return RedirectResponse(
        f"/worlds/{world_id}/crunch?merged={merged}&dropped={dropped}", status_code=303
    )


# ---------- entities ----------


@app.get("/worlds/{world_id}/entities/new")
def entity_new(request: Request, world_id: int, kind: str = "npc"):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
    kind = db.normalize_kind(kind)
    return page(
        request,
        "entity.html",
        world=world,
        entity=None,
        kind=kind,
        spec=fields.labels_for(kind),
        kinds=KINDS,
        importances=db.IMPORTANCE,
        palette=db.PALETTE,
        fonts=db.FONT_CHOICES,
        font_stacks=db.FONT_STACKS,
        error=None,
        saved=False,
        split=None,
        thumb_error="",
        thumb_job=0,
        avatar_ai=llm.can_image(),
    )


@app.get("/worlds/{world_id}/entities/{entity_id}")
def entity_edit(
    request: Request,
    world_id: int,
    entity_id: int,
    saved: int = 0,
    thumb_error: str = "",
    thumb_job: int = 0,
):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        split = db.pending_split(conn, entity_id)
    return page(
        request,
        "entity.html",
        world=world,
        entity=entity,
        kind=entity["kind"],
        spec=fields.labels_for(entity["kind"]),
        kinds=KINDS,
        importances=db.IMPORTANCE,
        palette=db.PALETTE,
        fonts=db.FONT_CHOICES,
        font_stacks=db.FONT_STACKS,
        error=None,
        saved=saved,
        split=split,
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        avatar_ai=llm.can_image(),
    )


@app.post("/worlds/{world_id}/entities")
async def add_entity(
    request: Request,
    world_id: int,
    kind: str = Form("npc"),
    name: str = Form(""),
    keywords: str = Form(""),
    importance: str = Form("normal"),
    color: str = Form(""),
    auto_color: str = Form(""),
    font: str = Form(""),
):
    kind = db.normalize_kind(kind)
    form = await request.form()
    values = fields.values_from(kind, form)
    name = name.strip()

    with db.session() as conn:
        world_or_404(conn, world_id)
        if not name:
            return page(
                request,
                "entity.html",
                world=world,
                entity=None,
                kind=kind,
                spec=fields.labels_for(kind),
                kinds=KINDS,
                importances=db.IMPORTANCE,
                palette=db.PALETTE,
                fonts=db.FONT_CHOICES,
                font_stacks=db.FONT_STACKS,
                error="A name is required.",
                saved=False,
                split=None,
                thumb_error="",
                thumb_job=0,
                avatar_ai=llm.can_image(),
            )
        entity_id = db.add_entity(
            conn,
            world_id,
            kind,
            name,
            keywords.strip(),
            values,
            color=resolve_color(conn, world_id, color, auto_color),
            importance=importance,
            font=font,
        )
    return RedirectResponse(f"/worlds/{world_id}/entities/{entity_id}", status_code=303)


@app.post("/worlds/{world_id}/entities/{entity_id}")
async def update_entity(
    request: Request,
    world_id: int,
    entity_id: int,
    kind: str = Form("npc"),
    keywords: str = Form(""),
    importance: str = Form("normal"),
    color: str = Form(""),
    auto_color: str = Form(""),
    font: str = Form(""),
):
    """Save an entry. The kind may change, so the row is rewritten against the *new* kind's
    columns and anything the old kind had that the new one does not is left in place.

    A rename is carried into the transcript here, inside the same transaction. Every stored
    `[char:Old]`, every `[asleep:Old]`, every cast line holding them, every player turn stamped
    `Old` and every scene still playing them resolve by name, and none of them used to follow
    the row. The case-only comparison means recasing a name still counts as a rename.
    """
    kind = db.normalize_kind(kind)
    form = await request.form()
    values = fields.values_from(kind, form)
    values["kind"] = kind
    with db.session() as conn:
        world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        old_name = (entity["name"] or "").strip()
        new_name = (values.get("name") or "").strip()
        db.update_entity(
            conn,
            entity_id,
            values,
            keywords.strip(),
            color=resolve_color(conn, world_id, color, auto_color),
            importance=importance,
            font=font,
        )
        if old_name and new_name and old_name.casefold() != new_name.casefold():
            touched = speech.rewrite_name(conn, world_id, old_name, new_name)
            log.info("entity %s renamed %r -> %r, %d message(s) retagged",
                     entity_id, old_name, new_name, touched)
    return RedirectResponse(f"/worlds/{world_id}/entities/{entity_id}?saved=1", status_code=303)


@app.post("/worlds/{world_id}/entities/{entity_id}/delete")
def delete_entity(world_id: int, entity_id: int):
    """Drop the row and retire their tags.

    The prose is not the row's to take with it: a deleted character still said what they said.
    So their beats become `[narrator]` — the words stay, the name goes — they come off every
    cast line, and any scene still playing them goes back to narrating.
    """
    with db.session() as conn:
        entity = entity_or_404(conn, world_id, entity_id)
        conn.execute("DELETE FROM entity WHERE id = ? AND world_id = ?", (entity_id, world_id))
        touched = speech.retire_name(conn, world_id, entity["name"] or "")
    thumbs.drop(entity.get("avatar") or "")
    log.info("entity %s (%s) deleted, %d message(s) retagged to narration",
             entity_id, entity["name"], touched)
    return RedirectResponse(f"/worlds/{world_id}", status_code=303)


@app.post("/worlds/{world_id}/entities/{entity_id}/split")
def split_entity(world_id: int, entity_id: int):
    """Queue the split of a body into typed fields. Never writes the entity itself."""
    with db.session() as conn:
        entity_or_404(conn, world_id, entity_id)
        running = db.pending_split(conn, entity_id)
        if running:
            return RedirectResponse(
                f"/worlds/{world_id}/entities/{entity_id}/split/{running['id']}",
                status_code=303,
            )
        job_id = db.create_job(conn, world_id, "split", 1, entity_id=entity_id)
    spawn(run_split(job_id, entity_id))
    return RedirectResponse(
        f"/worlds/{world_id}/entities/{entity_id}/split/{job_id}", status_code=303
    )


@app.get("/worlds/{world_id}/entities/{entity_id}/split/{job_id}")
def split_review(request: Request, world_id: int, entity_id: int, job_id: int):
    """The proposed split, prefilled and editable. Nothing applies until it is submitted."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        job = job_or_404(conn, job_id)

    spec = fields.labels_for(entity["kind"])
    if job["status"] in ("running", "error", "cancelled"):
        return page(request, "split.html", world=world, entity=entity, job=job,
                    values={}, spec=spec, failed=True)

    try:
        values = json.loads(job["payload"] or "{}").get("values") or {}
    except json.JSONDecodeError:
        values = {}
    return page(request, "split.html", world=world, entity=entity, job=job,
                values=values, spec=spec, failed=False)


@app.post("/worlds/{world_id}/entities/{entity_id}/split/{job_id}")
async def split_apply(
    request: Request, world_id: int, entity_id: int, job_id: int, keywords: str = Form("")
):
    """Apply one reviewed proposal.

    The job id is in the path rather than being implied, so the form can only ever write a
    proposal that was actually shown — a stale tab cannot apply a split it never rendered.
    """
    form = await request.form()
    with db.session() as conn:
        world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        job_or_404(conn, job_id)
        values = fields.values_from(entity["kind"], form)
        values["kind"] = entity["kind"]
        db.update_entity(conn, entity_id, values, keywords.strip())
    return RedirectResponse(f"/worlds/{world_id}/entities/{entity_id}?saved=1", status_code=303)


# ---------- family tree ----------


@app.get("/worlds/{world_id}/relations")
def relations_page(request: Request, world_id: int, job: int = 0, generated: int = 0,
                   error: str = ""):
    pending = None
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entities = db.cast_entities(conn, world_id)
        relations = db.relations_with_names(conn, world_id)
        tree = db.build_family_tree(relations)
        positions = db.node_positions(conn, world_id)
        if job:
            record = db.get_job(conn, job)
            if record and record["world_id"] == world_id and record["kind"] == "relations":
                if record["status"] == "running":
                    pending = record
                elif record["status"] == "error":
                    error = record["message"] or "The generation failed."
                elif record["status"] == "done":
                    try:
                        answered = json.loads(record["payload"] or "{}")
                        generated = int(answered.get("relations") or 0)
                    except json.JSONDecodeError:
                        pass
    for r in relations:
        r["kind_label"] = dict(db.RELATION_KINDS).get(r.get("kind", "parent"), r.get("kind", "parent"))
    return page(
        request,
        "relations.html",
        world=world,
        timeline=None,
        entities=entities,
        relations=relations,
        tree=tree,
        positions=positions,
        relation_kinds=db.RELATION_KINDS,
        form_action=f"/worlds/{world_id}/relations",
        pending=pending,
        generated=generated,
        error=error,
    )


@app.post("/worlds/{world_id}/relations")
def add_relation(
    world_id: int,
    parent_id: int = Form(...),
    child_id: int = Form(...),
    kind: str = Form("parent"),
    notes: str = Form(""),
):
    with db.session() as conn:
        world_or_404(conn, world_id)
        parent = entity_or_404(conn, world_id, parent_id)
        child = entity_or_404(conn, world_id, child_id)
        if parent["kind"] != "npc" or child["kind"] != "npc":
            return RedirectResponse(f"/worlds/{world_id}/relations?error=non_npc", status_code=303)
        db.add_relation(conn, world_id, None, parent_id, child_id, kind, notes)
    return RedirectResponse(f"/worlds/{world_id}/relations", status_code=303)


@app.post("/worlds/{world_id}/relations/api")
async def add_relation_api(world_id: int, request: Request):
    data = await request.json()
    with db.session() as conn:
        world_or_404(conn, world_id)
        parent = entity_or_404(conn, world_id, data["parent_id"])
        child = entity_or_404(conn, world_id, data["child_id"])
        if parent["kind"] != "npc" or child["kind"] != "npc":
            return JSONResponse({"ok": False, "error": "Only characters can be in the family tree."},
                                status_code=400)
        relation_id = db.add_relation(
            conn, world_id, None,
            data["parent_id"], data["child_id"],
            data.get("kind", "parent"), data.get("notes", ""),
        )
    return JSONResponse({"ok": True, "id": relation_id})


@app.post("/worlds/{world_id}/relations/{relation_id}/delete")
def delete_relation(world_id: int, relation_id: int):
    with db.session() as conn:
        db.delete_relation(conn, relation_id, world_id)
    return RedirectResponse(f"/worlds/{world_id}/relations", status_code=303)


@app.post("/worlds/{world_id}/relations/{relation_id}/delete/api")
def delete_relation_api(world_id: int, relation_id: int):
    with db.session() as conn:
        db.delete_relation(conn, relation_id, world_id)
    return JSONResponse({"ok": True})


@app.post("/worlds/{world_id}/relations/positions")
async def save_positions(world_id: int, request: Request):
    data = await request.json()
    with db.session() as conn:
        world_or_404(conn, world_id)
        for pos in data.get("positions", []):
            db.save_node_position(conn, world_id, None, pos["entity_id"], pos["x"], pos["y"])
    return JSONResponse({"ok": True})


@app.post("/worlds/{world_id}/relations/generate")
def generate_relations(world_id: int):
    """Ask the model to infer family relationships from the cast's descriptions."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        cast = db.cast_entities(conn, world_id)
        if len(cast) < 2:
            return RedirectResponse(f"/worlds/{world_id}/relations?error=no_cast", status_code=303)
        job_id = db.create_job(conn, world_id, "relations", 1)
    spawn(run_relation_proposal(job_id, world_id))
    return RedirectResponse(f"/worlds/{world_id}/relations?job={job_id}", status_code=303)


@app.get("/worlds/{world_id}/timelines/{timeline_id}/relations")
def timeline_relations_page(request: Request, world_id: int, timeline_id: int, job: int = 0,
                             generated: int = 0, error: str = ""):
    pending = None
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        entities = db.cast_entities(conn, world_id)
        relations = db.relations_with_names(conn, world_id, timeline_id)
        tree = db.build_family_tree(relations)
        positions = db.node_positions(conn, world_id, timeline_id)
        if job:
            record = db.get_job(conn, job)
            if record and record["world_id"] == world_id and record["kind"] == "relations":
                if record["status"] == "running":
                    pending = record
                elif record["status"] == "error":
                    error = record["message"] or "The generation failed."
                elif record["status"] == "done":
                    try:
                        answered = json.loads(record["payload"] or "{}")
                        generated = int(answered.get("relations") or 0)
                    except json.JSONDecodeError:
                        pass
    for r in relations:
        r["kind_label"] = dict(db.RELATION_KINDS).get(r.get("kind", "parent"), r.get("kind", "parent"))
    return page(
        request,
        "relations.html",
        world=world,
        timeline=timeline,
        entities=entities,
        relations=relations,
        tree=tree,
        positions=positions,
        relation_kinds=db.RELATION_KINDS,
        form_action=f"/worlds/{world_id}/timelines/{timeline_id}/relations",
        pending=pending,
        generated=generated,
        error=error,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations")
def add_timeline_relation(
    world_id: int,
    timeline_id: int,
    parent_id: int = Form(...),
    child_id: int = Form(...),
    kind: str = Form("parent"),
    notes: str = Form(""),
):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        parent = entity_or_404(conn, world_id, parent_id)
        child = entity_or_404(conn, world_id, child_id)
        if parent["kind"] != "npc" or child["kind"] != "npc":
            return RedirectResponse(
                f"/worlds/{world_id}/timelines/{timeline_id}/relations?error=non_npc",
                status_code=303,
            )
        db.add_relation(conn, world_id, timeline_id, parent_id, child_id, kind, notes)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/relations", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/api")
async def add_timeline_relation_api(world_id: int, timeline_id: int, request: Request):
    data = await request.json()
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        parent = entity_or_404(conn, world_id, data["parent_id"])
        child = entity_or_404(conn, world_id, data["child_id"])
        if parent["kind"] != "npc" or child["kind"] != "npc":
            return JSONResponse({"ok": False, "error": "Only characters can be in the family tree."},
                                status_code=400)
        relation_id = db.add_relation(
            conn, world_id, timeline_id,
            data["parent_id"], data["child_id"],
            data.get("kind", "parent"), data.get("notes", ""),
        )
    return JSONResponse({"ok": True, "id": relation_id})


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/{relation_id}/delete")
def delete_timeline_relation(world_id: int, timeline_id: int, relation_id: int):
    with db.session() as conn:
        db.delete_relation(conn, relation_id, world_id)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/relations", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/{relation_id}/delete/api")
def delete_timeline_relation_api(world_id: int, timeline_id: int, relation_id: int):
    with db.session() as conn:
        db.delete_relation(conn, relation_id, world_id)
    return JSONResponse({"ok": True})


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/positions")
async def save_timeline_positions(world_id: int, timeline_id: int, request: Request):
    data = await request.json()
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        for pos in data.get("positions", []):
            db.save_node_position(conn, world_id, timeline_id, pos["entity_id"], pos["x"], pos["y"])
    return JSONResponse({"ok": True})


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/generate")
def generate_timeline_relations(world_id: int, timeline_id: int):
    """Ask the model to infer family relationships for this timeline's cast."""
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        cast = db.cast_entities(conn, world_id)
        if len(cast) < 2:
            return RedirectResponse(
                f"/worlds/{world_id}/timelines/{timeline_id}/relations?error=no_cast",
                status_code=303,
            )
        job_id = db.create_job(conn, world_id, "relations", 1, timeline_id=timeline_id)
    spawn(run_relation_proposal(job_id, world_id, timeline_id))
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/relations?job={job_id}", status_code=303
    )


# ---------- world detail ----------


@app.get("/worlds/{world_id}")
def world_detail(
    request: Request,
    world_id: int,
    merged: int = 0,
    dropped: int = 0,
    cleanup: int = 0,
    delete: str = "",
    typed: str = "",
    thumb_error: str = "",
    thumb_job: int = 0,
):
    failure = ""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entities = db.entities(conn, world_id)
        colors = db.cast_colors(conn, world_id)
        broken = db.broken_titles(conn, world_id)
        timelines = db.rows(
            conn.execute(
                "SELECT t.*, "
                "(SELECT COUNT(*) FROM scene s WHERE s.timeline_id = t.id) AS scene_count, "
                "(SELECT COUNT(*) FROM message m JOIN scene s ON s.id = m.scene_id "
                " WHERE s.timeline_id = t.id) AS turn_count "
                "FROM timeline t WHERE t.world_id = ? ORDER BY t.created DESC",
                (world_id,),
            )
        )
        preset, preset_source = presets.resolve(conn, world)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
        extras = presets.extras(conn, "world", world_id)
        draft = open_draft(conn, world_id)
        relation_count = db.relation_count(conn, world_id)
        if cleanup:
            record = db.get_job(conn, cleanup)
            if record and record["world_id"] == world_id and record["kind"] == "cleanup":
                if record["status"] == "error":
                    failure = record["message"] or "The cleanup pass failed."
                elif record["status"] == "done":
                    try:
                        answered = json.loads(record["payload"] or "{}")
                    except json.JSONDecodeError:
                        answered = {}
                    merged = int(answered.get("merged") or 0)
                    dropped = int(answered.get("dropped") or 0)

    for t in timelines:
        label_timeline(t)

    return page(
        request,
        "world.html",
        world=world,
        entities=entities,
        colors=colors,
        timelines=timelines,
        broken=broken,
        merged=merged,
        dropped=dropped,
        failure=failure,
        delete=delete,
        typed=typed[:120],
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        thumb_action=f"/worlds/{world_id}/thumb",
        thumb_ai=llm.can_image(),
        kinds=KINDS,
        preset=preset,
        preset_source=preset_source,
        presets=available,
        extras=extras,
        draft=draft,
        relation_count=relation_count,
    )


@app.post("/worlds/{world_id}")
def update_world(
    world_id: int,
    name: str = Form("Untitled"),
    description: str = Form(""),
    tone: str = Form(""),
    rules: str = Form(""),
):
    with db.session() as conn:
        world_or_404(conn, world_id)
        conn.execute(
            "UPDATE world SET name = ?, description = ?, tone = ?, rules = ? WHERE id = ?",
            (name, description, tone, rules, world_id),
        )
    return RedirectResponse(f"/worlds/{world_id}", status_code=303)


@app.get("/worlds/{world_id}/prompt")
def prompt_page(request: Request, world_id: int, saved: int = 0):
    """How this world's prompt is assembled, and the one thing that replaces it wholesale.

    Read-only for the preset itself — its sections are edited on the preset — because the parts
    that belong to this page are the local ones: which preset is in force, what is appended
    above the contract, and the raw override that stands in for all of it.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        preset, preset_source = presets.resolve(conn, world)
        sections = presets.sections(conn, preset["id"]) if preset else presets.builtin_sections()
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
        extras = presets.extras(conn, "world", world_id)
    return page(
        request,
        "prompt.html",
        world=world,
        preset=preset,
        preset_source=preset_source,
        sections=sections,
        extras=extras,
        presets=available,
        saved=saved,
    )


@app.post("/worlds/{world_id}/prompt")
def save_prompt(
    world_id: int, use_raw_prompt: str = Form(""), raw_prompt: str = Form("")
):
    """Store the raw override. An unticked box clears the flag but keeps the text, so the typed
    prompt is still there if the world ever goes back to it."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        conn.execute(
            "UPDATE world SET use_raw_prompt = ?, raw_prompt = ? WHERE id = ?",
            (1 if use_raw_prompt else 0, raw_prompt, world_id),
        )
    return RedirectResponse(f"/worlds/{world_id}/prompt?saved=1", status_code=303)


@app.post("/worlds/{world_id}/preset")
def assign_world_preset(world_id: int, preset_id: str = Form("")):
    """Point the world at a preset, or back at the app default with an empty value."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        presets.assign(conn, "world", world_id, int(preset_id) if preset_id.isdigit() else None)
    return RedirectResponse(f"/worlds/{world_id}#prompt", status_code=303)


@app.post("/worlds/{world_id}/extras")
def add_world_extra(world_id: int, title: str = Form(""), content: str = Form("")):
    with db.session() as conn:
        world_or_404(conn, world_id)
        presets.add_extra(conn, "world", world_id, title, content)
    return RedirectResponse(f"/worlds/{world_id}#prompt", status_code=303)


@app.post("/worlds/{world_id}/extras/{extra_id}/delete")
def drop_extra(world_id: int, extra_id: int, back: str = Form("")):
    """Remove one local extra and return where the caller came from.

    `back` is the caller's own URL rather than a scope/id pair: an extra can be dropped from the
    world page, an arc, a scene or the assembly page, and only the caller knows which.
    """
    with db.session() as conn:
        world_or_404(conn, world_id)
        conn.execute("DELETE FROM preset_extra WHERE id = ?", (extra_id,))
    return RedirectResponse(back_to(back, world_id, f"/worlds/{world_id}"), status_code=303)


# ---------- timelines ----------


@app.post("/worlds/{world_id}/timelines")
def create_timeline(world_id: int, title: str = Form("")):
    with db.session() as conn:
        world_or_404(conn, world_id)
        cur = conn.execute(
            "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
            (world_id, db.clean_title(title, "New timeline")),
        )
        timeline_id = cur.lastrowid
        scene = db.add_scene(conn, timeline_id, "Scene 1")
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene['id']}", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/title")
def rename_timeline(
    world_id: int, timeline_id: int, title: str = Form(""), back: str = Form("")
):
    """Rename an arc.

    A blank or unusable title falls back to the same `Timeline N` that `label_timeline` would
    have shown, so clearing the box can never leave a row with nothing to print.
    """
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        fixed = db.clean_title(title, f"Timeline {timeline_id}")
        conn.execute("UPDATE timeline SET title = ? WHERE id = ?", (fixed, timeline_id))
    return RedirectResponse(
        back_to(back, world_id, f"/worlds/{world_id}/timelines/{timeline_id}"), status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/delete")
def delete_timeline(world_id: int, timeline_id: int):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        db.drop_timeline(conn, timeline_id)
    return RedirectResponse(f"/worlds/{world_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/branch")
def branch_timeline(world_id: int, timeline_id: int):
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        new_id = db.branch_timeline(conn, world_id, timeline)
    return RedirectResponse(f"/worlds/{world_id}/timelines/{new_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/preset")
def assign_timeline_preset(world_id: int, timeline_id: int, preset_id: str = Form("")):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        presets.assign(
            conn, "timeline", timeline_id, int(preset_id) if preset_id.isdigit() else None
        )
    return RedirectResponse(f"/worlds/{world_id}/timelines/{timeline_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/extras")
def add_timeline_extra(
    world_id: int, timeline_id: int, title: str = Form(""), content: str = Form("")
):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        presets.add_extra(conn, "timeline", timeline_id, title, content)
    return RedirectResponse(f"/worlds/{world_id}/timelines/{timeline_id}", status_code=303)


@app.get("/worlds/{world_id}/timelines/repair")
def repair_titles(world_id: int):
    try:
        with db.session() as conn:
            world_or_404(conn, world_id)
            collapsed, renamed = db.repair_titles(conn, world_id, strict=True)
            broken = db.broken_titles(conn, world_id)
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("repair failed on world %s", world_id)
        return RedirectResponse(
            f"/worlds/{world_id}/timelines?repair_error={quote(reason(exc))}", status_code=303
        )
    return RedirectResponse(
        f"/worlds/{world_id}/timelines?collapsed={collapsed}&renamed={renamed}&broken={broken}",
        status_code=303,
    )


@app.get("/worlds/{world_id}/timelines")
def timeline_overview(
    request: Request,
    world_id: int,
    collapsed: int = 0,
    renamed: int = 0,
    broken: int = 0,
    repair_error: str = "",
    thumb_error: str = "",
    thumb_job: int = 0,
):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timelines = world_timelines(conn, world_id)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
    return page(
        request,
        "timelines.html",
        world=world,
        timelines=timelines,
        collapsed=collapsed,
        renamed=renamed,
        broken=broken,
        repair_error=repair_error[:300],
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        thumb_ai=llm.can_image(),
        presets=available,
    )


@app.get("/worlds/{world_id}/timelines/{timeline_id}")
def timeline_view(
    request: Request,
    world_id: int,
    timeline_id: int,
    thumb_error: str = "",
    thumb_job: int = 0,
):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        entities = db.entities(conn, world_id)
        colors = db.cast_colors(conn, world_id)
        scenes = db.rows(
            conn.execute(
                "SELECT s.*, "
                "(SELECT COUNT(*) FROM message m WHERE m.scene_id = s.id) AS turn_count "
                "FROM scene s WHERE s.timeline_id = ? ORDER BY s.position, s.id",
                (timeline_id,),
            )
        )
        preset, preset_source = presets.resolve(conn, world, timeline)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
        extras = presets.extras(conn, "timeline", timeline_id)
        relation_count = db.timeline_relation_count(conn, world_id, timeline_id)
    label_timeline(timeline)
    for s in scenes:
        label_scene(s)
    return page(
        request,
        "timeline.html",
        world=world,
        timeline=timeline,
        entities=entities,
        colors=colors,
        scenes=scenes,
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        thumb_ai=llm.can_image(),
        thumb_action=f"/worlds/{world_id}/timelines/{timeline_id}/thumb",
        preset=preset,
        preset_source=preset_source,
        presets=available,
        extras=extras,
        relation_count=relation_count,
    )


# ---------- scenes ----------


@app.get("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}")
def scene_page(request: Request, world_id: int, timeline_id: int, scene_id: int):
    """The scene itself: its transcript, its state, and everything needed to steer it.

    The whole page comes off the row on every load, `pending` included — so a turn that is
    still running re-attaches to its own message after a refresh instead of starting a second
    reply, and a turn that failed shows the error it failed with.

    `thumb_action` and `thumb_ai` are handed over rather than set in the template: the drawer
    includes `_thumb.html`, which reads both, and a `{% set %}` inside the include could not
    put them there.

    `fonts` is name → font family for whoever in this world has chosen a voice, already
    resolved from the stored key to the stylesheet's own stack.

    `switch_note` is the pending point-of-view note, rendered from the same function the
    assembler uses, so the strip above the transcript says exactly what the next turn will
    send. It is empty for an ordinary scene, and it stands until it is dismissed by hand.

    Every user message carries its own `speaker`, so the transcript is read from the rows.
    `scene.player` is still passed implicitly by the template as a fallback for rows written
    before the column existed.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_or_404(conn, timeline_id, scene_id)
        messages = db.rows(
            conn.execute(
                "SELECT * FROM message WHERE scene_id = ? ORDER BY id", (scene_id,)
            )
        )
        cast = db.cast(conn, world_id)
        colors = db.cast_colors(conn, world_id, scene.get("player") or "")
        fonts = cast_font_css(conn, world_id, scene.get("player") or "")
        entities = db.entities(conn, world_id)
        preset, preset_source = presets.resolve(conn, world, timeline, scene)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
        extras = presets.effective_extras(conn, world_id, timeline_id, scene_id)
        pending = db.pending_chat(conn, scene_id)
    label_timeline(timeline)
    label_scene(scene)
    return page(
        request,
        "chat.html",
        world=world,
        timeline=timeline,
        scene=scene,
        messages=messages,
        cast=cast,
        colors=colors,
        fonts=fonts,
        entities=entities,
        preset=preset,
        preset_source=preset_source,
        presets=available,
        extras=extras,
        pending=pending,
        switch_note=prompt.switch_directive(scene),
        error=None,
        thumb_error="",
        thumb_job=0,
        thumb_ai=llm.can_image(),
        thumb_action=f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb",
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/message")
def post_message(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    content: str = Form(""),
    action: str = Form("send"),
):
    """Take the player's turn, and by default answer it.

    Who the turn was typed as is stamped onto the row here, from the scene as it stands at this
    moment — so later switching the point of view leaves this message attributed to whoever
    wrote it. Empty in narrator mode, which is narration.

    An empty box with Send is a request for a reply on its own, so the two are decided apart:
    `content` writes a message only when there is one, and `action` decides whether a turn
    follows. "Add without generating" saves and stops.
    """
    text = content.strip()
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        if text:
            who = (scene.get("player") or "").strip() if scene["mode"] == "character" else ""
            db.add_message(conn, scene_id, "user", text, who)

    if action == "add":
        return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)

    return RedirectResponse(
        scene_url(world_id, timeline_id, scene_id, resume_chat(world_id, timeline_id, scene_id)),
        status_code=303,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/cancel")
def cancel_chat(world_id: int, timeline_id: int, scene_id: int, request: Request):
    """Ask the running turn to stop.

    A flag, not a dropped connection: nothing on the page holds the request open, so there is
    no socket to close. The worker reads it before and after every model call and `_race`
    cancels the call in flight, which is what makes Stop take effect at once instead of at the
    end of a 300-second timeout.

    The job row is deliberately left as `running` here rather than being stamped `cancelled`
    immediately. The worker still has to write the prose it kept and then close the row itself
    with `db.cancel_job`; marking it done first would let the page settle and re-fetch before
    that prose existed, so the kept reply would flash away and need a reload to come back.

    Only a running chat job is flagged. A finished one is no longer in `pending_chat`, so a Stop
    pressed a moment too late does nothing — and `ok: false` in the answer is how the page
    knows to settle immediately rather than sit on a turn that has already closed.

    Answering JSON on `Accept` mirrors the point-of-view picker: the chat page fetches this so
    its own stream survives, and a plain POST still redirects for a browser without it.
    """
    _prune_cancel()

    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        running = db.pending_chat(conn, scene_id)

    if running:
        _cancel[running["id"]] = time.monotonic()
        log.info("chat job %s flagged for cancel (scene=%s)", running["id"], scene_id)

    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": bool(running), "job": running["id"] if running else None})

    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post(
    "/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/messages/{message_id}/edit"
)
def edit_message(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    message_id: int,
    content: str = Form(""),
):
    """Rewrite one message in place.

    Only the text changes — the row keeps its id, its role, its place and its speaker, so
    nothing else in the transcript shifts and an edited line does not silently change hands. An
    assistant reply is normalised on the way in for the same reason `run_chat` normalises one on
    the way out: an edit that strips the cast line should not leave a reply with no answer to
    who is in it.

    A blank box keeps whatever is already stored rather than writing an empty beat, because an
    empty message renders as a blank bubble with nothing to click.
    """
    text = content.replace("\r\n", "\n").strip()
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        message = message_or_404(conn, scene_id, message_id)
        if text:
            if message["role"] == "assistant":
                text = speech.normalize_reply(text, db.cast(conn, world_id))
            conn.execute("UPDATE message SET content = ? WHERE id = ?", (text, message_id))
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post(
    "/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/messages/{message_id}/cast"
)
async def set_message_cast(
    request: Request, world_id: int, timeline_id: int, scene_id: int, message_id: int
):
    """Rewrite who is in a message.

    The page offers a tick box per cast member, so the fix for a thin or wrong cast line is a
    click rather than hand-typing `[cast: ...]` into the message body. The names are checked
    against the world's own cast (plus the turn's frozen speaker) before being written, so a
    checkbox post cannot introduce somebody the world does not have.

    Ticking nobody is not an error — it writes a bare `[cast]`, which is the correct answer for
    a reply that is pure description.
    """
    form = await request.form()
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        message = message_or_404(conn, scene_id, message_id)
        offered = list(db.cast(conn, world_id))
        if message["role"] == "user" and (message["speaker"] or ""):
            offered.append(message["speaker"])
        wanted = [n for n in form.getlist("cast") if n in offered]
        text = speech.set_cast(message["content"], wanted, offered)
        conn.execute("UPDATE message SET content = ? WHERE id = ?", (text, message_id))
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/messages/{message_id}/delete")
def delete_message(world_id: int, timeline_id: int, scene_id: int, message_id: int):
    """Drop one message and leave the rest of the transcript exactly where it is.

    This is the narrow counterpart to *cut to here*, which takes the tail with it. Only the
    scene's own summary is cleared, because it was written about a transcript that has just
    changed under it and the next finished turn writes a fresh one.
    """
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        message_or_404(conn, scene_id, message_id)
        conn.execute("DELETE FROM message WHERE id = ?", (message_id,))
        db.set_summary(conn, scene_id, "")
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/rewind")
def rewind_scene(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    message_id: int = Form(0),
    resume: int = Form(0),
    keep: int = Form(0),
):
    """Drop a scene's tail and, on the retry button, take the turn again.

    `keep` spares the clicked message and cuts only what sits behind it, so a retry can never
    eat the beat it was pressed on; "cut to here" sends neither and takes that one too. The
    summary goes with the tail, because it described a future that no longer exists — the next
    finished turn writes a new one.
    """
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        removed = db.rewind(conn, scene_id, message_id, keep=bool(keep))
        db.set_summary(conn, scene_id, "")
    log.info("scene %s rewound at message %s (kept=%s, removed %d)",
             scene_id, message_id, bool(keep), removed)

    if not resume:
        return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)

    return RedirectResponse(
        scene_url(world_id, timeline_id, scene_id, resume_chat(world_id, timeline_id, scene_id)),
        status_code=303,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/branch")
def branch_scene(
    world_id: int, timeline_id: int, scene_id: int, message_id: int = Form(0)
):
    """Fork a new timeline here, carrying everything up to this beat.

    A `message_id` of 0 is the whole-scene button and keeps every message; from a beat it
    keeps that one out, which is the same "up to here" cut the rewind buttons use.
    """
    with db.session() as conn:
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_or_404(conn, timeline_id, scene_id)
        new_timeline, new_scene = db.branch_timeline_from_scene(
            conn, world_id, timeline, scene, message_id or None
        )
    log.info("scene %s branched into timeline %s scene %s", scene_id, new_timeline, new_scene)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{new_timeline}/scenes/{new_scene}", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/mode")
async def set_scene_mode(
    request: Request,
    world_id: int,
    timeline_id: int,
    scene_id: int,
    mode: str = Form("narrator"),
    player: str = Form(""),
):
    """Switch who the player speaks for from now on.

    Only the scene changes; the messages already written keep the speaker they were stamped
    with. The repaint that comes back re-parses each of the player's past beats under *its own*
    speaker, falling back to the new player only for rows written before the column existed.

    The outgoing name is recorded alongside (`scene.player_from`) whenever the pick actually
    changes, which is what `prompt.switch_directive` turns into the note that hands that
    character back to the model. Going *into* a character from narration has nobody to name, so
    the `NARRATING` sentinel is stored instead — "instead of a character" and "instead of
    narrating" are different sentences and neither is an empty slot. A re-post of the same pick
    writes nothing, so a note already standing survives a picker that is clicked twice. The
    case-only comparison means recasing a name is not a switch.

    The fresh note is answered with the repaint so the transcript's strip changes on the click
    rather than on the next load. It is read back off the row that was just written, not built
    from the form, so it goes through the same function and the same guards the assembler uses
    — a switch back to the pick already held yields an empty string and hides the strip.

    The picker is a fetch, so this answers with JSON. A plain form post still works — it gets a
    redirect and a reload instead.
    """
    mode = db.normalize_mode(mode)
    player = player.strip() if mode == "character" else ""

    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        was = (scene.get("player") or "").strip()
        if was.casefold() != player.casefold():
            db.set_scene_player_from(conn, scene_id, was or prompt.NARRATING)
        conn.execute(
            "UPDATE scene SET mode = ?, player = ? WHERE id = ?", (mode, player, scene_id)
        )
        fresh = db.one(conn.execute("SELECT * FROM scene WHERE id = ?", (scene_id,)))
        note = prompt.switch_directive(fresh or {})
        cast = db.cast(conn, world_id)
        tint = db.color_for(conn, world_id, player) if player else ""
        voice = cast_font_css(conn, world_id, player) if player else {}
        mine = db.rows(
            conn.execute(
                "SELECT id, content, speaker FROM message WHERE scene_id = ? AND role = 'user' "
                "ORDER BY id",
                (scene_id,),
            )
        )

    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse(
            {
                "mode": mode,
                "player": player,
                "tint": tint,
                "voice": voice,
                "switch_note": note,
                "user_beats": {
                    str(row["id"]): speech.parse_message(
                        row["content"], cast, row["speaker"] or player
                    )
                    for row in mine
                },
            }
        )
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/switch-note/dismiss")
def dismiss_switch_note(world_id: int, timeline_id: int, scene_id: int, request: Request):
    """Put the voice-switch note away.

    The note rides every turn until it is asked to stop, so there has to be a way to ask. It is
    cleared against the value that is actually on the row, so a dismiss pressed on a stale tab
    cannot wipe a note a later switch has already replaced.

    Answering JSON on `Accept` follows the POV picker and Stop: the chat page fetches this so
    its own scroll and stream survive, and the plain form post still works without JS.
    """
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        db.clear_scene_player_from(conn, scene_id, scene.get("player_from") or "")

    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": True})
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/when")
def set_scene_when(
    world_id: int, timeline_id: int, scene_id: int, when: str = Form("")
):
    """Rewrite the timeframe. The clock and the opening stamp follow it onto its own day, so
    the two grains cannot be left disagreeing."""
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        db.set_scene_when(conn, scene_id, when)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/opened")
def set_scene_opened(
    world_id: int, timeline_id: int, scene_id: int, opened: str = Form("")
):
    """Rewrite the fixed opening stamp, dragging the timeframe's year with it if they split."""
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        db.set_scene_opened(conn, scene_id, opened)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/brief")
def set_scene_brief(
    world_id: int, timeline_id: int, scene_id: int, brief: str = Form("")
):
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        db.set_scene_brief(conn, scene_id, brief)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/state")
def set_scene_state(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    location: str = Form(""),
    time: str = Form(""),
    agenda: str = Form(""),
):
    """Save the state by hand, which also claims the agenda.

    An agenda the player typed is not an invented spoiler, so `agenda_ai` drops to 0 and the
    page stops blurring it.
    """
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        db.set_state(conn, scene_id, location, time, agenda, agenda_ai=0)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/length")
def set_scene_length(
    world_id: int, timeline_id: int, scene_id: int, paragraphs: str = Form("2")
):
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        db.set_scene_length(conn, scene_id, paragraphs)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/preset")
def assign_scene_preset(
    world_id: int, timeline_id: int, scene_id: int, preset_id: str = Form("")
):
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        presets.assign(
            conn, "scene", scene_id, int(preset_id) if preset_id.isdigit() else None
        )
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/extras")
def add_scene_extra(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    title: str = Form(""),
    content: str = Form(""),
):
    with db.session() as conn:
        scene_or_404(conn, timeline_id, scene_id)
        presets.add_extra(conn, "scene", scene_id, title, content)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.get("/worlds/{world_id}/scenes-draft/{job_id}")
def scene_draft_page(request: Request, world_id: int, job_id: int):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        job = job_or_404(conn, job_id)
        if job["world_id"] != world_id or job["kind"] != "scene" or not job["timeline_id"]:
            raise HTTPException(404)
        timeline = timeline_or_404(conn, world_id, job["timeline_id"])
    label_timeline(timeline)

    if job["status"] == "done" and job["scene_id"]:
        return RedirectResponse(
            f"/worlds/{world_id}/timelines/{timeline['id']}/scenes/{job['scene_id']}",
            status_code=303,
        )

    failed = job["status"] in ("error", "cancelled")
    return page(
        request, "scene_draft.html", world=world, timeline=timeline, job=job, failed=failed
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes")
def create_scene(
    world_id: int,
    timeline_id: int,
    title: str = Form(""),
    when: str = Form(""),
    brief: str = Form(""),
):
    """Open a scene, straight through when a title and timeframe were typed.

    A fully typed scene never touches the model, so what was typed is exactly what is stored.
    The opening stamp is placed on the typed timeframe's own day, and the typed brief becomes
    the agenda — it is the same statement of intent, and it is not hidden as an invented
    spoiler because the player wrote it.
    """
    title = title.strip()
    when = when.strip()
    brief = brief.strip()

    scene_id = None
    job_id = None
    previous_id = None

    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        running = db.pending_scene(conn, timeline_id)
        if running:
            return RedirectResponse(
                f"/worlds/{world_id}/scenes-draft/{running['id']}", status_code=303
            )
        # A title and a timeframe are enough to skip the model. The brief is not required:
        # waiting on a model that may be down just to name a scene that already has its title
        # and its moment is what made this feel broken, and a blank brief is filled in later
        # from the scene's own settings.
        if title and when:
            previous = db.current_scene(conn, timeline_id)
            previous_id = previous["id"] if previous else None
            opened = opened_on(when)
            scene = db.add_scene(
                conn, timeline_id, title, when_at=when, brief=brief,
                opened_at=opened, time=opened,
                agenda=brief or None,
                agenda_ai=0 if brief else None,
            )
            db.set_state(
                conn, scene["id"], scene["location"], scene["time"], scene["agenda"],
                agenda_ai=scene["agenda_ai"],
            )
            scene_id = scene["id"]
        else:
            job_id = db.create_job(conn, world_id, "scene", 1, timeline_id=timeline_id)

    if scene_id is not None:
        if previous_id is not None:
            spawn(refresh_summary(previous_id))
        return RedirectResponse(
            f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}", status_code=303
        )

    spawn(run_scene(job_id, world_id, timeline_id, title, when, brief))
    return RedirectResponse(f"/worlds/{world_id}/scenes-draft/{job_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/title")
def rename_scene(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    title: str = Form(""),
    back: str = Form(""),
):
    """Rename a scene. Past the broken-repr guard and the same fallback `label_scene` uses."""
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        fixed = db.clean_title(title, f"Scene {scene.get('position', 0) + 1}")
        conn.execute("UPDATE scene SET title = ? WHERE id = ?", (fixed, scene_id))
    return RedirectResponse(
        back_to(back, world_id, f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}"),
        status_code=303,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/delete")
def delete_scene(world_id: int, timeline_id: int, scene_id: int):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        scene = scene_or_404(conn, timeline_id, scene_id)
        conn.execute("DELETE FROM job WHERE scene_id = ?", (scene_id,))
        conn.execute("DELETE FROM message WHERE scene_id = ?", (scene_id,))
        conn.execute(
            "DELETE FROM scene WHERE id = ? AND timeline_id = ?", (scene_id, timeline_id)
        )
        db.extras_for(conn, "scene", scene_id)
    thumbs.drop(scene["thumb"])
    return RedirectResponse(f"/worlds/{world_id}/timelines/{timeline_id}", status_code=303)
