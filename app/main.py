import asyncio
import base64
import json
import logging
import math
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import MutableHeaders

from . import accounts, backup, build, cards, crunch, db, fields, llm, presets, prose, prompt, settings, social, speech, tenancy, thumbs, translate, writer
from .prompt import (
    MODE_LABELS,
    assemble,
    normalize_mode,
    resolve_when,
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
RGB = re.compile(r"rgb\(\s*(\d{1,3})[\s,]+(\d{1,3})[\s,]+(\d{1,3})\s*\)", re.I)

_realm_serial = 0
_logout_at = 0.0
LOGOUT_WINDOW = 60.0

_loop = None
_tasks = set()

_cancel = {}

# Who the turn is about to attribute the next beat to, per running job. Written by the
# publish step from the reply's raw tail and read by the SSE loop, so the live transcript
# can show a typing indicator under the right name instead of going dead between
# paragraphs. A running job only - a finished one has nothing to hint at.
_hints = {}


def _jkey(job_id):
    """How the in-memory job maps key a job: by account *and* job id.

    Job ids come from each account's own database, so two accounts can both own a job 7.
    `_cancel` and `_hints` live in the one process, so a bare id would let one account's
    cancel flag stop the other's turn. The account slug rides along in the key.
    """
    return (tenancy.current() or "", int(job_id))

CANCEL_POLL = 0.1
CANCEL_TTL = 3600.0

MAX_FILES = 200
MAX_FIELDS = 40000
MAX_CARDS = 20
MAX_IMPORT_BYTES = 24 * 1024 * 1024


def reason(exc):
    return str(exc) or exc.__class__.__name__


def _age_seconds(stamp):
    """Seconds since a SQLite `datetime('now')` stamp (UTC). Unreadable reads as ancient."""
    try:
        when = datetime.strptime(str(stamp)[:19], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except (TypeError, ValueError):
        return 10 ** 9
    return max(0.0, (datetime.now(timezone.utc) - when).total_seconds())


# Where a streamed reply can be cut for the live transcript.
#
# The reply is published paragraph by paragraph, and a blank line is the obvious boundary. It is
# not the only one the model writes: beats often arrive on consecutive lines with no blank line
# between them, and keying on the blank line alone left the whole reply sitting in the buffer
# until the turn closed — the reply arrived in one piece however slowly it streamed. Four
# boundaries are safe, and the furthest one wins:
#
#   * the end of a blank line — a paragraph boundary;
#   * the start of a beat tag — the beat before it is finished even with no blank line.
#
# Both sit where a beat has finished, so what is published is whole and never re-parsed into a
# larger beat a moment later: a cut inside a sentence would land half a beat, the next event
# would carry it grown, and the live view would re-fade the same bubble on every sentence.
# Anything between two boundaries is a half-written sentence and is held back.
_BEAT_START = re.compile(
    r"^[ \t]*\[[ \t]*(?:char|npc|speaker|asleep)[ \t]*:[^\]\n]*\]"
    r"|^[ \t]*\[[ \t]*(?:guide|narrator)[ \t]*\]",
    re.M,
)
_BLANK_LINE = re.compile(r"\n[ \t]*\n")


def _stream_cut(text):
    """The furthest offset in `text` where a finished beat ends."""
    if not text:
        return 0
    cuts = [m.end() for m in _BLANK_LINE.finditer(text)]
    cuts += [m.start() for m in _BEAT_START.finditer(text) if m.start() > 0]
    return max(cuts) if cuts else 0


_TAG_HINT = re.compile(
    r"\[[ \t]*(?:char|npc|speaker|asleep)[ \t]*:([^\]\n]+)\]"
    r"|\[[ \t]*(?:guide|narrator)[ \t]*\]",
    re.I,
)


def _hint_for(job_id, text):
    """Record who is mid-sentence in `text`, or clear the hint when nobody is.

    A beat tag sitting at the very end of the buffer with no prose behind it yet is the next
    speaker, written but not yet answered. When every tag already has its words the hint is
    dropped, so the indicator disappears the moment the paragraph lands.
    """
    matches = list(_TAG_HINT.finditer(text or ""))
    if not matches:
        _hints.pop(_jkey(job_id), None)
        return
    last = matches[-1]
    after = text[last.end():].strip()
    if after:
        _hints.pop(_jkey(job_id), None)
        return
    name = (last.group(1) or "").strip()
    if name:
        _hints[_jkey(job_id)] = name
    else:
        _hints.pop(_jkey(job_id), None)


def _prune_cancel():
    if not _cancel:
        return
    cutoff = time.monotonic() - CANCEL_TTL
    for key, at in list(_cancel.items()):
        if at < cutoff:
            _cancel.pop(key, None)


async def _race(job_id, call, partial=None):
    task = asyncio.ensure_future(call)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL)
            if task in done:
                return task.result(), False
            if _jkey(job_id) in _cancel:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("chat job %s: aborted call raised", job_id)
                return (partial() if partial else ""), True
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
        raise



def day_of_when(text):
    return " ".join((text or "").split())[:80] or "today"


def _form_flag(value):
    """A form checkbox or toggle as a bool.

    `bool()` on a FastAPI `Form` string is wrong for every falsy value that is not empty:
    `bool("0")` is True, so a hidden `value="0"` posted beside an unticked box (the pattern
    the settings page and these toggles use) read back as "on". Only an explicit on-word
    counts as true, the same rule `settings.flag` applies to stored values.
    """
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _same_day(first, second):
    """True when two stamps land on the same date, whatever grain or prose they use.

    The model writes its opening stamp as prose ("Friday, December 25, 2026, before dawn") while
    a resolved timeframe is the bare ISO day, so comparing the two as text always read as a
    disagreement and rewrote a correct stamp.
    """
    a = fields.date_parts(first)
    b = fields.date_parts(second)
    if not a or not b:
        return db.day_of(first).lower() == db.day_of(second).lower()
    if a[0] != b[0]:
        return False
    if a[1] is not None and b[1] is not None and a[1] != b[1]:
        return False
    if a[2] is not None and b[2] is not None and a[2] != b[2]:
        return False
    return True


def _day_label(text):
    """A stamp's day with its weekday, the shape the opener is built in."""
    parts = fields.date_parts(text)
    if parts and parts[1] and parts[2]:
        day = date(parts[0], parts[1], parts[2])
        return f"{day.strftime('%A')} {day.isoformat()}"
    return day_of_when(text)


def back_to(back, world_id, default):
    """Where a form asked to return to, when it names this world's own page.

    The prefix is matched on a path boundary: a bare `startswith("/worlds/2")` also accepted
    `/worlds/20/…`, and the odd shapes `_safe_back` guards against (a scheme-relative `//host`,
    an `@`, an embedded newline) are refused here too rather than echoed into a redirect.
    """
    dest = (back or "").strip()
    root = f"/worlds/{world_id}"
    # This world's own page: exactly the root, or a path/fragment/query below it. Matched on
    # a boundary so `/worlds/2` does not accept `/worlds/20/...`, while keeping the
    # `/worlds/2#prompt` fragment the extras form posts.
    if not (dest == root or dest[: len(root) + 1] in (root + "/", root + "#", root + "?")):
        return default
    if "//" in dest or "@" in dest or "\n" in dest or "\r" in dest:
        return default
    return dest


def _archive_reply(request, payload, back, world_id, default):
    """JSON for the archive fetch calls, a redirect for its plain forms."""
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse(payload)
    return RedirectResponse(back_to(back, world_id, default), status_code=303)


async def _json_body(request):
    """The request's JSON body as a dict, or {} when it is missing or not an object.

    A JSON route that assumes a body can be parsed raises 500 on a malformed or absent one —
    which is the API's normal error case, not a server fault. Callers read keys with `.get`
    and validate before indexing; an empty dict therefore falls into their own 400 path.
    """
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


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


async def _backup_loop():
    """Take a scheduled copy of the database while BACKUP_ENABLED is on.

    Polls every five minutes rather than sleeping the whole interval in one go, so a change
    to BACKUP_ENABLED / BACKUP_INTERVAL_HOURS on the settings page takes effect without a
    restart. "Due" is judged per account from that account's newest backup file's mtime —
    backups are per-account files, so judging from the newest file anywhere would let one
    account's fresh copy (or a manual "Backup now") starve every other account. A restart
    therefore never forgets when a copy ran, and an account with no backups gets one on the
    first pass.
    """
    while True:
        try:
            if settings.flag("BACKUP_ENABLED"):
                interval = settings.number("BACKUP_INTERVAL_HOURS", 1, 720)
                keep = settings.number("BACKUP_KEEP_DAYS", 1, 3650)
                for slug in backup.due(interval):
                    log.info("scheduled backup for %s", slug or "the default database")
                    await asyncio.to_thread(backup.run, keep, slug)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("scheduled backup failed")
        await asyncio.sleep(300)


def _human_size(n):
    try:
        size = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


@asynccontextmanager
async def lifespan(app):
    global _loop
    _loop = asyncio.get_running_loop()

    try:
        accounts.bootstrap()
    except Exception:
        log.exception(
            "\n"
            "=============================================================\n"
            " Could not open the account store at %s — the process stays\n"
            " up so you can read this, but requests will fail until fixed.\n"
            "=============================================================",
            tenancy.CONTROL_DB,
        )

    for account in accounts.list_accounts():
        slug = account["name"]
        token = tenancy.activate(slug)
        try:
            path = tenancy.db_path(slug)
            try:
                db.init_db()
            except Exception:
                log.exception(
                    "\n"
                    "=============================================================\n"
                    " Database init failed for %s at %s — the process stays\n"
                    " up, but that account's requests will fail until fixed.\n"
                    "=============================================================",
                    slug, path,
                )
                continue
            if not db.check_writable():
                log.warning("the database at %s is NOT writable — reads work, writes 500", path)
            folder = thumbs.directory()
            try:
                folder.mkdir(parents=True, exist_ok=True)
                probe = folder / ".probe"
                probe.write_bytes(b"")
                probe.unlink()
            except OSError:
                log.warning("the thumb directory at %s is not writable — uploads will 500", folder)
            try:
                with db.session() as conn:
                    orphans = db.orphaned_jobs(conn)
                    for job in orphans:
                        db.revive_job(conn, job["id"])
                for job in orphans:
                    _resume_job(job)
            except Exception:
                log.exception("could not resume interrupted image jobs for %s", slug)
        finally:
            tenancy.reset(token)

    if _loop is not None:
        try:
            llm.refresh()
            prompt.refresh()
        except Exception:
            log.exception("could not load settings — running on the environment and defaults")

    if not accounts.count():
        log.warning("no accounts exist — every request will be challenged and refused")
    if not llm.can_image():
        log.info("no image model is set — thumbnails can be uploaded but not generated")

    backup_task = asyncio.create_task(_backup_loop())
    log.info("backup scheduler started (%s)",
             "on" if settings.flag("BACKUP_ENABLED") else "off")

    try:
        yield
    finally:
        backup_task.cancel()
        try:
            await backup_task
        except asyncio.CancelledError:
            pass
        pending = list(_tasks)
        if pending:
            log.info("waiting on %d background job(s) before shutdown", len(pending))
            try:
                await asyncio.wait([asyncio.wrap_future(f) for f in pending], timeout=10)
            except Exception:
                log.exception("background drain failed")


def _resume_job(job):
    """Re-run one image job a restart cut off, from its own payload."""
    try:
        payload = json.loads(job.get("payload") or "{}")
    except json.JSONDecodeError:
        payload = {}
    world_id = job["world_id"]
    kind = job.get("kind")
    next_url = payload.get("next") or f"/worlds/{world_id}"
    try:
        if kind == "thumb" and payload.get("target") and payload.get("id"):
            spawn(run_thumb(
                job["id"], world_id, payload["target"], int(payload["id"]), next_url,
                payload.get("prompt") or "",
            ))
        elif kind == "panel" and payload.get("message_id"):
            spawn(run_panel(
                job["id"], world_id, job.get("timeline_id") or 0,
                job.get("scene_id") or 0, int(payload["message_id"]), next_url,
            ))
        elif kind == "intro" and job.get("scene_id"):
            spawn(generate_scene_intro(
                world_id, job.get("timeline_id") or 0, job["scene_id"], job["id"],
            ))
    except Exception:
        log.exception("could not resume job %s", job.get("id"))


def _account_context(request):
    """Every template can see who is signed in (the nav badge, the admin card)."""
    return {"account": accounts.current_public()}


app = FastAPI(title="Dreamloom", lifespan=lifespan)
# auto_reload is off on purpose: the templates are on a bind mount, and with it on a half-saved
# edit is served to a live turn the moment the file changes — which is exactly while a stream
# is mid-reply and the settle fetch runs. A template change is picked up by restarting the
# container, like the Python.
templates = Jinja2Templates(directory=str(BASE / "templates"), auto_reload=False,
                            context_processors=[_account_context])
templates.env.globals["APP_VERSION"] = __import__("app").APP_VERSION
templates.env.globals["font_scale"] = settings.font_scale
templates.env.globals["wait_game"] = lambda: settings.flag("WAIT_GAME")
templates.env.globals["wait_quiz"] = lambda: settings.flag("WAIT_QUIZ")
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
templates.env.filters["kind"] = db.normalize_kind
templates.env.filters["iso_date"] = fields.iso_date
templates.env.filters["mode"] = lambda m: MODE_LABELS[normalize_mode(m)]
templates.env.filters["speech"] = speech.parse_message
templates.env.globals["build"] = BUILD
templates.env.globals["wash_for"] = speech.wash_for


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


def _account(user, password):
    """The account row for a valid Basic login, or None.

    Every account lives in the control store; a passwordless account accepts any password
    (see `accounts.check_password`). An unknown name and a wrong password are both None, so
    a probe cannot tell them apart.
    """
    if user is None or password is None:
        return None
    return accounts.verify(user, password)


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
        row = _account(user, password)
        if row:
            # The whole request — its handlers, its threadpool calls and any job spawned from
            # it — works on this account's database and thumbnails.
            token = tenancy.activate(row["name"])
            try:
                return await self.app(scope, receive, send)
            finally:
                tenancy.reset(token)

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
    """Render a template with the values every page needs.

    `font_scale` is read here rather than in each route so the `--font-scale` CSS variable
    in `base.html` is always live — a setting saved on one page takes effect on the next
    load of any other, without a restart and without each route having to know about it.
    `setdefault` keeps a caller's own value if they ever pass one explicitly.
    """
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


def scene_in_world_or_404(conn, world_id, timeline_id, scene_id):
    """One scene, but only when its timeline and world both match the URL.

    `scene_or_404` checks the scene sits on the timeline; it cannot check the timeline sits
    in the world the URL names. Without this, a link with a stale or hand-edited world id
    (a timeline copied from another world) resolved and acted on the scene anyway. Routes
    that also call `timeline_or_404` are covered by that check; this closes the rest.
    """
    scene = db.one(
        conn.execute(
            "SELECT s.* FROM scene s JOIN timeline t ON t.id = s.timeline_id "
            "WHERE s.id = ? AND s.timeline_id = ? AND t.world_id = ?",
            (scene_id, timeline_id, world_id),
        )
    )
    if not scene:
        raise HTTPException(404)
    return scene


def scene_of_world_or_404(conn, world_id, scene_id):
    """One scene, checked against its world only.

    For a caller that knows the world and the scene but has no timeline id in hand — the
    background thumbnail job is handed `(world_id, scene_id)` in its payload. Scoping to the
    world is what keeps a job from touching another world's scene; the timeline check is left
    to the routes that do carry a timeline id.
    """
    scene = db.one(
        conn.execute(
            "SELECT s.* FROM scene s JOIN timeline t ON t.id = s.timeline_id "
            "WHERE s.id = ? AND t.world_id = ?",
            (scene_id, world_id),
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
    # `auto` arrives as a form string ("on" or absent). Read it through `_form_flag` so an
    # explicit "0"/"false" is false rather than truthy, the same rule the toggles use.
    if _form_flag(auto):
        return db.next_color(conn, world_id)
    return parse_color(value)


def cast_font_css(conn, world_id, player="", timeline_id=None):
    return {
        name: db.FONT_STACKS[key]
        for name, key in db.cast_fonts(conn, world_id, player, timeline_id).items()
        if key in db.FONT_STACKS
    }


def merge_staged(staged, reply, cast=None, aliases=None):
    """Join a staged guide beat to the reply that continues it, dropping legacy cast lines."""
    staged = (staged or "").strip()
    reply = (reply or "").strip()
    if not staged:
        return reply
    if not reply:
        return staged
    _, _, left = speech.take_cast(staged)
    _, _, right = speech.take_cast(reply)
    return left.strip("\n") + "\n\n" + right.strip("\n")


def world_timelines(conn, world_id):
    found = db.rows(
        conn.execute(
            "SELECT t.*, (SELECT COUNT(*) FROM scene s WHERE s.timeline_id = t.id) AS scene_count, "
            "(SELECT COUNT(*) FROM message m JOIN scene s ON s.id = m.scene_id "
            " WHERE s.timeline_id = t.id) AS turn_count, "
            "(SELECT name FROM prompt_preset p WHERE p.id = t.preset_id) AS preset_name "
            "FROM timeline t WHERE t.world_id = ? ORDER BY t.created DESC",
            (world_id,),
        )
    )
    for t in found:
        label_timeline(t)
        # Ordered by the date each scene happens on, not the order the rows were typed: the
        # timeline is a record of events, so a scene set earlier in the story is listed first
        # even when it was created later. Undated scenes fall after the dated ones, in
        # creation order.
        t["scenes"] = db.rows(
            conn.execute(
                "SELECT s.id, s.title, s.position, s.mode, s.player, s.summary, s.brief, "
                "s.when_at, s.opened_at, s.location, s.time, s.agenda, s.agenda_ai, s.thumb, "
                "s.created, s.status, "
                "(SELECT COUNT(*) FROM message m WHERE m.scene_id = s.id) AS turn_count "
                "FROM scene s WHERE s.timeline_id = ?",
                (t["id"],),
            )
        )
        t["scenes"].sort(key=db.scene_sort_key)
        for s in t["scenes"]:
            label_scene(s)
            s["state"] = db.normalize_scene_status(s.get("status"))
        t["latest_id"] = t["scenes"][-1]["id"] if t["scenes"] else None
        t["entries"] = db.context_entries(conn, t["id"])
        t["entry_count"] = len(t["entries"])
        t["dev_count"] = sum(
            1 for e in t["entries"] if e["dev"] and e["dev"].get("is_open")
        )
        # Column default is 1, so a missing value means "shown". `or 0` turned None into 0
        # and made a freshly-migrated arc read as switched off.
        t["world_overlay"] = 1 if t.get("world_overlay") is None else int(t["world_overlay"])
    return found


def world_timeline(conn, world_id, timeline_id):
    """One arc in the same shape world_timelines returns, for the arc dossier page."""
    for t in world_timelines(conn, world_id):
        if t["id"] == timeline_id:
            return t
    return None


def archive_payload(world, timelines):
    """Data the archive case-file, stamps and badges need, as one JSON blob.

    Built here rather than reconstructed in the client so a status label, a fork parent
    and a scene URL come from the same place the server renders them."""
    by_id = {t["id"]: t for t in timelines}
    lanes, scenes = {}, {}
    for t in timelines:
        parent = by_id.get(t.get("parent_id")) if t.get("parent_id") else None
        rows = t.get("scenes") or []
        lanes[str(t["id"])] = {
            "id": t["id"],
            "title": t.get("title") or "",
            "url": f"/worlds/{world['id']}/timelines/{t['id']}",
            "parent": t.get("parent_id") or None,
            "parent_title": (parent or {}).get("title") or "",
            "pruned": bool(rows) and all(
                db.normalize_scene_status(s.get("status")) == "pruned" for s in rows
            ),
        }
        for index, s in enumerate(rows):
            state = db.normalize_scene_status(s.get("status"))
            desc = " ".join(
                x for x in (
                    (s.get("brief") or "").strip(),
                    (s.get("summary") or "").strip(),
                ) if x
            )
            if not desc:
                bits = []
                if s.get("when_at"):
                    bits.append("When: " + s["when_at"])
                if s.get("location"):
                    bits.append("At " + s["location"])
                desc = ". ".join(bits) or "No further record on file."
            scenes[str(s["id"])] = {
                "id": s["id"],
                # Dossier numbering follows the date order the track is laid out in, not the
                # order the rows were typed.
                "number": "%02d" % (index + 1),
                "title": s.get("title") or "",
                "when": s.get("when_at") or s.get("opened_at") or "",
                "date": _scene_date(s),
                "location": s.get("location") or "",
                "turns": s.get("turn_count") or 0,
                "mode": s.get("mode") or "narrator",
                "player": s.get("player") or "",
                "status": state,
                "label": db.SCENE_STATUS_LABEL.get(state, state.upper()),
                "timeline": t["id"],
                "timeline_title": t.get("title") or "",
                "parent_title": (parent or {}).get("title") or "",
                "desc": desc,
                "url": f"/worlds/{world['id']}/timelines/{t['id']}/scenes/{s['id']}",
            }
    return {
        "world": world["id"],
        "lanes": lanes,
        "scenes": scenes,
        "labels": dict(db.SCENE_STATUS_LABEL),
        "statuses": list(db.SCENE_STATUS),
    }


def _hex_points(cx, cy, r=8.5):
    """Six points of a pointy-top hexagon, ready for an SVG polygon."""
    dx, dy = r * 0.866, r * 0.5
    return " ".join(
        f"{x:.1f},{y:.1f}" for x, y in (
            (cx, cy - r), (cx + dx, cy - dy), (cx + dx, cy + dy),
            (cx, cy + r), (cx - dx, cy + dy), (cx - dx, cy - dy),
        )
    )


def _scene_date(row):
    """Parsed (year, month, day) for a scene's own date, or None.

    Drives the date label under each rail node and the day/week/month/year bundles the
    client builds when zoomed out. Free-text dates (‘Friday, December 18, 2026’,
    ‘August 2010’, ‘2020-01-25’) all pass through `fields.date_parts`.
    """
    found = fields.date_parts((row.get("when_at") or "") or (row.get("opened_at") or ""))
    return [found[0], found[1], found[2]] if found else None


def timeline_graph(timelines, entities=None):
    """Lay a world's arcs out as a rail map: one horizontal line per timeline, and each fork
    peeling off its parent at the scene it was branched from.

    parent_id records who forked whom, but not where. A branch copies its parent's scenes up
    to the fork and then continues on its own, so the fork point is recovered from the longest
    prefix of scene titles the child still shares with the parent. Everything is returned as
    ready-to-draw pixel geometry for _tva_graph.html: one lane per timeline, in draw order.
    """
    by_id = {t["id"]: t for t in timelines}
    children = {}
    roots = []
    for t in timelines:
        pid = t.get("parent_id")
        if pid in by_id and pid != t["id"]:
            children.setdefault(pid, []).append(t)
        else:
            roots.append(t)

    def order(items):
        return sorted(items, key=lambda t: (t.get("created") or "", t["id"]))

    roots = order(roots)
    for kids in children.values():
        kids.sort(key=lambda t: (t.get("created") or "", t["id"]))

    SP, LANE_H, PAD_L, PAD_T, PAD_R, PAD_B = 168, 132, 72, 96, 96, 28
    BEND = 52
    COLORS = ("#ffb02e", "#ff8a3c", "#ff5a3c", "#ffd27a", "#ff9d5c")
    lanes = []
    scene_units = {}
    visited = set()
    cursor = {"lane": 0, "max": 0.0}

    def place(t, parent, depth):
        if t["id"] in visited:
            return
        visited.add(t["id"])
        y = PAD_T + cursor["lane"] * LANE_H
        cursor["lane"] += 1
        t["_y"] = y
        scenes = t.get("scenes") or []
        latest_id = t.get("latest_id") or (scenes[-1]["id"] if scenes else None)
        fork_unit = None
        fork_py = None
        fork_px = None
        f = -1
        if parent is not None:
            p_scenes = parent.get("scenes") or []
            k = 0
            while (k < len(scenes) and k < len(p_scenes)
                   and (scenes[k].get("title") or "") == (p_scenes[k].get("title") or "")):
                k += 1
            if k == 0:
                k = min(len(scenes), len(p_scenes)) or 1
            if p_scenes:
                f = max(0, min(k - 1, len(p_scenes) - 1))
                fork_unit = scene_units.get((parent["id"], f), float(f))
            else:
                f = -1
                fork_unit = 0.0
            fork_py = parent.get("_y", y - LANE_H)
            fork_px = PAD_L + fork_unit * SP

        xs = []
        if parent is None:
            xs = [float(i) for i in range(len(scenes))]
        else:
            for i in range(len(scenes)):
                if i <= f:
                    xs.append(scene_units.get((parent["id"], i), fork_unit + (i - f)))
                else:
                    xs.append(fork_unit + (i - f))
        for i, xu in enumerate(xs):
            scene_units[(t["id"], i)] = xu

        own_from = 0 if parent is None else f + 1
        own = []
        max_u = max([0.0] + xs)
        for i, s in enumerate(scenes):
            if i < own_from:
                continue
            name = s.get("title") or ""
            nx = round(PAD_L + xs[i] * SP, 1)
            state = db.normalize_scene_status(s.get("status"))
            own.append({
                "id": s["id"],
                "x": nx,
                "y": y,
                "hex": _hex_points(nx, y),
                "idx": "%02d" % (i + 1),
                "title": name,
                "short": (name[:16] + "…") if len(name) > 17 else name,
                "when": s.get("when_at") or s.get("opened_at") or "",
                "date": _scene_date(s),
                "pos": (s.get("position") or 0) + 1,
                "live": s["id"] == latest_id and state == "live",
                "turns": s.get("turn_count") or 0,
                "state": state,
            })

        if parent is not None and not own and scenes:
            fi = max(0, min(f, len(scenes) - 1))
            ss = scenes[fi]
            stub_u = fork_unit + (BEND + 34) / SP
            max_u = max(max_u, stub_u)
            name = ss.get("title") or ""
            sx = round(PAD_L + stub_u * SP, 1)
            sstate = db.normalize_scene_status(ss.get("status"))
            own.append({
                "id": ss["id"],
                "x": sx,
                "y": y,
                "hex": _hex_points(sx, y),
                "idx": "%02d" % (fi + 1),
                "title": name,
                "short": "branch",
                "when": ss.get("when_at") or ss.get("opened_at") or "",
                "date": _scene_date(ss),
                "pos": (ss.get("position") or 0) + 1,
                "live": ss["id"] == latest_id and sstate == "live",
                "turns": ss.get("turn_count") or 0,
                "state": sstate,
            })

        if parent is None:
            start_unit = -0.3 if scenes else 0.0
            end_unit = (max(xs) + 0.35) if scenes else 0.55
            x1 = round(PAD_L + start_unit * SP, 1)
            x2 = round(PAD_L + end_unit * SP, 1)
            path = "M %s %s L %s %s" % (x1, y, x2, y)
            title_x = x1 + 4
            max_u = max(max_u, end_unit)
        else:
            end_u = max((max(xs) + 0.35) if scenes else 0.0, fork_unit + (BEND + 54) / SP)
            end_px = round(PAD_L + end_u * SP, 1)
            if own and own[-1]["x"] + 46 > end_px:
                end_px = own[-1]["x"] + 46
                end_u = (end_px - PAD_L) / SP
            c1 = round(fork_px + BEND * 0.45, 1)
            path = "M %s %s C %s %s %s %s %s %s L %s %s" % (
                fork_px, fork_py, c1, fork_py, c1, y, round(fork_px + BEND, 1), y, end_px, y
            )
            title_x = fork_px + BEND + 8
            max_u = max(max_u, end_u)

        lane_x1 = x1 if parent is None else round(fork_px + BEND, 1)
        lane_x2 = x2 if parent is None else end_px
        world_nodes = []
        if entities:
            taken = [s["x"] for s in own]
            span = max(0.0, lane_x2 - lane_x1)
            if span > 70:
                slots = max(1, min(len(entities), 8))
                step = span / (slots + 0.5)
                for i, ent in enumerate(entities[:slots]):
                    wx = lane_x1 + step * (i + 0.75)
                    for _ in range(5):
                        if all(abs(wx - tx) > 30 for tx in taken):
                            break
                        wx += 16
                    if wx > lane_x2 - 8:
                        continue
                    taken.append(wx)
                    world_nodes.append({
                        "id": ent.get("id"),
                        "label": (ent.get("name") or "?")[:16],
                        "kind": ent.get("kind") or "",
                        "x": round(wx, 1),
                        "y": round(y, 1),
                    })

        cursor["max"] = max(cursor["max"], max_u + 0.4)
        name = t.get("title") or ""
        meta_bits = [
            t.get("location") or "Nowhere yet",
            t.get("time") or "no time",
            "%d scene%s" % (len(scenes), "" if len(scenes) == 1 else "s"),
            "%d msg" % (t.get("turn_count") or 0),
        ]
        if parent is not None:
            meta_bits.append("fork of %s" % (parent.get("title") or "arc"))
        lanes.append({
            "id": t["id"],
            "title": name,
            "title_short": (name[:38] + "…") if len(name) > 39 else name,
            "y": y,
            "depth": depth,
            "color": COLORS[min(depth, len(COLORS) - 1)],
            "is_root": parent is None,
            "parent_id": parent["id"] if parent else None,
            "path": path,
            "title_x": round(title_x, 1),
            "title_y": y - 48,
            "meta_y": y - 33,
            "meta": " · ".join(meta_bits),
            "scenes": own,
            "entry_count": int(t.get("entry_count") or 0),
            "dev_count": int(t.get("dev_count") or 0),
            # `or 1` made a stored 0 read back as 1: `0 or 1` is 1. Keep an explicit None
            # check so an arc the reader switched the layer off for stays off.
            "world_overlay": 1 if t.get("world_overlay") is None else int(t["world_overlay"]),
            "pruned": bool(own) and all(s["state"] == "pruned" for s in own),
            "world_nodes": world_nodes,
            "badge_x": round(lane_x2, 1),
        })
        for kid in children.get(t["id"], []):
            place(kid, t, depth + 1)

    for r in roots:
        place(r, None, 0)
    for t in order(list(timelines)):
        if t["id"] not in visited:
            place(t, None, 0)

    width = max(680, int(PAD_L + cursor["max"] * SP + PAD_R))
    height = max(200, int(PAD_T + max(cursor["lane"] - 1, 0) * LANE_H + 44 + PAD_B))
    return {"lanes": lanes, "width": width, "height": height}


def running_import(conn, world_id):
    return db.one(
        conn.execute(
            "SELECT * FROM job WHERE world_id = ? AND kind IN ('text', 'card') "
            "AND status = 'running' ORDER BY id DESC LIMIT 1",
            (world_id,),
        )
    )


def open_draft(conn, world_id):
    for job in db.done_drafts(conn, world_id):
        try:
            payload = json.loads(job["payload"] or "{}")
        except json.JSONDecodeError:
            continue
        if payload.get("committed") or not payload.get("entries"):
            continue
        return job
    return None


def _like_term(query):
    """A lookup term escaped so `%`, `_` and `\\` match literally inside a LIKE pattern.

    The term is wrapped in percentage signs by the caller, so an unescaped `%` or `_` in what
    the model asked for would act as a wildcard and pull in unrelated entries. `db.search`
    names a backslash as the escape character, so those three characters are prefixed with it.
    """
    text = str(query or "").strip()
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def make_lookup(world_id, as_of="", timeline_id=None):
    def lookup(query: str):
        like = f"%{_like_term(query)}%"
        with db.session() as conn:
            found = db.search(conn, world_id, like, timeline_id=timeline_id)
            entries = db.ranked_entities(conn, world_id, timeline_id)
            relations = db.relations_with_names(conn, world_id, timeline_id)
        if not found:
            return "No matching world entries."
        # Later canon reached through a lookup still has to read as later canon: an entry dated
        # after this scene, or about a pair who have not met yet, cannot come back as present
        # fact just because the model asked for it by name.
        cast_names = [
            e.get("name") for e in entries if (e.get("kind") or "") in ("npc", "player")
        ]
        unmet = prompt.unmet_pairs(entries, cast_names, as_of, relations)
        parts = []
        for e in found:
            body = fields.render(e, as_of=as_of)
            stamp = prompt.entry_stamp(e, body, as_of, unmet)
            parts.append(f"{stamp}[{e['kind']}] {e['name']}\n{body}")
        gate = prompt.unmet_block(unmet)
        if gate:
            parts.append(gate)
        return "\n\n".join(parts)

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


def make_character(world_id, timeline_id, created=None):
    """The `add_character` tool: note a face the model just invented, in this timeline.

    A name is only *held* here, not written into the bible: a character has to persist —
    appear on the cast line of several replies — before earning a permanent entry. A
    one-line walk-on the model invented never becomes world canon, and never burns an image
    call on a face nobody will see again. `auto_avatars` promotes a held name once it has
    stuck around long enough, writing the entry from the description given here.

    A name the world already has is refused rather than duplicated: the cast line is
    allowed to invent, but not to fork somebody who already exists.
    """
    def apply(args):
        name = (args.get("name") or "").strip()
        if not name:
            return "A character needs a name."
        with db.session() as conn:
            existing = db._entity_by_name(conn, world_id, name, timeline_id)
            if existing:
                return f"{existing['name']} is already in the world bible."
            look = (args.get("look") or "").strip()
            personality = (args.get("personality") or "").strip()
            if not look or not personality:
                return (
                    "A new character needs a full entry: both their appearance (look) and "
                    "their personality, plus voice, wants and gender where the prose showed "
                    "them. Call add_character again with those filled in."
                )
            payload = {
                "look": look,
                "personality": personality,
                "gender": (args.get("gender") or "").strip(),
                "voice": (args.get("voice") or "").strip(),
                "wants": (args.get("wants") or "").strip(),
                "importance": db.normalize_importance(args.get("importance") or "low"),
            }
            db.hold_character(conn, world_id, timeline_id, name, payload)
        return (
            f"Noted {name} — kept on file, not written into the world bible yet. A new "
            "character only earns a permanent entry (and a face) once they have appeared "
            "in several replies; keep using them if they are here to stay."
        )

    return apply


async def auto_avatars(world_id, timeline_id, scene_id, text, extra_ids=(), message_id=None):
    """Promote characters who have persisted, and give faces to whoever has none.

    A name the model invents starts life on the *held* list (`held_character`), not in the
    world bible: a one-line walk-on or a name that flashes past in a single reply is not a
    character yet. Once that name has appeared on the cast line of enough replies —
    `AUTO_AVATAR_AFTER`, ten by default — it is written into the timeline as a LOW-importance
    npc and queued for a face. The same test applies to every AI-invented character that has
    an entry but no portrait yet: they get their face on the reply that crosses the line.

    Held names gather their description from whatever the model gave `add_character` (look,
    personality, voice, wants, gender); a name that only ever appeared on a cast line and was
    never described is written as a bare npc, matching the old walk-on shape, only after it
    has persisted.

    The scene's played character is skipped: that one is the writer's, not invented.

    Two separate switches are read here. AUTO_AVATAR governs the automatic side — holding a
    name straight off the cast line, and drawing a face. Promotion is neither: a name already
    on file (from `add_character`, or held off a cast line while the toggle was on) is written
    into the bible once it has persisted, even with the toggle off or no image model set.
    Losing the entry because a picture could not be drawn would be wrong.
    """
    auto_on = settings.flag("AUTO_AVATAR")
    draw_faces = auto_on and llm.can_image()
    try:
        with db.session() as conn:
            world_or_404(conn, world_id)
            scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
            player_low = (scene.get("player") or "").strip().lower()
            candidates = [int(i) for i in (extra_ids or ()) if i]
            introduced = list(candidates)
            # Names the reply writes down that are not on the cast yet: existing entries join
            # the face check, invented walk-ons are held (or re-touched) rather than turned
            # into entries on first sight — but only while the automatic feature is on; with
            # it off, only the tool puts a name on file.
            names = speech.prose_cast(
                text or "", db.cast(conn, world_id, timeline_id),
                db.cast_aliases(conn, world_id, timeline_id),
            )
            if auto_on and names:
                for name in names:
                    if not name.strip() or name.strip().lower() == player_low:
                        continue
                    row = db._entity_by_name(conn, world_id, name, timeline_id)
                    if row is not None:
                        candidates.append(row["id"])
                        continue
                    db.hold_character(conn, world_id, timeline_id, name)
            after = settings.number("AUTO_AVATAR_AFTER", 1, 50)
            counts = db.cast_message_counts(conn, timeline_id)
            # Promote any held name that has now appeared in enough replies. The count comes
            # from the timeline's stored cast lines, so it survives across scenes.
            for held in db.held_characters(conn, timeline_id):
                name = (held.get("name") or "").strip()
                if not name:
                    continue
                seen_in = counts.get((held.get("key") or name).strip().casefold(), 0)
                if seen_in < after:
                    log.info(
                        "held character %s: %d of %d replies so far",
                        name, seen_in, after,
                    )
                    continue
                # One promotion helper for both this and the manual "Keep as character"
                # button, so the two paths cannot drift. It also absorbs the case where
                # someone added the same person by hand while the name was held.
                entity_id, created = db.promote_character(conn, held, timeline_id)
                if not entity_id:
                    continue
                if created:
                    # Only a genuinely new entry counts as "introduced by this reply"; a
                    # name already in the bible is somebody the scene knew.
                    introduced.append(entity_id)
                candidates.append(entity_id)
                log.info(
                    "promoted held character %s (%s) after %d replies",
                    name, entity_id, seen_in,
                )
            if message_id and introduced:
                db.set_message_introduced(conn, message_id, introduced)
            # A walk-on is not a character yet: hold the automatic face back until the new
            # character has actually persisted — named on a few replies' cast lines — so a
            # stranger who appears for one line does not burn an image call. The count is
            # across the whole timeline, so a character carried between scenes still counts.
            targets, seen = [], set()
            for entity_id in candidates:
                if entity_id in seen:
                    continue
                seen.add(entity_id)
                row = db.entity(conn, entity_id)
                # Only a character the model invented gets an automatic face. An entry the
                # writer added by hand (origin '' or 'manual') is never auto-drawn, even
                # when the prose names them — they can press Generate on the entry if they
                # want a portrait.
                if not (row and row.get("origin") == "ai"
                        and not (row.get("avatar") or "").strip()):
                    continue
                seen_in = counts.get((row.get("name") or "").strip().casefold(), 0)
                if seen_in < after:
                    log.info(
                        "auto avatar held for %s (%s): %d of %d replies so far",
                        row["name"], entity_id, seen_in, after,
                    )
                    continue
                targets.append(row["id"])
        if not draw_faces:
            return
        for entity_id in targets:
            job_id, running = await queue_thumb(
                world_id, "entity", entity_id, scene_url(world_id, timeline_id, scene_id)
            )
            if not running:
                log.info("auto avatar job %s queued for entity %s", job_id, entity_id)
    except Exception:
        log.exception("auto avatar pass failed for scene %s", scene_id)


async def revision_entry_fix_pass(world_id, timeline_id, note):
    """Fix the world bible when a regenerate-with-a-change states a world fact.

    A correction like "no, the ship is called the Vigil" is about the world, not just the
    prose: left alone, the wrong entry stays wrong for every later turn. After the rewrite
    lands, this asks the model whether the note contradicts or is missing from the bible and
    applies the answer — editing an entry's fields, or creating a missing one. A prose-only
    note (tone, pacing, who speaks) yields no changes and nothing is touched.
    """
    note = (note or "").strip()
    if not note:
        return
    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline_or_404(conn, world_id, timeline_id)
            entries = db.ranked_entities(conn, world_id, timeline_id)
            # A character budget rather than an entry count: XO has more than eighty entries,
            # and cutting the list by count dropped whichever ones sorted last — often the
            # very entry the note was about. Every entry gets its name and a trimmed body so
            # the catalogue covers the whole bible in a bounded prompt.
            parts, spent = [], 0
            for e in entries:
                body = fields.render(e, fields.lookup_keys(e["kind"]))
                if len(body) > 220:
                    body = body[:220].rstrip() + "…"
                chunk = f"{e['name']} [{e['kind']}]\n{body}" if body else f"{e['name']} [{e['kind']}]"
                if spent + len(chunk) > 36000 and parts:
                    break
                parts.append(chunk)
                spent += len(chunk) + 2
            catalogue = "\n\n".join(parts)
        data = await llm.revision_entry_fix(world, note, catalogue)
        changes = [c for c in (data.get("changes") or []) if isinstance(c, dict)]
        if not changes:
            return
        applied = []
        with db.session() as conn:
            for change in changes[:6]:
                action = (change.get("action") or "").strip().lower()
                name = (change.get("name") or "").strip()
                values = change.get("values") if isinstance(change.get("values"), dict) else {}
                if not name:
                    continue
                if action == "set":
                    row = db._entity_by_name(conn, world_id, name, timeline_id)
                    if not row:
                        log.info("revision fix: no entry named %r to set", name)
                        continue
                    kind = db.normalize_kind(row.get("kind"))
                    merged = {k: row.get(k) for k in fields.keys(kind)}
                    for key, value in values.items():
                        if key in merged and str(fields.text_value(value)).strip():
                            merged[key] = fields.text_value(value)
                    db.update_entity(conn, row["id"], merged, row.get("keywords") or "")
                    applied.append(f"updated {row['name']}")
                    log.info("revision fix: updated entry %s (%s)", row["name"], row["id"])
                elif action == "create":
                    if db._entity_by_name(conn, world_id, name, timeline_id):
                        continue
                    kind = db.normalize_kind(change.get("kind"))
                    clean = {
                        k: fields.text_value(v) for k, v in values.items()
                        if k in fields.keys(kind) and str(v or "").strip()
                    }
                    # A corrected world fact belongs to the whole world; a new character
                    # belongs to the arc the correction was made in, the same way any other
                    # AI-invented character is stamped with its first timeline.
                    db.add_entity(
                        conn, world_id, kind, name,
                        keywords=(change.get("keywords") or "").strip(),
                        values=clean,
                        timeline_id=timeline_id if kind == "npc" else 0,
                        origin="ai",
                    )
                    applied.append(f"created {name} ({kind})")
                    log.info("revision fix: created %s entry %s", kind, name)
        if applied:
            log.info("revision fix for timeline %s: %s", timeline_id, "; ".join(applied))
    except Exception:
        log.exception("revision entry fix failed for timeline %s", timeline_id)


def _intro_messages(world, timeline, scene, gate=""):
    """The prompt that writes a scene's opening context, in the scene's own voice.

    The intro is the first thing the reader meets and the first turn the model reads back,
    so it has to be in the same grammatical person as the scenes that follow it. The
    narration rule comes from `prompt.intro_voice` — the same rule a reply gets — so a
    first-person scene (`pov` set) opens in "I" and an omniscient one opens in third.

    `gate` is the NOT YET MET block for this scene's day: the opening must not treat people
    who have not met yet as though they know each other, which is how a January 2020 scene
    opened with Emma already thinking about Raph.
    """
    who = (
        (scene.get("pov") or "").strip()
        or (scene.get("player") or "").strip()
        or "the character the scene follows"
    )
    voice = prompt.intro_voice(scene)
    intro_prompt = (
        "Write the context behind a roleplay scene: 2-3 sentences, past tense, in the "
        "same voice the scene will be told in. This is NOT the scene's first beat — it "
        f"is the background: why {who} is where they are, and why they are there now.\n\n"
        f"{voice}\n\n"
        f"World: {world['name']}\n"
        f"World description: {(world.get('description') or '')[:500]}\n"
        f"Timeline: {timeline['title']}\n"
        f"Scene title: {scene['title']}\n"
        f"When: {scene.get('when_at') or 'unspecified'}\n"
        f"Location: {scene.get('location') or 'unspecified'}\n"
        f"Brief: {scene.get('brief') or 'unspecified'}\n\n"
        f"Say why {who} came here and what brought them to this moment — the reason "
        f"behind the scene, not the scene itself. Stop where the scene is about to begin. "
        "Write it in that voice and no other: if the voice is first person, \"I\" is "
        f"{who}; if it is third person, name {who} as the narration names them. "
        "Do not address the reader, do not ask a question, and use no labels, prefixes "
        "or quotes around it."
    )
    if (gate or "").strip():
        intro_prompt += (
            "\n\nPeople who have not met yet on this scene's day — the background must not "
            "treat them as knowing each other, and must not name or foreshadow one to the "
            "other:\n" + gate.strip()
        )
    return [
        {
            "role": "system",
            "content": (
                "You are a creative writing assistant for a roleplay game. Write brief "
                "context notes that say why the scene's character is where they are and "
                "why — the background before the scene starts. 2-3 sentences. Write only "
                "the prose, in the narration voice the brief specifies — that is the voice "
                "the scene itself will be told in."
            ),
        },
        {"role": "user", "content": intro_prompt},
    ]


async def generate_scene_intro(world_id, timeline_id, scene_id, job_id=None):
    """Write the context behind a scene and keep it as the first message of the transcript.

    Not the scene's first beat — the background: why the character we are following is where
    they are, and why they are there now. It is written before the gate page lets the reader
    in, and it is the first turn the model reads back afterwards.

    `job_id` is the intro job the gate page watches; each step reports what it is doing so the
    wait shows progress instead of a spinner. The call is tool-free — the tool-calling path
    answered this plain writing request with a 500 often enough that the opening rarely landed.

    Failure is recorded on the job and swallowed: the scene stands, the gate offers the way in,
    and the drawer's box is there for a reader who wants to write it by hand.
    """
    try:
        db.stage_job(job_id, "Reading the world and the scene…")
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
            already = db.count_messages(conn, scene_id)
        if already:
            if job_id:
                db.finish_job(job_id, {"scene_id": scene_id, "skipped": True})
            return

        who = (
            (scene.get("pov") or "").strip()
            or (scene.get("player") or "").strip()
            or "the character the scene follows"
        )
        with db.session() as conn:
            entries = db.ranked_entities(conn, world_id, timeline_id)
            cast_names = [
                e.get("name") for e in entries
                if (e.get("kind") or "") in ("npc", "player")
            ]
            relations = db.relations_with_names(conn, world_id, timeline_id)
        as_of = (scene.get("when_at") or scene.get("opened_at") or "").strip()
        gate = prompt.unmet_block(prompt.unmet_pairs(entries, cast_names, as_of, relations))
        messages = _intro_messages(world, timeline, scene, gate=gate)

        db.stage_job(job_id, f"Writing the context behind {who} — waiting on the model…")
        intro = await llm.complete(messages)
        intro = (intro or "").strip()
        if not intro:
            if job_id:
                db.fail_job(job_id, "The model returned an empty intro.")
            return
        db.stage_job(job_id, "Saving the scene context…")
        with db.session() as conn:
            if db.count_messages(conn, scene_id):
                if job_id:
                    db.finish_job(job_id, {"scene_id": scene_id, "skipped": True})
                return
            # One copy, not two: the opening IS the transcript's first message. `scene.intro`
            # used to be written beside it and the two drifted apart on every edit.
            intro_id = db.add_message(conn, scene_id, "assistant", intro)
            # The opening is the scene at its very start, so its snapshot is the fallback a
            # rewind lands on when the cut leaves no later turn behind.
            state = db.one(
                conn.execute(
                    "SELECT location, time, agenda, agenda_ai, when_at, state_at "
                    "FROM scene WHERE id = ?",
                    (scene_id,),
                )
            )
            if state:
                db.set_message_state(conn, intro_id, state)
        if job_id:
            db.finish_job(job_id, {"scene_id": scene_id})
        log.info("generated intro for scene %s (%d chars)", scene_id, len(intro))
    except Exception as exc:
        log.exception("intro generation failed for scene %s", scene_id)
        if job_id:
            db.fail_job(job_id, reason(exc))


# ---------- thumbnails ----------


def _thumb_row(conn, target, ids, row_id=None, timeline_id=None):
    if target == "world":
        return world_or_404(conn, ids[0])
    if target == "timeline":
        return timeline_or_404(conn, ids[0], ids[1])
    if target == "entity":
        return entity_or_404(conn, ids[0], row_id if row_id is not None else ids[1])
    # Scene: the routes know both the timeline and the scene, so they pass `timeline_id` and
    # check everything the URL names. The background thumbnail job only carries a world and
    # a scene, so it falls back to the world-only check. Either way the row must belong to
    # the world in the URL — a bare lookup by scene id let a cross-world form clear another
    # world's thumbnail, and the same-world/wrong-timeline form went through as well.
    world_id = ids[0] if ids else 0
    scene_id = row_id if row_id is not None else ids[2]
    if timeline_id is not None:
        return scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
    return scene_of_world_or_404(conn, world_id, scene_id)


def _with(url, key, value):
    """Add a query parameter, keeping any #fragment last.

    A URL's fragment has to be the final part, so appending `?key=...` to
    `/worlds/5/characters#char-519` produced `/worlds/5/characters#char-519?key=...` — the
    parameter became part of the anchor and was never seen by the server. Splitting the
    fragment off first means a form that returns to a card on the Characters room still
    lands on the card.
    """
    base, hashmark, fragment = url.partition("#")
    joiner = "&" if "?" in base else "?"
    out = f"{base}{joiner}{key}={quote(str(value)[:300])}"
    return out + hashmark + fragment if hashmark else out


def _safe_back(back, prefix, fallback):
    """Where a form asked to return to, when it names an in-app path under `prefix`.

    Avatar forms on the Characters room post to the entity avatar routes and want to land
    back on the room rather than the full editor. Anything that is not an app path under
    the world (an off-site URL, a scheme-relative `//host`, an embedded newline) falls
    back instead of being echoed into a redirect.
    """
    dest = (back or "").strip()
    if (not dest.startswith(prefix) or "//" in dest or "@" in dest
            or "\n" in dest or "\r" in dest):
        return fallback
    return dest


async def _upload_bytes(file, limit, label="image"):
    """Read an upload up to `limit` bytes, or refuse it while it is still streaming.

    `await file.read()` with no bound buffered the whole body in memory first, so a very
    large upload was only caught by `thumbs.validate` after it had already been loaded.
    Reading in chunks and stopping at the cap keeps a refusal cheap.
    """
    chunks = []
    size = 0
    while True:
        chunk = await file.read(262144)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise thumbs.ThumbError(
                f"That {label} is larger than {max(1, limit // 1048576)} MB."
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _image_prompt(world, target, row, cast_rows, looks, typed):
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

    gender = fields.gender_line(entity)
    if gender:
        bits.append(gender)

    bits.append("Head and shoulders, square frame, no text.")
    return "\n\n".join(bits)


async def make_thumb(world_id, target, row_id, prompt_text="", job_id=None):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        row = _thumb_row(conn, target, (world_id, row_id, row_id), row_id)
        looks = db.looks(conn, world_id)
        cast_rows = db.cast_entities(conn, world_id)

    label = (
        (row.get("name") if target == "entity" else (row.get("title") or row.get("name")))
        or "the picture"
    )
    db.stage_job(job_id, f"Writing the picture prompt for {label}…")
    typed = (prompt_text or "").strip()
    if target == "entity":
        prompt_text = await _avatar_prompt(world, row, cast_rows, typed)
        expect = "a head-and-shoulders portrait of %s%s%s" % (
            row.get("name") or "the character",
            (": " + (row.get("look") or "")[:200]) if (row.get("look") or "").strip() else "",
            ("; " + fields.gender_line(row)) if fields.gender_line(row) else "",
        )
    else:
        prompt_text = await _image_prompt(world, target, row, cast_rows, looks, typed)
        expect = (row.get("title") or row.get("name") or "").strip()

    # Likeness references: any cast member who already has a face and whose name the picture
    # is meant to include, so the judge can check the drawn faces match the cast. An avatar
    # draw is the face itself, so it carries no reference of its own.
    refs = []
    if target != "entity":
        lowered = (prompt_text or "").lower()
        for r in cast_rows:
            name = (r.get("name") or "").strip()
            face_name = (r.get("avatar") or "").strip()
            if name and face_name and name.lower() in lowered:
                face = thumbs.read(face_name)
                if face:
                    refs.append((name, face))

    reference = thumbs.read(world["thumb"]) if target != "world" else None
    tries = settings.number("IMAGE_QA_TRIES", 1, 6) if settings.flag("IMAGE_QA") else 1
    tries = max(1, tries)
    data = b""
    for attempt in range(1, tries + 1):
        db.stage_job(job_id, f"Drawing {label} — attempt {attempt} of {tries}…")
        data = await llm.imagine(prompt_text, reference)
        if attempt >= tries:
            break
        db.stage_job(job_id, f"Checking {label} looks right — attempt {attempt} of {tries}…")
        ok, why = await llm.qa_image(prompt_text, data, expect, refs=refs)
        if ok:
            break
        log.info(
            "image QA rejected %s %s (attempt %d/%d): %s",
            target, row_id, attempt, tries, why,
        )
    db.stage_job(job_id, f"Saving {label}…")
    name = thumbs.store(data)
    with db.session() as conn:
        old = db.set_thumb(conn, target, row_id, name, prompt_text)
    thumbs.drop(old)
    return name


async def run_thumb(job_id, world_id, target, row_id, next_url, prompt_text=""):
    try:
        name = await make_thumb(world_id, target, row_id, prompt_text, job_id=job_id)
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


# A comic panel drawn for one reply and played as a page in the beat player. Separate from the
# thumbnail job because a thumbnail belongs to a row and a panel belongs to a message, and the
# panel is the one the QA loop actually matters for: a face that does not match the cast is the
# failure mode this feature has.
PANEL_TAIL = (
    "One comic-book panel, bold inks, flat cel shading, dramatic light, no text, no lettering, "
    "no speech balloons, no watermark, no frame or border."
)


async def _panel_prompt(world, scene, cast_rows, text):
    looks = "; ".join(
        f"{r['name']}: {r['look']}" for r in cast_rows if (r.get("look") or "").strip()
    )
    moment = " ".join((text or "").split())[:600]
    bits = []
    for value in (scene.get("location"), scene.get("time"), moment,
                  (world or {}).get("tone"), looks):
        if value and str(value).strip():
            bits.append(str(value).strip())
    body = ". ".join(b.rstrip(".") for b in bits)
    return (body[:1000].strip() + " " + PANEL_TAIL).strip()


async def make_panel(world_id, timeline_id, scene_id, message_id, job_id=None):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        message = message_or_404(conn, scene_id, message_id)
        cast_rows = db.cast_entities(conn, world_id, timeline_id)

    db.stage_job(job_id, "Writing the panel prompt…")
    prompt_text = await _panel_prompt(world, scene, cast_rows, message.get("content") or "")
    content_low = (message.get("content") or "").lower()
    named = [
        r for r in cast_rows
        if (r.get("name") or "").strip() and (r.get("name") or "").lower() in content_low
    ]
    expect = ", ".join(r["name"] for r in named)
    # Each named character who already has a face is sent along as a reference likeness, so the
    # judge can check the drawn faces match the cast rather than only that a person is present.
    refs = []
    for r in named:
        face = thumbs.read(r.get("avatar") or "") if (r.get("avatar") or "").strip() else None
        if face:
            refs.append((r["name"], face))
    reference = thumbs.read(world["thumb"]) if world.get("thumb") else None
    tries = settings.number("IMAGE_QA_TRIES", 1, 6) if settings.flag("IMAGE_QA") else 1
    tries = max(1, tries)
    data = b""
    for attempt in range(1, tries + 1):
        db.stage_job(job_id, f"Drawing the comic panel — attempt {attempt} of {tries}…")
        data = await llm.imagine(prompt_text, reference)
        if attempt >= tries:
            break
        db.stage_job(job_id, f"Checking the panel looks right — attempt {attempt} of {tries}…")
        ok, why = await llm.qa_image(prompt_text, data, expect, refs=refs)
        if ok:
            break
        log.info("panel QA rejected message %s (attempt %d/%d): %s", message_id, attempt, tries, why)
    db.stage_job(job_id, "Saving the comic panel…")
    name = thumbs.store(data)
    with db.session() as conn:
        old = db.set_panel(conn, message_id, name)
    thumbs.drop(old)
    return name


async def run_panel(job_id, world_id, timeline_id, scene_id, message_id, next_url):
    try:
        name = await make_panel(world_id, timeline_id, scene_id, message_id, job_id=job_id)
    except Exception as exc:
        log.exception("panel job %s failed (message=%s)", job_id, message_id)
        db.fail_job(job_id, reason(exc))
        return
    log.info("panel job %s drew %s for message %s", job_id, name, message_id)
    db.finish_job(job_id, {"message_id": message_id, "next": next_url})


async def queue_panel(world_id, timeline_id, scene_id, message_id, next_url):
    with db.session() as conn:
        running = db.pending_panel(conn, world_id, message_id)
        if running:
            return running["id"], True
        job_id = db.create_job(
            conn,
            world_id,
            "panel",
            1,
            payload={"message_id": message_id, "scene_id": scene_id, "next": next_url},
            timeline_id=timeline_id,
            scene_id=scene_id,
        )
    spawn(run_panel(job_id, world_id, timeline_id, scene_id, message_id, next_url))
    return job_id, False


async def auto_panel(world_id, timeline_id, scene_id, message_id):
    """Draw the reply's comic panel when PANEL_ART is on. Off by default."""
    if not settings.flag("PANEL_ART") or not llm.can_image():
        return
    try:
        with db.session() as conn:
            row = db.one(
                conn.execute("SELECT content, panel FROM message WHERE id = ?", (message_id,))
            )
        if not row or not (row.get("content") or "").strip() or (row.get("panel") or "").strip():
            return
        await queue_panel(
            world_id, timeline_id, scene_id, message_id,
            scene_url(world_id, timeline_id, scene_id),
        )
    except Exception:
        log.exception("auto panel failed for message %s", message_id)


async def _upload_thumb(target, ids, next_url, world_id, file, row_id=None, timeline_id=None):
    if file is None or not file.filename:
        return RedirectResponse(_with(next_url, "thumb_error", "No file was chosen."), 303)
    # Validate the target row first. It used to run after the file was already written to
    # disk, so a request naming a row that does not exist (or belongs to another world) left
    # an orphaned image behind while still answering with the 404.
    with db.session() as conn:
        row = _thumb_row(conn, target, ids, row_id, timeline_id)
        row_id = row["id"]
    try:
        data = await _upload_bytes(file, thumbs.MAX_BYTES)
    except thumbs.ThumbError as exc:
        return RedirectResponse(_with(next_url, "thumb_error", str(exc)), 303)
    try:
        name = await asyncio.to_thread(thumbs.store, data)
    except thumbs.ThumbError as exc:
        return RedirectResponse(_with(next_url, "thumb_error", str(exc)), 303)

    with db.session() as conn:
        row = _thumb_row(conn, target, ids, row_id, timeline_id)
        old = db.set_thumb(
            conn, target, row["id"], name, row.get("thumb_prompt") or row.get("avatar_prompt") or ""
        )
    thumbs.drop(old)
    return RedirectResponse(next_url, 303)


async def _generate_thumb(target, ids, next_url, world_id, prompt_text, row_id=None, timeline_id=None):
    with db.session() as conn:
        row = _thumb_row(conn, target, ids, row_id, timeline_id)
    job_id, running = await queue_thumb(world_id, target, row["id"], next_url, prompt_text)
    if running:
        return RedirectResponse(_with(next_url, "thumb_job", job_id), 303)
    return RedirectResponse(f"/thumbs-draft/{job_id}", 303)


def _remove_thumb(target, ids, next_url, row_id=None, timeline_id=None):
    with db.session() as conn:
        row = _thumb_row(conn, target, ids, row_id, timeline_id)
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

    if job["kind"] not in ("thumb", "panel") or not (
        payload.get("target") or payload.get("message_id")
    ):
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
        timeline_id,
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
        timeline_id,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/thumb/remove")
def remove_scene_thumb(world_id: int, timeline_id: int, scene_id: int):
    return _remove_thumb(
        "scene",
        (world_id, timeline_id, scene_id),
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}",
        scene_id,
        timeline_id,
    )


@app.post("/worlds/{world_id}/entities/{entity_id}/avatar")
async def upload_entity_avatar(
    world_id: int, entity_id: int, file: UploadFile = File(None), back: str = Form("")
):
    return await _upload_thumb(
        "entity",
        (world_id, entity_id),
        _safe_back(back, f"/worlds/{world_id}/", f"/worlds/{world_id}/entities/{entity_id}"),
        world_id,
        file,
        entity_id,
    )


@app.post("/worlds/{world_id}/entities/{entity_id}/avatar/generate")
async def generate_entity_avatar(
    world_id: int, entity_id: int, prompt: str = Form(""), back: str = Form("")
):
    return await _generate_thumb(
        "entity",
        (world_id, entity_id),
        _safe_back(back, f"/worlds/{world_id}/", f"/worlds/{world_id}/entities/{entity_id}"),
        world_id,
        prompt,
        entity_id,
    )


@app.post("/worlds/{world_id}/entities/{entity_id}/avatar/remove")
def remove_entity_avatar(world_id: int, entity_id: int, back: str = Form("")):
    return _remove_thumb(
        "entity", (world_id, entity_id),
        _safe_back(back, f"/worlds/{world_id}/", f"/worlds/{world_id}/entities/{entity_id}"),
        entity_id,
    )


@app.post(
    "/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/messages/{message_id}/panel"
)
async def generate_panel(
    world_id: int, timeline_id: int, scene_id: int, message_id: int
):
    if not llm.can_image():
        return RedirectResponse(
            _with(scene_url(world_id, timeline_id, scene_id), "thumb_error",
                  "Set an image model in Settings first."),
            303,
        )
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        message_or_404(conn, scene_id, message_id)
    job_id, running = await queue_panel(
        world_id, timeline_id, scene_id, message_id,
        scene_url(world_id, timeline_id, scene_id),
    )
    if running:
        return RedirectResponse(
            _with(scene_url(world_id, timeline_id, scene_id), "thumb_job", job_id), 303
        )
    return RedirectResponse(f"/thumbs-draft/{job_id}", 303)


@app.post(
    "/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/messages/{message_id}/panel/remove"
)
def remove_panel(world_id: int, timeline_id: int, scene_id: int, message_id: int):
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        message_or_404(conn, scene_id, message_id)
        old = db.set_panel(conn, message_id, "")
    thumbs.drop(old)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post(
    "/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/messages/{message_id}/avatars"
)
async def redraw_introduced_avatars(
    world_id: int, timeline_id: int, scene_id: int, message_id: int
):
    """Redraw the faces of the characters one reply introduced, and nobody else.

    The ids were saved when the turn ran: `add_character` calls plus cast-line names that did
    not exist before it. Everyone who was already in the cast is left as they are, so this is
    safe to press on a reply that merely mentions old friends.
    """
    back = scene_url(world_id, timeline_id, scene_id)
    if not llm.can_image():
        return RedirectResponse(
            _with(back, "thumb_error", "Set an image model in Settings first."), 303
        )
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        message = message_or_404(conn, scene_id, message_id)
        rows = [
            row for row in (db.entity(conn, i) for i in db.introduced_ids(message))
            if row and row["world_id"] == world_id and row["kind"] == "npc"
        ]
    if not rows:
        return RedirectResponse(
            _with(back, "thumb_error", "No new characters were introduced in that reply."), 303
        )
    first_job = 0
    for row in rows:
        job_id, _running = await queue_thumb(world_id, "entity", row["id"], back)
        if not first_job:
            first_job = job_id
    if not first_job:
        return RedirectResponse(back, 303)
    return RedirectResponse(f"/thumbs-draft/{first_job}", 303)


# ---------- settings ----------


@app.get("/settings/models")
async def settings_models(base: str = "", key: str = "", target: str = "text"):
    if not accounts.is_admin():
        raise HTTPException(403)
    if target not in ("text", "image"):
        target = "text"
    ok, models, note = await llm.list_models(base, key, target)
    return JSONResponse({"ok": ok, "models": models, "note": note[:300]})


@app.get("/settings")
async def settings_page(
    request: Request,
    saved: int = 0,
    reset: int = 0,
    probe: str = "",
    probe_ok: int = 0,
    probe_note: str = "",
    error: str = "",
    backup_saved: str = "",
    backup_error: str = "",
    user_saved: str = "",
    user_error: str = "",
):
    # The percent sliders are shares of the selected model's advertised window, so the page
    # needs the window itself to show what each share comes to in tokens. Cached after the
    # first lookup, and a failure here only hides the token preview — it never blocks the
    # settings page.
    context_window = 0
    try:
        context_window = await llm.model_context_tokens()
    except Exception:
        log.exception("could not read the advertised context window")
    backups = []
    # Admins see every account's copies; a signed-in non-admin sees only their own, the same
    # scope the "Backup now" button already applies. Otherwise the card leaks other
    # accounts' filenames (and so the fact that they exist) to any logged-in user.
    only_slug = None if accounts.is_admin() else (tenancy.current() or None)
    for name, path, size, mtime in backup.list_backups(only_slug):
        try:
            when = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            when = ""
        backups.append({"name": name, "size": _human_size(size), "when": when})
    return page(
        request,
        "settings.html",
        groups=settings.groups(),
        context_window=context_window,
        saved=saved,
        reset=reset,
        probe=probe,
        probe_ok=probe_ok,
        probe_note=probe_note[:400],
        error=error[:300],
        backups=backups,
        backup_saved=backup_saved[:200],
        backup_error=backup_error[:400],
        user_saved=user_saved[:200],
        user_error=user_error[:300],
        users=accounts.list_accounts() if accounts.is_admin() else [],
        backup_dir=str(backup.directory()),
        build=BUILD,
        db_path=str(tenancy.db_path()),
        thumb_dir=str(thumbs.directory()),
    )


@app.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    with db.session() as conn:
        changed = settings.save(conn, form, admin=accounts.is_admin())
    llm.refresh()
    prompt.refresh()
    log.info("settings saved: %d value(s) changed", changed)
    return RedirectResponse(f"/settings?saved={changed}", status_code=303)


@app.post("/settings/backup")
def backup_now():
    """Take one database backup immediately, from the Backups card on the settings page."""
    try:
        slug = None if accounts.is_admin() else tenancy.current()
        written = backup.run(keep_days=settings.number("BACKUP_KEEP_DAYS", 1, 3650), slug=slug)
    except Exception as exc:
        log.exception("manual backup failed")
        return RedirectResponse(
            _with("/settings", "backup_error", "Backup failed: " + reason(exc)), status_code=303
        )
    names = ", ".join(p.name for p in written) or "nothing to back up"
    return RedirectResponse(_with("/settings", "backup_saved", names), status_code=303)


@app.post("/settings/reset")
def reset_settings():
    with db.session() as conn:
        count = settings.reset(conn, admin=accounts.is_admin())
    llm.refresh()
    prompt.refresh()
    log.info("settings reset: %d override(s) cleared", count)
    return RedirectResponse(f"/settings?reset={count}", status_code=303)


@app.post("/settings/users")
def create_user(name: str = Form(""), display: str = Form(""), password: str = Form(""),
                admin: int = Form(0)):
    """Add an account. Admin-only; the new account gets an empty database of its own."""
    if not accounts.is_admin():
        raise HTTPException(403)
    try:
        slug = accounts.create(name, display, password, admin=bool(admin))
    except ValueError as exc:
        return RedirectResponse(_with("/settings", "user_error", str(exc)), status_code=303)
    return RedirectResponse(_with("/settings", "user_saved", "added " + slug), status_code=303)


@app.post("/settings/users/{name}/password")
def user_password(name: str, password: str = Form("")):
    """Set an account's password (admin, or the account itself). A blank clears it."""
    if not accounts.get(name):
        raise HTTPException(404)
    if not (accounts.is_admin() or tenancy.slug(name) == tenancy.current()):
        raise HTTPException(403)
    accounts.set_password(name, password)
    return RedirectResponse(_with("/settings", "user_saved", "password for " + name), status_code=303)


@app.post("/settings/users/{name}/admin")
def user_admin(name: str, on: int = Form(0)):
    if not accounts.is_admin():
        raise HTTPException(403)
    row = accounts.get(name)
    if not row:
        raise HTTPException(404)
    if not on and row["is_admin"] and len(accounts.admins()) <= 1:
        return RedirectResponse(
            _with("/settings", "user_error", "The last admin cannot be demoted."), status_code=303
        )
    accounts.set_admin(name, bool(on))
    return RedirectResponse(_with("/settings", "user_saved", "admin for " + name), status_code=303)


@app.post("/settings/users/{name}/remove")
def user_remove(name: str):
    """Remove an account row. Its database stays on disk under users/<name>/."""
    if not accounts.is_admin():
        raise HTTPException(403)
    row = accounts.get(name)
    if not row:
        raise HTTPException(404)
    if row["is_admin"] and len(accounts.admins()) <= 1:
        return RedirectResponse(
            _with("/settings", "user_error", "The last admin cannot be removed."), status_code=303
        )
    accounts.remove(name)
    return RedirectResponse(_with("/settings", "user_saved", "removed " + name), status_code=303)


@app.post("/settings/test")
async def test_settings(target: str = Form("text")):
    if not accounts.is_admin():
        raise HTTPException(403)
    if target == "image":
        ok, note = await llm.probe_image()
    else:
        ok, note = await llm.probe_text()
    return RedirectResponse(
        f"/settings?probe={quote(target)}&probe_ok={1 if ok else 0}"
        f"&probe_note={quote(note[:380])}",
        status_code=303,
    )


# ---------- reading-overlay translation ----------


@app.post("/translate")
async def translate_text(request: Request):
    """One sentence for the reading overlay, from the cache or the local NLLB model."""
    data = await _json_body(request)
    text = " ".join(str(data.get("text") or "").split())
    if not text:
        return JSONResponse({"ok": False, "reason": "Nothing to translate."}, status_code=400)
    text = text[:1200]
    known, target = translate.preferences()
    wanted = translate.code_for(data.get("target")) or target
    code = translate.code_for(data.get("source")) or ""
    if not code:
        code, _score = translate.detect(text)
    if not code:
        return JSONResponse({"ok": False, "reason": "That line's language could not be told."})
    if code in known or code == wanted:
        return JSONResponse({
            "ok": True, "text": text, "lang": code, "name": translate.name(code),
            "target": wanted or code, "same": True,
        })
    if not translate.ready():
        return JSONResponse({"ok": False, "reason": "The translation model is not installed."})
    if not wanted:
        wanted = "en"
    out = await asyncio.to_thread(translate.translate, text, code, wanted)
    if not out:
        return JSONResponse({"ok": False, "reason": "The model could not translate that line."})
    return JSONResponse({
        "ok": True, "text": out, "lang": code, "name": translate.name(code),
        "target": wanted,
    })


@app.post("/translate/scan")
async def translate_scan(request: Request):
    """Which of a batch of sentences are in a language the reader does not list."""
    data = await _json_body(request)
    texts = data.get("texts")
    if not isinstance(texts, list):
        return JSONResponse({"ok": False, "langs": []})
    known, _target = translate.preferences()
    found = []
    for raw in texts[:400]:
        line = " ".join(str(raw or "").split())[:300]
        code, _score = translate.detect(line) if line else ("", 0.0)
        found.append(code if code and code not in known else "")
    return JSONResponse({"ok": True, "langs": found, "known": known})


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


async def refresh_summary(scene_id, job_id=None):
    """Write (or refresh) one scene's running summary.

    `summary_turns` records how many messages the summary covered, so a later switch can tell
    a missing summary from a stale one. `job_id` ties the work to a background summary job so
    the progress strip can name the scene while it is being written.
    """
    try:
        with db.session() as conn:
            scene = db.one(conn.execute("SELECT * FROM scene WHERE id = ?", (scene_id,)))
            if scene is None:
                return
            world = db.one(
                conn.execute(
                    "SELECT world.* FROM world JOIN timeline t ON t.world_id = world.id "
                    "WHERE t.id = ?",
                    (scene["timeline_id"],),
                )
            )
            messages = db.scene_messages(conn, scene_id)
            total = db.count_messages(conn, scene_id)
        if not messages:
            return
        if job_id:
            db.stage_job(job_id, f"Summarising {scene['title']}…")
        summary = await llm.summarize(scene["title"], scene["summary"], messages)
        if summary:
            with db.session() as conn:
                db.set_summary(conn, scene_id, summary, turns=total)
        if summary and world and not scene["thumb"] and llm.can_image():
            try:
                await make_thumb(world["id"], "scene", scene_id)
            except Exception:
                log.exception("thumb for scene %s failed — the summary stands", scene_id)
    except Exception:
        log.exception("summary failed for scene %s", scene_id)


def summary_targets(conn, timeline_id, exclude=0, force=False):
    """Scenes in this arc that want (or, with `force`, can take) a fresh summary.

    `exclude` keeps the scene the reader is currently in out of the sweep: it is still being
    written, so re-summarising it on every page load would fire a model call per reload.
    `force` ignores how current a summary is — used by the rewrite-all button after the
    summary length or prompt has changed. A scene with no transcript is never a target.
    """
    out = []
    for s in db.scenes(conn, timeline_id):
        if int(exclude or 0) and int(s["id"]) == int(exclude):
            continue
        n = db.count_messages(conn, s["id"])
        if n <= 0:
            continue
        if not force:
            done = int(s.get("summary_turns") or 0)
            if (s.get("summary") or "").strip() and n <= done:
                continue
        out.append(s)
    return out


def summary_due(conn, timeline_id, exclude=0):
    """Scenes whose transcript exists but has outgrown its stored summary."""
    return summary_targets(conn, timeline_id, exclude=exclude)


async def sweep_summaries(world_id, timeline_id, exclude=0, force=False):
    """Write every missing or stale scene summary in an arc, quietly in the background.

    Triggered whenever a scene is opened: earlier scenes that were never written up (or were
    written up before more turns landed) get a summary so the next scene's prompt carries a
    recap of what actually happened. With `force` every scene with a transcript is rewritten
    regardless of how current its summary is. One summary job runs per arc at a time.
    """
    job_id = None
    try:
        with db.session() as conn:
            world_or_404(conn, world_id)
            due = summary_targets(conn, timeline_id, exclude=exclude, force=force)
            busy = conn.execute(
                "SELECT COUNT(*) FROM job WHERE timeline_id = ? AND kind = 'summary' "
                "AND status = 'running'",
                (timeline_id,),
            ).fetchone()[0]
            if busy or not due:
                return
            targets = [(s["id"], s["title"]) for s in due]
            job_id = db.create_job(
                conn, world_id, "summary", len(targets), timeline_id=timeline_id
            )
        for i, (sid, title) in enumerate(targets, start=1):
            db.stage_job(job_id, f"Summary {i} of {len(targets)}: {title}…")
            await refresh_summary(sid, job_id=job_id)
            db.bump_job(job_id, i, len(targets))
        db.finish_job(job_id, {"timeline_id": timeline_id})
    except Exception:
        log.exception("summary sweep failed for timeline %s", timeline_id)
        if job_id:
            try:
                db.fail_job(job_id, "Summary sweep failed.")
            except Exception:
                log.exception("could not close summary job %s", job_id)


QUIZ_BATCH = 3
QUIZ_QUEUE_MAX = 3


def _clean_quiz_item(item):
    """One question, its choices and the entry line it grew from.

    Returns ("", [], "") when the model's answer was unusable. `basis` is a short quote from
    the entry, shown under the question so the writer can judge the pick against the text it
    came from — so it is trimmed hard and dropped rather than grown if the model over-writes.
    """
    if not isinstance(item, dict):
        return "", [], ""
    question = str(item.get("question") or "").strip()
    choices = []
    for choice in item.get("choices") or []:
        text = str(choice or "").strip()
        if text and text not in choices:
            choices.append(text)
    if len(question) < 8 or len(choices) < 2:
        return "", [], ""
    basis = " ".join(str(item.get("basis") or "").split())[:240]
    return question, choices[:4], basis


def _quiz_relation_lines(relations, name):
    """Canon relationship lines involving one character, for the quiz prompt.

    The quiz is about who this person is, and their entry often names other people ("Raph's
    girlfriend", "Emma's friend"). The relations map says who those people actually are
    without handing the model whole other entries; it is context for telling people apart,
    never a subject to ask about.
    """
    low = (name or "").strip().casefold()
    if not low:
        return []
    out = []
    for r in relations or ():
        parent = (r.get("parent_name") or "").strip()
        child = (r.get("child_name") or "").strip()
        if low not in (parent.casefold(), child.casefold()):
            continue
        kind = prompt.RELATION_LABELS.get(r.get("kind", "parent"), "parent")
        line = f"{parent} is the {kind} of {child}"
        notes = (r.get("notes") or "").strip()
        if notes:
            line += f" ({notes})"
        out.append(line)
    return out[:20]


async def quiz_after_turn(world_id, scene_id=None):
    """Queue the next few wait-quiz questions after a reply lands, or when a scene opens.

    Runs off to the side and never holds the turn up. Skipped while the queue is already deep
    enough, so a long session does not pile questions up faster than they are answered, and
    the character asked about is the one with the fewest questions so far - the quiz walks the
    cast instead of settling on whoever the model happens to like.

    Questions come from the character's own entry and nothing else: no scene, no timeline, no
    transcript. `scene_id` is kept only so the caller's signature does not change and so a
    reply can still trigger the pass; it is not used to aim the questions, and the row is no
    longer tagged with it. What the writer wants from the quiz is what the entry leaves
    unsaid, not a decision about the beat they just played.

    A question skipped with "ask me again later" is re-asked with fresh choices before any new
    ground is opened. A failure here is only logged: the quiz is a nicety and must never break
    a scene.
    """
    try:
        if not settings.flag("WAIT_QUIZ"):
            return
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            regen_rows = db.quiz_regen_pending(conn, world_id)
            if not regen_rows and len(db.quiz_pending(conn, world_id)) >= QUIZ_QUEUE_MAX:
                return
            timeline_id = None
            if scene_id:
                scene_row = db.one(
                    conn.execute("SELECT timeline_id FROM scene WHERE id = ?", (scene_id,))
                )
                timeline_id = (scene_row or {}).get("timeline_id") or None
            # Questions are only for characters worth asking about: a low-importance walk-on
            # the AI invented gets no quiz. Anything already queued about one is closed first,
            # so it cannot sit at the head of the queue and block the real cast.
            db.quiz_drop_unimportant(conn, world_id)
            cast = [
                r for r in db.cast_entities(conn, world_id, timeline_id)
                if (r.get("importance") or "normal").lower() != "low"
            ]
            if not cast:
                return
            counts = db.quiz_counts(conn, world_id)
            regen = db.quiz_take(conn, regen_rows[0]["id"], world_id) if regen_rows else None

        if regen is not None:
            focus = next((r for r in cast if r["id"] == regen.get("entity_id")), None)
            if focus is None:
                with db.session() as conn:
                    db.quiz_skip(conn, regen["id"], regen=False)
                return
            # "Already asked" is this character's own history only — re-asking another
            # character's settled ground is what put the wrong person's traits into her
            # questions.
            with db.session() as conn:
                asked = db.quiz_asked(conn, world_id, focus["id"])
                relations = db.relations_with_names(conn, world_id, timeline_id)
            data = await llm.quiz_questions(
                world, focus, asked=[q for q in asked if q != regen["question"]],
                prior=regen["question"],
                relations=_quiz_relation_lines(relations, focus["name"]),
            )
            regen_items = data.get("questions") if isinstance(data, dict) else None
            item = next(iter(regen_items or []), None)
            question, choices, basis = _clean_quiz_item(item)
            if not question:
                with db.session() as conn:
                    db.quiz_skip(conn, regen["id"], regen=False)
                return
            with db.session() as conn:
                db.quiz_replace(conn, regen["id"], question, choices, basis)
            log.info("quiz: regenerated question %s for %s", regen["id"], focus["name"])
            return

        focus = sorted(cast, key=lambda r: (counts.get(r["id"], 0), r["name"].lower()))[0]
        with db.session() as conn:
            asked = db.quiz_asked(conn, world_id, focus["id"])
            relations = db.relations_with_names(conn, world_id, timeline_id)
        data = await llm.quiz_questions(
            world, focus, asked=asked,
            relations=_quiz_relation_lines(relations, focus["name"]),
        )
        items = data.get("questions") if isinstance(data, dict) else None
        if not items:
            log.info("quiz: no questions for %s (world=%s)", focus["name"], world_id)
            return
        added = 0
        with db.session() as conn:
            for item in items[:QUIZ_BATCH]:
                question, choices, basis = _clean_quiz_item(item)
                if not question:
                    continue
                db.add_quiz(conn, world_id, focus["id"], focus["name"], question, choices,
                            basis=basis)
                added += 1
            db.quiz_trim(conn, world_id, keep=QUIZ_QUEUE_MAX + QUIZ_BATCH)
        log.info("quiz: queued %d question(s) for %s (world=%s)",
                 added, focus["name"], world_id)
    except Exception:
        log.exception("quiz generation failed (world=%s)", world_id)


async def summarize_if_due(scene_id):
    try:
        with db.session() as conn:
            count = db.count_messages(conn, scene_id)
        if count and count % settings.number("SUMMARY_EVERY_MESSAGES", 1, 200) == 0:
            await refresh_summary(scene_id)
    except Exception:
        log.exception("due summary failed for scene %s", scene_id)


ENTRY_HINT = (
    "\n\nThe passage is ONE message from an ongoing roleplay scene, not a source book. "
    "Treat only what this message actually establishes as canon: what is said, done, seen "
    "or named in it. Do not retell the plot as a lore entry and do not copy events into "
    "entries; extract the durable facts a world bible would want — people, places, "
    "objects, rules and lore that the message reveals. Known characters already in the "
    "cast keep their existing names. Name-only references, quoted dialogue and momentary "
    "actions are not entries unless they establish a fact about the world or a character. "
    "Fill the fields the message supports and leave the rest empty rather than inventing. "
    "If the message carries nothing durable, call save_entries with an empty entries list."
)


def entry_hint(focus=""):
    """The extractor's brief for turning one message into entries, plus the writer's note."""
    hint = ENTRY_HINT
    focus = " ".join(str(focus or "").split())[:400]
    if focus:
        hint += (
            "\n\nThe writer says what this entry should be about — a note on what to look "
            "for and what information to extract. Follow it first, and drop anything it "
            "does not ask for: " + focus
        )
    return hint


async def run_job(job_id, text, hint="", entries=None, extra=None):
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

    if extra:
        drafts.update(extra)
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
    try:
        with db.session() as conn:
            cast = db.cast_entities(conn, world_id, timeline_id)
        if len(cast) < 2:
            db.fail_job(job_id, "Need at least two characters to propose relationships.")
            return
        data = await llm.propose_relations(cast)
        relations = data.get("relations") if isinstance(data, dict) else None
        if not isinstance(relations, list) or not relations:
            db.finish_job(job_id, {"relations": 0})
            return
        name_to_id = {c["name"].lower(): c["id"] for c in cast}
        added = 0
        with db.session() as conn:
            for rel in relations:
                # The model writes this list, so an item may be a bare string or null; skip
                # those rather than letting `.get` raise and fail the whole proposal.
                if not isinstance(rel, dict):
                    continue
                parent_name = fields.text_value(rel.get("parent"))
                child_name = fields.text_value(rel.get("child"))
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


async def _plan_fields(world, timeline, previous, cast, title, when, brief, entries=(),
                           relations=()):
    """Fill in whatever the form left blank, keeping everything typed fixed.

    A fuzzy timeframe ("somewhere in 2020", "the next morning") is turned into a real day here,
    before the scene is stored: ages, the graph and the clock all need one, and a reader who
    named a year should get a day inside it that follows the scene before this one.
    """
    typed_when = (when or "").strip()
    typed_brief = (brief or "").strip()
    want = ["where", "opened_at", "agenda"]
    for name, value in (("title", title), ("when", typed_when), ("brief", typed_brief)):
        if not value:
            want.append(name)
    given = {"title": (title or "").strip(), "when": typed_when, "brief": typed_brief}

    # Pairs the bible says have not met yet as of the day this scene is being planned for.
    # The planner must not write an agenda that stages the meeting early: that is exactly how
    # a scene dated 2020-01-20 inherited the agenda of the meeting scene dated 2020-01-25.
    probe_when = typed_when or (
        (previous or {}).get("when_at") or (timeline or {}).get("time") or ""
    )
    unmet = prompt.unmet_pairs(entries or (), list(cast or ()), probe_when, relations)
    plan = await llm.plan_scene(
        world, timeline, previous, cast, want, given, gate=prompt.unmet_block(unmet)
    )

    title = (title or plan.get("title") or "").strip()[:80]
    when = (typed_when or plan.get("when") or "").strip()[:80]
    brief = (typed_brief or plan.get("brief") or "").strip()[:400]
    where = (plan.get("where") or "").strip()[:120]
    opened = (plan.get("opened_at") or "").strip()[:120]
    agenda = (plan.get("agenda") or "").strip()[:200]

    from_model = bool(agenda)
    if not agenda and typed_brief:
        agenda = typed_brief

    if not when:
        when = suggest_when(previous["when_at"] if previous else timeline["time"])
    if not brief:
        brief = suggest_brief()

    when, opened_auto = resolve_when(when, previous["when_at"] if previous else timeline["time"])
    if typed_when:
        if not opened:
            opened = opened_auto
        elif not _same_day(opened, when):
            opened = db.move_day(opened, _day_label(when))
    elif not opened:
        opened = suggest_opened(previous["opened_at"] if previous else when)
    return title, when, brief, where, opened, agenda, from_model


async def run_scene(job_id, world_id, timeline_id, title, when, brief, present,
                       pov="", narrator=""):
    """Plan and open a scene inside whatever the form already settled.

    Every field the form already carried is passed to the model as fixed (see `_plan_fields`),
    so a typed brief stays the agenda's pressure rather than a caption on an invented scene.
    The same rules are enforced here rather than trusted to the model: a typed timeframe is
    re-anchored onto the opening stamp's day so the two cannot disagree.

    After the scene is created the opening is written, and a quiz question is queued about it,
    both in the background - the gate page waits on the first and offers the second.

    `present` is the comma-joined list of NPC names the player ticked on the scene creation
    form. It is passed straight through to `db.add_scene`, which stores it and lets the prompt
    assembler filter the cast to only those characters.
    """
    typed = [
        key for key, value in (
            ("title", (title or "").strip()),
            ("when", (when or "").strip()),
            ("brief", (brief or "").strip()),
            ("present", (present or "").strip()),
        ) if value
    ]
    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            # A scene can be dated into the middle of an arc. "The scene it follows" is then
            # the one before that day, not the newest scene on the timeline — anchoring to the
            # newest handed the planner a *future* scene as its neighbour, and the plan
            # inherited that scene's agenda (a meeting the earlier scene is meant to precede).
            previous = db.scene_at(conn, timeline_id, when)
            cast = db.cast(conn, world_id, timeline_id)
            entries = db.ranked_entities(conn, world_id, timeline_id)
            relations = db.relations_with_names(conn, world_id, timeline_id)

        if previous is not None:
            await refresh_summary(previous["id"])

        # Planning is the long wait on this page, so it is what the Stop button interrupts.
        # `_race` kills the in-flight model call within a poll and hands back the empty
        # partial; the job is then stamped cancelled and no scene row is created. Nothing has
        # been written at this point, so there is nothing to undo.
        planned, stopped = await _race(
            job_id,
            _plan_fields(
                world, timeline, previous, cast, title, when, brief, entries=entries,
                relations=relations,
            ),
            partial=lambda: None,
        )
        if stopped or planned is None or _jkey(job_id) in _cancel:
            db.cancel_job(job_id)
            log.info("scene job %s stopped before the scene was made", job_id)
            return
        title, when, brief, where, opened, agenda, from_model = planned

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
                present=present, pov=(pov or "").strip(), narrator=(narrator or "").strip(),
            )
            db.set_state(
                conn, scene["id"], scene["location"], scene["time"], scene["agenda"],
                agenda_ai=scene["agenda_ai"],
            )
            db.set_scene_typed(conn, scene["id"], typed)
        db.set_job_scene(job_id, scene["id"])
        db.finish_job(job_id, {"scene_id": scene["id"], "timeline_id": timeline_id})
        log.info("scene job %s created scene %s on timeline %s", job_id, scene["id"], timeline_id)

        with db.session() as conn:
            intro_job = db.create_job(
                conn, world_id, "intro", 1, timeline_id=timeline_id, scene_id=scene["id"]
            )
        spawn(generate_scene_intro(world_id, timeline_id, scene["id"], intro_job))
        spawn(quiz_after_turn(world_id, scene["id"]))
    except Exception as exc:
        log.exception("scene job %s failed (world=%s timeline=%s)",
                      job_id, world_id, timeline_id)
        db.fail_job(job_id, reason(exc))
    finally:
        # The job is over however it ended, so the cancel flag comes off here rather than
        # sitting in the set for the life of the process.
        _cancel.pop(_jkey(job_id), None)


async def run_scene_regen(job_id, world_id, timeline_id, scene_id):
    """Rewrite an existing scene from the same brief, keeping every field the reader typed.

    The opening being regenerated is a request to regenerate the whole scene: the title, the
    timeframe and the brief the reader set are held fixed, everything the model invented is
    planned again, the transcript is cleared, and a fresh opening is written as its first
    message. Fields that were left blank the first time are left to the model again.
    """
    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
            cast = db.cast(conn, world_id, timeline_id)
            # "The scene before this one" means earlier in the story's date order, not earlier
            # in creation order: a scene set on an earlier day is what the recap should follow
            # even when it was typed later.
            previous = db.previous_scene(conn, timeline_id, scene_id)
            entries = db.ranked_entities(conn, world_id, timeline_id)
            relations = db.relations_with_names(conn, world_id, timeline_id)
        typed = [k for k in (scene.get("typed_fields") or "").split(",") if k]
        title = scene["title"] if "title" in typed else ""
        when = scene["when_at"] if "when" in typed else ""
        brief = scene["brief"] if "brief" in typed else ""

        # The long wait on this page is the planner call; Stop interrupts it the same way it
        # interrupts scene creation. Nothing has been rewritten yet at this point, so a stop
        # here leaves the existing scene exactly as it was.
        planned, stopped = await _race(
            job_id,
            _plan_fields(
                world, timeline, previous, cast, title, when, brief, entries=entries,
                relations=relations,
            ),
            partial=lambda: None,
        )
        if stopped or planned is None or _jkey(job_id) in _cancel:
            db.cancel_job(job_id)
            log.info("scene regen job %s stopped before the scene was rewritten", job_id)
            return
        new_title, new_when, new_brief, where, opened, agenda, from_model = planned
        with db.session() as conn:
            conn.execute(
                "UPDATE scene SET title = ?, brief = ?, when_at = ?, opened_at = ?, "
                "location = ?, agenda = ?, agenda_ai = ? WHERE id = ?",
                (
                    new_title or scene["title"], new_brief, new_when, opened,
                    where, agenda, (1 if from_model else 0) if agenda else 0, scene_id,
                ),
            )
            db.delete_messages(conn, "scene_id = ?", (scene_id,))
            db.set_state(conn, scene_id, where, opened, agenda,
                         agenda_ai=(1 if from_model else 0))
        db.finish_job(job_id, {"scene_id": scene_id, "timeline_id": timeline_id})
        log.info("scene job %s regenerated scene %s (typed=%s)", job_id, scene_id, typed)
        with db.session() as conn:
            intro_job = db.create_job(
                conn, world_id, "intro", 1, timeline_id=timeline_id, scene_id=scene_id
            )
        spawn(generate_scene_intro(world_id, timeline_id, scene_id, intro_job))
        spawn(quiz_after_turn(world_id, scene_id))
    except Exception as exc:
        log.exception("scene regen job %s failed (scene=%s)", job_id, scene_id)
        db.fail_job(job_id, reason(exc))
    finally:
        _cancel.pop(_jkey(job_id), None)


async def run_chat(job_id, world_id, timeline_id, scene_id):
    message_id = None
    context_tokens = 0
    created_characters = []
    revision_note = ""

    try:
        try:
            context_tokens = await llm.model_context_tokens()
        except Exception:
            log.exception("could not read the advertised context window")
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
            scenes = db.scenes(conn, timeline_id)
            cast = db.cast(conn, world_id, timeline_id)
            aliases = db.cast_aliases(conn, world_id, timeline_id)
            goals = db.scene_goals(conn, scene_id)
            cast_rows = db.cast_entities(conn, world_id, timeline_id)
            entries = db.ranked_entities(conn, world_id, timeline_id)
            relations = db.relations_with_names(conn, world_id, timeline_id)
            preset, _scope = presets.resolve(conn, world, timeline, scene)
            sections = presets.sections(conn, preset["id"]) if preset else presets.builtin_sections()
            extras = presets.effective_extras(conn, world_id, timeline_id, scene_id)
            # Invented characters who have not yet earned a bible entry. Their descriptions
            # still ride the prompt so the model keeps them consistent turn to turn instead
            # of meeting the same name with no memory of it. A name that already has an
            # entry (added by hand while it was held, or promoted on an earlier turn) is
            # skipped here — the cast block and the entries already cover them, and listing
            # them twice invites the model to treat one person as two.
            known = {(row.get("name") or "").strip().casefold() for row in cast_rows}
            held = [
                dict(row, payload=db._json_or_empty(row.get("payload")))
                for row in db.held_characters(conn, timeline_id)
                if (row.get("name") or "").strip().casefold() not in known
            ]
            # A blank assistant row is a job's placeholder, not a turn. Left in, the model
            # reads it back as its own last line and the turn after it can be swallowed.
            history = db.rows(
                conn.execute(
                    "SELECT role, content, speaker, cast_pin FROM message WHERE scene_id = ? "
                    "AND NOT (role = 'assistant' AND trim(content) = '') ORDER BY id",
                    (scene_id,),
                )
            )
            since_state = db.turns_since_state(conn, scene_id, scene.get("state_at") or "")
            # A regenerate-with-a-change carries the writer's note on the job itself, because
            # the route that queued it and the turn that runs it are separate requests.
            try:
                job_note = json.loads((db.get_job(conn, job_id) or {}).get("payload") or "{}")
            except json.JSONDecodeError:
                job_note = {}
            revision_note = str(job_note.get("revision") or "").strip()
            # A per-turn cast pin lives on the user message that carried it, so regenerating
            # that same turn keeps the pin even though the job payload does not repeat it.
            last_pin = ""
            for m in reversed(history):
                if (m.get("role") or "") == "user":
                    last_pin = (m.get("cast_pin") or "").strip()
                    break
            social_digest = social.digest(conn, timeline_id)
            # Neighbouring scenes' turns, so the prompt can carry the closest ones whole when
            # the window allows instead of only their summaries. One query for the arc.
            sibling_ids = [s["id"] for s in scenes if s.get("id") != scene_id]
            scene_transcripts = db.scene_transcripts(conn, sibling_ids)
            messages = assemble(
                world, timeline, scenes, scene, sections, history, cast,
                turns_since_state=since_state, extras=extras, cast_rows=cast_rows,
                entries=entries, relations=relations, goals=goals,
                context_tokens=context_tokens,
                revision=str(job_note.get("revision") or ""),
                revision_original=str(job_note.get("revision_original") or ""),
                cast_pin=str(job_note.get("cast_pin") or last_pin or ""),
                social_digest=social_digest,
                held=held,
                scene_transcripts=scene_transcripts,
            )
            db.set_scene_last_prompt(conn, scene_id, prompt.as_text(messages))
            message_id = db.add_message(conn, scene_id, "assistant")

        db.set_job_message(job_id, message_id)

        lookup = make_lookup(
            world_id, (scene.get("when_at") or scene.get("opened_at") or ""),
            timeline_id,
        )
        state = make_state(scene_id)
        character = make_character(world_id, timeline_id, created_characters)

        buffer = []
        published = [""]
        # What was staged before the reply call, so the live transcript shows it too. Without
        # it the reader sees the reply stream on its own and then watches a whole paragraph
        # appear above it the moment the turn closes.
        staged_ref = [""]
        staged_at = [time.monotonic()]

        def keep(piece):
            buffer.append(piece)
            text = "".join(buffer)
            # Someone is mid-sentence in this turn: note who before the cut test, because the
            # hint is about the *unfinished* beat and the cut is about the finished ones.
            _hint_for(job_id, text)
            # Publish only up to the last finished beat. The live transcript parses whatever is
            # in the message row, so half a sentence would be cut into beats of its own;
            # `_stream_cut` finds the furthest safe boundary and everything before it is whole.
            # Never let a hiccup in this write cost the turn — the final content is written
            # below.
            cut = _stream_cut(text)
            if not cut:
                return
            prefix = text[:cut].rstrip()
            if not prefix or prefix == published[0]:
                return
            # A legacy cast line on its own parses to no beats and flashes an empty bubble; a
            # half-arrived one would surface as literal `[cast: ...` prose in the middle of the
            # message. Models no longer write one, so both are stripped defensively.
            _names, _found, rest = speech.take_cast(prefix)
            if not rest.strip():
                return
            if not _found and prefix.lstrip().lower().startswith("[cast"):
                return
            published[0] = prefix
            body = (staged_ref[0] + "\n\n" + rest.strip("\n")) if staged_ref[0] else rest
            try:
                # Tag as it is published, so the live transcript shows the same named beats as
                # the stored reply rather than a nameless script that changes on completion.
                tagged = speech.tag_stream(body, cast, aliases)
                db.set_message_content(message_id, tagged)
                log.info(
                    "chat job %s: published %d chars (%d live, %.1fs in)",
                    job_id, len(tagged), len(prefix), time.monotonic() - staged_at[0],
                )
            except Exception:
                log.exception("chat job %s: could not publish partial prose", job_id)

        reply = ""
        staged = ""
        stopped = _jkey(job_id) in _cancel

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
                staged = speech.normalize_reply(staged, cast, aliases)
                staged_ref[0] = staged
                # The continuation call is skipped, so nothing else will publish this turn.
                # Writing the staged beat straight to the message row lets the live stream
                # show it as the reply while the turn closes.
                db.set_message_content(message_id, staged)
                log.info(
                    "chat job %s: guide direction written out (%d chars) — the reply",
                    job_id, len(staged),
                )

        stopped = stopped or _jkey(job_id) in _cancel
        # A guide turn that named somebody and asked for an act is answered by writing that
        # act out, and nothing after it. The staged beat is the whole reply, so the
        # continuation call is skipped rather than asked not to continue — the model that
        # was told "do not write what happens next" wrote it anyway.
        if not stopped and not staged:
            try:
                reply, hit = await _race(
                    job_id,
                    llm.generate_stream(messages, lookup, state, keep, character=character),
                    partial=lambda: "".join(buffer),
                )
            except Exception:
                if not buffer:
                    raise
                log.exception("chat job %s: the reply call failed, keeping %d chars",
                              job_id, len(buffer))
                reply, hit = "".join(buffer), True
            stopped = stopped or hit
        else:
            reply = ""

        stopped = stopped or _jkey(job_id) in _cancel

        final = merge_staged(staged, reply, cast, aliases)
        # Tag whatever the reply left untagged; that is what keeps a guided turn's beats as
        # named as an unguided one's.
        final = speech.normalize_reply(final, cast, aliases)

        if stopped:
            if final.strip():
                db.set_message_content(message_id, final)
                snapshot_scene_state(scene_id, message_id)
            else:
                db.drop_message(message_id)
            db.cancel_job(job_id)
            log.info("chat job %s stopped with %d chars kept", job_id, len(final))
            return

        db.set_message_content(message_id, final)
        snapshot_scene_state(scene_id, message_id)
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
        _cancel.pop(_jkey(job_id), None)
        _hints.pop(_jkey(job_id), None)

    db.finish_job(job_id, {"scene_id": scene_id, "message_id": message_id})
    if revision_note:
        spawn(revision_entry_fix_pass(world_id, timeline_id, revision_note))
    spawn(summarize_if_due(scene_id))
    spawn(quiz_after_turn(world_id, scene_id))
    spawn(maybe_quick_place(world_id, timeline_id, scene_id))
    spawn(auto_avatars(
        world_id, timeline_id, scene_id, final, created_characters, message_id
    ))
    spawn(auto_panel(world_id, timeline_id, scene_id, message_id))


def start_chat(world_id, timeline_id, scene_id, revision="", cast_pin="", original=""):
    """Start a chat turn, or None when one is already running anywhere.

    The check and the insert are not atomic on their own: two requests (a double send, or a
    send from another tab) can both see no running turn and both create a job, and then two
    replies write into the same transcript. `idx_job_one_chat` is the real lock - the insert
    raises IntegrityError if another turn slipped in, and that request simply stops.

    `revision` is the writer's note from "regenerate with a change". It rides on the job's
    payload rather than in the transcript, because it is an instruction about this one reply
    and not something the scene should read back as a player turn later. `original` is the
    reply the note is about to edit — carried alongside it so the model revises that text
    instead of writing a fresh reply from scratch.
    """
    note = (revision or "").strip()
    pin = (cast_pin or "").strip()
    prior = (original or "").strip()
    payload = {}
    if note:
        payload["revision"] = note
    if prior and note:
        payload["revision_original"] = prior
    if pin:
        payload["cast_pin"] = pin
    try:
        with db.session() as conn:
            if db.running_chat(conn):
                return None
            job_id = db.create_job(
                conn, world_id, "chat", 1,
                payload=payload or None,
                timeline_id=timeline_id, scene_id=scene_id,
            )
    except sqlite3.IntegrityError:
        return None
    spawn(run_chat(job_id, world_id, timeline_id, scene_id))
    return job_id


def resume_chat(world_id, timeline_id, scene_id, revision="", cast_pin="", original=""):
    job_id = start_chat(
        world_id, timeline_id, scene_id, revision=revision, cast_pin=cast_pin, original=original
    )
    if job_id is None:
        with db.session() as conn:
            # Only this scene's own turn is attached to the scene page; a turn running in
            # another scene is a refusal, not something to stream here.
            running = db.pending_chat(conn, scene_id)
        job_id = running["id"] if running else None
    return job_id


def scene_url(world_id, timeline_id, scene_id, job_id=None, debug=False, busy=None,
              draft=""):
    url = f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}"
    params = []
    if job_id:
        params.append(f"job={job_id}")
    if debug:
        params.append("debug=1")
    if busy:
        params.append(f"busy={int(busy)}")
    if draft:
        # Handed back so a refused send does not eat what was typed.
        params.append("draft=" + quote(draft[:4000]))
    return f"{url}?{'&'.join(params)}" if params else url


@app.get("/login")
def login_alias():
    return RedirectResponse("/", status_code=303)


# The nav button is a POST form while a typed `/logout` link is a GET, so the handler accepts
# both. A method-specific route left the button returning 405 and the reader stuck logged in.
@app.get("/logout")
@app.post("/logout")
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


def world_map_layout(worlds):
    """Deterministic constellation positions for the world selector map.

    Worlds sit on a phyllotaxis spiral (golden angle), so any count spreads evenly without
    overlapping, and the placement depends only on list order — a world holds the same spot
    on every load, so the map is a map and not a reshuffle. Returns (nodes, edges): each node
    carries map_x / map_y in percent plus a size tier, and the edges are nearest-neighbour
    links rendered as faint constellation lines.
    """
    count = len(worlds)
    nodes = []
    for i, world in enumerate(worlds):
        row = dict(world)
        angle = i * 2.399963229728653  # golden angle
        radius = math.sqrt((i + 0.5) / max(count, 1))
        x = 50.0 + math.cos(angle) * radius * 43.0
        y = 50.0 + math.sin(angle) * radius * 37.0
        row["map_x"] = round(min(94.0, max(6.0, x)), 2)
        row["map_y"] = round(min(90.0, max(10.0, y)), 2)
        entities = int(row.get("entity_count") or 0)
        row["map_size"] = "lg" if entities >= 60 else ("md" if entities >= 20 else "sm")
        row["map_delay"] = round(-((i * 1.7) % 9), 2)
        row["map_hue"] = int((i * 137.508 + 265) % 360)
        nodes.append(row)

    edges = []
    for i, a in enumerate(nodes):
        best = None
        for j, b in enumerate(nodes):
            if i == j:
                continue
            dist = math.hypot(a["map_x"] - b["map_x"], (a["map_y"] - b["map_y"]) * 1.5)
            if best is None or dist < best[0]:
                best = (dist, j)
        if best and best[0] < 78:
            edges.append({
                "x1": a["map_x"], "y1": a["map_y"],
                "x2": nodes[best[1]]["map_x"], "y2": nodes[best[1]]["map_y"],
                "opacity": round(max(0.08, 0.5 - best[0] / 190.0), 2),
            })
    return nodes, edges


@app.get("/")
def index(request: Request):
    with db.session() as conn:
        worlds = db.rows(
            conn.execute(
                "SELECT world.*, "
                "(SELECT COUNT(*) FROM entity WHERE entity.world_id = world.id) AS entity_count, "
                "(SELECT COUNT(*) FROM timeline WHERE timeline.world_id = world.id) AS timeline_count "
                "FROM world ORDER BY world.created DESC"
            )
        )
        # Ordered by the newest message in the scene, not by when the scene row was made:
        # "where you left off" means the scene you were last writing, and every scene in a
        # freshly branched timeline shares a creation second, so `scene.created` read as an
        # arbitrary order. `last_at` is shown as the activity stamp beside the title.
        recent = db.rows(
            conn.execute(
                "SELECT scene.*, timeline.title AS timeline_title, timeline.world_id AS world_id, "
                "(SELECT world.name FROM world WHERE world.id = timeline.world_id) AS world_name, "
                "(SELECT MAX(message.created) FROM message WHERE message.scene_id = scene.id) "
                "  AS last_at "
                "FROM scene "
                "JOIN timeline ON timeline.id = scene.timeline_id "
                "WHERE EXISTS (SELECT 1 FROM message WHERE message.scene_id = scene.id) "
                "ORDER BY last_at DESC, scene.id DESC LIMIT 3"
            )
        )
    for s in recent:
        label_scene(s)
        s["timeline_title"] = db.clean_title(s["timeline_title"], f"Timeline {s['timeline_id']}")
    layout, edges = world_map_layout(worlds)
    return page(request, "worlds.html", worlds=worlds, layout=layout, edges=edges,
                recent=recent, error=None)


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
        # Every branch must yield a column called `thumb`: the entity table stores its picture
        # in `avatar`, and reading `r["thumb"]` off that branch raised IndexError, so a world
        # with any entity portrait could not be deleted at all. The later picture columns
        # (comic panels, social media, social avatars) are swept here too — they are files on
        # disk whose rows cascade away with the world, so leaving them out leaked them.
        doomed = list(dict.fromkeys(
            r["thumb"]
            for r in conn.execute(
                "SELECT thumb FROM world WHERE id = ? UNION ALL "
                "SELECT thumb FROM timeline WHERE world_id = ? UNION ALL "
                "SELECT s.thumb FROM scene s JOIN timeline t ON t.id = s.timeline_id "
                "WHERE t.world_id = ? UNION ALL "
                "SELECT avatar AS thumb FROM entity WHERE world_id = ? AND avatar != '' "
                "UNION ALL "
                "SELECT m.panel AS thumb FROM message m JOIN scene s ON s.id = m.scene_id "
                "JOIN timeline t ON t.id = s.timeline_id "
                "WHERE t.world_id = ? AND m.panel != '' "
                "UNION ALL "
                "SELECT media AS thumb FROM social_post WHERE world_id = ? AND media != '' "
                "UNION ALL "
                "SELECT avatar AS thumb FROM social_profile WHERE world_id = ? "
                "AND avatar != ''",
                (world_id, world_id, world_id, world_id, world_id, world_id, world_id),
            ).fetchall()
            if r["thumb"]
        ))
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
        # A world's private presets cascade away with it; any scope elsewhere that was
        # assigned one keeps a dead id unless cleared here.
        presets.repair_pointers(conn)
    for name in doomed:
        thumbs.drop(name)
    log.info("world %s (%s) deleted, %d picture(s) removed", world_id, world["name"], len(doomed))
    return RedirectResponse("/", status_code=303)


@app.get("/worlds/import")
def import_form(request: Request):
    return page(request, "import_new.html", error=None)


def _merge(payloads):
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
    picked = [f for f in (files or []) if f is not None and f.filename]
    if len(picked) > MAX_CARDS:
        return page(
            request,
            "import_new.html",
            error=f"{len(picked)} files at once is over the {MAX_CARDS}-file limit.",
        )

    # Read each card in bounded chunks rather than loading the whole upload first, so an
    # oversized file is refused while it streams. Per-file cap is the batch cap, so the
    # total-size check below still reports the batch figure it always did.
    payloads = []
    for f in picked:
        try:
            data = await _upload_bytes(f, MAX_IMPORT_BYTES, "file")
        except thumbs.ThumbError as exc:
            return page(request, "import_new.html", error=str(exc))
        payloads.append((Path(f.filename).stem, data))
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
    # A message-to-entry job belongs to its scene: back and cancel go there, not the import page.
    entry_job = job["kind"] == "entry"
    back = f"/worlds/{world['id']}/import"
    if entry_job and job.get("scene_id") and job.get("timeline_id"):
        back = scene_url(world["id"], job["timeline_id"], job["scene_id"])
    return page(request, "progress.html", job=job, world=world, entry_job=entry_job,
                back_url=back)


@app.get("/jobs/{job_id}/status")
def job_status(job_id: int):
    """One job's state, plus the two numbers the wait clock needs.

    `elapsed` is measured by the database's clock (see `db.job_elapsed`) because `created` is
    written by SQLite in UTC and a browser in another timezone would read a fresh job as hours
    old. `eta` is the median of recent finished runs of the *same kind* - a chat turn is not
    measured against an import - and is 0 until there is history to take it from.
    """
    with db.session() as conn:
        job = job_or_404(conn, job_id)
        eta = db.job_eta(conn, job["kind"])
        elapsed = db.job_elapsed(conn, job)
    return JSONResponse(
        {
            "id": job["id"],
            "kind": job["kind"],
            "status": job["status"],
            "done": job["done"],
            "total": job["total"],
            "message": job["message"],
            "stage": job.get("stage") or "",
            "message_id": job["message_id"],
            "scene_id": job["scene_id"],
            "entity_id": job["entity_id"],
            "created": job["created"],
            "finished": job.get("finished") or "",
            "eta": eta,
            "elapsed": elapsed,
        }
    )


@app.get("/worlds/{world_id}/jobs/running")
def running_jobs_route(world_id: int):
    """What background work is running for this world right now, with its stage line."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        found = db.running_jobs(conn, world_id)
    return JSONResponse({"jobs": found})


@app.get("/jobs/{job_id}/stream")
async def job_stream(job_id: int, cursor: int = 0, debug: int = 0):
    async def events():
        last = ""
        last_hint = ""
        started = time.monotonic()
        sent = 0
        # Last frame that parsed cleanly. A reply that trips the parser must not kill this
        # stream: without the `done` frame a page with streaming off sits on "Generating…"
        # forever, because nothing else ends the wait.
        last_segments = []
        while True:
            with db.session() as conn:
                job = db.get_job(conn, job_id)
                if job is None:
                    yield "event: error\ndata: " + json.dumps({"message": "Job vanished."}) + "\n\n"
                    return
                status = job["status"]
                message = job["message"]
                message_id = job["message_id"]
                cast = db.cast(conn, job["world_id"], job.get("timeline_id") or None)
                aliases = db.cast_aliases(conn, job["world_id"], job.get("timeline_id") or None)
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

            # The typing hint is independent of the published text: it is set while the buffer
            # ends on a bare beat tag and cleared the moment prose arrives, so it changes
            # *between* segments frames. Without its own event the poll would only ever see the
            # cleared state and the indicator would never appear.
            hint = _hints.get(_jkey(job_id), "")
            if hint != last_hint:
                last_hint = hint
                yield "event: hint\ndata: " + json.dumps({"name": hint}) + "\n\n"

            if text != last:
                last = text
                try:
                    last_segments = speech.parse_message(text, cast, speaker, aliases)
                except Exception:
                    log.exception(
                        "job %s: live reply could not be parsed — keeping the last frame",
                        job_id,
                    )
                segments = last_segments
                sent += 1
                payload = {"segments": segments, "hint": _hints.get(_jkey(job_id), "")}
                if debug:
                    # Server clock, not the browser's: a stalled publish shows up as a flat `at`
                    # with the beat count frozen, which is exactly what a client-side clock
                    # cannot tell apart from a slow gateway.
                    payload["stats"] = {
                        "chars": len(text),
                        "beats": len(segments),
                        "sent": sent,
                        "at": round(time.monotonic() - started, 2),
                    }
                yield "event: segments\ndata: " + json.dumps(payload) + "\n\n"

            if status in ("done", "cancelled"):
                payload = {}
                if debug:
                    payload = {
                        "status": status,
                        "sent": sent,
                        "at": round(time.monotonic() - started, 2),
                    }
                yield "event: done\ndata: " + json.dumps(payload) + "\n\n"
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
    """The reviewed preview for any finished extraction job.

    `text` and `card` are imports of a source; `entry` is a message-to-entry extraction made
    from a scene. They share the review screen because it is the same edit-then-commit step,
    but an entry preview drops the world-field section and goes back to its scene.
    """
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        job = job_or_404(conn, job_id)

    if job["world_id"] != world_id or job["kind"] not in ("text", "card", "entry"):
        raise HTTPException(404)
    if job["status"] != "done":
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    try:
        drafts = json.loads(job["payload"] or "{}")
    except json.JSONDecodeError:
        drafts = {}
    if not drafts.get("entries"):
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)

    entry_job = job["kind"] == "entry"
    back_url = ""
    if entry_job and job.get("timeline_id") and job.get("scene_id"):
        back_url = scene_url(world_id, job["timeline_id"], job["scene_id"])

    committed = bool(drafts.pop("committed", False))
    return import_page_ctx(
        request, world, drafts=drafts, error=None, draft_job=job_id, committed=committed,
        entry_job=entry_job, back_url=back_url,
    )


@app.post("/worlds/{world_id}/import/commit")
async def import_commit(request: Request, world_id: int, job_id: int = Form(0)):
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
                "trigger": (form.get(f"trigger_{i}") or "always").strip(),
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
        # Only entities in this world may be touched. A form carried across tabs or edited by
        # hand could otherwise name an id from another world, and the merge/delete below goes
        # straight by id.
        owned = {
            row["id"]
            for row in conn.execute(
                "SELECT id FROM entity WHERE world_id = ?", (world_id,)
            ).fetchall()
        }

        for i in indices:
            if form.get(f"skip_{i}"):
                continue
            ids = [
                int(x) for x in form.getlist(f"group_{i}")
                if str(x).strip().isdigit() and int(x) in owned
            ]
            if len(ids) < 2:
                continue
            try:
                keep = int(form.get(f"keep_{i}") or 0)
            except (TypeError, ValueError):
                keep = 0
            if keep not in ids:
                keep = ids[0]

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

        dead_ids = [
            int(x) for x in form.getlist("dead")
            if str(x).strip().isdigit() and int(x) in owned
        ]
        if dead_ids:
            db.delete_entities(conn, dead_ids)
            dropped = len(dead_ids)

    log.info("crunch on world %s merged %d group(s), dropped %d entr(ies)",
             world_id, merged, dropped)
    back = (form.get("back") or "").strip()
    if back == f"/worlds/{world_id}/entries":
        return RedirectResponse(
            f"/worlds/{world_id}/entries?merged={merged}&dropped={dropped}", status_code=303
        )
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


def _entity_context(kind, values, skip=()):
    """An entry's filled fields as labelled lines, for an LLM prompt."""
    lines = []
    for f in fields.labels_for(kind):
        key = f["key"]
        if key in skip:
            continue
        value = str((values or {}).get(key) or "").strip()
        if value:
            lines.append(f"- {f['label']}: {value}")
    return "\n".join(lines)


async def _suggest_entity_aliases(kind, name, values, existing="", timeout=None):
    """Ask the model for alternate names, swallowing any failure as ''.

    `timeout` bounds the wait when the call is part of a form submission, so a slow or silent
    model cannot hold up creating an entry.
    """
    bits = [f"- Kind: {kind}"]
    if name:
        bits.append(f"- Name: {name}")
    extra = _entity_context(kind, values)
    if extra:
        bits.append(extra)
    call = llm.suggest_aliases(kind, name, "\n".join(bits), existing)
    try:
        if timeout:
            return await asyncio.wait_for(call, timeout)
        return await call
    except asyncio.TimeoutError:
        log.info("alternate-name suggestion timed out for %s %r", kind, name)
        return ""
    except Exception:
        log.exception("could not suggest alternate names for %s %r", kind, name)
        return ""


@app.post("/worlds/{world_id}/entities")
async def add_entity(
    request: Request,
    world_id: int,
    kind: str = Form("npc"),
    name: str = Form(""),
    keywords: str = Form(""),
    aliases: str = Form(""),
    importance: str = Form("normal"),
    color: str = Form(""),
    auto_color: str = Form(""),
    font: str = Form(""),
    unpinned: str = Form(""),
    keywords_only: str = Form(""),
):
    kind = db.normalize_kind(kind)
    form = await request.form()
    values = fields.values_from(kind, form)
    name = name.strip()
    aliases = aliases.strip()

    with db.session() as conn:
        world = world_or_404(conn, world_id)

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

    if not aliases:
        aliases = await _suggest_entity_aliases(kind, name, values, timeout=45)

    with db.session() as conn:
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
            aliases=aliases,
            unpinned=_form_flag(unpinned),
            trigger="keywords" if _form_flag(keywords_only) else "always",
        )
    return RedirectResponse(f"/worlds/{world_id}/entities/{entity_id}", status_code=303)


@app.post("/worlds/{world_id}/entities/{entity_id}")
async def update_entity(
    request: Request,
    world_id: int,
    entity_id: int,
    kind: str = Form("npc"),
    name: str = Form(""),
    keywords: str = Form(""),
    aliases: str = Form(""),
    importance: str = Form("normal"),
    color: str = Form(""),
    auto_color: str = Form(""),
    font: str = Form(""),
    unpinned: str = Form(""),
    keywords_only: str = Form(""),
):
    kind = db.normalize_kind(kind)
    form = await request.form()
    values = fields.values_from(kind, form)
    values["kind"] = kind
    with db.session() as conn:
        world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        old_name = (entity["name"] or "").strip()
        new_name = name.strip()
        db.update_entity(
            conn,
            entity_id,
            values,
            keywords.strip(),
            color=resolve_color(conn, world_id, color, auto_color),
            importance=importance,
            font=font,
            name=name,
            aliases=aliases.strip(),
            unpinned=_form_flag(unpinned),
            trigger="keywords" if _form_flag(keywords_only) else "always",
        )
        if old_name and new_name and old_name.casefold() != new_name.casefold():
            touched = speech.rewrite_name(conn, world_id, old_name, new_name)
            log.info("entity %s renamed %r -> %r, %d message(s) retagged",
                     entity_id, old_name, new_name, touched)
    return RedirectResponse(f"/worlds/{world_id}/entities/{entity_id}?saved=1", status_code=303)


@app.post("/worlds/{world_id}/entities/{entity_id}/delete")
def delete_entity(world_id: int, entity_id: int):
    with db.session() as conn:
        entity = entity_or_404(conn, world_id, entity_id)
        # One shared delete: loose references are cleared, the row goes, and the portrait is
        # unlinked after the commit unless another row still points at the same file.
        db.delete_entities(conn, [entity_id])
        touched = speech.retire_name(conn, world_id, entity["name"] or "")
    log.info("entity %s (%s) deleted, %d message(s) retagged to narration",
             entity_id, entity["name"], touched)
    return RedirectResponse(f"/worlds/{world_id}", status_code=303)


@app.post("/worlds/{world_id}/entities/{entity_id}/split")
def split_entity(world_id: int, entity_id: int):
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
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        job = job_or_404(conn, job_id)
        # The job must be this entity's split, not any job by bare id: otherwise another
        # world's job payload could be shown on (and applied to) this entry.
        if (job["world_id"] != world_id or job["entity_id"] != entity_id
                or job["kind"] != "split"):
            raise HTTPException(404)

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
    form = await request.form()
    with db.session() as conn:
        world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        job = job_or_404(conn, job_id)
        # Same scope check as the review page: only this entity's own split may be applied.
        if (job["world_id"] != world_id or job["entity_id"] != entity_id
                or job["kind"] != "split"):
            raise HTTPException(404)
        values = fields.values_from(entity["kind"], form)
        values["kind"] = entity["kind"]
        db.update_entity(conn, entity_id, values, keywords.strip())
    return RedirectResponse(f"/worlds/{world_id}/entities/{entity_id}?saved=1", status_code=303)


@app.post("/worlds/{world_id}/develop-field")
async def develop_field(
    world_id: int,
    request: Request,
):
    """Develop or create content for a single entity field using the LLM.

    Takes the field key, current value, entity kind, name, and all other field values.
    If the field has content, the model expands and enriches it; if empty, it creates
    content based on the other fields and the entity's context.
    """
    data = await _json_body(request)
    field_key = data.get("field", "")
    current_value = data.get("value", "")
    kind = db.normalize_kind(data.get("kind", "npc"))
    name = data.get("name", "")
    fields_data = data.get("fields", {}) or {}
    entity_id = data.get("entity_id")

    stored = {}
    with db.session() as conn:
        world_or_404(conn, world_id)
        if entity_id not in (None, "", "null"):
            try:
                eid = int(entity_id)
            except (TypeError, ValueError):
                eid = 0
            if eid:
                row = db.entity(conn, eid)
                if row and row["world_id"] == world_id:
                    stored = dict(row)

    spec = fields.labels_for(kind)
    field_label = field_key
    for f in spec:
        if f["key"] == field_key:
            field_label = f["label"]
            break

    context_lines = [f"- Kind: {kind}"]
    if name:
        context_lines.append(f"- Name: {name}")
    for f in spec:
        key = f["key"]
        if key == field_key:
            continue
        value = fields_data.get(key, "")
        if value:
            context_lines.append(f"- {f['label']}: {value}")

    context_text = "\n".join(context_lines)

    if field_key == "aliases":
        try:
            merged = dict(fields_data or {})
            if stored:
                for f in spec:
                    key = f["key"]
                    if not str(merged.get(key) or "").strip():
                        merged[key] = stored.get(key) or ""
                if not str(merged.get("keywords") or "").strip():
                    merged["keywords"] = stored.get("keywords") or ""
                if not name:
                    name = (stored.get("name") or "").strip()
                if not current_value:
                    current_value = (stored.get("aliases") or "").strip()
            result = await _suggest_entity_aliases(kind, name, merged, current_value)
            result = result or current_value
            if not result:
                return JSONResponse(
                    {"ok": False, "error": "The model suggested no alternate names."}
                )
            return JSONResponse({"ok": True, "content": result})
        except Exception as exc:
            log.exception("alias suggestion failed")
            return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)

    if current_value:
        instruction = (
            f'Here is what is currently written in the "{field_label}" field:\n\n'
            f"{current_value}\n\n"
            f"Expand and enrich this content. Make it more detailed, vivid, and specific. "
            f"Keep the tone consistent with the other fields."
        )
    else:
        instruction = (
            f'Create content for the "{field_label}" field. Base it on the other fields '
            f"and the entity's kind and name. Make it vivid and specific."
        )

    prompt = (
        f"You are helping develop entries for a roleplay world building tool.\n\n"
        f"Here is what is known about this entity:\n{context_text}\n\n"
        f"{instruction}\n\n"
        f"Write only the content for the {field_label} field. Do not include the field name, "
        f"labels, or any explanation. Write 2-4 sentences of vivid, specific detail."
    )

    messages = [
        {
            "role": "system",
            "content": (
                "You are a creative writing assistant for a roleplay world building tool. "
                "You help develop rich, vivid character and entity descriptions. Write only "
                "the requested content with no labels, prefixes, or explanations."
            ),
        },
        {"role": "user", "content": prompt},
    ]

    try:
        result = await llm.complete(messages)
        return JSONResponse({"ok": True, "content": (result or "").strip()})
    except Exception as exc:
        log.exception("field development failed")
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)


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
    data = await _json_body(request)
    parent_id = data.get("parent_id")
    child_id = data.get("child_id")
    if not parent_id or not child_id:
        return JSONResponse({"ok": False, "error": "Two characters are needed."},
                            status_code=400)
    with db.session() as conn:
        world_or_404(conn, world_id)
        parent = entity_or_404(conn, world_id, parent_id)
        child = entity_or_404(conn, world_id, child_id)
        if parent["kind"] != "npc" or child["kind"] != "npc":
            return JSONResponse({"ok": False, "error": "Only characters can be in the family tree."},
                                status_code=400)
        relation_id = db.add_relation(
            conn, world_id, None,
            parent_id, child_id,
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
    data = await _json_body(request)
    with db.session() as conn:
        world_or_404(conn, world_id)
        # The FK on relation_position.entity_id is global, so a posted id from another
        # world would be accepted. Only this world's entities may be positioned here.
        owned = {r["id"] for r in db.rows(conn.execute(
            "SELECT id FROM entity WHERE world_id = ?", (world_id,)
        ))}
        for pos in data.get("positions") or []:
            if not isinstance(pos, dict) or "entity_id" not in pos:
                continue
            try:
                eid = int(pos["entity_id"])
            except (TypeError, ValueError):
                continue
            if eid not in owned:
                continue
            db.save_node_position(
                conn, world_id, None, eid,
                pos.get("x", 0), pos.get("y", 0),
            )
    return JSONResponse({"ok": True})


@app.post("/worlds/{world_id}/relations/generate")
def generate_relations(world_id: int):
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
        entities = db.cast_entities(conn, world_id, timeline_id)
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
    data = await _json_body(request)
    parent_id = data.get("parent_id")
    child_id = data.get("child_id")
    if not parent_id or not child_id:
        return JSONResponse({"ok": False, "error": "Two characters are needed."},
                            status_code=400)
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        parent = entity_or_404(conn, world_id, parent_id)
        child = entity_or_404(conn, world_id, child_id)
        if parent["kind"] != "npc" or child["kind"] != "npc":
            return JSONResponse({"ok": False, "error": "Only characters can be in the family tree."},
                                status_code=400)
        relation_id = db.add_relation(
            conn, world_id, timeline_id,
            parent_id, child_id,
            data.get("kind", "parent"), data.get("notes", ""),
        )
    return JSONResponse({"ok": True, "id": relation_id})


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/{relation_id}/delete")
def delete_timeline_relation(world_id: int, timeline_id: int, relation_id: int):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        db.delete_timeline_relation(conn, relation_id, world_id, timeline_id)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/relations", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/{relation_id}/delete/api")
def delete_timeline_relation_api(world_id: int, timeline_id: int, relation_id: int):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        db.delete_timeline_relation(conn, relation_id, world_id, timeline_id)
    return JSONResponse({"ok": True})


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/positions")
async def save_timeline_positions(world_id: int, timeline_id: int, request: Request):
    data = await _json_body(request)
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        # Same guard as the world-level route: the FK on relation_position.entity_id is
        # global, so only this world's own entities may be positioned here.
        owned = {r["id"] for r in db.rows(conn.execute(
            "SELECT id FROM entity WHERE world_id = ?", (world_id,)
        ))}
        for pos in data.get("positions") or []:
            if not isinstance(pos, dict) or "entity_id" not in pos:
                continue
            try:
                eid = int(pos["entity_id"])
            except (TypeError, ValueError):
                continue
            if eid not in owned:
                continue
            db.save_node_position(
                conn, world_id, timeline_id, eid,
                pos.get("x", 0), pos.get("y", 0),
            )
    return JSONResponse({"ok": True})


@app.post("/worlds/{world_id}/timelines/{timeline_id}/relations/generate")
def generate_timeline_relations(world_id: int, timeline_id: int):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        cast = db.cast_entities(conn, world_id, timeline_id)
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
        # The arc register and rail map are the timeline monitor's own data, so the world page
        # carries the same shapes and can render the arcs itself instead of linking away.
        timelines = world_timelines(conn, world_id)
        preset, preset_source = presets.resolve(conn, world)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
        extras = presets.extras(conn, "world", world_id)
        draft = open_draft(conn, world_id)
        relation_count = db.relation_count(conn, world_id)
        journal_total = db.journal_count(conn, world_id)
        build_total = db.build_count(conn, world_id)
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

    graph = timeline_graph(timelines, entities)

    return page(
        request,
        "world.html",
        graph=graph,
        arc_json=archive_payload(world, timelines),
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
        entry_types=db.ENTRY_TYPES,
        draft=draft,
        relation_count=relation_count,
        journal_total=journal_total,
        build_total=build_total,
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
        entry_types=db.ENTRY_TYPES,
        presets=available,
        saved=saved,
    )


@app.post("/worlds/{world_id}/prompt")
def save_prompt(
    world_id: int, use_raw_prompt: str = Form(""), raw_prompt: str = Form("")
):
    with db.session() as conn:
        world_or_404(conn, world_id)
        conn.execute(
            "UPDATE world SET use_raw_prompt = ?, raw_prompt = ? WHERE id = ?",
            (1 if use_raw_prompt else 0, raw_prompt, world_id),
        )
    return RedirectResponse(f"/worlds/{world_id}/prompt?saved=1", status_code=303)


@app.post("/worlds/{world_id}/preset")
def assign_world_preset(world_id: int, preset_id: str = Form("")):
    with db.session() as conn:
        world_or_404(conn, world_id)
        presets.assign(conn, "world", world_id, int(preset_id) if preset_id.isdigit() else None)
    return RedirectResponse(f"/worlds/{world_id}#prompt", status_code=303)


@app.post("/worlds/{world_id}/extras")
def add_world_extra(
    world_id: int,
    title: str = Form(""),
    content: str = Form(""),
    type: str = Form("NOTE"),
):
    with db.session() as conn:
        world_or_404(conn, world_id)
        presets.add_extra(conn, "world", world_id, title, content, type=type)
    return RedirectResponse(f"/worlds/{world_id}#prompt", status_code=303)


@app.post("/worlds/{world_id}/extras/{extra_id}/delete")
def drop_extra(world_id: int, extra_id: int, back: str = Form("")):
    with db.session() as conn:
        world_or_404(conn, world_id)
        _world_extra_or_404(conn, world_id, extra_id)
        conn.execute("DELETE FROM preset_extra WHERE id = ?", (extra_id,))
    return RedirectResponse(back_to(back, world_id, f"/worlds/{world_id}"), status_code=303)


# ---------- timelines ----------


@app.post("/worlds/{world_id}/timelines")
def create_timeline(
    world_id: int, title: str = Form(""), back: str = Form("")
):
    with db.session() as conn:
        world_or_404(conn, world_id)
        cur = conn.execute(
            "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
            (world_id, db.clean_title(title, "New timeline")),
        )
        timeline_id = cur.lastrowid
        scene = db.add_scene(conn, timeline_id, "Scene 1")
    if back:
        base = back_to(back, world_id, f"/worlds/{world_id}/timelines")
        sep = "&" if "?" in base else "?"
        return RedirectResponse(f"{base}{sep}new={timeline_id}", status_code=303)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene['id']}", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/title")
def rename_timeline(
    world_id: int, timeline_id: int, title: str = Form(""), back: str = Form("")
):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        fixed = db.clean_title(title, f"Timeline {timeline_id}")
        conn.execute("UPDATE timeline SET title = ? WHERE id = ?", (fixed, timeline_id))
    return RedirectResponse(
        back_to(back, world_id, f"/worlds/{world_id}/timelines/{timeline_id}"), status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/description")
def set_timeline_description(
    world_id: int, timeline_id: int, description: str = Form(""), back: str = Form("")
):
    """The arc's own general description; blank means it inherits the world's."""
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        conn.execute(
            "UPDATE timeline SET description = ? WHERE id = ?",
            (description.strip(), timeline_id),
        )
    return RedirectResponse(
        back_to(back, world_id, f"/worlds/{world_id}/timelines/{timeline_id}"), status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/summaries")
def rewrite_timeline_summaries(world_id: int, timeline_id: int):
    """Rewrite every scene summary in this arc with the current summary prompt and length.

    Summaries written under an older, shorter prompt stay short on their own: the automatic
    sweep only revisits a scene once new turns have landed in it. This forces every scene
    with a transcript to be summed up again, in the background, one summary job per arc.
    """
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        busy = conn.execute(
            "SELECT COUNT(*) FROM job WHERE timeline_id = ? AND kind = 'summary' "
            "AND status = 'running'",
            (timeline_id,),
        ).fetchone()[0]
        targets = summary_targets(conn, timeline_id, force=True)
    # The sweep bails out when a summary job is already running for this arc, so
    # `summaries` carries that back to the page rather than claiming a fresh run
    # started: -1 means one is already in flight, 0 means nothing to rewrite.
    if busy:
        return RedirectResponse(
            f"/worlds/{world_id}/timelines/{timeline_id}?summaries=-1", status_code=303
        )
    if targets:
        spawn(sweep_summaries(world_id, timeline_id, force=True))
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}?summaries={len(targets)}",
        status_code=303,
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
    world_id: int,
    timeline_id: int,
    title: str = Form(""),
    content: str = Form(""),
    type: str = Form("NOTE"),
    back: str = Form(""),
):
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        presets.add_extra(conn, "timeline", timeline_id, title, content, type=type)
    return RedirectResponse(
        back_to(back, world_id, f"/worlds/{world_id}/timelines/{timeline_id}"),
        status_code=303,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/extras/{extra_id}")
def update_timeline_extra(
    world_id: int,
    timeline_id: int,
    extra_id: int,
    title: str = Form(""),
    content: str = Form(""),
    type: str = Form("NOTE"),
    back: str = Form(""),
):
    """Rewrite one arc entry (title, text, type) in place from the TVA dossier."""
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        row = _timeline_extra_or_404(conn, world_id, extra_id)
        if row["owner_id"] != timeline_id:
            raise HTTPException(404)
        presets.update_extra(conn, extra_id, title=title, content=content, type=type)
    return RedirectResponse(
        back_to(back, world_id, f"/worlds/{world_id}/timelines/{timeline_id}"),
        status_code=303,
    )


def _timeline_extra_or_404(conn, world_id, extra_id):
    row = db.one(
        conn.execute(
            "SELECT e.* FROM preset_extra e JOIN timeline t ON t.id = e.owner_id "
            "WHERE e.id = ? AND e.scope = 'timeline' AND t.world_id = ?",
            (extra_id, world_id),
        )
    )
    if not row:
        raise HTTPException(404)
    return row


def _world_extra_or_404(conn, world_id, extra_id):
    """One extra section, but only when it belongs to this world.

    Extras attach to three kinds of owner (a world, a timeline, a scene), so a delete by bare
    id could reach into another world's arc or scene. Each scope is joined back to the world
    in the URL, and a row from elsewhere is reported as missing rather than deleted.
    """
    row = db.one(
        conn.execute(
            "SELECT e.* FROM preset_extra e WHERE e.id = ? AND ("
            "  (e.scope = 'world' AND e.owner_id = ?)"
            "  OR (e.scope = 'timeline' AND EXISTS ("
            "        SELECT 1 FROM timeline t WHERE t.id = e.owner_id AND t.world_id = ?))"
            "  OR (e.scope = 'scene' AND EXISTS ("
            "        SELECT 1 FROM scene s JOIN timeline t ON t.id = s.timeline_id "
            "        WHERE s.id = e.owner_id AND t.world_id = ?))"
            ")",
            (extra_id, world_id, world_id, world_id),
        )
    )
    if not row:
        raise HTTPException(404)
    return row


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/status")
def set_scene_status_route(
    request: Request,
    world_id: int,
    timeline_id: int,
    scene_id: int,
    status: str = Form("live"),
    back: str = Form(""),
):
    """Prune / file / restore behind the archive's status stamps.

    JSON for the archive's fetch calls (the prune ceremony waits on it before the stamp
    slams in); a redirect for the plain form path with JS off.
    """
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_status(conn, scene_id, status)
        state = db.normalize_scene_status(status)
    return _archive_reply(
        request,
        {"ok": True, "status": state, "label": db.SCENE_STATUS_LABEL.get(state, state.upper())},
        back,
        world_id,
        f"/worlds/{world_id}/timelines/{timeline_id}",
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/overlay")
def toggle_timeline_overlay(
    request: Request,
    world_id: int,
    timeline_id: int,
    on: str = Form(""),
    back: str = Form(""),
):
    """Show or hide the world-entry layer on one timeline. Persisted per timeline."""
    shown = _form_flag(on)
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        db.set_world_overlay(conn, timeline_id, shown)
    return _archive_reply(
        request, {"ok": True, "on": shown}, back, world_id,
        f"/worlds/{world_id}/timelines",
    )


@app.post("/worlds/{world_id}/entries/{extra_id}/dev")
def set_entry_dev(
    request: Request,
    world_id: int,
    extra_id: int,
    status: str = Form(""),
    back: str = Form(""),
):
    """Open the development order on a context entry, or move it along."""
    with db.session() as conn:
        _timeline_extra_or_404(conn, world_id, extra_id)
        order = db.ensure_dev_order(conn, extra_id)
        if status:
            db.set_dev_status(conn, order["id"], status)
        order = db.dev_order(conn, extra_id) or order
    return _archive_reply(
        request,
        {
            "ok": True,
            "order": order["id"],
            "status": order["status"],
            "label": db.DEV_STATUS_LABEL.get(order["status"], order["status"].upper()),
        },
        back, world_id, f"/worlds/{world_id}/timelines",
    )


@app.post("/worlds/{world_id}/entries/{extra_id}/dev/task")
def add_entry_dev_task(
    request: Request,
    world_id: int,
    extra_id: int,
    text: str = Form(""),
    back: str = Form(""),
):
    with db.session() as conn:
        _timeline_extra_or_404(conn, world_id, extra_id)
        order = db.ensure_dev_order(conn, extra_id)
        task_id = db.add_dev_task(conn, order["id"], text)
    return _archive_reply(
        request, {"ok": bool(task_id), "task": task_id}, back, world_id,
        f"/worlds/{world_id}/timelines",
    )


@app.post("/worlds/{world_id}/dev-tasks/{task_id}")
def set_dev_task_route(
    request: Request,
    world_id: int,
    task_id: int,
    done: str = Form(""),
    back: str = Form(""),
):
    with db.session() as conn:
        row = db.one(
            conn.execute(
                "SELECT k.id FROM dev_task k JOIN dev_order o ON o.id = k.order_id "
                "JOIN preset_extra e ON e.id = o.extra_id "
                "JOIN timeline t ON t.id = e.owner_id "
                "WHERE k.id = ? AND t.world_id = ?",
                (task_id, world_id),
            )
        )
        if not row:
            raise HTTPException(404)
        finished = _form_flag(done)
        db.set_dev_task(conn, task_id, done=finished)
    return _archive_reply(
        request, {"ok": True, "done": finished}, back, world_id,
        f"/worlds/{world_id}/timelines",
    )


@app.post("/worlds/{world_id}/dev-tasks/{task_id}/delete")
def drop_dev_task_route(
    request: Request,
    world_id: int,
    task_id: int,
    back: str = Form(""),
):
    with db.session() as conn:
        row = db.one(
            conn.execute(
                "SELECT k.id FROM dev_task k JOIN dev_order o ON o.id = k.order_id "
                "JOIN preset_extra e ON e.id = o.extra_id "
                "JOIN timeline t ON t.id = e.owner_id "
                "WHERE k.id = ? AND t.world_id = ?",
                (task_id, world_id),
            )
        )
        if not row:
            raise HTTPException(404)
        db.drop_dev_task(conn, task_id)
    return _archive_reply(
        request, {"ok": True}, back, world_id, f"/worlds/{world_id}/timelines",
    )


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


KIND_ORDER = ("npc", "location", "faction", "item", "lore", "rule")


def _entry_completeness(entity):
    """How much of this entry is filled in, and which fields are empty.

    The manager is meant to show at a glance which entries are still bare. An entry is
    `essential` complete when the fields that carry its identity are present: everything the
    kind has except the optional `secrets` / `content` catch-alls, which are routinely blank.
    """
    spec = fields.labels_for(entity["kind"])
    missing_all, missing_essential = [], []
    for f in spec:
        if not str(entity.get(f["key"]) or "").strip():
            missing_all.append(f["key"])
            if f["key"] not in ("secrets", "content"):
                missing_essential.append(f["key"])
    total = len(spec)
    filled = total - len(missing_all)
    labels = [f["label"] for f in spec if f["key"] in missing_all]
    return {
        "filled": filled,
        "total": total,
        "missing": missing_all,
        "missing_essential": missing_essential,
        "missing_labels": labels,
        "incomplete": bool(missing_essential),
        "anyfield": bool(missing_all),
    }


def _field_coverage(entities):
    """Per kind and field: how many entries leave it blank.

    The completeness column answers "is this entry bare"; this answers "which field is the
    whole cast missing", which is the question that actually tells you what to fill next.
    Sorted worst-first by share blank, then by raw count.
    """
    out = []
    for kind in KIND_ORDER:
        rows = [e for e in entities if e["kind"] == kind]
        if not rows:
            continue
        for label_row in fields.labels_for(kind):
            key = label_row["key"]
            blank = sum(1 for e in rows if not str(e.get(key) or "").strip())
            if blank:
                out.append(
                    {
                        "kind": kind,
                        "key": key,
                        "label": label_row["label"],
                        "blank": blank,
                        "total": len(rows),
                    }
                )
    out.sort(key=lambda r: (-(r["blank"] / r["total"]), -r["blank"], r["label"]))
    return out


@app.get("/worlds/{world_id}/entries")
def entry_manager(
    request: Request,
    world_id: int,
    kind: str = "",
    importance: str = "",
    trigger: str = "",
    timeline: str = "",
    missing: str = "",
    q: str = "",
    sort: str = "name",
    merged: int = 0,
    dropped: int = 0,
):
    """The entry manager: every entry in a world with its health and filters."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entities = db.entities(conn, world_id)
        timelines = db.rows(
            conn.execute(
                "SELECT id, title FROM timeline WHERE world_id = ? ORDER BY created, id",
                (world_id,),
            )
        )
        relations = db.rows(
            conn.execute(
                "SELECT parent_id, child_id FROM relation WHERE world_id = ?", (world_id,)
            )
        )

    # Duplicates are computed here so the manager is the one place a world is cleaned, rather
    # than a second page that has to be opened beside it. Both passes are mechanical — nothing
    # here calls the model; the model-assisted pass stays on the crunch page.
    duplicates = crunch.groups(entities)
    debris = crunch.dead(entities)
    coverage = _field_coverage(entities)

    timeline_names = {
        t["id"]: db.clean_title(t["title"], f"Timeline {t['id']}") for t in timelines
    }
    linked = {}
    for r in relations:
        linked[r["parent_id"]] = linked.get(r["parent_id"], 0) + 1
        linked[r["child_id"]] = linked.get(r["child_id"], 0) + 1

    rows = []
    kind_counts = {}
    for e in entities:
        health = _entry_completeness(e)
        tid = int(e.get("timeline_id") or 0)
        rows.append(
            {
                "e": e,
                "kind": e["kind"],
                "rank": db.rank_importance(e.get("importance")),
                "timeline_label": timeline_names.get(tid, f"Timeline {tid}")
                if tid
                else "World-wide",
                "links": linked.get(e["id"], 0),
                "has_avatar": bool((e.get("avatar") or "").strip()),
                "has_keywords": bool((e.get("keywords") or "").strip()),
                "trigger": (e.get("trigger_mode") or "always"),
                **health,
            }
        )
        kind_counts[e["kind"]] = kind_counts.get(e["kind"], 0) + 1

    stats = {
        "total": len(rows),
        "incomplete": sum(1 for r in rows if r["incomplete"]),
        "no_avatar": sum(1 for r in rows if r["kind"] == "npc" and not r["has_avatar"]),
        "keywords_only": sum(1 for r in rows if r["trigger"] == "keywords"),
        "scoped": sum(1 for r in rows if int(r["e"].get("timeline_id") or 0)),
    }
    kind_stats = [
        {"kind": k, "count": kind_counts[k]} for k in KIND_ORDER if kind_counts.get(k)
    ]

    return page(
        request,
        "entries.html",
        world=world,
        rows=rows,
        timelines=timelines,
        kind_stats=kind_stats,
        stats=stats,
        filter_kind=kind,
        filter_importance=importance,
        filter_trigger=trigger,
        filter_timeline=timeline,
        filter_missing=missing,
        filter_q=q,
        filter_sort=sort,
        duplicates=duplicates,
        debris=debris,
        coverage=coverage,
        merged=merged,
        dropped=dropped,
        field_labels=fields.labels(),
    )


@app.post("/worlds/{world_id}/entries/{entity_id}/quick")
def entry_quick_edit(
    world_id: int, entity_id: int, field: str = Form(""), value: str = Form("")
):
    """Change one entry's importance, trigger or keywords straight from the manager table."""
    with db.session() as conn:
        entity_or_404(conn, world_id, entity_id)
        if field == "importance":
            conn.execute(
                "UPDATE entity SET importance = ? WHERE id = ? AND world_id = ?",
                (db.normalize_importance(value), entity_id, world_id),
            )
        elif field == "trigger_mode":
            conn.execute(
                "UPDATE entity SET trigger_mode = ? WHERE id = ? AND world_id = ?",
                (db.normalize_trigger(value), entity_id, world_id),
            )
        elif field == "keywords":
            conn.execute(
                "UPDATE entity SET keywords = ? WHERE id = ? AND world_id = ?",
                (value.strip(), entity_id, world_id),
            )
    return RedirectResponse(f"/worlds/{world_id}/entries", status_code=303)


@app.post("/worlds/{world_id}/entries/bulk")
async def entry_manager_bulk(request: Request, world_id: int):
    """Apply one bulk change to the ticked entries of a world."""
    form = await request.form()
    ids = [int(v) for v in form.getlist("ids") if str(v).isdigit()]
    action = (form.get("action") or "").strip()
    with db.session() as conn:
        world_or_404(conn, world_id)
        if not ids:
            return RedirectResponse(f"/worlds/{world_id}/entries", status_code=303)
        marks = ",".join("?" for _ in ids)
        if action == "importance":
            value = db.normalize_importance(form.get("importance_value"))
            conn.execute(
                f"UPDATE entity SET importance = ? WHERE world_id = ? AND id IN ({marks})",
                (value, world_id, *ids),
            )
        elif action == "trigger":
            value = db.normalize_trigger(form.get("trigger_value"))
            conn.execute(
                f"UPDATE entity SET trigger_mode = ? WHERE world_id = ? AND id IN ({marks})",
                (value, world_id, *ids),
            )
        elif action == "add_keywords":
            extra = (form.get("keywords_value") or "").strip()
            if extra:
                found = db.rows(
                    conn.execute(
                        f"SELECT id, keywords FROM entity WHERE world_id = ? AND id IN ({marks})",
                        (world_id, *ids),
                    )
                )
                for row in found:
                    merged = crunch.union_keywords(row.get("keywords") or "", extra)
                    conn.execute(
                        "UPDATE entity SET keywords = ? WHERE id = ?", (merged, row["id"])
                    )
        elif action == "unpin":
            conn.execute(
                f"UPDATE entity SET unpinned = 1 WHERE world_id = ? AND id IN ({marks})",
                (world_id, *ids),
            )
        elif action == "pin":
            conn.execute(
                f"UPDATE entity SET unpinned = 0 WHERE world_id = ? AND id IN ({marks})",
                (world_id, *ids),
            )
        elif action == "delete":
            found = db.rows(
                conn.execute(
                    f"SELECT id, name, avatar FROM entity WHERE world_id = ? AND id IN ({marks})",
                    (world_id, *ids),
                )
            )
            # One shared delete: loose references clear, rows go, portraits unlink after the
            # commit unless another row still points at the same file.
            db.delete_entities(conn, [row["id"] for row in found])
            for row in found:
                speech.retire_name(conn, world_id, row["name"] or "")
    return RedirectResponse(f"/worlds/{world_id}/entries", status_code=303)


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
        entities = db.entities(conn, world_id)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
    return page(
        request,
        "timelines.html",
        world=world,
        timelines=timelines,
        entities=entities,
        graph=timeline_graph(timelines, entities),
        collapsed=collapsed,
        renamed=renamed,
        broken=broken,
        repair_error=repair_error[:300],
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        thumb_ai=llm.can_image(),
        presets=available,
        minutes=settings.flag("MINUTES_ENABLED"),
        scene_status=db.SCENE_STATUS_LABEL,
        dev_status=db.DEV_STATUS_LABEL,
        dev_statuses=db.DEV_STATUS,
        entry_types=db.ENTRY_TYPES,
        arc_json=archive_payload(world, timelines),
    )


@app.get("/worlds/{world_id}/timelines-panel")
def timelines_panel(request: Request, world_id: int):
    """The rail-map timeline view as a fragment, fetched into the overlay sheet by worlds.js."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timelines = world_timelines(conn, world_id)
        entities = db.entities(conn, world_id)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
    return templates.TemplateResponse(
        request,
        "_timelines_panel.html",
        {
            "world": world,
            "timelines": timelines,
            "entities": entities,
            "graph": timeline_graph(timelines, entities),
            "font_scale": settings.font_scale(),
            "minutes": settings.flag("MINUTES_ENABLED"),
            "scene_status": db.SCENE_STATUS_LABEL,
            "dev_status": db.DEV_STATUS_LABEL,
            "dev_statuses": db.DEV_STATUS,
            "entry_types": db.ENTRY_TYPES,
            "presets": available,
            "thumb_ai": llm.can_image(),
            "arc_json": archive_payload(world, timelines),
        },
    )


@app.get("/worlds/{world_id}/timelines/{timeline_id}")
def timeline_view(
    request: Request,
    world_id: int,
    timeline_id: int,
    thumb_error: str = "",
    thumb_job: int = 0,
    # -2 (the default) means the page was opened normally, not after a rewrite attempt,
    # so no feedback notice is shown. -1 = a summary job is already running, 0 = there was
    # nothing with a transcript to rewrite, >0 = a sweep started for that many scenes.
    summaries: int = -2,
):
    """One arc as a TVA dossier. Shares _tva_arc.html with the timeline monitor page and
    the overlay sheet, so the arc's controls, scene log and entry editor read the same
    everywhere the TVA menu reaches."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        entities = db.entities(conn, world_id, timeline_id)
        colors = db.cast_colors(conn, world_id, timeline_id=timeline_id)
        arc = world_timeline(conn, world_id, timeline_id)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
        preset, preset_source = presets.resolve(conn, world, timeline)
        relation_count = db.timeline_relation_count(conn, world_id, timeline_id)
    label_timeline(timeline)
    return page(
        request,
        "timeline.html",
        world=world,
        timeline=timeline,
        t=arc,
        entities=entities,
        colors=colors,
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        thumb_ai=llm.can_image(),
        preset=preset,
        preset_source=preset_source,
        presets=available,
        relation_count=relation_count,
        minutes=settings.flag("MINUTES_ENABLED"),
        scene_status=db.SCENE_STATUS_LABEL,
        dev_status=db.DEV_STATUS_LABEL,
        dev_statuses=db.DEV_STATUS,
        entry_types=db.ENTRY_TYPES,
        summaries=summaries,
        compact=False,
    )


# ---------- scenes ----------


@app.get("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}")
def scene_page(request: Request, world_id: int, timeline_id: int, scene_id: int,
               busy: int = 0, draft: str = "", entry_error: int = 0):
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        messages = db.rows(
            conn.execute(
                "SELECT * FROM message WHERE scene_id = ? ORDER BY id", (scene_id,)
            )
        )
        for message in messages:
            introduced = db.introduced_ids(message)
            if introduced:
                message["introduced_names"] = [
                    row["name"] for row in (db.entity(conn, i) for i in introduced) if row
                ]
            # A guide turn dims behind a blur five seconds after it was sent; the page hands
            # the template how long ago it was written so a reload mid-wait still settles.
            if message.get("role") == "user" and not (message.get("speaker") or "").strip():
                message["guide_age"] = _age_seconds(message.get("created"))
        # The scene's opening lives in the transcript's first message, not a column of its own.
        intro_text = ""
        if messages and messages[0].get("role") == "assistant":
            intro_text = (messages[0].get("content") or "").strip()
        cast = db.cast(conn, world_id, timeline_id)
        aliases = db.cast_aliases(conn, world_id, timeline_id)
        unpinned = db.unpinned(conn, world_id, timeline_id)
        colors = db.cast_colors(conn, world_id, scene.get("player") or "", timeline_id)
        fonts = cast_font_css(conn, world_id, scene.get("player") or "", timeline_id)
        entities = db.entities(conn, world_id, timeline_id)
        preset, preset_source = presets.resolve(conn, world, timeline, scene)
        available = [
            p for p in presets.all_of(conn) if not p["world_id"] or p["world_id"] == world_id
        ]
        extras = presets.effective_extras(conn, world_id, timeline_id, scene_id)
        pending = db.pending_chat(conn, scene_id)
        goals = db.scene_goals(conn, scene_id)
        goal_for = {(g["name"] or "").lower(): g["goal"] or "" for g in goals}

        # Who the latest message is actually about, judged by how often each name appears in
        # it. The voice picker puts these directly after the Guide, most-mentioned first, so
        # the person the scene just put on stage is one tap away instead of lost in the cast
        # list. A stable sort keeps the original cast order among people named equally often.
        last_text = ""
        for row in reversed(messages):
            if (row.get("content") or "").strip():
                last_text = row["content"]
                break
        counts = speech.mention_counts(last_text, cast, aliases)
        cast_mentions = {
            name.lower(): counts.get(name, 0) for name in cast
        }
        cast_order = sorted(cast, key=lambda n: -cast_mentions.get((n or "").lower(), 0))

        # The prose surface keeps its own document beside the chat transcript. On the first
        # time a scene is opened in prose view the document is seeded from the transcript, so
        # switching back and forth never loses either version. Writes only happen here when
        # the seed is genuinely new — an already-written document is left exactly as the
        # writer left it.
        view = db.normalize_view(scene.get("view"))
        # Hidden author notes (`<!-- ... -->`) are the writer's own plans: kept in the stored
        # document so the model reads them back, but never shown. The editor gets the
        # note-free copy (`prose.display`) and the notes are re-attached on save.
        stored_prose = scene.get("prose") or ""
        prose_doc = prose.display(stored_prose)
        if view == "prose" and not prose_doc.strip() and messages:
            seeded = prose.flatten(messages, cast, aliases)
            db.set_scene_prose(conn, scene_id, seeded)
            prose_doc = prose.display(seeded)

    label_timeline(timeline)
    label_scene(scene)
    # The scene's number on the page follows the timeline's date order, not the order rows
    # were typed — the same position the dossier's scene log shows.
    with db.session() as conn:
        ordered = db.scenes(conn, timeline_id)
    scene_no = next(
        (i + 1 for i, row in enumerate(ordered) if row["id"] == scene_id),
        (scene.get("position") or 0) + 1,
    )
    # Opening a scene is a switch: any scene in this arc whose transcript has no summary yet
    # (or has grown past the one it has) gets written up in the background, so the next
    # scene's prompt carries a recap of what actually happened rather than "not written up
    # yet". The open scene is left out — it is still being written.
    spawn(sweep_summaries(world_id, timeline_id, exclude=scene_id))
    error = ""
    if busy:
        error = ("A reply is still being written — your message wasn’t sent. "
                 "It is back in the box, ready to send when the turn finishes.")
    quick_note = ""
    if (scene.get("quick") or "") == "1":
        left = max(0, QUICK_PLACE_AFTER - sum(
            1 for m in messages if (m.get("content") or "").strip()
        ))
        quick_note = (
            "Quick play — this scene is not dated or filed yet. It goes onto the timeline "
            "by itself "
            + (f"after {left} more message{'' if left == 1 else 's'}." if left
               else "as soon as this turn lands.")
        )
    return page(
        request,
        "scene_prose.html" if view == "prose" else "chat.html",
        world=world,
        timeline=timeline,
        scene=scene,
        scene_no=scene_no,
        messages=messages,
        cast=cast,
        cast_order=cast_order,
        cast_mentions=cast_mentions,
        aliases=aliases,
        unpinned=unpinned,
        colors=colors,
        fonts=fonts,
        entities=entities,
        preset=preset,
        preset_source=preset_source,
        presets=available,
        extras=extras,
        entry_types=db.ENTRY_TYPES,
        goals=goals, goal_for=goal_for,
        pending=pending,
        view=view,
        prose_doc=prose_doc,
        intro_text=intro_text,
        switch_note=prompt.switch_directive(scene),
        beat_auto_open=settings.flag("BEAT_AUTO_OPEN"),
        voice_blips=settings.flag("VOICE_BLIPS"),
        ambient_audio=settings.flag("AMBIENT_AUDIO"),
        stream_speed=settings.decimal("STREAM_SPEED", 0.5, 6),
        stream_reply=settings.flag("STREAM_REPLY"),
        quick_note=quick_note,
        translate_known=translate.preferences()[0],
        translate_target=translate.preferences()[1],
        translate_ready=translate.ready(),
        error=error,
        draft=draft,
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
    debug: int = 0,
    cast_pin: Optional[List[str]] = Form(None),
):
    text = content.strip()
    # A per-turn cast pin — "only these people in the next reply". Tick boxes in the composer's
    # impersonation menu post here as `cast_pin`; the list is deduped and carried on the job
    # payload, so it closes the cast for exactly the reply this send triggers and no other.
    pin_names, pin_seen = [], set()
    for raw in cast_pin or ():
        for part in str(raw or "").split(","):
            name = part.strip()
            if name and name.casefold() not in pin_seen:
                pin_seen.add(name.casefold())
                pin_names.append(name)
    pin = ", ".join(pin_names)
    with db.session() as conn:
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        if text:
            if action != "add":
                # A turn already in flight froze its prompt before this message existed, so
                # storing it now would leave a turn the model never saw - the "new message
                # skipped" symptom. Refuse it and hand the draft back to the composer.
                running = db.running_chat(conn)
                if running:
                    return RedirectResponse(
                        scene_url(
                            world_id, timeline_id, scene_id,
                            busy=running["id"], draft=text, debug=bool(debug),
                        ),
                        status_code=303,
                    )
            who = (scene.get("player") or "").strip() if scene["mode"] == "character" else ""
            db.add_message(conn, scene_id, "user", text, who, cast_pin=pin)

    if action == "add":
        return RedirectResponse(
            scene_url(world_id, timeline_id, scene_id, debug=bool(debug)), status_code=303
        )

    return RedirectResponse(
        scene_url(
            world_id, timeline_id, scene_id,
            resume_chat(world_id, timeline_id, scene_id, cast_pin=pin), debug=bool(debug),
        ),
        status_code=303,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/cancel")
def cancel_chat(world_id: int, timeline_id: int, scene_id: int, request: Request):
    _prune_cancel()

    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        running = db.pending_chat(conn, scene_id)

    if running:
        _cancel[_jkey(running["id"])] = time.monotonic()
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
    text = content.replace("\r\n", "\n").strip()
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        message = message_or_404(conn, scene_id, message_id)
        if text:
            if message["role"] == "assistant":
                text = speech.normalize_reply(
                    text, db.cast(conn, world_id, timeline_id),
                    db.cast_aliases(conn, world_id, timeline_id),
                )
            conn.execute("UPDATE message SET content = ? WHERE id = ?", (text, message_id))
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/messages/{message_id}/delete")
def delete_message(world_id: int, timeline_id: int, scene_id: int, message_id: int):
    _prune_cancel()
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        message_or_404(conn, scene_id, message_id)
        db.delete_messages(conn, "id = ?", (message_id,))
        db.set_summary(conn, scene_id, "")
        rollback_scene_state(conn, scene_id)
        # A turn in flight was assembled from the transcript as it stood before this delete,
        # so it would answer from a message that is gone. Stop it, the same as rewind does.
        stale = db.pending_chat(conn, scene_id)
    if stale:
        _cancel[_jkey(stale["id"])] = time.monotonic()
        db.cancel_job(stale["id"])
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


_SET_STATE_BLOCK = re.compile(r"\[[ \t]*set_state[ \t]*\]", re.I)


def _last_scene_state(messages):
    """The newest `[set_state]` block written into the surviving transcript, as a dict."""
    decoder = json.JSONDecoder()
    found = None
    for m in messages or ():
        body = m.get("content") or ""
        for match in _SET_STATE_BLOCK.finditer(body):
            rest = body[match.end():].lstrip()
            if not rest.startswith("{"):
                continue
            try:
                obj, _end = decoder.raw_decode(rest)
            except ValueError:
                continue
            if isinstance(obj, dict):
                found = obj
    return found


def rollback_scene_state(conn, scene_id):
    """Put the scene's clock and agenda back to what the surviving transcript says.

    A rewind removes the turns, but the scene's `location`, `time`, `agenda` and `when_at` were
    written by `set_state` inside those removed turns. Left as they were, the next prompt still
    describes a scene the reader just deleted ("active agenda: ...", "it now stands at 8:31")
    and the model carries on from events that no longer happened - the scraped messages stay in
    the context however clean the transcript is.

    The newest surviving message's snapshot is the authority. Rows written before snapshots
    existed fall back to replaying the last `[set_state]` block left in the prose, and failing
    that the stamp is simply refreshed so the prompt stops treating the old state as current.
    """
    state = _scene_state_from_snapshot(conn, scene_id)
    if state is None:
        state = _last_scene_state(db.scene_messages(conn, scene_id))
    if state:
        db.set_state(
            conn, scene_id,
            state.get("location"), state.get("time"), state.get("agenda"),
            agenda_ai=int(state.get("agenda_ai") or 0),
            when_at=state.get("when_at") or state.get("when"),
        )
        # set_state stamps state_at to now; keep the original stamp so the prompt's
        # "two turns have passed" logic still reads honestly after a cut.
        stamp = state.get("state_at")
        if stamp:
            conn.execute("UPDATE scene SET state_at = ? WHERE id = ?", (stamp, scene_id))
        return True
    conn.execute("UPDATE scene SET state_at = datetime('now') WHERE id = ?", (scene_id,))
    return False


def snapshot_scene_state(scene_id, message_id):
    """Record the scene's state on the message that was just written."""
    try:
        with db.session() as conn:
            state = db.one(
                conn.execute(
                    "SELECT location, time, agenda, agenda_ai, when_at, state_at "
                    "FROM scene WHERE id = ?",
                    (scene_id,),
                )
            )
            if state:
                db.set_message_state(conn, message_id, state)
    except Exception:
        log.exception("could not snapshot scene state for message %s", message_id)


def _scene_state_from_snapshot(conn, scene_id):
    row = db.one(
        conn.execute(
            "SELECT state_snap FROM message WHERE scene_id = ? AND state_snap != '' "
            "ORDER BY id DESC LIMIT 1",
            (scene_id,),
        )
    )
    if not row:
        return None
    try:
        state = json.loads(row.get("state_snap") or "{}")
    except (TypeError, ValueError):
        return None
    return state if isinstance(state, dict) and state else None


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/rewind")
def rewind_scene(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    message_id: int = Form(0),
    resume: int = Form(0),
    keep: int = Form(0),
    guidance: str = Form(""),
):
    _prune_cancel()
    original = ""
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        if resume and guidance.strip():
            # The reply about to be deleted is handed to the model as the text to revise, so
            # "regenerate with a change" edits that reply instead of writing a new one from
            # scratch. Only an assistant reply is ever "the previous reply" here.
            row = db.one(
                conn.execute(
                    "SELECT content, role FROM message WHERE id = ? AND scene_id = ?",
                    (message_id, scene_id),
                )
            )
            if row and row.get("role") == "assistant":
                original = (row.get("content") or "").strip()
        removed = db.rewind(conn, scene_id, message_id, keep=bool(keep))
        db.set_summary(conn, scene_id, "")
        # The removed turns may have moved the clock, the place and the agenda with `set_state`.
        # Roll those back to the newest state the surviving transcript still holds, or the next
        # prompt describes a scene that no longer exists.
        rollback_scene_state(conn, scene_id)
        # A turn still in flight was assembled from the transcript as it stood *before* this
        # delete, so it would go on writing from the beats just removed — and `start_chat`
        # would see it running and hand the regenerate the old job id instead of a fresh one.
        stale = db.pending_chat(conn, scene_id)

    # Cancelled after the delete commits: `db.cancel_job` opens its own connection, and a
    # second writer inside the open transaction would sit on the lock until it timed out. The
    # `WHERE status = 'running'` guard makes a job that finished in the gap a no-op.
    if stale:
        _cancel[_jkey(stale["id"])] = time.monotonic()
        db.cancel_job(stale["id"])
    log.info("scene %s rewound at message %s (kept=%s, removed %d)",
             scene_id, message_id, bool(keep), removed)

    if not resume:
        return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)

    note = (guidance or "").strip()
    if note:
        log.info("scene %s regenerating with guidance (%d chars)", scene_id, len(note))
    return RedirectResponse(
        scene_url(
            world_id, timeline_id, scene_id,
            resume_chat(
                world_id, timeline_id, scene_id, revision=note, original=original
            ),
        ),
        status_code=303,
    )


@app.get("/worlds/{world_id}/quiz/next")
def quiz_next(world_id: int, scene: int = 0):
    """The next queued question for a wait, or empty - the wait arcade asks for this."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        row = db.quiz_next(conn, world_id, scene or None)
    if not row:
        return JSONResponse({"empty": True})
    try:
        choices = json.loads(row["choices"] or "[]")
    except json.JSONDecodeError:
        choices = []
    if not isinstance(choices, list) or not choices:
        return JSONResponse({"empty": True})
    return JSONResponse(
        {
            "id": row["id"],
            "entity_id": row["entity_id"] or 0,
            "entity_name": row["entity_name"] or "",
            "question": row["question"] or "",
            "basis": row.get("basis") or "",
            "choices": choices,
            "scene_id": row.get("scene_id") or 0,
        }
    )


@app.post("/worlds/{world_id}/quiz/{quiz_id}/answer")
async def quiz_answer(world_id: int, quiz_id: int, request: Request):
    """Record an answer and write it onto the character as a settled fact."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    with db.session() as conn:
        world_or_404(conn, world_id)
        row = db.quiz_take(conn, quiz_id, world_id)
    if row is None:
        raise HTTPException(404)
    if row["status"] != "pending":
        return JSONResponse({"ok": False, "error": "already answered"})
    try:
        choices = [str(c) for c in json.loads(row["choices"] or "[]")]
    except json.JSONDecodeError:
        choices = []
    # A custom answer typed by hand wins over a listed choice: the player can say it better
    # than the three offered lines, and it is still written onto the entry as a settled fact.
    custom = str((payload or {}).get("text") or "").strip()
    if custom:
        answer = custom
    else:
        try:
            index = int((payload or {}).get("choice"))
        except (TypeError, ValueError):
            index = -1
        if index < 0 or index >= len(choices):
            return JSONResponse({"ok": False, "error": "unknown choice"}, status_code=400)
        answer = choices[index].strip()
    question = (row["question"] or "").strip()
    fact = f"{question} \u2014 {answer}" if question else answer
    saved = False
    with db.session() as conn:
        entity_id = row["entity_id"]
        if entity_id and db.entity(conn, entity_id):
            saved = db.add_entity_fact(conn, entity_id, fact)
        db.quiz_answer(conn, quiz_id, answer)
    log.info("quiz %s answered for %s (world=%s): %s", quiz_id, row["entity_name"], world_id, answer)
    return JSONResponse({"ok": True, "fact": fact, "saved": saved, "answer": answer})


@app.post("/worlds/{world_id}/quiz/{quiz_id}/skip")
async def quiz_skip_route(world_id: int, quiz_id: int, request: Request):
    """Skip a question.

    `regen` keeps it aside to be asked again later with fresh choices - done then, not now, so
    skipping never blocks a wait on a model call. Without it the question is closed for good.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    regen = bool((payload or {}).get("regen"))
    with db.session() as conn:
        world_or_404(conn, world_id)
        row = db.quiz_take(conn, quiz_id, world_id)
        if row is None:
            raise HTTPException(404)
        db.quiz_skip(conn, quiz_id, regen=regen)
    log.info("quiz %s skipped (regen=%s)", quiz_id, regen)
    return JSONResponse({"ok": True, "regen": regen})


@app.post("/worlds/{world_id}/quiz/{quiz_id}/remove")
async def quiz_remove_route(world_id: int, quiz_id: int, request: Request):
    """"Nah, remove that altogether".

    The question grew out of a line in the entry that does not make sense — usually a
    mis-split import from early alpha — so the line is deleted from the entry and the
    question discarded with it. Skipping alone left the broken line in place and the next
    batch quoted it again. Sibling questions built from the same line are closed too.
    """
    with db.session() as conn:
        world_or_404(conn, world_id)
        row = db.quiz_take(conn, quiz_id, world_id)
        if row is None:
            raise HTTPException(404)
        entity_id = row["entity_id"]
        basis = (row.get("basis") or "").strip()
        removed = 0
        siblings = 0
        if entity_id and db.entity(conn, entity_id):
            removed = db.remove_entity_text(conn, entity_id, basis)
            siblings = db.quiz_drop_basis(conn, world_id, entity_id, basis, skip_id=quiz_id)
        db.quiz_skip(conn, quiz_id, regen=False)
    log.info(
        "quiz %s removed: %d line(s) from entity %s, %d sibling question(s) closed",
        quiz_id, removed, entity_id, siblings,
    )
    return JSONResponse({"ok": True, "removed": removed, "siblings": siblings})


@app.get("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/enter")
def scene_enter(request: Request, world_id: int, timeline_id: int, scene_id: int):
    """The threshold page: the opening being written, and one question to settle first."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        cast = db.cast(conn, world_id, timeline_id)
    label_timeline(timeline)
    label_scene(scene)
    return page(
        request,
        "scene_gate.html",
        world=world,
        timeline=timeline,
        scene=scene,
        cast=cast,
        quiz_on=settings.flag("WAIT_QUIZ"),
    )


@app.get("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/ready")
def scene_ready(world_id: int, timeline_id: int, scene_id: int):
    """Whether the scene's opening has landed yet - the gate page polls this.

    An opening counts as there when `intro` holds text *or* the transcript already has a
    message. `generate_scene_intro` returns early on a scene that already has one (a branch
    carries its parent's messages, and a re-entry after a failure does too) and swallows a
    model error, so checking `intro` alone left the gate polling a scene that would never
    report ready.
    """
    with db.session() as conn:
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        # The opening is the transcript's first message, so the transcript is the only thing
        # that can make a scene ready.
        ready = db.count_messages(conn, scene_id) > 0
        job = db.latest_job(conn, scene_id, "intro")
    return JSONResponse(
        {
            "ready": ready,
            "stage": (job or {}).get("stage") or "",
            "status": (job or {}).get("status") or "",
        }
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/regen")
def regen_scene(world_id: int, timeline_id: int, scene_id: int):
    """Regenerate a whole scene from the same pre-set fields, with a fresh opening."""
    _prune_cancel()
    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        job_id = db.create_job(
            conn, world_id, "scene", 1, payload={"regen": scene_id}, timeline_id=timeline_id
        )
        db.set_job_scene(job_id, scene_id)
    spawn(run_scene_regen(job_id, world_id, timeline_id, scene_id))
    return RedirectResponse(f"/worlds/{world_id}/scenes-draft/{job_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/branch")
def branch_scene(
    world_id: int, timeline_id: int, scene_id: int, message_id: int = Form(0)
):
    with db.session() as conn:
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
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
    mode = db.normalize_mode(mode)
    player = player.strip() if mode == "character" else ""

    with db.session() as conn:
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        was = (scene.get("player") or "").strip()
        if was.casefold() != player.casefold():
            db.set_scene_player_from(conn, scene_id, was or prompt.NARRATING)
        conn.execute(
            "UPDATE scene SET mode = ?, player = ? WHERE id = ?", (mode, player, scene_id)
        )
        fresh = db.one(conn.execute("SELECT * FROM scene WHERE id = ?", (scene_id,)))
        note = prompt.switch_directive(fresh or {})
        cast = db.cast(conn, world_id, timeline_id)
        aliases = db.cast_aliases(conn, world_id, timeline_id)
        tint = db.color_for(conn, world_id, player, timeline_id) if player else ""
        voice = cast_font_css(conn, world_id, player, timeline_id) if player else {}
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
                        row["content"], cast, row["speaker"] or "", aliases,
                        player=True,
                    )
                    for row in mine
                },
            }
        )
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/switch-note/dismiss")
def dismiss_switch_note(world_id: int, timeline_id: int, scene_id: int, request: Request):
    with db.session() as conn:
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.clear_scene_player_from(conn, scene_id, scene.get("player_from") or "")

    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": True})
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/when")
def set_scene_when(
    world_id: int, timeline_id: int, scene_id: int, when: str = Form("")
):
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_when(conn, scene_id, when)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/opened")
def set_scene_opened(
    world_id: int, timeline_id: int, scene_id: int, opened: str = Form("")
):
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_opened(conn, scene_id, opened)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/brief")
def set_scene_brief(
    world_id: int, timeline_id: int, scene_id: int, brief: str = Form("")
):
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_brief(conn, scene_id, brief)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/pov")
def set_scene_pov_route(
    world_id: int, timeline_id: int, scene_id: int,
    pov: str = Form(""), narrator: str = Form(""),
):
    """Save a scene's story POV and narrator. Empty string is the omniscient default."""
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_pov(conn, scene_id, pov, narrator)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/present")
async def set_scene_present_route(
    request: Request, world_id: int, timeline_id: int, scene_id: int,
):
    """Lock this scene's cast to the ticked characters, or unlock it with none ticked.

    The lock (`scene.present`) is the scene's membership list: when it is non-empty only those
    people are in the scene, the prompt is filtered to them, and the model is told the cast is
    closed — so a character from the far side of the world cannot simply walk in. Empty means
    no lock, the whole cast is available and the model may bring on whoever the scene calls
    for. A player message naming somebody else brings them in for that turn regardless.
    """
    form = await request.form()
    names = [n.strip() for n in form.getlist("present") if n.strip()]
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_present(conn, scene_id, names)
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": True, "present": ", ".join(names)})
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/goal")
def set_scene_goal_route(
    world_id: int, timeline_id: int, scene_id: int,
    name: str = Form(""), goal: str = Form(""),
):
    """Save or clear one character's short-term inner thought for this scene."""
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_goal(conn, scene_id, name, goal)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/intro")
def set_scene_intro(
    world_id: int, timeline_id: int, scene_id: int, intro: str = Form("")
):
    """Save the scene's opening text, edited by hand from the settings drawer.

    The opening IS the transcript's first message, so this edits that message and nothing
    else. Clearing the box drops the message too; a scene with a user turn already in it is
    left alone rather than having the opening spliced in above it.
    """
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        text = intro.strip()
        first = db.one(
            conn.execute(
                "SELECT id, role, content FROM message WHERE scene_id = ? ORDER BY id LIMIT 1",
                (scene_id,),
            )
        )
        if first and first["role"] == "assistant":
            if text:
                conn.execute(
                    "UPDATE message SET content = ? WHERE id = ?", (text, first["id"])
                )
            else:
                db.delete_messages(conn, "id = ?", (first["id"],))
        elif text and first is None:
            db.add_message(conn, scene_id, "assistant", text)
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
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_state(conn, scene_id, location, time, agenda, agenda_ai=0)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/length")
def set_scene_length(
    world_id: int, timeline_id: int, scene_id: int, paragraphs: str = Form("2")
):
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_length(conn, scene_id, paragraphs)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/view")
def set_scene_view(
    world_id: int, timeline_id: int, scene_id: int, view: str = Form("chat")
):
    """Switch a scene between the chat transcript and the prose document."""
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        db.set_scene_view(conn, scene_id, view)
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/prose")
async def save_scene_prose(
    request: Request, world_id: int, timeline_id: int, scene_id: int
):
    """Autosave the prose document from the editor (JSON when fetched, form otherwise)."""
    form = await request.form()
    posted = str(form.get("prose") or "")
    with db.session() as conn:
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        # The editor only ever holds the note-free copy; the stored document keeps its hidden
        # author notes, so they are merged back in front of the words that used to follow them.
        text = prose.remerge(posted, scene.get("prose") or "")
        db.set_scene_prose(conn, scene_id, text)
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": True, "chars": len(text)})
    return RedirectResponse(scene_url(world_id, timeline_id, scene_id), status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/prose/continue")
async def continue_scene_prose(world_id: int, timeline_id: int, scene_id: int, request: Request):
    """Stream a prose continuation for a scene. Server-sent events: `delta`, then `done`.

    Mirrors the Writer's continuation: the document is posted with the request so an edit
    made a second before pressing Continue applies to this very continuation. The full
    scene canon (preset, entries, cast, relations, state) rides the prose prompt, but the
    request is plain prose — no cast line, no beat tags, no tools.
    """
    form = await request.form()
    posted = form.get("prose")
    # One short session stores the posted document and proves the scene exists; the network
    # await for the advertised window then happens with no connection held open, and a
    # second session builds the prompt from the stored row.
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        if posted is not None:
            db.set_scene_prose(
                conn, scene_id, prose.remerge(str(posted), scene.get("prose") or "")
            )
    try:
        context_tokens = await llm.model_context_tokens()
    except Exception:
        context_tokens = 0
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        base = prose.tidy(scene.get("prose") or "")
        preset, _scope = presets.resolve(conn, world, timeline, scene)
        sections = presets.sections(conn, preset["id"]) if preset else presets.builtin_sections()
        extras = presets.effective_extras(conn, world_id, timeline_id, scene_id)
        messages, prefill = prose.build_for_scene(
            conn, world, timeline, scene, base,
            sections=sections, extras=extras, context_tokens=context_tokens,
        )
        db.set_scene_last_prompt(conn, scene_id, prompt.as_text(messages))

    queue: asyncio.Queue = asyncio.Queue()

    async def produce():
        try:
            clean = await prose.continue_doc(
                messages, prefill, on_delta=lambda piece: queue.put_nowait(("delta", piece))
            )
            clean = (clean or "").strip()
            if not clean:
                queue.put_nowait(("error", "The model returned nothing."))
                return
            sep = "\n\n" if base.strip() and not base.endswith("\n\n") else ""
            merged = base + sep + clean
            with db.session() as conn:
                db.set_scene_prose(conn, scene_id, merged)
            # The editor gets the note-free copy; the stored document keeps its hidden notes.
            queue.put_nowait(("done", {"text": clean, "prose": prose.display(merged)}))
        except Exception as exc:
            log.exception("prose continuation failed for scene %s", scene_id)
            queue.put_nowait(("error", reason(exc)))
        finally:
            queue.put_nowait(("end", None))

    async def events():
        task = asyncio.create_task(produce())
        try:
            while True:
                kind, payload = await queue.get()
                if kind == "end":
                    break
                if kind == "delta":
                    yield "event: delta\ndata: " + json.dumps({"text": payload}) + "\n\n"
                elif kind == "done":
                    yield "event: done\ndata: " + json.dumps(payload) + "\n\n"
                elif kind == "error":
                    yield "event: error\ndata: " + json.dumps({"message": payload}) + "\n\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/preset")
def assign_scene_preset(
    world_id: int, timeline_id: int, scene_id: int, preset_id: str = Form("")
):
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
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
    type: str = Form("NOTE"),
):
    with db.session() as conn:
        scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        presets.add_extra(conn, "scene", scene_id, title, content, type=type)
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
        # Into the gate, not straight into the chat: the opening is written there and one
        # question is there to settle first.
        return RedirectResponse(
            f"/worlds/{world_id}/timelines/{timeline['id']}/scenes/{job['scene_id']}/enter",
            status_code=303,
        )

    failed = job["status"] in ("error", "cancelled")
    return page(
        request, "scene_draft.html", world=world, timeline=timeline, job=job, failed=failed
    )


@app.post("/worlds/{world_id}/scenes-draft/{job_id}/cancel")
def cancel_scene_draft(world_id: int, job_id: int, request: Request):
    """Stop a scene that is still being planned, before any scene row exists.

    The planner call is the only long wait here, and `run_scene` runs it through `_race`. So
    flagging the job stops the in-flight model call within a poll and the job closes as
    `cancelled` with no scene created. The `cancelled` stamp is written here too, so the page
    the form redirects to has already settled rather than polling a job the worker has not
    noticed yet.
    """
    _prune_cancel()
    with db.session() as conn:
        world_or_404(conn, world_id)
        job = job_or_404(conn, job_id)
        if job["world_id"] != world_id or job["kind"] != "scene":
            raise HTTPException(404)
        running = job["status"] == "running"
    if running and db.cancel_job(job_id):
        # `_cancel` is only armed when the row actually flipped: a job that closed between the
        # read and the update would otherwise leave an entry in the set that nothing ever pops.
        _cancel[_jkey(job_id)] = time.monotonic()
        log.info("scene job %s flagged for cancel", job_id)
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": running})
    return RedirectResponse(f"/worlds/{world_id}/scenes-draft/{job_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes")
async def create_scene(
    request: Request,
    world_id: int,
    timeline_id: int,
    title: str = Form(""),
    when: str = Form(""),
    brief: str = Form(""),
    pov: str = Form(""),
    narrator: str = Form(""),
):
    """Open a scene, straight through when a title and timeframe were typed.

    A blank scene (the `blank` checkbox) skips the model entirely: no planning, no invented
    agenda and no auto-written opening — the reader already knows what happens and will
    write it themselves. Everything typed is stored, and the scene opens straight in the
    chat.

    A fully typed scene never touches the model, so what was typed is exactly what is stored.
    The opening stamp is placed on the typed timeframe's own day, and the typed brief becomes
    the agenda. A fuzzy timeframe ("somewhere in 2020") is resolved to a real day that follows
    the scene before it, so ages, the clock and the graph all have something to stand on.

    Which fields the reader typed is recorded on the scene, so regenerating it later keeps
    exactly those and lets the model redo the rest.

    The scene lands on its gate page rather than straight in the chat: the opening is being
    written there, and one quiz question is there to settle first.
    """
    form = await request.form()
    present_names = [n.strip() for n in form.getlist("present") if n.strip()]
    present = ", ".join(present_names)
    blank = _form_flag(form.get("blank") or "")

    title = title.strip()
    when = when.strip()
    brief = brief.strip()
    typed = [
        key for key, value in (
            ("title", title), ("when", when), ("brief", brief), ("present", present),
        ) if value
    ]

    scene_id = None
    job_id = None
    previous_id = None

    with db.session() as conn:
        timeline_or_404(conn, world_id, timeline_id)
        timeline = db.one(conn.execute("SELECT * FROM timeline WHERE id = ?", (timeline_id,))) or {}
        running = db.pending_scene(conn, timeline_id)
        if running:
            return RedirectResponse(
                f"/worlds/{world_id}/scenes-draft/{running['id']}", status_code=303
            )
        if blank or (title and when):
            # A typed scene dated into the middle of an arc has to anchor to the scene before
            # that day, not the newest one on the timeline. `current_scene` returns the newest
            # by date order — so a scene typed for 2020-01-20 was planned against a 2020-01-25
            # scene that already existed and inherited its agenda (the meeting this earlier
            # scene was supposed to lead into). `scene_at` picks the latest scene strictly
            # before the typed day, and the newest when the day is unreadable; a scene dated
            # before every other gets no anchor rather than one that happens later.
            previous = db.scene_at(conn, timeline_id, when)
            previous_id = previous["id"] if previous else None
            when_value, opened = when, ""
            if when:
                when_value, opened = resolve_when(
                    when, previous["when_at"] if previous else (timeline.get("time") or "")
                )
            if blank:
                # No model planning and no invented agenda: the reader already knows what
                # happens. An empty agenda stays empty rather than inheriting the last scene
                # one, and no opening is written — the transcript is theirs to start.
                scene = db.add_scene(
                    conn, timeline_id, title or None,
                    when_at=when_value or None, brief=brief,
                    opened_at=opened or None, time=opened or None,
                    agenda=brief, agenda_ai=0,
                    present=present, pov=pov.strip(), narrator=narrator.strip(),
                )
            else:
                scene = db.add_scene(
                    conn, timeline_id, title, when_at=when_value, brief=brief,
                    opened_at=opened, time=opened,
                    agenda=brief or None,
                    agenda_ai=0 if brief else None,
                    present=present, pov=pov.strip(), narrator=narrator.strip(),
                )
            db.set_state(
                conn, scene["id"], scene["location"], scene["time"], scene["agenda"],
                agenda_ai=scene["agenda_ai"],
            )
            db.set_scene_typed(conn, scene["id"], typed)
            scene_id = scene["id"]
        else:
            job_id = db.create_job(conn, world_id, "scene", 1, timeline_id=timeline_id)

    if scene_id is not None:
        if previous_id is not None:
            spawn(refresh_summary(previous_id))
        if blank:
            # No opening and no quiz — straight into the empty transcript to write it.
            return RedirectResponse(
                scene_url(world_id, timeline_id, scene_id), status_code=303
            )
        with db.session() as conn:
            intro_job = db.create_job(
                conn, world_id, "intro", 1, timeline_id=timeline_id, scene_id=scene_id
            )
        spawn(generate_scene_intro(world_id, timeline_id, scene_id, intro_job))
        spawn(quiz_after_turn(world_id, scene_id))
        return RedirectResponse(
            f"/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/enter",
            status_code=303,
        )

    spawn(run_scene(job_id, world_id, timeline_id, title, when, brief, present, pov, narrator))
    return RedirectResponse(f"/worlds/{world_id}/scenes-draft/{job_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/scenes/{scene_id}/title")
def rename_scene(
    world_id: int,
    timeline_id: int,
    scene_id: int,
    title: str = Form(""),
    back: str = Form(""),
):
    with db.session() as conn:
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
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
        scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
        conn.execute("DELETE FROM job WHERE scene_id = ?", (scene_id,))
        db.delete_messages(conn, "scene_id = ?", (scene_id,))
        conn.execute(
            "DELETE FROM scene WHERE id = ? AND timeline_id = ?", (scene_id, timeline_id)
        )
        db.repair_scene_refs(conn, scene_id)
        db.extras_for(conn, "scene", scene_id)
    thumbs.drop(scene["thumb"])
    return RedirectResponse(f"/worlds/{world_id}/timelines/{timeline_id}", status_code=303)


# ---------- quick play ----------

# How many turns a Quick Play scene gets to establish itself before it is dated and filed
# onto the timeline by itself.
QUICK_PLACE_AFTER = 5


def _quick_transcript(messages):
    """A scene's opening turns as plain prose with each speaker's label, for placement."""
    parts = []
    for m in messages or ():
        body = speech.plain_prose(m.get("content") or "")
        if not body:
            continue
        who = (m.get("speaker") or "").strip()
        if (m.get("role") or "") == "user" and not who:
            parts.append("[GUIDE] " + body)
        elif (m.get("role") or "") == "user" and who:
            parts.append(f"{who}: {body}")
        else:
            parts.append(body)
    return "\n\n".join(parts)[:6000]


async def maybe_quick_place(world_id, timeline_id, scene_id):
    """Queue the placement pass for a Quick Play scene once it has a few turns.

    Runs after every turn, so it has to know when not to: a placement still running is not
    doubled, and a pass that already ran and came back with nothing usable is not retried
    every single turn — the attempt is capped, and only a failed call earns the second one.
    """
    try:
        with db.session() as conn:
            scene = db.one(conn.execute("SELECT quick FROM scene WHERE id = ?", (scene_id,)))
            if not scene or (scene.get("quick") or "") != "1":
                return
            if db.count_messages(conn, scene_id) < QUICK_PLACE_AFTER:
                return
            tried = conn.execute(
                "SELECT status FROM job WHERE scene_id = ? AND kind = 'place'",
                (scene_id,),
            ).fetchall()
            done = [r["status"] for r in tried]
            if "running" in done or "done" in done:
                return
            if len(done) >= 2:
                return
            job_id = db.create_job(
                conn, world_id, "place", 1, timeline_id=timeline_id, scene_id=scene_id
            )
    except Exception:
        log.exception("could not queue placement for scene %s", scene_id)
        return
    await place_quick_scene(world_id, timeline_id, scene_id, job_id)


async def place_quick_scene(world_id, timeline_id, scene_id, job_id=None):
    """Date, title and file a Quick Play scene onto its timeline from its own first turns.

    Quick Play opens a blank, undated scene so the writer can just start. After a few turns
    this reads them against the arc's dated scenes and writes the day, the clock, the place,
    the title and the lean onto the scene — and the timeline sorts by date, so the scene
    lands at the point in the arc the prose actually describes.
    """
    try:
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            scene = scene_in_world_or_404(conn, world_id, timeline_id, scene_id)
            if (scene.get("quick") or "") != "1":
                if job_id:
                    db.finish_job(job_id, {"scene_id": scene_id, "skipped": True})
                return
            scenes = [s for s in db.scenes(conn, timeline_id) if s["id"] != scene_id]
            cast = db.cast(conn, world_id, timeline_id)
            rows_ = db.rows(
                conn.execute(
                    "SELECT role, content, speaker FROM message WHERE scene_id = ? ORDER BY id",
                    (scene_id,),
                )
            )
        transcript = _quick_transcript(rows_)
        if not transcript.strip():
            if job_id:
                db.finish_job(job_id, {"scene_id": scene_id, "skipped": True})
            return
        db.stage_job(job_id, "Working out where this scene falls on the arc…")
        data = await llm.place_scene(
            world, timeline, scenes, transcript, cast=cast, current=scene
        )
        raw_when = (data.get("when") or "").strip()
        raw_opened = (data.get("opened_at") or "").strip()
        if not (raw_when or raw_opened):
            if job_id:
                db.finish_job(job_id, {"scene_id": scene_id, "skipped": True})
            return
        title = (data.get("title") or "").strip()[:80]
        location = (data.get("location") or "").strip()[:120]
        agenda = (data.get("agenda") or "").strip()[:200]
        # A relative date ("the next evening") resolves from the newest scene on the arc, not
        # from the timeline's carried state, so it lands after the events it follows.
        anchor = (scenes[-1].get("when_at") if scenes else "") or timeline.get("time") or ""
        when_val, opened_auto = resolve_when(raw_when or raw_opened, anchor)
        opened_val = raw_opened or opened_auto
        if not _same_day(opened_val, when_val):
            opened_val = db.move_day(opened_val, _day_label(when_val))
        # A title the writer typed on the empty scene is theirs; only the stock "Scene N"
        # placeholder is replaced with what the placement read out of the prose.
        stock = db.clean_title(None, f"Scene {int(scene.get('position') or 0) + 1}")
        keep_title = bool((scene.get("title") or "").strip()) and \
            (scene.get("title") or "").strip() != stock
        with db.session() as conn:
            conn.execute("UPDATE scene SET quick = '' WHERE id = ?", (scene_id,))
            if title and not keep_title:
                conn.execute("UPDATE scene SET title = ? WHERE id = ?", (title, scene_id))
            db.set_state(
                conn, scene_id,
                location or scene.get("location"),
                opened_val,
                agenda or scene.get("agenda"),
                agenda_ai=1 if agenda else int(scene.get("agenda_ai") or 0),
                when_at=when_val,
            )
        if job_id:
            db.finish_job(job_id, {"scene_id": scene_id, "title": title, "when": when_val})
        log.info(
            "quick scene %s placed: %r at %r (%r)", scene_id, title, when_val, location
        )
    except Exception as exc:
        log.exception("placing quick scene %s failed", scene_id)
        if job_id:
            db.fail_job(job_id, reason(exc))


@app.get("/quick-play")
def quick_play_page(request: Request):
    """Pick a world to start a Quick Play scene in."""
    with db.session() as conn:
        worlds = db.rows(
            conn.execute(
                "SELECT world.*, "
                "(SELECT COUNT(*) FROM entity WHERE entity.world_id = world.id) AS entity_count "
                "FROM world ORDER BY world.created DESC"
            )
        )
        for w in worlds:
            tl = db.last_used_timeline(conn, w["id"])
            w["last_timeline"] = (
                db.clean_title(tl["title"], f"Timeline {tl['id']}") if tl else ""
            )
            w["last_at"] = (tl or {}).get("last_at") or ""
    return page(request, "quickplay.html", worlds=worlds)


@app.post("/worlds/{world_id}/quick-play")
def quick_play_start(world_id: int):
    """Open a blank scene on the world's last-used arc and go straight into it."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        tl = db.last_used_timeline(conn, world_id)
        if tl is None:
            cur = conn.execute(
                "INSERT INTO timeline (world_id, title) VALUES (?, ?)",
                (world_id, db.clean_title(db.FIRST_TIMELINE, "Timeline1")),
            )
            timeline_id = cur.lastrowid
        else:
            timeline_id = tl["id"]
        scene = db.quick_scene(conn, timeline_id)
    return RedirectResponse(scene_url(world_id, timeline_id, scene["id"]), status_code=303)


# ---------- writer (journal documents) ----------


def journal_or_404(conn, world_id, entry_id):
    row = db.journal(conn, entry_id)
    if not row or row["world_id"] != world_id:
        raise HTTPException(404)
    return row


def _writer_npcs(conn, world_id):
    """Characters a journal can be written as — npc entries only, by name."""
    return [e for e in db.entities(conn, world_id) if e["kind"] == "npc"]


def _writer_entity_id(conn, world_id, raw):
    """A posted writer `entity_id`, but only when that npc lives in this world.

    The field is a plain `entity_id` posted by a form, and `db.entity()` looks a row up by
    id alone — so without this check a document in one world would attach to (and render
    into its prompt) a character from another world in the same account database. Blank,
    non-numeric, missing, another world's or a non-npc all mean "no character".
    """
    text = str(raw or "").strip()
    if not text.isdigit():
        return None
    row = db.entity(conn, int(text))
    if not row or row.get("world_id") != world_id or row.get("kind") != "npc":
        return None
    return row["id"]


@app.get("/worlds/{world_id}/writer")
def writer_index(request: Request, world_id: int):
    """The Writer: every journal document in this world, newest first."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entries = db.journal_rows(conn, world_id)
        npcs = _writer_npcs(conn, world_id)
    return page(
        request,
        "writer.html",
        world=world,
        entries=entries,
        npcs=npcs,
        kinds=db.JOURNAL_KINDS,
        kind_labels=db.JOURNAL_KIND_LABEL,
    )


@app.post("/worlds/{world_id}/writer")
def writer_create(
    world_id: int,
    title: str = Form(""),
    entity_id: str = Form(""),
    kind: str = Form("journal"),
):
    """Start a new document and land straight in the editor on its blank page."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        eid = _writer_entity_id(conn, world_id, entity_id)
        entry_id = db.add_journal(conn, world_id, entity_id=eid, title=title, kind=kind)
    return RedirectResponse(f"/worlds/{world_id}/writer/{entry_id}", status_code=303)


@app.get("/worlds/{world_id}/writer/{entry_id}")
def writer_entry(request: Request, world_id: int, entry_id: int):
    """The novel-style editor for one journal document."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        entry = journal_or_404(conn, world_id, entry_id)
        npcs = _writer_npcs(conn, world_id)
        siblings = db.journal_rows(
            conn, world_id, entity_id=entry.get("entity_id") or None, limit=30
        )
    return page(
        request,
        "writer_entry.html",
        world=world,
        entry=entry,
        npcs=npcs,
        siblings=[s for s in siblings if s["id"] != entry_id],
        kinds=db.JOURNAL_KINDS,
        kind_labels=db.JOURNAL_KIND_LABEL,
        modes=db.JOURNAL_MODES,
        mode_labels=db.JOURNAL_MODE_LABEL,
        paragraphs_options=(2, 3, 4, 5, 6, 8),
    )


@app.post("/worlds/{world_id}/writer/{entry_id}/save")
def writer_save(
    world_id: int,
    entry_id: int,
    title: str = Form(""),
    body: str = Form(""),
    kind: str = Form("journal"),
    mode: str = Form("inline"),
    paragraphs: str = Form("2"),
    style: str = Form(""),
    entity_id: str = Form(""),
):
    """Autosave from the editor: title, prose and the small settings beside them."""
    with db.session() as conn:
        journal_or_404(conn, world_id, entry_id)
        db.update_journal(
            conn,
            entry_id,
            title=title,
            body=body,
            kind=kind,
            mode=mode,
            paragraphs=paragraphs,
            style=style,
            entity_id=_writer_entity_id(conn, world_id, entity_id),
        )
    return RedirectResponse(f"/worlds/{world_id}/writer/{entry_id}", status_code=303)


@app.post("/worlds/{world_id}/writer/{entry_id}/delete")
def writer_delete(world_id: int, entry_id: int):
    with db.session() as conn:
        journal_or_404(conn, world_id, entry_id)
        db.drop_journal(conn, entry_id)
    return RedirectResponse(f"/worlds/{world_id}/writer", status_code=303)


@app.post("/worlds/{world_id}/writer/{entry_id}/continue")
async def writer_continue(world_id: int, entry_id: int, request: Request):
    """Stream a continuation for one document. Server-sent events: `delta`, then `done`.

    The editor posts its current fields alongside the request, so a change made a second
    before pressing Continue (the mode, the prose, the character) is applied to this very
    continuation rather than waiting on the next autosave round trip.

    In `inline` mode the produced text is spliced into the body and the previous body is kept
    as the undo snapshot. In `suggest` mode the text is held as `pending` and the body does
    not move until Accepted.
    """
    form = await request.form()
    posted_body = form.get("body")
    # Only write the settings the client actually sent. Reading a missing field as "" would
    # normalise it to its default and silently reset it (a letter back to a journal, a picked
    # character back to none) for any client that posts just the prose.
    patch = {
        key: str(form[key])
        for key in ("kind", "mode", "paragraphs", "style")
        if key in form
    }
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        journal_or_404(conn, world_id, entry_id)
        # entity_id needs the connection to confirm the character is this world's npc, so
        # it is resolved here rather than carried in the string patch above.
        if "entity_id" in form:
            patch["entity_id"] = _writer_entity_id(conn, world_id, form["entity_id"]) or ""
        if patch:
            db.update_journal(conn, entry_id, **patch)
        if posted_body is not None:
            db.set_journal_body(conn, entry_id, str(posted_body))
        entry = db.journal(conn, entry_id)
        entity = db.entity(conn, entry["entity_id"]) if entry.get("entity_id") else None
        recent = writer.recent_for(
            conn, world_id, entry.get("entity_id"), exclude_id=entry_id
        )

    queue: asyncio.Queue = asyncio.Queue()
    base_body = entry.get("body") or ""
    mode = db.normalize_journal_mode(entry.get("mode"))

    async def produce():
        try:
            clean = await writer.continue_entry(
                world,
                entry,
                entity=entity,
                recent=recent,
                on_delta=lambda piece: queue.put_nowait(("delta", piece)),
            )
            clean = (clean or "").strip()
            if not clean:
                queue.put_nowait(("error", "The model returned nothing."))
                return
            with db.session() as conn:
                if mode == "suggest":
                    db.set_journal_pending(conn, entry_id, clean, at=len(base_body))
                    row = db.journal(conn, entry_id) or {}
                    queue.put_nowait(("done", {
                        "mode": "suggest",
                        "text": clean,
                        "pending": row.get("pending") or clean,
                        "body": row.get("body") or base_body,
                    }))
                else:
                    merged, at = db.splice_journal(base_body, clean)
                    db.set_journal_gen(conn, entry_id, merged, at, base_body)
                    queue.put_nowait(("done", {
                        "mode": "inline",
                        "text": clean,
                        "body": merged,
                        "gen_from": at,
                    }))
        except Exception as exc:
            log.exception("writer continuation failed for journal %s", entry_id)
            queue.put_nowait(("error", reason(exc)))
        finally:
            queue.put_nowait(("end", None))

    async def events():
        task = asyncio.create_task(produce())
        try:
            while True:
                kind, payload = await queue.get()
                if kind == "end":
                    break
                if kind == "delta":
                    yield "event: delta\ndata: " + json.dumps({"text": payload}) + "\n\n"
                elif kind == "done":
                    yield "event: done\ndata: " + json.dumps(payload) + "\n\n"
                elif kind == "error":
                    yield "event: error\ndata: " + json.dumps({"message": payload}) + "\n\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/worlds/{world_id}/writer/{entry_id}/undo")
def writer_undo(world_id: int, entry_id: int):
    """Roll back the last continuation (inline splice or accepted suggestion)."""
    with db.session() as conn:
        journal_or_404(conn, world_id, entry_id)
        restored = db.undo_journal(conn, entry_id)
    if restored is None:
        return JSONResponse({"ok": False, "error": "Nothing to undo."}, status_code=400)
    return JSONResponse({"ok": True, "body": restored})


@app.post("/worlds/{world_id}/writer/{entry_id}/accept")
def writer_accept(world_id: int, entry_id: int):
    """Splice a pending suggestion into the body (Suggest mode)."""
    with db.session() as conn:
        journal_or_404(conn, world_id, entry_id)
        merged = db.accept_journal_pending(conn, entry_id)
    if merged is None:
        return JSONResponse({"ok": False, "error": "No suggestion waiting."}, status_code=400)
    return JSONResponse({"ok": True, "body": merged})


@app.post("/worlds/{world_id}/writer/{entry_id}/discard")
def writer_discard(world_id: int, entry_id: int):
    """Throw a pending suggestion away without touching the body."""
    with db.session() as conn:
        journal_or_404(conn, world_id, entry_id)
        db.discard_journal_pending(conn, entry_id)
    return JSONResponse({"ok": True})


# ---------- world builder (bible-editing conversation) ----------


async def run_build(job_id, world_id):
    """Run one builder turn in the background and store the reply.

    `build.respond` makes its own model calls with the tool schema, which can take a while
    (search, read, edit, then answer), so the HTTP request that triggers it only queues the
    turn — the page polls `build/state` and reloads when the job is done.
    """
    try:
        db.stage_job(job_id, "Reading the world bible…")
        with db.session() as conn:
            history = db.build_history(conn, world_id)
        turns = [
            {"role": m["role"], "content": m["content"]}
            for m in history
            if (m.get("role") or "") in ("user", "assistant") and (m.get("content") or "").strip()
        ]
        if not turns:
            db.finish_job(job_id, {"world_id": world_id, "skipped": True})
            return
        db.stage_job(job_id, "Thinking about the change…")
        reply = await build.respond(world_id, turns)
        reply = (reply or "").strip()
        if not reply:
            db.fail_job(job_id, "The model returned an empty reply.")
            return
        with db.session() as conn:
            db.add_build_message(conn, world_id, "assistant", reply)
        db.finish_job(job_id, {"world_id": world_id})
    except Exception as exc:
        log.exception("build turn failed (job=%s world=%s)", job_id, world_id)
        db.fail_job(job_id, reason(exc))


@app.get("/worlds/{world_id}/build")
def build_page(request: Request, world_id: int, job: int = 0):
    """The world builder: a chat that edits the bible with full tools."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        messages = db.build_history(conn, world_id)
        count = db.build_count(conn, world_id)
        entity_count = conn.execute(
            "SELECT COUNT(*) FROM entity WHERE world_id = ?", (world_id,)
        ).fetchone()[0]
        running_job = db.get_job(conn, job) if job else None
        # A reload mid-turn loses the ?job= param. The running row is the state, so the page
        # still shows the work in progress and resumes polling the turn already in flight.
        pending = db.pending_build(conn, world_id)
    if pending is None and running_job and running_job["status"] == "running":
        pending = running_job
    failed = ""
    if running_job and running_job["status"] == "error":
        failed = running_job.get("message") or "The builder turn failed."
    job_id = (pending or {}).get("id") or (running_job or {}).get("id") or 0
    return page(
        request,
        "build.html",
        world=world,
        messages=messages,
        count=count,
        entity_count=entity_count,
        pending=pending,
        failed=failed,
        job_id=job_id,
    )


@app.post("/worlds/{world_id}/build")
async def build_send(world_id: int, content: str = Form("")):
    """Queue one builder turn: store the message and start the job.

    If a turn is already running for this world the message is not stored — it would land
    below the reply the running turn is about to write, out of order — and the page simply
    attaches to the turn already in flight. The job is created before the message so a race
    that loses the unique index leaves no unanswered message behind.
    """
    text = content.strip()
    with db.session() as conn:
        world_or_404(conn, world_id)
        running = db.pending_build(conn, world_id)
        if running:
            return RedirectResponse(
                f"/worlds/{world_id}/build?job={running['id']}", status_code=303
            )
        if not text:
            return RedirectResponse(f"/worlds/{world_id}/build", status_code=303)
        try:
            job_id = db.create_job(conn, world_id, "build", 1)
        except sqlite3.IntegrityError:
            # Two sends raced past the check above; the index kept the first, attach to it.
            again = db.pending_build(conn, world_id)
            if again:
                return RedirectResponse(
                    f"/worlds/{world_id}/build?job={again['id']}", status_code=303
                )
            return RedirectResponse(f"/worlds/{world_id}/build", status_code=303)
        db.add_build_message(conn, world_id, "user", text)
    spawn(run_build(job_id, world_id))
    return RedirectResponse(f"/worlds/{world_id}/build?job={job_id}", status_code=303)


@app.get("/worlds/{world_id}/build/state")
def build_state(world_id: int, job: int = 0):
    """Whether the queued builder turn has finished — polled by the build page."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        row = db.get_job(conn, job) if job else None
        count = db.build_count(conn, world_id)
    row = row or {}
    return JSONResponse(
        {
            "status": row.get("status") or "done",
            "stage": row.get("stage") or "",
            "message": row.get("message") or "",
            "count": count,
        }
    )


@app.post("/worlds/{world_id}/build/clear")
def build_clear(world_id: int):
    """Drop the builder conversation for this world. Entries it wrote are left alone."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        db.clear_build(conn, world_id)
    return RedirectResponse(f"/worlds/{world_id}/build", status_code=303)


# ---------- social media (per-timeline Instagram / X / YouTube) ----------

MEDIA_STYLES = {
    "instagram": "Instagram photo, natural light, candid, shallow focus, no text, no lettering, no watermark.",
    "x": "Photo attached to a tweet, candid, natural light, no text, no lettering, no watermark.",
    "youtube": "YouTube thumbnail, bold composition, high contrast, cinematic light, no text, no lettering, no watermark.",
}


def _social_player(conn, timeline_id, timeline=None):
    """Who the writer is playing here: the arc's player, else the newest scene's.

    "Newest" is by the story's own date order, not creation order, so a scene set later in
    the story but typed earlier still decides the fallback name.
    """
    newest = ""
    for scene in reversed(db.scenes(conn, timeline_id)):
        found = (scene.get("player") or "").strip()
        if found:
            newest = found
            break
    return ((timeline or {}).get("player") or newest).strip()


def _social_latest_when(conn, timeline_id):
    scenes = db.scenes(conn, timeline_id)
    for s in reversed(scenes):
        found = (s.get("when_at") or s.get("opened_at") or "").strip()
        if found:
            return found
    return ""


def _social_safe_back(back, prefix, fallback):
    dest = (back or "").strip()
    if not dest.startswith(prefix) or "//" in dest or "@" in dest or "\n" in dest or "\r" in dest:
        return fallback
    return dest


async def run_social(job_id, world_id, timeline_id, platform, count, brief=""):
    """Draft one batch of social posts for a timeline and file it."""
    try:
        db.stage_job(job_id, "Reading the timeline…")
        with db.session() as conn:
            world = world_or_404(conn, world_id)
            timeline = timeline_or_404(conn, world_id, timeline_id)
            scenes = db.scenes(conn, timeline_id)
            social.ensure(conn)
            social.ensure_profiles(conn, world_id, timeline_id,
                                   player=_social_player(conn, timeline_id, timeline))
            profiles = social.profiles(conn, timeline_id, platform)
            fallback = ""
            for s in reversed(scenes):
                fallback = (s.get("when_at") or s.get("opened_at") or "").strip()
                if fallback:
                    break
        db.stage_job(job_id, f"Drafting {social.PLATFORM_LABEL[platform]} posts…")
        data = await social.draft(
            world, timeline, scenes, profiles, platform, count=count, brief=brief
        )
        db.stage_job(job_id, "Filing the posts…")
        with db.session() as conn:
            added = social.store_batch(
                conn, world_id, timeline_id, platform, data, fallback_when=fallback
            )
        db.finish_job(job_id, {"platform": platform, "added": added})
        log.info("social job %s added %d %s post(s) to timeline %s",
                 job_id, added, platform, timeline_id)
    except Exception as exc:
        log.exception("social job %s failed (world=%s timeline=%s %s)",
                      job_id, world_id, timeline_id, platform)
        db.fail_job(job_id, reason(exc))


async def run_social_media(job_id, world_id, timeline_id, platform, post_id):
    """Draw the picture for one social post from its own prompt (QA'd against the cast)."""
    try:
        if not llm.can_image():
            raise ValueError("No image model is configured — set one in settings first.")
        with db.session() as conn:
            world_or_404(conn, world_id)
            timeline_or_404(conn, world_id, timeline_id)
            post = social.post_by_id(conn, timeline_id, platform, post_id)
            cast_rows = db.cast_entities(conn, world_id, timeline_id)
        if not post:
            raise ValueError("That post is gone.")
        db.stage_job(job_id, "Writing the image prompt…")
        base = " ".join(
            (post.get("media_prompt") or post.get("title") or post.get("body") or "").split()
        )[:900]
        prompt_text = (base + " " + MEDIA_STYLES.get(platform, MEDIA_STYLES["x"])).strip()
        low = prompt_text.lower()
        refs = []
        for r in cast_rows:
            name = (r.get("name") or "").strip()
            face_name = (r.get("avatar") or "").strip()
            if name and face_name and name.lower() in low:
                face = thumbs.read(face_name)
                if face:
                    refs.append((name, face))
        tries = settings.number("IMAGE_QA_TRIES", 1, 6) if settings.flag("IMAGE_QA") else 1
        tries = max(1, tries)
        data = b""
        for attempt in range(1, tries + 1):
            db.stage_job(job_id, f"Drawing the image — attempt {attempt} of {tries}…")
            data = await llm.imagine(prompt_text)
            if attempt >= tries:
                break
            db.stage_job(job_id, f"Checking the image — attempt {attempt} of {tries}…")
            ok, why = await llm.qa_image(
                prompt_text, data, post.get("title") or "a social media picture", refs=refs
            )
            if ok:
                break
            log.info("social media QA rejected post %s (attempt %d/%d): %s",
                     post_id, attempt, tries, why)
        db.stage_job(job_id, "Saving the image…")
        name = thumbs.store(data)
        with db.session() as conn:
            old = social.set_media(conn, post_id, name, "image")
        thumbs.drop(old)
        db.finish_job(job_id, {"post_id": post_id})
    except Exception as exc:
        log.exception("social media job %s failed (post=%s)", job_id, post_id)
        db.fail_job(job_id, reason(exc))


@app.get("/worlds/{world_id}/timelines/{timeline_id}/social")
def social_hub(request: Request, world_id: int, timeline_id: int, job: int = 0,
               error: str = ""):
    """All three timelines' socials at a glance, with a generate button for each."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        social.ensure(conn)
        social.ensure_profiles(conn, world_id, timeline_id,
                               player=_social_player(conn, timeline_id, timeline))
        stats = social.stats(conn, timeline_id)
        trends = social.trends(conn, timeline_id)
        profiles = social.profiles(conn, timeline_id)
        recent = []
        for platform in social.PLATFORMS:
            found = social.feed(conn, timeline_id, platform, limit=4)
            social.attach_replies(conn, found, limit_each=0)
            recent += found
        recent.sort(key=lambda p: p["id"], reverse=True)
        recent = recent[:10]
        job_row = db.get_job(conn, job) if job else None
    pending = job_row if (job_row and job_row["status"] == "running") else None
    failed = ""
    if job_row and job_row["status"] == "error":
        failed = job_row.get("message") or "The generator failed."
    return page(
        request,
        "social.html",
        world=world,
        timeline=timeline,
        stats=stats,
        trends=trends,
        profiles=profiles,
        recent=recent,
        platforms=social.PLATFORMS,
        labels=social.PLATFORM_LABEL,
        pending=pending,
        failed=failed,
        error=error[:300],
        job_id=(pending or {}).get("id") if pending else 0,
        back=f"/worlds/{world_id}/timelines/{timeline_id}/social",
    )


@app.get("/worlds/{world_id}/timelines/{timeline_id}/social/state")
def social_state(world_id: int, timeline_id: int, job: int = 0):
    """Whether a queued social batch (or media job) has finished — polled by the page."""
    row = {}
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        if job:
            row = db.get_job(conn, job) or {}
    return JSONResponse(
        {
            "status": row.get("status") or "done",
            "stage": row.get("stage") or "",
            "message": row.get("message") or "",
        }
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/generate")
async def social_generate(
    world_id: int,
    timeline_id: int,
    platform: str = Form("x"),
    count: int = Form(6),
    brief: str = Form(""),
    back: str = Form(""),
):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    try:
        n = max(1, min(int(count or 6), 12))
    except (TypeError, ValueError):
        n = 6
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        job_id = db.create_job(
            conn, world_id, "social", 1,
            payload={"platform": platform, "brief": brief[:1000]},
            timeline_id=timeline_id,
        )
    spawn(run_social(job_id, world_id, timeline_id, platform, n, brief))
    prefix = f"/worlds/{world_id}/timelines/{timeline_id}/social"
    dest = _social_safe_back(back, prefix, f"{prefix}/{platform}")
    joiner = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{joiner}job={job_id}", status_code=303)


@app.get("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}")
def social_page(
    request: Request,
    world_id: int,
    timeline_id: int,
    platform: str,
    u: str = "",
    v: int = 0,
    tab: str = "",
    dm: int = 0,
    q: str = "",
    job: int = 0,
    media_job: int = 0,
    error: str = "",
):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        social.ensure(conn)
        social.ensure_profiles(conn, world_id, timeline_id,
                               player=_social_player(conn, timeline_id, timeline))
        me = social.you_profile(conn, timeline_id, platform)
        profiles = social.profiles(conn, timeline_id, platform)
        view = "feed"
        profile = None
        profile_posts = []
        post = None
        post_replies = []
        feed_posts = []
        notes_list = []
        dm_convs = []
        dm_msgs = []
        dm_other = None
        if tab == "notes":
            view = "notes"
            if me:
                notes_list = social.notes(conn, timeline_id, platform, me["id"])
                social.mark_notes_seen(conn, timeline_id, platform, me["id"])
        elif tab == "dm":
            view = "dm"
            if me:
                dm_convs = social.dm_threads(conn, timeline_id, platform, me["id"])
                if dm:
                    other = social.profile_by_id(conn, dm)
                    if other and other["timeline_id"] == timeline_id \
                            and other["platform"] == platform:
                        dm_other = other
                        dm_msgs = social.dm_thread(
                            conn, timeline_id, platform, me["id"], other["id"]
                        )
                        social.mark_dm_seen(conn, timeline_id, platform, me["id"], other["id"])
        elif u:
            view = "profile"
            profile = social.profile_by_handle(conn, timeline_id, platform, u)
            if not profile:
                raise HTTPException(404)
            profile_posts = social.feed(
                conn, timeline_id, platform, profile_id=profile["id"], limit=60
            )
            social.attach_replies(conn, profile_posts, limit_each=0)
        elif v:
            view = "post"
            post = social.post_by_id(conn, timeline_id, platform, v)
            if not post:
                raise HTTPException(404)
            post_replies = social.post_replies(conn, post["id"])
        else:
            feed_posts = social.feed(conn, timeline_id, platform, q=q, limit=120)
            social.attach_replies(conn, feed_posts, limit_each=2)
        trends = social.trends(conn, timeline_id, platform)
        unread_notes = 0
        unread_dms = 0
        if me:
            unread_notes = sum(
                1 for n in social.notes(conn, timeline_id, platform, me["id"]) if not n["seen"]
            )
            unread_dms = sum(
                c["unread"] for c in social.dm_threads(conn, timeline_id, platform, me["id"])
            )
        job_row = db.get_job(conn, job) if job else None
        media_row = db.get_job(conn, media_job) if media_job else None
        latest_when = _social_latest_when(conn, timeline_id)
    pending = job_row if (job_row and job_row["status"] == "running") else None
    media_pending = media_row if (media_row and media_row["status"] == "running") else None
    failed = ""
    if job_row and job_row["status"] == "error":
        failed = job_row.get("message") or "The generator failed."
    elif media_row and media_row["status"] == "error":
        failed = media_row.get("message") or "The image failed."
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    return page(
        request,
        f"social_{platform}.html",
        world=world,
        timeline=timeline,
        platform=platform,
        label=social.PLATFORM_LABEL[platform],
        view=view,
        me=me,
        profiles=profiles,
        profile=profile,
        profile_posts=profile_posts,
        post=post,
        post_replies=post_replies,
        feed_posts=feed_posts,
        notes_list=notes_list,
        unread_notes=unread_notes,
        dm_convs=dm_convs,
        dm_other=dm_other,
        dm_msgs=dm_msgs,
        unread_dms=unread_dms,
        trends=trends,
        q=q,
        latest_when=latest_when,
        pending=pending,
        media_pending=media_pending,
        failed=failed,
        error=error[:300],
        job_id=(pending or {}).get("id") if pending else 0,
        media_job=(media_pending or {}).get("id") if media_pending else 0,
        can_media=llm.can_image(),
        platforms=social.PLATFORMS,
        labels=social.PLATFORM_LABEL,
        back=base,
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/post")
async def social_post_create(
    world_id: int,
    timeline_id: int,
    platform: str,
    author: int = Form(0),
    body: str = Form(""),
    title: str = Form(""),
    when: str = Form(""),
    link: str = Form(""),
    file: UploadFile = File(None),
):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    text = " ".join((body or "").split())
    head = " ".join((title or "").split())
    if not text and not head:
        return RedirectResponse(_with(base, "error", "Write something first."), 303)
    data = None
    if file is not None and file.filename:
        try:
            data = await _upload_bytes(file, thumbs.MAX_VIDEO_BYTES, "file")
        except thumbs.ThumbError as exc:
            return RedirectResponse(_with(base, "error", str(exc)), 303)
    # Validate the world, timeline and chosen account before writing any upload to disk,
    # so a request with a bad URL or no account to post as never leaves an orphaned file.
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline = timeline_or_404(conn, world_id, timeline_id)
        social.ensure(conn)
        social.ensure_profiles(conn, world_id, timeline_id,
                               player=_social_player(conn, timeline_id, timeline))
        profiles = social.profiles(conn, timeline_id, platform)
        me = social.you_profile(conn, timeline_id, platform)
        chosen = next((p for p in profiles if p["id"] == author), None) or me \
            or (profiles[0] if profiles else None)
        if chosen is None:
            return RedirectResponse(_with(base, "error", "No account to post as yet."), 303)
        author_id = chosen["id"]
        when_at = (when or "").strip()[:120]
        if not when_at:
            when_at = _social_latest_when(conn, timeline_id)
    media, kind = "", ""
    if data is not None:
        try:
            media = await asyncio.to_thread(thumbs.store_media, data)
        except thumbs.ThumbError as exc:
            return RedirectResponse(_with(base, "error", str(exc)), 303)
        kind = thumbs.media_kind(media)
    try:
        with db.session() as conn:
            post_id = social.add_post(
                conn, world_id, timeline_id, platform, author_id,
                body=text, title=head, when_at=when_at, media=media, media_kind=kind,
                link=link,
            )
    except Exception:
        if media:
            thumbs.drop(media)
        raise
    return RedirectResponse(f"{base}?v={post_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/post/{post_id}/delete")
def social_post_delete(world_id: int, timeline_id: int, platform: str, post_id: int):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    media = ""
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        # delete_post returns the media filename it removed; the route used to throw it away,
        # leaking the picture on disk after the post was gone.
        media = social.delete_post(conn, timeline_id, platform, post_id)
    thumbs.drop(media)
    return RedirectResponse(
        f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}", status_code=303
    )


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/post/{post_id}/like")
def social_post_like(request: Request, world_id: int, timeline_id: int, platform: str,
                     post_id: int, back: str = Form("")):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        post = social.post_by_id(conn, timeline_id, platform, post_id)
        if not post:
            raise HTTPException(404)
        likes = social.like_post(conn, post_id, 1)
    if "application/json" in (request.headers.get("accept") or "").lower():
        return JSONResponse({"ok": True, "likes": likes, "short": social.short(likes)})
    prefix = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    dest = _social_safe_back(back, prefix, f"{prefix}?v={post_id}")
    return RedirectResponse(dest, status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/post/{post_id}/reply")
def social_post_reply(world_id: int, timeline_id: int, platform: str, post_id: int,
                      author: int = Form(0), body: str = Form("")):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    text = " ".join((body or "").split())
    if not text:
        return RedirectResponse(f"{base}?v={post_id}", status_code=303)
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        post = social.post_by_id(conn, timeline_id, platform, post_id)
        if not post:
            raise HTTPException(404)
        profiles = social.profiles(conn, timeline_id, platform)
        me = social.you_profile(conn, timeline_id, platform)
        chosen = next((p for p in profiles if p["id"] == author), None) or me \
            or (profiles[0] if profiles else None)
        if chosen:
            when_at = (post.get("when_at") or "").strip()
            social.add_reply(conn, post_id, chosen["id"], text[:2000], when_at=when_at)
            if me and post.get("profile_id") == me["id"]:
                social.add_note(
                    conn, timeline_id, platform, me["id"], "comment",
                    f"@{chosen['handle']} replied to your post: {text[:120]}",
                    post_id=post_id, when_at=when_at,
                )
    return RedirectResponse(f"{base}?v={post_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/post/{post_id}/media")
def social_post_media(world_id: int, timeline_id: int, platform: str, post_id: int):
    """Queue an image draw for one post, from its own media prompt."""
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    if not llm.can_image():
        return RedirectResponse(
            _with(f"{base}?v={post_id}", "error", "Set an image model in settings first."), 303
        )
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        post = social.post_by_id(conn, timeline_id, platform, post_id)
        if not post:
            raise HTTPException(404)
        job_id = db.create_job(
            conn, world_id, "socialmedia", 1, payload={"post_id": post_id},
            timeline_id=timeline_id,
        )
    spawn(run_social_media(job_id, world_id, timeline_id, platform, post_id))
    return RedirectResponse(f"{base}?v={post_id}&media_job={job_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/post/{post_id}/media/upload")
async def social_post_media_upload(world_id: int, timeline_id: int, platform: str,
                                   post_id: int, file: UploadFile = File(None)):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    if file is None or not file.filename:
        return RedirectResponse(
            _with(f"{base}?v={post_id}", "error", "No file was chosen."), 303
        )
    # Validate the target post before storing anything: this route used to write the upload
    # to disk first, so a bad post id left an orphaned file behind while raising 404.
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        post = social.post_by_id(conn, timeline_id, platform, post_id)
        if not post:
            raise HTTPException(404)
    try:
        data = await _upload_bytes(file, thumbs.MAX_VIDEO_BYTES, "file")
    except thumbs.ThumbError as exc:
        return RedirectResponse(_with(f"{base}?v={post_id}", "error", str(exc)), 303)
    try:
        name = await asyncio.to_thread(thumbs.store_media, data)
    except thumbs.ThumbError as exc:
        return RedirectResponse(_with(f"{base}?v={post_id}", "error", str(exc)), 303)
    kind = thumbs.media_kind(name)
    try:
        with db.session() as conn:
            old = social.set_media(conn, post_id, name, kind)
    except Exception:
        thumbs.drop(name)
        raise
    thumbs.drop(old)
    return RedirectResponse(f"{base}?v={post_id}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/dm")
def social_dm_send(world_id: int, timeline_id: int, platform: str, to: int = Form(0),
                   body: str = Form(""), when: str = Form("")):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}?tab=dm"
    text = " ".join((body or "").split())
    if not text:
        return RedirectResponse(base, status_code=303)
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        social.ensure(conn)
        me = social.you_profile(conn, timeline_id, platform)
        other = social.profile_by_id(conn, to)
        if not me or not other or other["timeline_id"] != timeline_id \
                or other["platform"] != platform:
            raise HTTPException(404)
        when_at = (when or "").strip() or _social_latest_when(conn, timeline_id)
        social.add_dm(conn, world_id, timeline_id, platform, me["id"], other["id"],
                      text[:3000], when_at=when_at, seen=1)
    return RedirectResponse(f"{base}&dm={to}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/profile")
def social_profile_add(world_id: int, timeline_id: int, platform: str,
                       display: str = Form(""), handle: str = Form(""),
                       bio: str = Form("")):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    if not (display or handle or "").strip():
        return RedirectResponse(_with(base, "error", "A new account needs a name."), 303)
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        social.ensure(conn)
        pid = social.add_profile(
            conn, world_id, timeline_id, platform, display or handle,
            handle=handle or "", bio=bio or "", origin="extra",
        )
        row = social.profile_by_id(conn, pid)
    return RedirectResponse(f"{base}?u={row['handle']}", status_code=303)


@app.post("/worlds/{world_id}/timelines/{timeline_id}/social/{platform}/profile/{profile_id}")
def social_profile_save(world_id: int, timeline_id: int, platform: str, profile_id: int,
                        display: str = Form(""), handle: str = Form(""), bio: str = Form(""),
                        followers: str = Form(""), following: str = Form(""),
                        verified: int = Form(0), link: str = Form("")):
    if platform not in social.PLATFORMS:
        raise HTTPException(404)
    base = f"/worlds/{world_id}/timelines/{timeline_id}/social/{platform}"
    with db.session() as conn:
        world_or_404(conn, world_id)
        timeline_or_404(conn, world_id, timeline_id)
        profile = social.profile_by_id(conn, profile_id)
        if not profile or profile["timeline_id"] != timeline_id \
                or profile["platform"] != platform:
            raise HTTPException(404)
        try:
            social.update_profile(
                conn, profile_id, display=display, handle=handle, bio=bio,
                followers=social._int(followers, profile["followers"]),
                following=social._int(following, profile["following"]),
                verified=bool(verified), link=link,
            )
        except ValueError as exc:
            return RedirectResponse(_with(f"{base}?u={profile['handle']}", "error", str(exc)), 303)
        row = social.profile_by_id(conn, profile_id)
    return RedirectResponse(f"{base}?u={row['handle']}", status_code=303)


# ---------- characters (the cast, quick-editable in one place) ----------


@app.get("/worlds/{world_id}/characters")
def characters_page(request: Request, world_id: int, thumb_error: str = "",
                    thumb_job: int = 0):
    """Every NPC in one room: quick-edit the prompt fields, jump to the full editor."""
    with db.session() as conn:
        world = world_or_404(conn, world_id)
        characters = db.rows(
            conn.execute(
                "SELECT * FROM entity WHERE world_id = ? AND kind = 'npc' ORDER BY name",
                (world_id,),
            )
        )
        timelines = db.rows(
            conn.execute(
                "SELECT id, title FROM timeline WHERE world_id = ? ORDER BY created, id",
                (world_id,),
            )
        )
        # Names the model invented that have not yet persisted long enough to earn an entry.
        # Shown so the writer can see who is on probation and promote or drop them by hand.
        # Each card carries how many replies it has appeared in so far, against the number it
        # needs to earn an entry on its own — so "on probation" is a progress mark, not a wait.
        held = db.held_for_world(conn, world_id)
        need = settings.number("AUTO_AVATAR_AFTER", 1, 50)
        counts_by_timeline = {}
        for row in held:
            row["payload"] = db._json_or_empty(row.get("payload"))
            tl = row.get("timeline_id") or 0
            if tl not in counts_by_timeline:
                counts_by_timeline[tl] = db.cast_message_counts(conn, tl)
            key = (row.get("key") or row.get("name") or "").strip().casefold()
            row["seen_in"] = counts_by_timeline[tl].get(key, 0)
            row["need"] = need
    timeline_names = {
        t["id"]: db.clean_title(t["title"], f"Timeline {t['id']}") for t in timelines
    }
    with_face = sum(1 for c in characters if (c.get("avatar") or "").strip())
    return page(
        request,
        "characters.html",
        world=world,
        characters=characters,
        held=held,
        timeline_names=timeline_names,
        spec=fields.labels_for("npc"),
        importances=db.IMPORTANCE,
        with_face=with_face,
        thumb_error=thumb_error[:300],
        thumb_job=thumb_job,
        avatar_ai=llm.can_image(),
    )


@app.post("/worlds/{world_id}/characters/{entity_id}/quick")
async def character_quick_edit(world_id: int, entity_id: int, request: Request):
    """Save one field of one character straight from the Characters room.

    Autosave posts one form per field, so this only ever rewrites the named column —
    `db.update_entity` would rewrite every column from a one-field form and blank the rest.
    Only npc fields are reachable, and the column name comes from the field spec rather than
    from the request.
    """
    form = await request.form()
    field = str(form.get("field") or "").strip()
    value = fields.text_value(form.get("value"))
    allowed = set(fields.keys("npc"))
    with db.session() as conn:
        world_or_404(conn, world_id)
        entity = entity_or_404(conn, world_id, entity_id)
        if db.normalize_kind(entity.get("kind")) != "npc":
            raise HTTPException(404)
        if field == "importance":
            conn.execute(
                "UPDATE entity SET importance = ? WHERE id = ? AND world_id = ?",
                (db.normalize_importance(value), entity_id, world_id),
            )
        elif field == "trigger_mode":
            conn.execute(
                "UPDATE entity SET trigger_mode = ? WHERE id = ? AND world_id = ?",
                (db.normalize_trigger(value), entity_id, world_id),
            )
        elif field == "keywords":
            conn.execute(
                "UPDATE entity SET keywords = ? WHERE id = ? AND world_id = ?",
                (value[:400], entity_id, world_id),
            )
        elif field in allowed:
            conn.execute(
                f"UPDATE entity SET {field} = ? WHERE id = ? AND world_id = ?",
                (value, entity_id, world_id),
            )
    return RedirectResponse(f"/worlds/{world_id}/characters#char-{entity_id}", status_code=303)


@app.post("/worlds/{world_id}/characters/held/{held_id}/promote")
async def promote_held_character(world_id: int, held_id: int):
    """Write an invented, still-held character into the bible now, by hand.

    A held name normally waits until it has appeared in enough replies; this lets the writer
    say "they're real, keep them" immediately. The new npc is stamped with the arc the name
    was first seen in, and a face is queued for it when an image model is configured — the
    same way an automatic promotion gets one.
    """
    entity_id = 0
    created_new = False
    with db.session() as conn:
        world_or_404(conn, world_id)
        row = db.held_by_id(conn, held_id, world_id)
        if not row:
            raise HTTPException(404)
        entity_id, created_new = db.promote_character(conn, row, row.get("timeline_id"))
    log.info("held character %s promoted by hand to entity %s", held_id, entity_id)
    room = f"/worlds/{world_id}/characters"
    if created_new and llm.can_image():
        job_id, running = await queue_thumb(world_id, "entity", entity_id, room)
        if not running:
            log.info("avatar job %s queued for promoted entity %s", job_id, entity_id)
            # The wait page carries the job; its `next` is the room, so the face lands back
            # on the room rather than on a bare draft URL.
            return RedirectResponse(f"/thumbs-draft/{job_id}", status_code=303)
    suffix = f"#char-{entity_id}" if entity_id else ""
    return RedirectResponse(f"{room}{suffix}", status_code=303)


@app.post("/worlds/{world_id}/characters/held/{held_id}/dismiss")
def dismiss_held_character(world_id: int, held_id: int):
    """Drop an invented name from the held list — it never becomes an entry."""
    with db.session() as conn:
        world_or_404(conn, world_id)
        if not db.held_by_id(conn, held_id, world_id):
            raise HTTPException(404)
        db.release_character(conn, held_id)
    log.info("held character %s dismissed", held_id)
    return RedirectResponse(f"/worlds/{world_id}/characters", status_code=303)
