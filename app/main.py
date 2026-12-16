import asyncio
import base64
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import MutableHeaders

from . import cards, crunch, db, llm, prompt, settings, speech, thumbs
from .prompt import (
    MODE_LABELS,
    assemble,
    normalize_mode,
    suggest_brief,
    suggest_opened,
    suggest_when,
)

BASE = Path(__file__).parent
BUILD = "2026-12-16-when"

KINDS = db.KINDS

log = logging.getLogger("uvicorn.error")

REALM = "Dreamloom"

# Bumped by /logout and rendered into the realm. A browser happily replays cached Basic
# credentials on its own, so the only way to make it ask again is to move to a realm it has
# no stored pair for. Static on a fresh process, so the very first visitor is not stranded.
_realm_serial = 0

# When the last logout challenge went out, on the monotonic clock. A challenge alone never
# terminates: the retry the prompt produces is byte-identical to the request that caused it,
# so it would be challenged again, with a new realm, forever. This stamp is what tells the
# two apart. It is a de-duplicator, not a session — it says nothing about who is logged in.
_logout_at = 0.0

# Long enough to cover typing a password, short enough that a much later visit to /logout is
# not mistaken for the answer to an old challenge.
LOGOUT_WINDOW = 60.0

# The server's event loop, captured at startup, plus strong references to the jobs we
# scheduled on it. Handler threads have no running loop of their own, so nothing here may
# rely on asyncio.get_running_loop() being callable from the current thread.
_loop = None
_tasks = set()

# Starlette parses forms with max_fields=1000 by default, and both bulk forms count fields
# against the *rows*, not against anything fixed: the import posts four per entry and the
# crunch review posts three per group member. The ceilings here are set well past what the
# chunk cap, the card size cap and crunch.CATALOGUE_LIMIT can actually produce, so neither
# form can be rejected before its handler runs. Requests that carry no explicit ceiling fall
# back to Starlette's, which is why only the two bulk writers pass these.
MAX_FILES = 200
MAX_FIELDS = 40000


def reason(exc):
    """Exception → the shortest useful string.

    A bare `raise SomeError()` stringifies to "" and would land in the job row as a blank
    error, leaving the client toast reading "unknown error". Fall back to the class name.
    """
    return str(exc) or exc.__class__.__name__


def spawn(coro):
    """Schedule a coroutine on the server loop from any thread.

    Sync handlers run in a worker thread where asyncio.create_task() has no loop to attach
    to, so everything background goes through here. The future is held until it completes:
    an unreferenced one can be collected while still running.
    """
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
    # First, before anything that can raise: a request that lands during a failed startup
    # should hit the DB error, not a None loop.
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
            " Bind-mounting ./data instead of a named volume? Then:\n"
            "  - SELinux host: mount needs the :Z flag (./data:/data:Z)\n"
            "  - ownership:  sudo chown -R %s:%s ./data\n"
            " Or just use the named volume from docker-compose.yml.\n"
            "=============================================================",
            db.DB_PATH,
            os.getuid() if hasattr(os, "getuid") else "you",
            os.getgid() if hasattr(os, "getgid") else "you",
        )
    else:
        if not db.check_writable():
            log.warning(
                "\n"
                "=============================================================\n"
                " The database at %s is NOT writable. Reads work, writes 500.\n"
                " Fix one of these:\n"
                "  - SELinux host: the volume needs the :Z flag (./data:/data:Z)\n"
                "  - ownership:  sudo chown -R %s:%s ./data\n"
                "  - or use a named volume instead of a bind mount\n"
                "=============================================================",
                db.DB_PATH,
                os.getuid() if hasattr(os, "getuid") else "you",
                os.getgid() if hasattr(os, "getgid") else "you",
            )
        try:
            thumbs.THUMB_DIR.mkdir(parents=True, exist_ok=True)
            probe = thumbs.THUMB_DIR / ".probe"
            probe.write_bytes(b"")
            probe.unlink()
        except OSError:
            log.warning("the thumb directory at %s is not writable — uploads will 500",
                        thumbs.THUMB_DIR)

    # Settings must be loaded before anything reads the model name or runs a turn, and after
    # the schema exists. The table is read once here and again after every save, so the
    # module globals in llm and prompt are always the live values.
    if _loop is not None:
        try:
            llm.refresh()
            prompt.refresh()
        except Exception:
            log.exception("could not load settings — running on the environment and defaults")

    if current_password() == "changeme":
        log.warning("the password is still the default 'changeme' — change it in settings")
    if current_user() == "admin" and current_password() != "changeme":
        log.info("the auth user is the default 'admin' — change it in settings")
    if not llm.can_image():
        log.info(
            "no image model is set — thumbnails can be uploaded but not generated. "
            "Set one in settings to turn generation on."
        )

    try:
        yield
    finally:
        # Give a half-written reply or a running extraction a chance to land before the loop
        # goes away. Bounded: a hung upstream model must not hold the restart hostage.
        pending = list(_tasks)
        if pending:
            log.info("waiting on %d background job(s) before shutdown", len(pending))
            try:
                await asyncio.wait(
                    [asyncio.wrap_future(f) for f in pending], timeout=10
                )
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
    """Basic auth user: settings override, then environment, then 'admin'.

    Read per request rather than captured at import, so a change on the settings page applies
    to the next request. Stripped — a hand-edited env collects trailing spaces that are
    invisible in a browser prompt — and empty falls through to the default rather than
    matching nothing.
    """
    return (settings.value("APP_USER") or "admin").strip() or "admin"


def current_password():
    """Basic auth password, by the same chain. Kept as written, spaces and all."""
    return settings.value("APP_PASSWORD") or "changeme"


def _realm():
    """Current protection space. Changes on logout so cached credentials stop applying."""
    return REALM if not _realm_serial else f"{REALM}-{_realm_serial}"


def _credentials(scope):
    """(user, password) decoded from the Authorization header, or (None, None).

    The split is on the *first* colon, so the username cannot contain one. Anything after it
    is the password, colons and all.
    """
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
    """Constant-time check of both halves. A missing header never matches."""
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
    """HTTP Basic in front of everything but the static files.

    A wrong or missing pair is answered with 401 rather than a redirect, so the browser's own
    credential prompt does the work and no page needs to render a login form.

    Thumbnails are *not* exempt. They carry world names and scene titles, so they stay behind
    the gate; only genuinely public assets ride along under /static. The pair comes from
    current_user()/current_password(), so a change on the settings page takes effect on the
    next request with no restart.
    """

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
    """Stamp every page no-store — except thumbnails.

    A thumb filename is random and content-addressed by nothing but its own name, so the one
    thing it can safely be is immutable. Letting it through un-stamped is what makes a page
    of cards one request per image instead of one per redraw.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"].startswith("/thumbs/"):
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


def job_or_404(conn, job_id):
    job = db.get_job(conn, job_id)
    if not job:
        raise HTTPException(404)
    return job


def label_timeline(timeline):
    """Give a timeline dict a title safe to print. Mutates and returns it.

    Every view that renders a title runs it through here, so a row the repair has not reached
    yet still draws as "Timeline 47" instead of its stored repr. That is what makes the repair
    a database tidy-up rather than the only thing between a broken row and the screen — and it
    is why a failed pass no longer *looks* like the feature being broken.
    """
    timeline["title"] = db.clean_title(timeline["title"], f"Timeline {timeline['id']}")
    return timeline


def label_scene(scene):
    """Give a scene dict a title safe to print, by the same rule as label_timeline()."""
    scene["title"] = db.clean_title(
        scene["title"], f"Scene {scene.get('position', 0) + 1}"
    )
    return scene


def world_timelines(conn, world_id):
    """Every timeline of a world, each carrying its scenes in story order.

    The list is a chronology, not a set of "resume" buttons: a timeline opens onto its scenes
    and a scene is what you enter, so the shape of the arc is legible before anything is
    clicked and continuing is a choice rather than a jump past the map. `latest_id` marks the
    newest scene, which the list tags as the place to continue.

    `location`/`time`/`agenda` on the timeline row are the mirror of the last state written in
    any of its scenes; they are shown as a summary only, and the scene is what the prompt reads.
    `agenda_ai` rides along so the card can blur an agenda the model invented. `thumb` rides
    along on both the arc and each scene so the list can show one at either level.

    Titles are normalised on the way out — see label_timeline() — so this view cannot show a
    stored repr on either a card or a scene line, whether or not the repair has run.

    Shared by the overlay panel and the standalone page so the two can never show different
    things.
    """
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
    """The world's newest still-running extraction, if one is in flight.

    Makes the import page a stable way back to a job you navigated away from, and lets
    import_extract refuse a second run over the same source. Cleanup jobs are excluded on
    purpose: they are not extractions, so they must not disable the extract button.
    """
    return db.one(
        conn.execute(
            "SELECT * FROM job WHERE world_id = ? AND kind IN ('text', 'card') "
            "AND status = 'running' ORDER BY id DESC LIMIT 1",
            (world_id,),
        )
    )


def make_lookup(world_id):
    """Return a lookup callable that opens its own connection.

    The result is handed to llm.generate_stream() and called while no session of ours is
    open, so it must not capture a connection.
    """

    def lookup(query: str):
        like = f"%{query.strip()}%"
        with db.session() as conn:
            found = db.rows(
                conn.execute(
                    "SELECT kind, name, content FROM entity WHERE world_id = ? AND "
                    "(name LIKE ? OR keywords LIKE ? OR content LIKE ?) LIMIT 8",
                    (world_id, like, like, like),
                )
            )
        if not found:
            return "No matching world entries."
        return "\n\n".join(f"[{e['kind']}] {e['name']}\n{e['content']}" for e in found)

    return lookup


def make_state(scene_id):
    """Apply the model's state updates to this scene.

    Like make_lookup this runs mid-generation, so it opens its own connection. db.set_state
    stamps the scene, which is what the update cadence is measured against, and takes the
    scene's timeframe on the same call — the timeframe and the clock are one moment at two
    grains, so they are written together and reconciled against each other rather than
    through a second write that could contradict what was just stored.

    `agenda_ai` is left at its model default of True: a write from mid-generation means the
    model wrote the agenda, which is exactly the case the UI blurs. The opening stamp is
    deliberately not writable here — it is fixed at creation.

    A tool call that arrives twice because the upstream was retried is harmless: this writes
    the same fields to the same row twice.
    """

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


def _thumb_row(conn, target, ids):
    """The row a thumb target names, 404ing on a bad one. `ids` are the path parameters."""
    if target == "world":
        return world_or_404(conn, ids[0])
    if target == "timeline":
        return timeline_or_404(conn, ids[0], ids[1])
    return scene_or_404(conn, ids[1], ids[2])


def _with(url, key, value):
    """Append a query parameter to a URL that may already carry one."""
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}{key}={quote(str(value)[:300])}"


async def make_thumb(world_id, target, row_id, prompt_text=""):
    """Draw and store one thumb for a row. Returns the filename.

    Split out from the job wrapper so the summary checkpoint can call it directly and skip
    the job row entirely. The world's own thumb, when it has one, is sent as a style
    reference — a world's look is worth matching, and the picture is already on disk.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        row = _thumb_row(conn, target, (world_id, row_id, row_id) if target != "timeline"
                         else (world_id, row_id))
    prompt_text = (prompt_text or "").strip() or thumbs.suggest(target, row, world)
    reference = thumbs.read(world["thumb"]) if target != "world" else None
    data = await llm.imagine(prompt_text, reference)
    name = thumbs.store(data)
    with db.session() as conn:
        old = db.set_thumb(conn, target, row_id, name, prompt_text)
    thumbs.drop(old)
    return name


async def run_thumb(job_id, world_id, target, row_id, next_url):
    """Job wrapper around make_thumb: report the outcome, never raise into the loop."""
    try:
        name = await make_thumb(world_id, target, row_id)
    except Exception as exc:
        log.exception("thumb job %s failed (world=%s %s=%s)", job_id, world_id, target, row_id)
        db.fail_job(job_id, reason(exc))
        return
    log.info("thumb job %s drew %s for %s %s", job_id, name, target, row_id)
    db.finish_job(job_id, {"target": target, "id": row_id, "next": next_url})


async def queue_thumb(world_id, target, row_id, next_url):
    """Start a thumb job unless one is already running for this exact row.

    Returns (job id, whether it was already running). A second click follows the first job
    instead of spending another image; `next_url` is the caller's own page, carried in the
    payload so a shared wait page knows where to hand back.
    """
    with db.session() as conn:
        running = db.pending_thumb(conn, world_id, target, row_id)
        if running:
            return running["id"], True
        job_id = db.create_job(
            conn,
            world_id,
            "thumb",
            1,
            payload={"target": target, "id": row_id, "next": next_url},
        )
    spawn(run_thumb(job_id, world_id, target, row_id, next_url))
    return job_id, False


async def _upload_thumb(target, ids, next_url, world_id, file):
    """Store an uploaded image against a row and send the caller back.

    Uploads are synchronous: the file is already in memory, so a job would only add a
    redirect. A rejected file comes back as `thumb_error` on the page rather than a bare 400,
    because the message has to say which of size and format failed.
    """
    if file is None or not file.filename:
        return RedirectResponse(_with(next_url, "thumb_error", "No file was chosen."), 303)
    data = await file.read()
    try:
        name = await asyncio.to_thread(thumbs.store, data)
    except thumbs.ThumbError as exc:
        return RedirectResponse(_with(next_url, "thumb_error", str(exc)), 303)

    with db.session() as conn:
        row = _thumb_row(conn, target, ids)
        old = db.set_thumb(conn, target, row["id"], name, row.get("thumb_prompt") or "")
    thumbs.drop(old)
    return RedirectResponse(next_url, 303)


async def _generate_thumb(target, ids, next_url, world_id, prompt_text):
    """Queue a thumb job and send the caller to the shared wait page."""
    with db.session() as conn:
        row = _thumb_row(conn, target, ids)
    job_id, running = await queue_thumb(world_id, target, row["id"], next_url)
    if running:
        return RedirectResponse(_with(next_url, "thumb_job", job_id), 303)
    return RedirectResponse(f"/thumbs-draft/{job_id}", 303)


def _remove_thumb(target, ids, next_url):
    with db.session() as conn:
        row = _thumb_row(conn, target, ids)
        old = db.set_thumb(conn, target, row["id"], "", row.get("thumb_prompt") or "")
    thumbs.drop(old)
    return RedirectResponse(next_url, 303)


@app.get("/thumbs/{name}")
def serve_thumb(name: str):
    """Serve one stored thumbnail.

    Immutable because the name is random and content never changes under it — a regeneration
    writes a new file. Media type comes from the extension, which was set from magic bytes on
    the way in, so a lying `.png` still renders.
    """
    target = thumbs.path(name)
    if target is None or not target.is_file():
        raise HTTPException(404)
    return FileResponse(
        target,
        media_type=thumbs.media(name),
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/thumbs-draft/{job_id}")
def thumb_wait(request: Request, job_id: int):
    """The wait while an image is drawn.

    Jobs are per-row and short, so this is a single shared page rather than three: it polls
    the job and replaces itself with the payload's `next`, carrying `thumb_job` so the page
    can say the image is landing. A job that already closed hands straight back.
    """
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
    return await _upload_thumb(
        "world", (world_id,), f"/worlds/{world_id}", world_id, file
    )


@app.post("/worlds/{world_id}/thumb/generate")
async def generate_world_thumb(world_id: int, prompt_text: str = Form("")):
    return await _generate_thumb(
        "world", (world_id,), f"/worlds/{world_id}", world_id, prompt_text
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
    world_id: int, timeline_id: int, prompt_text: str = Form("")
):
    return await _generate_thumb(
        "timeline",
        (world_id, timeline_id),
        f"/worlds/{world_id}/timelines/{timeline_id}",
        world_id,
        prompt_text,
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
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb/generate")
async def generate_scene_thumb(
    world_id: int, timeline_id: int, scene_id: int, prompt_text: str = Form("")
):
    return await _generate_thumb(
        "scene",
        (world_id, timeline_id, scene_id),
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}",
        world_id,
        prompt_text,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb/remove")
def remove_scene_thumb(world_id: int, timeline_id: int, scene_id: int):
    return _remove_thumb(
        "scene",
        (world_id, timeline_id, scene_id),
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}",
    )


# ---------- settings ----------


@app.get("/settings/models")
async def settings_models(base: str = "", key: str = "", target: str = "text"):
    """The model list one endpoint offers, as JSON for the settings picker.

    `base` and `key` arrive from the form, so an address you have typed but not saved can be
    listed — otherwise you would have to save a guess before you could check it. A blank base
    falls back to the stored one for `target`, and a blank or masked key to the stored key, so
    the browser never has to hold the real secret.

    Always 200 with a `note`, even when listing fails: the field stays typeable and the page
    only has one response shape to handle.
    """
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
    """Everything that used to need an .env edit and a restart.

    Each field shows its live value, how that value came about, and the default a blank box
    would fall back to. `probe` is the result of a test the caller ran, not a background job —
    both probes are short and the answer is only useful on the page that asked.
    """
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
    """Write overrides, reload the modules, and hand back to the page.

    The refresh happens after the transaction commits, so a failed write leaves the running
    process on the old values rather than a half-applied mix.

    Changing the credentials makes the redirect itself challenge — the browser is being asked
    for the new pair, which is the point, but it reads like a logout for a second.
    """
    form = await request.form()
    with db.session() as conn:
        changed = settings.save(conn, form)
    llm.refresh()
    prompt.refresh()
    log.info("settings saved: %d value(s) changed", changed)
    return RedirectResponse(f"/settings?saved={changed}", status_code=303)


@app.post("/settings/reset")
def reset_settings():
    """Drop every override, returning the install to its environment and defaults.

    Saved credentials go with it, so a browser that was using an override pair is challenged
    on the way back and the env/default pair applies again.
    """
    with db.session() as conn:
        count = settings.reset(conn)
    llm.refresh()
    prompt.refresh()
    log.info("settings reset: %d override(s) cleared", count)
    return RedirectResponse(f"/settings?reset={count}", status_code=303)


@app.post("/settings/test")
async def test_settings(target: str = Form("text")):
    """Probe one endpoint and report back on the settings page.

    Text asks for the model list, which proves URL, auth and reachability without spending a
    completion. Images run one real generation, because a base URL that answers a GET proves
    nothing about /images/generations.
    """
    if target == "image":
        ok, note = await llm.probe_image()
    else:
        ok, note = await llm.probe_text()
    return RedirectResponse(
        f"/settings?probe={quote(target)}&probe_ok={1 if ok else 0}"
        f"&probe_note={quote(note[:380])}",
        status_code=303,
    )


# ---------- background work ----------


async def refresh_summary(scene_id):
    """Rewrite one scene's summary. Best effort.

    Called before the next scene is created, and on a checkpoint inside a long scene. The
    summary is what the sibling lines in every other scene's prompt are built from, so it is
    the continuity mechanism — not decoration.

    It is also the hook the scene's thumbnail hangs off: the summary is the first prose that
    describes the scene as a whole, so it is the moment an image prompt can be built from
    something better than a title. An image is drawn only when the scene has none — a manual
    or already-generated thumb is left alone — and its failure is swallowed, because a scene
    with no picture is fine and a scene with no summary is not.
    """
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
                log.info("drew a thumb for scene %s from its summary", scene_id)
            except Exception:
                log.exception("thumb for scene %s failed — the summary stands", scene_id)
    except Exception:
        log.exception("summary failed for scene %s", scene_id)


async def summarize_if_due(scene_id):
    """Recap the scene once it has passed a checkpoint of turns.

    Fired from the chat job after the reply lands, so it never delays the prose. Only on the
    multiple: scenario-length scenes get a fresh recap every SUMMARY_EVERY turns rather than a
    model call on every single one, and the scene after this one gets one regardless when it
    is created.
    """
    try:
        with db.session() as conn:
            count = db.count_messages(conn, scene_id)
        if count and count % settings.number("SUMMARY_EVERY_MESSAGES", 1, 200) == 0:
            await refresh_summary(scene_id)
    except Exception:
        log.exception("due summary failed for scene %s", scene_id)


async def run_job(job_id, text, hint="", entries=None):
    """Extract in the background, reporting each finished chunk as progress."""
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
    """crunch.sweep() on its own connection, shaped for a worker thread."""
    with db.session() as conn:
        return crunch.sweep(conn, world_id, written)


async def run_cleanup(job_id, world_id, written):
    """Merge and drop the debris from the import that just committed.

    Separate from the commit on purpose. The entries are already on disk in their own
    transaction by the time this runs, so the sweep is additive: if it raises, the job records
    the error and the world keeps every row that was written. The sweep is a chunk of CPU-bound
    matching plus its own SQLite writes, so it goes to a thread — inline it would block the
    loop for the whole pass while the browser waits.

    Merging is world-wide (it never costs prose) but the drop pass is limited to `written`, the
    ids this import inserted.
    """
    try:
        merged, dropped = await asyncio.to_thread(_sweep, world_id, set(written))
        db.finish_job(job_id, {"merged": merged, "dropped": dropped})
        log.info("cleanup job %s on world %s merged %d group(s), dropped %d entr(ies)",
                 job_id, world_id, merged, dropped)
    except Exception as exc:
        log.exception("cleanup job %s failed (world=%s)", job_id, world_id)
        db.fail_job(job_id, reason(exc))


async def run_proposal(job_id, world_id):
    """Ask the model which entries of this world are the same subject.

    The answer is stored raw in the job payload; hydrate() cleans the ids up at render time,
    so a model that invents or repeats an id cannot put anything bad on the review page.
    """
    try:
        with db.session() as conn:
            found = db.entities(conn, world_id)
        catalogue, used, total = crunch.build_catalogue(found)
        if not catalogue:
            db.fail_job(job_id, "This world has no entries to compare.")
            return
        data = await llm.propose_merges(catalogue, used, total)
        groups = data.get("groups") if isinstance(data, dict) else None
        db.finish_job(job_id, {
            "groups": groups or [],
            "used": used,
            "total": total,
        })
        log.info("crunch job %s proposed %d group(s) over %d entries",
                 job_id, len(groups or []), used)
    except Exception as exc:
        log.exception("crunch job %s failed (world=%s)", job_id, world_id)
        db.fail_job(job_id, reason(exc))


async def run_scene(job_id, world_id, timeline_id, title, when, brief):
    """Plan a new scene into being: its opening state first, then its framing.

    The scene's state is part of the draft, not something the first reply has to invent.
    `where`, the opening stamp and the agenda are always asked for — the new scene form has no
    boxes for any of them — so a scene opens somewhere concrete, at a clocked moment, with an
    intent of its own, instead of inheriting the last scene's place and place-in-the-world by
    default. The opening stamp carries a weekday and a date, so a scene is a moment in a
    calendar rather than a mood. Anything the model declines still inherits through add_scene.

    The agenda is planned even though it is spoilery, and flagged as generated so the UI can
    blur it. The clock is seeded from the opening stamp; after that only `time` moves.

    The timeframe and the opening are asked for separately, so the model can place one in a
    different year than the other. `add_scene` repairs that pair on the way in — the clock is
    the detailed fact — so a draft cannot store a scene listed years away from its own clock.

    The scene it follows is recapped before the model is asked to place this one: the sibling
    line in the prompt is built from that summary, and a new scene opening on "not written up
    yet" is exactly the continuity gap this is here to close. That recap is also where the
    previous scene's thumbnail is drawn, if it has none yet.

    Only the fields the caller left empty are asked for otherwise, so anything typed by hand
    comes through untouched. The stock phrases are the floor: if the model errors or answers
    with nothing usable, the scene is still created with a sensible timeframe, start and brief
    rather than the button being dead — the model is an improvement on the seed, not a
    dependency. A transient upstream failure no longer reaches even that floor, because the
    POST itself is retried before it gives up.
    """
    want = ["where", "opened_at", "agenda"]
    for name, value in (("title", title), ("when", when), ("brief", brief)):
        if not value:
            want.append(name)
    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            previous = db.current_scene(conn, timeline_id)
            cast = db.cast(conn, world_id)

        if previous is not None:
            await refresh_summary(previous["id"])

        plan = await llm.plan_scene(world, timeline, previous, cast, want)

        title = (title or plan.get("title") or "").strip()[:80]
        when = (when or plan.get("when") or "").strip()[:80]
        brief = (brief or plan.get("brief") or "").strip()[:400]
        where = (plan.get("where") or "").strip()[:120]
        opened = (plan.get("opened_at") or "").strip()[:120]
        agenda = (plan.get("agenda") or "").strip()[:200]
        if not when:
            when = suggest_when(previous["when_at"] if previous else timeline["time"])
        if not brief:
            brief = suggest_brief()
        if not opened:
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
                agenda_ai=1 if agenda else None,
            )
            # The state is written and stamped here rather than left to the first reply, so
            # the opening turn is not told it is overdue after a manual-looking creation.
            db.set_state(
                conn, scene["id"], scene["location"], scene["time"], scene["agenda"],
                agenda_ai=scene["agenda_ai"],
            )
        db.set_job_scene(job_id, scene["id"])
        db.finish_job(job_id, {"scene_id": scene["id"], "timeline_id": timeline_id})
        log.info("scene job %s created scene %s on timeline %s (opened %s · %s)",
                 job_id, scene["id"], timeline_id, scene["opened_at"], scene["location"])
    except Exception as exc:
        log.exception("scene job %s failed (world=%s timeline=%s)",
                      job_id, world_id, timeline_id)
        db.fail_job(job_id, reason(exc))


async def run_chat(job_id, world_id, timeline_id, scene_id):
    """Stream a reply into a fresh assistant message so the client can watch it land.

    The user turn is written by the request handler, not here — that keeps the transcript
    honest even if the job dies before this function runs. Everything up to and including the
    model call is inside the try, so a failure in prompt assembly (a missing helper, an empty
    cast lookup) lands in the job row instead of vanishing into the loop's exception handler.
    """
    message_id = None
    buf = []
    last = 0.0

    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            scene = scene_or_404(conn, timeline_id, scene_id)
            scenes = db.scenes(conn, timeline_id)
            cast = db.cast(conn, world_id)
            sections = db.rows(
                conn.execute(
                    "SELECT * FROM prompt_section WHERE world_id = ? ORDER BY position",
                    (world_id,),
                )
            )
            history = db.rows(
                conn.execute(
                    "SELECT role, content FROM message WHERE scene_id = ? ORDER BY id",
                    (scene_id,),
                )
            )
            # Counted before the assistant stub is written, so the empty row does not count
            # as a turn that has already had its chance to update the state.
            since_state = db.turns_since_state(conn, scene_id, scene.get("state_at") or "")
            messages = assemble(
                world, timeline, scenes, scene, sections, history, cast,
                turns_since_state=since_state,
            )
            message_id = db.add_message(conn, scene_id, "assistant")

        db.set_job_message(job_id, message_id)

        def on_delta(piece):
            nonlocal last
            buf.append(piece)
            now = time.monotonic()
            if now - last > 0.15:
                last = now
                db.set_message_content(message_id, "".join(buf))

        lookup = make_lookup(world_id)
        state = make_state(scene_id)
        # Upstream 5xx and dropped connections are retried inside generate_stream, but only
        # before the first fragment lands here — buf is the reason a partial round cannot be
        # replayed without doubling the prose.
        reply = await llm.generate_stream(messages, lookup, state, on_delta)
        db.set_message_content(message_id, speech.normalize_reply(reply or "".join(buf), cast))
        log.info("chat job %s wrote %d chars into message %s", job_id, len(reply or ""), message_id)
    except Exception as exc:
        log.exception(
            "chat job %s failed (world=%s timeline=%s scene=%s)", job_id, world_id, timeline_id, scene_id
        )
        # An assistant turn that never got a single character would sit in the transcript as
        # an empty bubble with nothing pointing past it, and the retry controls stay hidden
        # while the job is pending. Drop it so the user turn is last and a plain resend works.
        if message_id is not None:
            try:
                with db.session() as conn:
                    row = db.one(
                        conn.execute(
                            "SELECT content FROM message WHERE id = ?", (message_id,)
                        )
                    )
                    if not ((row or {}).get("content") or "").strip():
                        db.drop_message(message_id)
            except Exception:
                log.exception("could not clear empty message %s", message_id)
        db.fail_job(job_id, reason(exc))
        return

    # Close the job before summarizing. The client reloads on `done` and the summarizer is a
    # whole second round-trip; leaving it in front of the finish holds the stream open and the
    # composer disabled long after the prose is complete.
    db.finish_job(job_id, {"scene_id": scene_id, "message_id": message_id})
    spawn(summarize_if_due(scene_id))


def start_chat(world_id, timeline_id, scene_id):
    """Open a chat job and schedule it. Returns None when one is already running."""
    with db.session() as conn:
        if db.pending_chat(conn, scene_id):
            log.info("scene %s already has a running chat job; not starting another", scene_id)
            return None
        job_id = db.create_job(
            conn, world_id, "chat", 1, timeline_id=timeline_id, scene_id=scene_id
        )
    log.info("chat job %s started (world=%s timeline=%s scene=%s)", job_id, world_id,
             timeline_id, scene_id)
    spawn(run_chat(job_id, world_id, timeline_id, scene_id))
    return job_id


def scene_url(world_id, timeline_id, scene_id, job_id=None):
    """Chat URL, optionally carrying the job that was just started.

    The job id survives the redirect, so the page can show a generation indicator even if the
    job row is already in flight by the time the scene is read back.
    """
    url = f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}"
    return f"{url}?job={job_id}" if job_id else url


@app.get("/login")
def login_alias():
    """The login page is gone; old bookmarks land on the world list after the challenge."""
    return RedirectResponse("/", status_code=303)


@app.get("/logout")
def logout(request: Request):
    """Drop the browser's cached credentials by moving to a new realm.

    Browsers replay Basic credentials for as long as they match the realm, so there is no
    server-side session to destroy — the challenge has to be reissued under a realm the
    browser has no stored pair for, and it prompts again.

    A challenge on its own never terminates, though: the retry the prompt produces is the same
    request, so it is challenged again, with a newer realm, forever. The window is what makes
    it stop. Inside it the arriving credentials are treated as the answer to the challenge we
    just issued and the caller is sent back to the world list; outside it, the challenge is
    (re)issued. Cancelling the prompt leaves the "logged out" page up instead, which is the
    closest thing to staying logged out that Basic has.
    """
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
    """Create a world.

    The first timeline's title goes through db.clean_title(), so the value bound to the
    column is text even if somebody hands in a method by mistake.
    """
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO world (name, description, tone, rules) VALUES (?, ?, ?, ?)",
            (name, description, tone, rules),
        )
        world_id = cur.lastrowid
        db.seed_sections(conn, world_id)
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
    """Delete a world, but only once the caller has typed its name.

    The browser already asks three times — open the panel, type the name, answer the dialog —
    and this is the check underneath all of them, so the guarantee does not rest on JS having
    run. A stale tab, a form resubmit or a click with scripting off all have to arrive with
    the name spelled out. On a near miss nothing is touched and the caller is sent back to the
    world page with the panel open and the reason on it, which puts the retry one edit away
    instead of losing the world to a typo in a different field.

    A hard reload of the POST re-submits it and so reads as the name matching again, which is
    the intended meaning: the world still exists, so nothing surprising happens.

    Thumbs go with it: every file the world, its arcs and its scenes name is unlinked after
    the delete commits. A cascade removes the rows, not the files.
    """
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
                "WHERE t.world_id = ?",
                (world_id, world_id, world_id),
            ).fetchall()
            if r["thumb"]
        ]
        conn.execute("DELETE FROM world WHERE id = ?", (world_id,))
    for name in doomed:
        thumbs.drop(name)
    log.info("world %s (%s) deleted, %d thumb(s) removed", world_id, world["name"], len(doomed))
    return RedirectResponse("/", status_code=303)


@app.get("/worlds/import")
def import_form(request: Request):
    return page(request, "import_new.html", error=None)


async def import_card(request: Request, data: bytes, name: str):
    try:
        payload = cards.build_world(cards.load(data), name)
    except cards.CardError as exc:
        return page(request, "import_new.html", error=str(exc))

    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO world (name, description, tone, rules, source_text) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                payload["name"],
                payload["description"],
                payload["tone"],
                payload["rules"],
                payload["source_text"],
            ),
        )
        world_id = cur.lastrowid
        db.seed_sections(conn, world_id)
        cur = conn.execute(
            "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
            (world_id, db.clean_title(db.FIRST_TIMELINE, "Timeline1")),
        )
        db.add_scene(conn, cur.lastrowid, "Scene 1")
        _, used = llm.plan_chunks(payload["source_text"])
        job_id = db.create_job(conn, world_id, "card", used)

    spawn(run_job(job_id, payload["source_text"], cards.CARD_HINT, payload["seed_entries"]))
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@app.post("/worlds/import")
async def import_world(
    request: Request,
    name: str = Form(""),
    text: str = Form(""),
    file: UploadFile = File(None),
):
    stem = ""
    if file is not None and file.filename:
        data = await file.read()
        stem = Path(file.filename).stem
    else:
        data = text.encode("utf-8", "replace")

    if not data.strip():
        return page(request, "import_new.html", error="Nothing to import.")

    if cards.looks_like_card(data):
        return await import_card(request, data, name.strip() or stem)

    raw = data.decode("utf-8", "replace")
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO world (name, source_text) VALUES (?, ?)",
            (name.strip() or stem or "Imported world", raw),
        )
        world_id = cur.lastrowid
        db.seed_sections(conn, world_id)
        cur = conn.execute(
            "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
            (world_id, db.clean_title(db.FIRST_TIMELINE, "Timeline1")),
        )
        db.add_scene(conn, cur.lastrowid, "Scene 1")
    return RedirectResponse(f"/worlds/{world_id}/import", status_code=303)


@app.get("/worlds/{world_id}/import")
def import_page(request: Request, world_id: int):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        job = running_import(conn, world_id)
    return import_page_ctx(request, world, drafts=None, error=None, job=job)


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

    # One extraction per world: re-clicking while one is in flight follows it rather than
    # doubling the work and the spend.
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
    """Machine-readable job state. Also the first thing the chat page probes on load, so a
    job that failed during the redirect shows its error instead of an idle-looking page."""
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
            "created": job["created"],
        }
    )


@app.get("/jobs/{job_id}/stream")
async def job_stream(job_id: int, cursor: int = 0):
    """Server-sent events carrying the assistant message a chat job is writing into.

    Segments are emitted, not raw text, so the client can attribute each beat to a speaker
    without reimplementing the tag parser. Each event carries the whole message, which keeps
    a re-attribution honest when a speaker tag arrives a few characters late. `cursor` is
    accepted for old clients and otherwise unused. The job runs independently of this
    connection.
    """
    async def events():
        last = ""
        while True:
            with db.session() as conn:
                job = db.get_job(conn, job_id)
                if job is None:
                    yield "event: error\ndata: " + json.dumps({"message": "Job vanished."}) + "\n\n"
                    return
                # Status before text: the writer stores content and only then flips to done,
                # so reading status first means a done status guarantees the body is whole.
                status = job["status"]
                message = job["message"]
                message_id = job["message_id"]
                cast = db.cast(conn, job["world_id"])
                text = ""
                if message_id:
                    row = db.one(
                        conn.execute(
                            "SELECT content FROM message WHERE id = ?", (message_id,)
                        )
                    )
                    text = (row or {}).get("content") or ""

            if text != last:
                last = text
                payload = json.dumps({"segments": speech.parse(text, cast)})
                yield "event: segments\ndata: " + payload + "\n\n"

            # `cancelled` closes like `done`: nothing more will be written, and leaving the
            # stream open would spin the EventSource forever.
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
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        job = job_or_404(conn, job_id)

    if job["world_id"] != world_id:
        raise HTTPException(404)
    if job["status"] != "done":
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    return import_page_ctx(request, world, drafts=json.loads(job["payload"]), error=None)


@app.post("/worlds/{world_id}/import/commit")
async def import_commit(request: Request, world_id: int):
    """Write the reviewed entries, then hand cleanup to a job and leave.

    The writes are deliberately in a **separate, short transaction** that commits before any
    sweeping. When the sweep shared that transaction, anything it raised rolled the entries
    back with it, and because the sweep is a chunk of CPU-bound matching the request could
    still be running long after the browser was ready to move on — so navigating away from a
    slow commit could land you on a world with nothing in it. Saving first makes the entries
    unconditionally durable: the sweep is now purely additive, and it failing costs you a
    banner, not the import.

    Two more things live here because they can stop the save before it starts:

    * **Field ceiling.** A character card seeds a preview row per lorebook entry and the
      extraction chunk cap is 60 passages, so the four-fields-per-entry POST is routinely in
      the thousands; the default 1000-field limit rejects the whole thing with "Too many
      fields" before a row is written. MAX_FIELDS covers 5000 rows, with a TypeError fallback
      for a Starlette old enough not to take the kwargs.
    * **Colour scans.** db.add_entities() allocates every speaker colour in one pass instead
      of re-reading the used set per row, which keeps the transaction short at this size.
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

    rows = []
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
            content = (form.get(f"content_{i}") or "").strip()
            if not name or not content:
                continue
            rows.append((
                form.get(f"kind_{i}"),
                name,
                (form.get(f"keywords_{i}") or "").strip(),
                content,
            ))
        written = set(db.add_entities(conn, world_id, rows)) if rows else set()

    # Everything above is committed. From here on a failure is cosmetic.
    if not written:
        return RedirectResponse(f"/worlds/{world_id}", status_code=303)

    try:
        with db.session() as conn:
            job_id = db.create_job(conn, world_id, "cleanup", len(written))
        spawn(run_cleanup(job_id, world_id, written))
    except Exception:
        log.exception("could not queue cleanup for world %s", world_id)
        return RedirectResponse(f"/worlds/{world_id}", status_code=303)

    return RedirectResponse(f"/worlds/{world_id}/cleanup/{job_id}", status_code=303)


@app.get("/worlds/{world_id}/cleanup/{job_id}")
def cleanup_page(request: Request, world_id: int, job_id: int):
    """The wait between "entries saved" and "world page".

    A job that already closed bounces straight through to the world page, so a refresh here is
    never a dead end. The sweep is bounded work, so there is no progress bar — just the spinner
    and the job id.
    """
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
    """Queue the model pass. Returns at once and lets the page poll the job."""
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
    """Propose duplicates to merge and dead entries to drop. Read-only until committed.

    Lexical groups render immediately. `job` is a model pass: while it runs the page polls it,
    and once it lands its groups are hydrated onto the same form so both passes share one
    review page and one commit.
    """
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
    )


@app.post("/worlds/{world_id}/crunch")
async def crunch_commit(request: Request, world_id: int):
    """Apply checked groups, then drop checked dead entries.

    Every rendered group posts three fields per member (a `keep_N` radio, a `group_N` hidden
    id and a `skip_N` box) on top of the `dead` boxes, so the field count tracks how much was
    found, not how big the world is. At crunch.MAX_GROUP × a full catalogue that is several
    thousand fields — past Starlette's 1000 default, which rejects the POST outright instead of
    applying any of it.

    The group indices are read off the payload rather than counted to a fixed number, so a
    hard-coded cap cannot silently leave the tail of a long review unapplied. A group is only
    visited if its hidden ids actually arrived.
    """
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
            if crunch.apply(conn, keep, ids, mode):
                merged += 1

        # After the merges, so an id that was absorbed and also listed as dead is simply
        # already gone; deleting a missing row is a no-op.
        dead_ids = [
            int(x) for x in form.getlist("dead") if str(x).strip().isdigit()
        ]
        if dead_ids:
            db.delete_entities(conn, dead_ids)
            dropped = len(dead_ids)

    log.info("crunch on world %s merged %d group(s), dropped %d entr(ies)",
             world_id, merged, dropped)
    return RedirectResponse(
        f"/worlds/{world_id}/crunch?merged={merged}&dropped={dropped}", status_code=303
    )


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
    """The world page. `merged`/`dropped` report the cleanup that follows an import.

    `cleanup` is the id of the job that ran it: the counts of a finished pass are read from the
    job's payload rather than passed in the URL, and a failed pass is reported here as a
    banner — the entries it never got to are already on disk either way.

    `delete` is the outcome of a delete attempt that came back: `mismatch` means the typed name
    missed and the panel is re-rendered open with the reason on it, `typed` carried along so
    the box keeps what was actually entered.

    `thumb_error` is a rejected upload or a failed draw, `thumb_job` a draw that has just
    landed; both are one-line banners over the thumb block.

    The timeline list is labelled on the way out and reports how many titles here still read
    as a repr, with the fix beside it: this is the page the repair lands back on, so a pass
    that could not get the lock is visible here rather than silent.

    A timeline link here opens the arc, not its newest scene: the arcs are the map, and
    resuming is a choice made from the arc rather than one made for you.

    Read-only apart from cast_colors(), which stamps a colour onto an NPC that has none. No
    code path here can delete an entity, so a refresh is always non-destructive.
    """
    failure = ""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entities = db.entities(conn, world_id)
        colors = db.cast_colors(conn, world_id)
        broken = db.broken_titles(conn, world_id)
        timelines = db.rows(
            conn.execute(
                "SELECT t.*, (SELECT COUNT(*) FROM scene s WHERE s.timeline_id = t.id) AS scene_count, "
                "(SELECT COUNT(*) FROM message m JOIN scene s ON s.id = m.scene_id "
                " WHERE s.timeline_id = t.id) AS turn_count "
                "FROM timeline t WHERE t.world_id = ? ORDER BY t.created DESC",
                (world_id,),
            )
        )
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


@app.post("/worlds/{world_id}/entities")
def add_entity(
    world_id: int,
    kind: str = Form("npc"),
    name: str = Form(...),
    keywords: str = Form(""),
    content: str = Form(""),
):
    """Add an entity by hand. Name is required; the body is trimmed but optional.

    The body used to be the trap: a body-less row was deleted by the next import commit,
    world-wide and without a word. The sweep is now scoped to the ids an import itself
    writes, so whatever goes in here stays.

    Kind defaults to npc because NPCs are the cast: they are the only kind the scene picker
    and the tag parser will offer, so anything typed in to be played has to land as one.
    """
    name = name.strip()
    content = content.strip()
    with db.session() as conn:
        world_or_404(conn, world_id)
        if name:
            db.add_entity(conn, world_id, kind, name, keywords.strip(), content)
    return RedirectResponse(f"/worlds/{world_id}", status_code=303)


@app.post("/worlds/{world_id}/entities/{entity_id}/delete")
def delete_entity(world_id: int, entity_id: int):
    with db.session() as conn:
        conn.execute("DELETE FROM entity WHERE id = ? AND world_id = ?", (entity_id, world_id))
    return RedirectResponse(f"/worlds/{world_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines")
def create_timeline(world_id: int, title: str = Form("")):
    """Create an arc.

    The title comes through db.clean_title(), so an empty submit gets a name instead of a
    blank row and a method that slipped in as the value is normalised before it is bound.
    """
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


@app.post("/worlds/{world_id}/timelines/{timeline_id}/delete")
def delete_timeline(world_id: int, timeline_id: int):
    """Delete an arc, going through db.drop_timeline so its thumbs come with it."""
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        db.drop_timeline(conn, timeline_id)
    return RedirectResponse(f"/worlds/{world_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/branch")
def branch_timeline(world_id: int, timeline_id: int):
    """Fork a whole timeline, transcripts included."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        new_id = db.branch_timeline(conn, world_id, timeline)
    return RedirectResponse(f"/worlds/{world_id}/timelines/{new_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/mode")
def update_mode(
    request: Request,
    world_id: int,
    timeline_id: int,
    scene_id: int,
    mode: str = Form("narrator"),
    player: str = Form(""),
):
    """Set the point of view for this scene.

    A cast chip posts a hidden mode and a hidden name, so the pair always arrives together.
    The name is also folded onto the cast's own spelling where one matches: the tag parser and
    the stored player are case-sensitive even though the colour lookup is not, and a chip
    carries the canonical spelling while a typed name does not.

    The chat page posts this with fetch and asks for JSON, so switching character does not
    reload the transcript. The transcript does still have to be re-attributed, though — the
    player is the fallback that turns their untagged beats into speech — so the response
    carries the re-parsed user turns for the client to swap in. Plain form posts (no JS, or a
    failed fetch) get the old redirect.
    """
    wants_json = "application/json" in request.headers.get("accept", "")
    player = player.strip()
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        if player:
            known = {n.lower(): n for n in db.cast(conn, world_id)}
            player = known.get(player.lower(), player)
        mode = normalize_mode(mode)
        conn.execute(
            "UPDATE scene SET mode = ?, player = ? WHERE id = ?",
            (mode, player, scene["id"]),
        )
        if not wants_json:
            pass
        else:
            cast = db.cast(conn, world_id)
            colors = db.cast_colors(conn, world_id, player)
            beats = {}
            for m in db.rows(
                conn.execute(
                    "SELECT id, content FROM message WHERE scene_id = ? AND role = 'user' "
                    "ORDER BY id",
                    (scene_id,),
                )
            ):
                beats[str(m["id"])] = speech.parse_message(m["content"], cast, player)
            payload = {
                "mode": mode,
                "player": player,
                "tint": colors.get(player.lower(), ""),
                "user_beats": beats,
            }

    if not wants_json:
        return RedirectResponse(
            f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}", status_code=303
        )
    return JSONResponse(payload)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/when")
def update_when(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    when: str = Form(""),
):
    """Hand-edit the scene's timeframe.

    The agent keeps it current by itself; this is the overrule, for a date it got wrong or a
    scene created before the field existed. db.set_scene_when restamps the scene so the turn
    after a manual fix is not immediately told its state is overdue.

    This is the one place a different year is a correction rather than a mistake, so the
    opening and the clock move onto the new day with it — leaving the clock behind would show
    the scene happening years before its own `now`, which is exactly what is being fixed. Each
    keeps its own time of day.
    """
    when = when.strip()
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        if when:
            db.set_scene_when(conn, scene["id"], when)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/opened")
def update_opened(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    opened: str = Form(""),
):
    """Hand-correct the scene's opening stamp.

    The one state field the model never rewrites, so this is the only way it can be wrong and
    stay wrong. It is expected to carry a weekday, a date and a clock time — and db.
    set_scene_opened takes the timeframe's day with it when the correction lands in another
    year, so the pair cannot be left split by the fix meant to repair it.
    """
    opened = opened.strip()
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        if opened:
            db.set_scene_opened(conn, scene["id"], opened)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/brief")
def update_brief(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    brief: str = Form(""),
):
    """Hand-edit what the scene is for. Blank is allowed — it just stops steering."""
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        db.set_scene_brief(conn, scene["id"], brief)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/state")
def update_state(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    location: str = Form(""),
    time: str = Form(""),
    agenda: str = Form(""),
):
    """Hand-edit this scene's state.

    The state hangs off the scene, not the timeline, because it depends on when the scene
    happens: two scenes days apart cannot share a location or a clock. Goes through
    db.set_state, so the stamp resets and the model is not immediately told the state is
    overdue after you have just written it yourself.

    The form carries no timeframe box, so the stored one is passed through untouched unless
    the new clock lands in another year — db.set_state repairs that itself, from the clock.

    `agenda_ai=0` on the way through: an agenda you typed is yours, so it stops being blurred.
    """
    with db.session() as conn:
        scene = scene_or_404(conn, timeline_id, scene_id)
        db.set_state(conn, scene["id"], location, time, agenda, agenda_ai=0)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}", status_code=303
    )


@app.get("/worlds/{world_id}/timelines-panel")
def timeline_panel(request: Request, world_id: int):
    """The timeline view as an overlay fragment, fetched when a world is picked.

    A fragment (no base.html) because worlds.js injects it into the sheet. The URL is
    deliberately not under `/timelines/`, so it can never be mistaken for a typed
    `timeline_id` route no matter what order things are declared in.

    Every timeline opens onto its scenes here rather than onto a resume link, so picking a
    world shows the arcs and picking an arc shows the order of its scenes. The standalone page
    and this share world_timelines(), so the sheet is never a different set of facts than the
    page it stands in for — including the labelled titles.

    Thumbs are drawn from the standalone pages, not here: the sheet has no wait surface of its
    own, so it shows whatever is already stored.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timelines = world_timelines(conn, world_id)
    return page(request, "_timelines_panel.html", world=world, timelines=timelines)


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
    """Every arc in the world with its scenes laid out in order, newest arc first.

    The standalone twin of the overlay panel: reached by middle-click, by ctrl-click, by a
    reload while the sheet is up, or with JS off. It carries a link back into the overlay.

    It is also where the title repair lands and where its result is read back, because this is
    the page that shows the titles: `collapsed` and `renamed` are the pass's counts, `broken`
    is how many titles still read as a repr after it (non-zero means it lost the write lock or
    missed a row) and `repair_error` is why it failed outright.

    The redirect used to come back to the world page, which by then had no repair section on
    it, so every outcome — success, partial, failure — was indistinguishable from nothing
    having happened.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timelines = world_timelines(conn, world_id)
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
    )


@app.get("/worlds/{world_id}/timelines/repair")
def repair_titles(world_id: int):
    """Rewrite titles stored as a broken repr and collapse empty duplicate arcs.

    **Declaration order matters.** `timeline_id` is typed `int`, so a route registered after
    `/worlds/{world_id}/timelines/{timeline_id}` never sees the request: "repair" goes to the
    int converter and comes back as
    `int_parsing — Input should be a valid integer, unable to parse string as an integer`
    without ever reaching a handler. This one is declared first, so it wins.

    A plain GET, because the pass is idempotent and cannot cost prose: it only drops timelines
    holding zero messages and only rewrites titles that are already a repr. Two clicks, a
    refresh or a prefetch all land on the same result.

    **It is a write, and writes lose.** A reply streaming into a scene, an import or a cleanup
    sweep all hold the SQLite write lock; once `busy_timeout` expires the whole pass rolls back
    and the titles are untouched. That always looked like success, because the redirect went to
    a page with no repair section on it. So the count of titles still broken is read back
    inside the same session and carried to the page, and a raised pass carries its reason
    there too — a failure now says so, with the remedy, instead of quietly doing nothing.

    Scoped to one world so repairing what is on screen cannot change anything under you
    elsewhere. `strict=True` makes the failure raise so it can be caught; because the pass is
    one transaction, the rollback also means a failed pass changes nothing at all.
    """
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
    log.info("repaired titles on world %s: collapsed %d, renamed %d, %d still broken",
             world_id, collapsed, renamed, broken)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines?collapsed={collapsed}&renamed={renamed}&broken={broken}",
        status_code=303,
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
                "SELECT s.*, (SELECT COUNT(*) FROM message m WHERE m.scene_id = s.id) AS turn_count "
                "FROM scene s WHERE s.timeline_id = ? ORDER BY s.position, s.id",
                (timeline_id,),
            )
        )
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
    )


@app.get("/worlds/{world_id}/scenes-draft/{job_id}")
def scene_draft_page(request: Request, world_id: int, job_id: int):
    """The wait while a blank scene is being drafted, and the way through to the result.

    The route sits beside `/scenes/` rather than under it, so it can never be read as a scene
    id. A job that has already closed bounces straight on — into the scene it made, or back
    here rendered as a failure — so a reload is never a dead end.

    The whole job row is handed to the template, not just a flag: its `id` is what the poll
    script interpolates, and a bare boolean here renders "Job #" with no number and, worse,
    `const jobId = ;` — a syntax error that leaves the page unable to poll at all. The row is
    also where the failure page reads its message from.
    """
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
    """Append the next scene, handing every blank field to the model.

    Three fields drive a scene and any of them may arrive empty. A blank timeframe used to be
    filled with a stock phrase and a blank title with a number, which read as filler even when
    the world was rich enough to do better; now a blank title, timeframe or brief is the
    model's to invent, out of the world, the scene it follows and that scene's state.

    Whether or not the form was filled, the scene is always opened: a start stamp with a
    weekday, a date and a clock time, and an agenda. Both are model work on the drafting path.
    The all-typed path has no round-trip to spend, so it stamps the start locally from the
    timeframe and carries the agenda forward unblurred.

    Drafting runs as a job because it is a round-trip: the POST lands on a waiting page that
    polls it, and the page bounces into the finished scene. One draft per timeline at a time —
    a second click follows the first job instead of spending another. The stock phrases are
    still the floor if the model fails, so the button is never dead.

    With all three typed there is nothing to invent and the scene is written at once, but its
    state is still stamped from what it inherited — a new scene is never stateless — and the
    scene before it is recapped in the background so the sibling line is there for the first
    reply. `suggest_opened` anchors the opening on the typed timeframe, and db.add_scene
    reconciles the pair, so the two cannot land in different years.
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
        if title and when and brief:
            previous = db.current_scene(conn, timeline_id)
            previous_id = previous["id"] if previous else None
            opened = suggest_opened(when)
            scene = db.add_scene(
                conn, timeline_id, title, when_at=when, brief=brief,
                opened_at=opened, time=opened, agenda_ai=0,
            )
            db.set_state(
                conn, scene["id"], scene["location"], scene["time"], scene["agenda"],
                agenda_ai=0,
            )
            scene_id = scene["id"]
        else:
            job_id = db.create_job(conn, world_id, "scene", 1, timeline_id=timeline_id)

    if scene_id is not None:
        # The recap is spawned rather than awaited here: every field was typed, so the page
        # can go straight into the scene and the summary only has to beat the first reply.
        if previous_id is not None:
            spawn(refresh_summary(previous_id))
        return RedirectResponse(
            f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}", status_code=303
        )

    spawn(run_scene(job_id, world_id, timeline_id, title, when, brief))
    return RedirectResponse(f"/worlds/{world_id}/scenes-draft/{job_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/delete")
def delete_scene(world_id: int, timeline_id: int, scene_id: int):
    """Delete one scene, its transcript, the jobs that point at it and its thumb.

    The dependants are cleared by hand rather than left to the cascade: a database migrated
    from the pre-timeline layout carries a `job.scene_id` that was only bolted on with ALTER
    TABLE, and a bolted-on column has no foreign key, so nothing cascades from it. Messages go
    for the same reason and because a transcript with no scene can never be read again.

    Nothing is created in its place. A timeline is allowed to stand empty — the page then says
    so and offers the New scene form — because a replacement scene appearing the instant you
    deleted one reads exactly like the delete having failed, which is what it used to do.
    """
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        scene = scene_or_404(conn, timeline_id, scene_id)
        conn.execute("DELETE FROM job WHERE scene_id = ?", (scene_id,))
        conn.execute("DELETE FROM message WHERE scene_id = ?", (scene_id,))
        conn.execute(
            "DELETE FROM scene WHERE id = ? AND timeline_id = ?", (scene_id, timeline_id)
        )
    thumbs.drop(scene["thumb"])
    log.info("scene %s deleted from timeline %s", scene_id, timeline_id)
    return RedirectResponse(f"/worlds/{world_id}/timelines/{timeline_id}", status_code=303)


@app.get("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}")
def chat(
    request: Request,
    world_id: int,
    timeline_id: int,
    scene_id: int,
    trip: int = 0,
    job: int = 0,
    thumb_error: str = "",
    thumb_job: int = 0,
):
    """The scene surface. `job` is the generation the caller was redirected from, if any.

    It is adopted when it belongs to this scene and has not closed cleanly, so a job that
    failed during the redirect still renders its error instead of leaving you on a page that
    looks idle. A job that already finished yields a plain page with the finished reply.

    The scene's thumbnail lives in the settings drawer rather than on the bar: the bar is
    already the thing that folds away to give the transcript room, so it is the last place that
    should gain height.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_or_404(conn, timeline_id, scene_id)
        entities = db.entities(conn, world_id)
        colors = db.cast_colors(conn, world_id, scene["player"])
        messages = db.rows(
            conn.execute("SELECT * FROM message WHERE scene_id = ? ORDER BY id", (scene_id,))
        )
        pending = db.pending_chat(conn, scene_id)
        if pending is None and job:
            started = db.get_job(conn, job)
            if started and started["scene_id"] == scene_id and started["status"] in ("running", "error"):
                pending = started
        # db.cast() is the single definition of "who can speak", shared with the tag parser
        # and the colour map. The current player is prepended when it is no longer in that
        # list (renamed entity, or a name typed by hand) so the chip for whoever you already
        # are is always there to confirm or switch away from.
        cast = db.cast(conn, world_id)
        if scene["player"] and scene["player"] not in cast:
            cast.insert(0, scene["player"])
    label_timeline(timeline)
    label_scene(scene)
    return page(
        request,
        "chat.html",
        world=world,
        timeline=timeline,
        scene=scene,
        entities=entities,
        colors=colors,
        messages=messages,
        pending=pending,
        cast=cast,
        error=None,
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        thumb_ai=llm.can_image(),
        thumb_action=f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb",
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/message")
def send_message(
    request: Request,
    world_id: int,
    timeline_id: int,
    scene_id: int,
    content: str = Form(""),
    action: str = Form("send"),
):
    """Write the turn here, then hand generation to a job.

    `action=add` writes the turn and stops, so you can voice several characters in a row.
    An empty box with `action=send` writes nothing and just asks for the next reply.
    """
    content = content.strip()
    add_only = action == "add"

    if not content and add_only:
        return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)

    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        scene_or_404(conn, timeline_id, scene_id)
        if content:
            db.add_message(conn, scene_id, "user", content)
        busy = bool(db.pending_chat(conn, scene_id))

    job_id = None
    if not add_only and not busy:
        job_id = start_chat(world_id, timeline_id, scene_id)
    return RedirectResponse(
        scene_url(world_id, timeline_id, scene_id, job_id), status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/rewind")
def rewind_scene(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    message_id: int = Form(...),
    resume: str = Form("0"),
):
    """Drop the transcript from message_id on. Optionally regenerate the open turn."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        scene_or_404(conn, timeline_id, scene_id)
        if db.pending_chat(conn, scene_id):
            return RedirectResponse(
                scene_url(world_id, timeline_id, scene_id), status_code=303
            )
        db.rewind(conn, scene_id, message_id)
        last = db.last_message(conn, scene_id)

    job_id = None
    if resume == "1" and last and last["role"] == "user":
        job_id = start_chat(world_id, timeline_id, scene_id)
    return RedirectResponse(
        scene_url(world_id, timeline_id, scene_id, job_id), status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/branch")
def branch_scene(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    message_id: int = Form(0),
):
    """Fork a brand-new timeline at a message: earlier scenes and the prefix come along."""
    url = f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}"
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_or_404(conn, timeline_id, scene_id)
        if db.pending_chat(conn, scene_id):
            return RedirectResponse(url, status_code=303)
        new_timeline, new_scene = db.branch_timeline_from_scene(
            conn, world_id, timeline, scene, message_id
        )
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{new_timeline}/scenes/{new_scene}", status_code=303
    )


@app.get("/worlds/{world_id}/prompt")
def prompt_editor(request: Request, world_id: int):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        sections = db.rows(
            conn.execute(
                "SELECT * FROM prompt_section WHERE world_id = ? ORDER BY position", (world_id,)
            )
        )
    return page(request, "prompt.html", world=world, sections=sections, saved=False)


@app.post("/worlds/{world_id}/prompt")
async def save_prompt(request: Request, world_id: int):
    form = await request.form()
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        sections = db.rows(
            conn.execute(
                "SELECT * FROM prompt_section WHERE world_id = ? ORDER BY position", (world_id,)
            )
        )
        for s in sections:
            sid = str(s["id"])
            conn.execute(
                "UPDATE prompt_section SET title = ?, content = ?, enabled = ? WHERE id = ?",
                (
                    form.get(f"title_{sid}", s["title"]),
                    form.get(f"content_{sid}", s["content"]),
                    1 if form.get(f"enabled_{sid}") else 0,
                    s["id"],
                ),
            )
        conn.execute(
            "UPDATE world SET raw_prompt = ?, use_raw_prompt = ? WHERE id = ?",
            (
                form.get("raw_prompt", ""),
                1 if form.get("use_raw_prompt") else 0,
                world_id,
            ),
        )
        sections = db.rows(
            conn.execute(
                "SELECT * FROM prompt_section WHERE world_id = ? ORDER BY position", (world_id,)
            )
        )
    return page(request, "prompt.html", world=world, sections=sections, saved=True)
