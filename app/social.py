"""In-universe social media: a private Instagram / X / YouTube per timeline.

Each timeline (arc) carries its own little internet: accounts for that arc's cast plus
invented onlookers and a profile for whoever the writer plays, posts dated by the arc's
own scenes, replies, likes, DMs, notification notes and trends. Nothing here is shared
between timelines — an alternate branch can have a completely different public record —
and nothing here touches the scene pipeline except `digest()`, which hands the scene
prompt a short, read-only line of what the public has been saying.

Tables are created by `ensure(conn)` (called from `db.init_db` and from every route) so
the feature ships additively with no migration step. Media files ride the existing
`thumbs` store, which now accepts MP4 and WebM as well as pictures, and are served by
the authenticated `/thumbs/{name}` route (which supports range requests, so video
scrubbing works).
"""

import logging
import re
import zlib

from . import db, fields, llm

log = logging.getLogger("uvicorn.error")

PLATFORMS = ("instagram", "x", "youtube")
PLATFORM_LABEL = {"instagram": "Instagram", "x": "X", "youtube": "YouTube"}

TABLES = """
CREATE TABLE IF NOT EXISTS social_profile (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    timeline_id INTEGER NOT NULL REFERENCES timeline(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    entity_id INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'cast',
    display TEXT NOT NULL DEFAULT '',
    handle TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    avatar TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    followers INTEGER NOT NULL DEFAULT 0,
    following INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    you INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(timeline_id, platform, handle)
);

CREATE TABLE IF NOT EXISTS social_post (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL REFERENCES world(id) ON DELETE CASCADE,
    timeline_id INTEGER NOT NULL REFERENCES timeline(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    profile_id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    when_at TEXT NOT NULL DEFAULT '',
    sort_at INTEGER NOT NULL DEFAULT 0,
    media TEXT NOT NULL DEFAULT '',
    media_kind TEXT NOT NULL DEFAULT '',
    media_prompt TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    likes INTEGER NOT NULL DEFAULT 0,
    views INTEGER NOT NULL DEFAULT 0,
    reposts INTEGER NOT NULL DEFAULT 0,
    subscribers INTEGER NOT NULL DEFAULT 0,
    liked INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS social_reply (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL REFERENCES social_post(id) ON DELETE CASCADE,
    profile_id INTEGER NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    likes INTEGER NOT NULL DEFAULT 0,
    when_at TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS social_dm (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL,
    timeline_id INTEGER NOT NULL REFERENCES timeline(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    from_id INTEGER NOT NULL,
    to_id INTEGER NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    when_at TEXT NOT NULL DEFAULT '',
    seen INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS social_note (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id INTEGER NOT NULL,
    timeline_id INTEGER NOT NULL REFERENCES timeline(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    profile_id INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'like',
    body TEXT NOT NULL DEFAULT '',
    post_id INTEGER NOT NULL DEFAULT 0,
    when_at TEXT NOT NULL DEFAULT '',
    seen INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

HANDLE_RE = re.compile(r"^[A-Za-z0-9_.]{1,30}$")


# ---------- small helpers ----------


def ensure(conn):
    """Create the social tables if they are not there yet. Idempotent and cheap."""
    conn.executescript(TABLES)


def _int(value, fallback=0):
    try:
        if isinstance(value, str):
            value = value.strip().replace(",", "").replace(" ", "")
            mult = 1
            if value[-1:].lower() == "k":
                mult, value = 1000, value[:-1]
            elif value[-1:].lower() == "m":
                mult, value = 1000000, value[:-1]
            return int(float(value) * mult)
        return int(value)
    except (TypeError, ValueError):
        return int(fallback or 0)


def short(n):
    """1.2K / 3.4M for engagement counts, for the templates."""
    v = _int(n, 0)
    sign = "-" if v < 0 else ""
    v = abs(v)
    if v >= 1_000_000:
        return sign + f"{v / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if v >= 1_000:
        return sign + f"{v / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return sign + str(v)


def _seed_count(text, low, high):
    """A stable pseudo-random count from a name, so a profile keeps its numbers."""
    h = zlib.crc32((text or "").encode("utf-8")) & 0xFFFFFFFF
    span = max(1, int(high) - int(low) + 1)
    return int(low) + h % span


def slug(name):
    """A handle-shaped version of a display name: no spaces, no punctuation."""
    base = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    return (base[:24] or "user")


def _date_key(text):
    """A sortable YYYYMMDD stamp from a free-text date, or 0 when it cannot be read."""
    try:
        found = fields.date_parts(text or "")
    except Exception:
        found = None
    if not found:
        return 0
    try:
        year, month, day = (int(found[0] or 0), int(found[1] or 1), int(found[2] or 1))
    except (TypeError, ValueError):
        return 0
    if not year:
        return 0
    return year * 10000 + month * 100 + day


def _unique_handle(conn, timeline_id, platform, base, skip_id=0):
    base = (base or "user")[:24] or "user"
    handle = base
    n = 2
    while True:
        row = db.one(
            conn.execute(
                "SELECT id FROM social_profile WHERE timeline_id = ? AND platform = ? "
                "AND lower(handle) = lower(?) AND id != ?",
                (timeline_id, platform, handle, skip_id),
            )
        )
        if not row:
            return handle
        handle = f"{base[:22]}{n}"
        n += 1


# ---------- profiles ----------


def _public_profile(row):
    if not row:
        return None
    out = dict(row)
    out.setdefault("followers_short", short(out.get("followers")))
    out.setdefault("following_short", short(out.get("following")))
    return out


def _bio_for(entity):
    bits = []
    for key, limit in (("personality", 140), ("look", 120)):
        value = " ".join(str(entity.get(key) or "").split())
        if value:
            bits.append(value[:limit])
            break
    if not bits:
        bits.append(f"{entity.get('kind') or 'resident'}".capitalize())
    return " · ".join(bits)[:160]


def profiles(conn, timeline_id, platform=None):
    """Every social account in this timeline, optionally narrowed to one platform."""
    ensure(conn)
    params = [timeline_id]
    sql = (
        "SELECT pr.*, (SELECT COUNT(*) FROM social_post p WHERE p.profile_id = pr.id) "
        "AS post_count FROM social_profile pr WHERE pr.timeline_id = ?"
    )
    if platform:
        sql += " AND pr.platform = ?"
        params.append(platform)
    sql += " ORDER BY pr.you DESC, pr.followers DESC, pr.display"
    return [_public_profile(r) for r in db.rows(conn.execute(sql, tuple(params)))]


def profile_by_id(conn, profile_id):
    ensure(conn)
    row = db.one(conn.execute("SELECT * FROM social_profile WHERE id = ?", (profile_id,)))
    return _public_profile(row) if row else None


def profile_by_handle(conn, timeline_id, platform, handle):
    ensure(conn)
    key = (handle or "").strip().lstrip("@")
    row = db.one(
        conn.execute(
            "SELECT * FROM social_profile WHERE timeline_id = ? AND platform = ? "
            "AND lower(handle) = lower(?)",
            (timeline_id, platform, key),
        )
    )
    return _public_profile(row) if row else None


def you_profile(conn, timeline_id, platform):
    ensure(conn)
    row = db.one(
        conn.execute(
            "SELECT * FROM social_profile WHERE timeline_id = ? AND platform = ? "
            "AND you = 1 ORDER BY id LIMIT 1",
            (timeline_id, platform),
        )
    )
    return _public_profile(row) if row else None


def _create_profile(conn, world_id, timeline_id, platform, display, *, handle="", bio="",
                    entity_id=0, origin="extra", avatar="", you=0, verified=0,
                    followers=None, following=None, link=""):
    base = slug(handle or display)
    unique = _unique_handle(conn, timeline_id, platform, base)
    if followers is None:
        followers = _seed_count(f"{unique}:{platform}", 40, 9000)
    if following is None:
        following = _seed_count(f"{unique}:following", 20, 900)
    cur = conn.execute(
        "INSERT INTO social_profile (world_id, timeline_id, platform, entity_id, origin, "
        "display, handle, bio, avatar, link, followers, following, verified, you) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (world_id, timeline_id, platform, int(entity_id or 0), origin,
         (display or unique)[:80], unique, (bio or "")[:300], avatar or "",
         (link or "")[:200], _int(followers), _int(following),
         1 if verified else 0, 1 if you else 0),
    )
    return cur.lastrowid


def add_profile(conn, world_id, timeline_id, platform, display, handle="", bio="", origin="extra"):
    """Add an account by hand. Never raises for a missing or awkward handle."""
    ensure(conn)
    return _create_profile(
        conn, world_id, timeline_id, platform, display or handle or "Guest",
        handle=handle or "", bio=bio or "", origin=origin,
    )


def update_profile(conn, profile_id, *, display, handle, bio, followers, following, verified, link):
    """Edit a profile by hand. Raises ValueError for a malformed or duplicate handle."""
    row = db.one(conn.execute("SELECT * FROM social_profile WHERE id = ?", (profile_id,)))
    if not row:
        raise ValueError("That account is gone.")
    chosen = (handle or "").strip().lstrip("@")
    if not chosen:
        chosen = row["handle"]
    if not HANDLE_RE.fullmatch(chosen):
        raise ValueError("Handles are 1-30 letters, digits, dots or underscores.")
    clash = db.one(
        conn.execute(
            "SELECT id FROM social_profile WHERE timeline_id = ? AND platform = ? "
            "AND lower(handle) = lower(?) AND id != ?",
            (row["timeline_id"], row["platform"], chosen, profile_id),
        )
    )
    if clash:
        raise ValueError("Another account already uses that handle.")
    conn.execute(
        "UPDATE social_profile SET display = ?, handle = ?, bio = ?, followers = ?, "
        "following = ?, verified = ?, link = ? WHERE id = ?",
        ((display or row["display"]).strip()[:80], chosen, (bio or "")[:300],
         _int(followers, row["followers"]), _int(following, row["following"]),
         1 if verified else 0, (link or "")[:200], profile_id),
    )
    return db.one(conn.execute("SELECT * FROM social_profile WHERE id = ?", (profile_id,)))


def ensure_profiles(conn, world_id, timeline_id, player=""):
    """Give every cast NPC an account on every platform, and the player one marked 'you'.

    Idempotent: only missing accounts are created. A cast member's followers are seeded from
    their name so the numbers do not change between page loads.
    """
    ensure(conn)
    cast_rows = db.cast_entities(conn, world_id, timeline_id)
    player_low = (player or "").strip().lower()
    player_entity = None
    for row in cast_rows:
        if (row.get("name") or "").strip().lower() == player_low:
            player_entity = row
            break
    for platform in PLATFORMS:
        existing = {
            r["entity_id"]: r for r in db.rows(
                conn.execute(
                    "SELECT id, entity_id, avatar FROM social_profile WHERE timeline_id = ? "
                    "AND platform = ? AND entity_id != 0",
                    (timeline_id, platform),
                )
            )
        }
        # Keep each account's picture in step with the character it belongs to. The avatar
        # is copied once at creation, so a rerolled or removed portrait otherwise leaves the
        # account pointing at a file that no longer exists — 15 live profiles were doing
        # exactly that, and every one rendered as a broken image.
        for row in cast_rows:
            prof = existing.get(row["id"])
            if not prof:
                continue
            want = row.get("avatar") or ""
            if (prof.get("avatar") or "") != want:
                conn.execute(
                    "UPDATE social_profile SET avatar = ? WHERE id = ?", (want, prof["id"])
                )
        for row in cast_rows:
            if row["id"] in existing:
                continue
            importance = (row.get("importance") or "normal").lower()
            high = importance in ("always", "high")
            followers = _seed_count(f"{row['name']}:{platform}", 220, 48000 if high else 9000)
            if platform == "youtube":
                followers *= 2
            _create_profile(
                conn, world_id, timeline_id, platform, row["name"],
                handle=slug(row["name"]), bio=_bio_for(row), entity_id=row["id"],
                origin="cast", avatar=row.get("avatar") or "", verified=high,
                followers=followers,
                following=max(12, followers // 120),
            )
        # Whoever the writer plays gets an account marked `you`. If that name is already a
        # cast member, their existing account is promoted instead of duplicating it.
        you_row = db.one(
            conn.execute(
                "SELECT * FROM social_profile WHERE timeline_id = ? AND platform = ? "
                "AND you = 1 LIMIT 1",
                (timeline_id, platform),
            )
        )
        if you_row is None:
            if player_entity is not None:
                target = db.one(
                    conn.execute(
                        "SELECT * FROM social_profile WHERE timeline_id = ? AND platform = ? "
                        "AND entity_id = ? LIMIT 1",
                        (timeline_id, platform, player_entity["id"]),
                    )
                )
                if target:
                    conn.execute("UPDATE social_profile SET you = 1 WHERE id = ?", (target["id"],))
                    continue
                _create_profile(
                    conn, world_id, timeline_id, platform, player_entity["name"],
                    handle=slug(player_entity["name"]), bio=_bio_for(player_entity),
                    entity_id=player_entity["id"], origin="cast",
                    avatar=player_entity.get("avatar") or "", you=1,
                    followers=_seed_count(f"{player_entity['name']}:you", 120, 9000),
                )
            elif (player or "").strip():
                _create_profile(
                    conn, world_id, timeline_id, platform, player.strip(),
                    handle=slug(player), bio="The writer's account in this timeline.",
                    origin="you", you=1,
                    followers=_seed_count(f"{player}:you:{platform}", 120, 9000),
                )
        else:
            # The arc's player may have changed since the accounts were made. Move `you`.
            keep_entity = player_entity["id"] if player_entity is not None else 0
            current_entity = int(you_row.get("entity_id") or 0)
            if keep_entity and current_entity != keep_entity:
                target = db.one(
                    conn.execute(
                        "SELECT id FROM social_profile WHERE timeline_id = ? AND platform = ? "
                        "AND entity_id = ? LIMIT 1",
                        (timeline_id, platform, keep_entity),
                    )
                )
                if target:
                    conn.execute("UPDATE social_profile SET you = 0 WHERE id = ?", (you_row["id"],))
                    conn.execute("UPDATE social_profile SET you = 1 WHERE id = ?", (target["id"],))


# ---------- posts ----------


def _post_row(conn, post_id):
    return db.one(
        conn.execute(
            "SELECT p.*, pr.display, pr.handle, pr.avatar, pr.verified, pr.you "
            "FROM social_post p JOIN social_profile pr ON pr.id = p.profile_id "
            "WHERE p.id = ?",
            (post_id,),
        )
    )


def post_by_id(conn, timeline_id, platform, post_id):
    ensure(conn)
    row = _post_row(conn, post_id)
    if not row or row["timeline_id"] != timeline_id or row["platform"] != platform:
        return None
    out = dict(row)
    for key in ("likes", "views", "reposts", "subscribers"):
        out[key + "_short"] = short(out.get(key))
    return out


def feed(conn, timeline_id, platform, limit=120, profile_id=None, q=""):
    ensure(conn)
    params = [timeline_id, platform]
    sql = (
        "SELECT p.*, pr.display, pr.handle, pr.avatar, pr.verified, pr.you "
        "FROM social_post p JOIN social_profile pr ON pr.id = p.profile_id "
        "WHERE p.timeline_id = ? AND p.platform = ?"
    )
    if profile_id:
        sql += " AND p.profile_id = ?"
        params.append(profile_id)
    text = (q or "").strip()
    if text:
        like = "%" + text.replace("%", "").replace("_", "") + "%"
        sql += (
            " AND (p.body LIKE ? OR p.title LIKE ? OR pr.handle LIKE ? OR pr.display LIKE ?)"
        )
        params.extend([like, like, like, like])
    sql += " ORDER BY p.sort_at DESC, p.id DESC LIMIT ?"
    params.append(max(1, min(int(limit or 120), 500)))
    found = []
    for row in db.rows(conn.execute(sql, tuple(params))):
        item = dict(row)
        for key in ("likes", "views", "reposts", "subscribers"):
            item[key + "_short"] = short(item.get(key))
        found.append(item)
    return found


def add_post(conn, world_id, timeline_id, platform, profile_id, *, body="", title="",
             when_at="", media="", media_kind="", media_prompt="", link="", likes=0,
             views=0, reposts=0, subscribers=0):
    ensure(conn)
    when_at = (when_at or "").strip()[:120]
    cur = conn.execute(
        "INSERT INTO social_post (world_id, timeline_id, platform, profile_id, title, body, "
        "when_at, sort_at, media, media_kind, media_prompt, link, likes, views, reposts, "
        "subscribers) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (world_id, timeline_id, platform, int(profile_id), (title or "")[:200],
         (body or "").strip()[:4000], when_at, _date_key(when_at), media or "",
         (media_kind or "")[:10], (media_prompt or "")[:1200], (link or "")[:300],
         _int(likes), _int(views), _int(reposts), _int(subscribers)),
    )
    return cur.lastrowid


def delete_post(conn, timeline_id, platform, post_id):
    ensure(conn)
    row = _post_row(conn, post_id)
    if not row or row["timeline_id"] != timeline_id or row["platform"] != platform:
        return ""
    conn.execute("DELETE FROM social_post WHERE id = ?", (post_id,))
    return row.get("media") or ""


def set_media(conn, post_id, name, kind="image"):
    """Swap a post's media and return the filename it replaced, for the caller to drop."""
    old = db.one(conn.execute("SELECT media FROM social_post WHERE id = ?", (post_id,)))
    conn.execute(
        "UPDATE social_post SET media = ?, media_kind = ? WHERE id = ?",
        (name or "", (kind or "")[:10], post_id),
    )
    return (old or {}).get("media") or ""


def like_post(conn, post_id, delta=1):
    """Like a post once. Returns the new count.

    A second click must not add a second like: the button stays pressed after the first, and
    a page loaded long after would otherwise be able to like the same post again from the
    server's point of view. Toggling off is not offered — the count is the world's, not the
    account's.
    """
    row = db.one(conn.execute("SELECT likes, liked FROM social_post WHERE id = ?", (post_id,)))
    if not row:
        return 0
    if row["liked"]:
        return int(row["likes"] or 0)
    conn.execute(
        "UPDATE social_post SET likes = MAX(0, likes + ?), liked = 1 WHERE id = ?",
        (int(delta), post_id),
    )
    row = db.one(conn.execute("SELECT likes FROM social_post WHERE id = ?", (post_id,)))
    return int((row or {}).get("likes") or 0)


# ---------- replies ----------


def add_reply(conn, post_id, profile_id, body, when_at="", likes=0):
    ensure(conn)
    cur = conn.execute(
        "INSERT INTO social_reply (post_id, profile_id, body, likes, when_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (post_id, int(profile_id), (body or "").strip()[:2000], _int(likes),
         (when_at or "").strip()[:120]),
    )
    return cur.lastrowid


def _replies_for(conn, post_id):
    return [
        dict(r) for r in db.rows(
            conn.execute(
                "SELECT r.*, pr.display, pr.handle, pr.avatar, pr.verified, pr.you "
                "FROM social_reply r JOIN social_profile pr ON pr.id = r.profile_id "
                "WHERE r.post_id = ? ORDER BY r.likes DESC, r.id ASC",
                (post_id,),
            )
        )
    ]


def post_replies(conn, post_id):
    ensure(conn)
    return _replies_for(conn, post_id)


def attach_replies(conn, posts, limit_each=2):
    """Attach replies (capped when `limit_each` > 0) and a total count to each post."""
    for post in posts:
        rs = _replies_for(conn, post["id"])
        post["reply_count"] = len(rs)
        post["replies"] = rs[:limit_each] if limit_each else rs
    return posts


# ---------- notes (notifications) ----------


def add_note(conn, timeline_id, platform, profile_id, kind, body, post_id=0, when_at=""):
    ensure(conn)
    # `timeline` carries world_id and id, not its own id again. The five placeholders are
    # platform, profile_id, kind, body, post_id, when_at — six after the two carried across.
    row = db.one(conn.execute("SELECT world_id FROM timeline WHERE id = ?", (timeline_id,)))
    if not row:
        return 0
    cur = conn.execute(
        "INSERT INTO social_note (world_id, timeline_id, platform, profile_id, kind, body, "
        "post_id, when_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (row["world_id"], timeline_id, platform, int(profile_id), (kind or "like")[:20],
         (body or "")[:400], int(post_id or 0), (when_at or "")[:120]),
    )
    return cur.lastrowid


def notes(conn, timeline_id, platform, profile_id):
    ensure(conn)
    return [
        dict(r) for r in db.rows(
            conn.execute(
                "SELECT * FROM social_note WHERE timeline_id = ? AND platform = ? "
                "AND profile_id = ? ORDER BY id DESC LIMIT 80",
                (timeline_id, platform, profile_id),
            )
        )
    ]


def mark_notes_seen(conn, timeline_id, platform, profile_id):
    ensure(conn)
    conn.execute(
        "UPDATE social_note SET seen = 1 WHERE timeline_id = ? AND platform = ? "
        "AND profile_id = ?",
        (timeline_id, platform, profile_id),
    )


# ---------- DMs ----------


def add_dm(conn, world_id, timeline_id, platform, from_id, to_id, body, when_at="", seen=0):
    ensure(conn)
    cur = conn.execute(
        "INSERT INTO social_dm (world_id, timeline_id, platform, from_id, to_id, body, "
        "when_at, seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (world_id, timeline_id, platform, int(from_id), int(to_id),
         (body or "").strip()[:3000], (when_at or "").strip()[:120], 1 if seen else 0),
    )
    return cur.lastrowid


def dm_threads(conn, timeline_id, platform, profile_id):
    """One entry per other account this profile has exchanged DMs with, newest first."""
    ensure(conn)
    rows = db.rows(
        conn.execute(
            "SELECT CASE WHEN m.from_id = ? THEN m.to_id ELSE m.from_id END AS other_id, "
            "MAX(m.id) AS last_id, "
            "SUM(CASE WHEN m.to_id = ? AND m.seen = 0 THEN 1 ELSE 0 END) AS unread "
            "FROM social_dm m WHERE m.timeline_id = ? AND m.platform = ? "
            "AND (m.from_id = ? OR m.to_id = ?) "
            "GROUP BY other_id ORDER BY last_id DESC",
            (profile_id, profile_id, timeline_id, platform, profile_id, profile_id),
        )
    )
    out = []
    for row in rows:
        other = profile_by_id(conn, row["other_id"])
        last = db.one(conn.execute("SELECT * FROM social_dm WHERE id = ?", (row["last_id"],)))
        if not other or not last:
            continue
        out.append({
            "other": other,
            "last": dict(last),
            "unread": int(row["unread"] or 0),
            "last_id": int(row["last_id"]),
        })
    return out


def dm_thread(conn, timeline_id, platform, a, b):
    ensure(conn)
    return [
        dict(r) for r in db.rows(
            conn.execute(
                "SELECT m.*, f.handle AS from_handle, f.display AS from_display, "
                "f.avatar AS from_avatar FROM social_dm m "
                "JOIN social_profile f ON f.id = m.from_id "
                "WHERE m.timeline_id = ? AND m.platform = ? "
                "AND ((m.from_id = ? AND m.to_id = ?) OR (m.from_id = ? AND m.to_id = ?)) "
                "ORDER BY m.id",
                (timeline_id, platform, a, b, b, a),
            )
        )
    ]


def mark_dm_seen(conn, timeline_id, platform, profile_id, other_id):
    ensure(conn)
    conn.execute(
        "UPDATE social_dm SET seen = 1 WHERE timeline_id = ? AND platform = ? "
        "AND to_id = ? AND from_id = ?",
        (timeline_id, platform, profile_id, other_id),
    )


# ---------- stats + trends ----------


def stats(conn, timeline_id):
    ensure(conn)
    out = {platform: {"posts": 0, "accounts": 0, "likes": 0, "replies": 0}
           for platform in PLATFORMS}
    for platform in PLATFORMS:
        out[platform]["accounts"] = conn.execute(
            "SELECT COUNT(*) FROM social_profile WHERE timeline_id = ? AND platform = ?",
            (timeline_id, platform),
        ).fetchone()[0]
        row = db.one(
            conn.execute(
                "SELECT COUNT(*) AS posts, COALESCE(SUM(likes), 0) AS likes "
                "FROM social_post WHERE timeline_id = ? AND platform = ?",
                (timeline_id, platform),
            )
        )
        out[platform]["posts"] = int((row or {}).get("posts") or 0)
        out[platform]["likes"] = int((row or {}).get("likes") or 0)
        out[platform]["replies"] = conn.execute(
            "SELECT COUNT(*) FROM social_reply r JOIN social_post p ON p.id = r.post_id "
            "WHERE p.timeline_id = ? AND p.platform = ?",
            (timeline_id, platform),
        ).fetchone()[0]
    out["total_posts"] = sum(out[p]["posts"] for p in PLATFORMS)
    return out


HASH_RE = re.compile(r"#([A-Za-z0-9_]{2,30})")


def trends(conn, timeline_id, platform=None):
    """Top hashtags across this timeline's posts (or one platform's), most used first."""
    ensure(conn)
    params = [timeline_id]
    sql = "SELECT body, platform FROM social_post WHERE timeline_id = ?"
    if platform:
        sql += " AND platform = ?"
        params.append(platform)
    sql += " ORDER BY id DESC LIMIT 400"
    counts = {}
    where = {}
    for row in db.rows(conn.execute(sql, tuple(params))):
        for tag in HASH_RE.findall(row.get("body") or ""):
            key = tag.lower()
            counts[key] = counts.get(key, 0) + 1
            where.setdefault(key, row.get("platform") or platform or "x")
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:8]
    return [{"tag": "#" + tag, "count": count, "platform": where.get(tag, "x")}
            for tag, count in ranked]


# ---------- AI drafting ----------

SYSTEM = (
    "You write in-universe social media content for a roleplaying setting. Stay completely "
    "inside the fiction: no meta-commentary, no real-world brands unless the setting has them. "
    "Output strict JSON only — no prose before or after, no markdown code fence."
)

PLATFORM_BRIEF = {
    "instagram": (
        "Instagram: caption-led photo posts. `body` is the caption (1-3 sentences, hashtags "
        "allowed). `title` stays empty. `media_prompt` is a concrete plain-text description of "
        "the photo — who or what is in frame, the place, the lighting. No text or lettering in "
        "the picture. `likes` is the like count. `views` 0. `reposts` 0."
    ),
    "x": (
        "X (Twitter): short, punchy posts. `body` is the post and must be 280 characters or "
        "fewer. `title` stays empty. `media_prompt` describes an attached photo, or is empty "
        "when the post needs none. `likes`, `reposts` and `views` are plausible counts."
    ),
    "youtube": (
        "YouTube: `title` is the video title (catchy, no channel name). `body` is the video "
        "description (2-4 sentences). `media_prompt` describes the thumbnail picture — who or "
        "what is in frame, bold and readable, no text or lettering. `views` is the view count, "
        "`likes` the likes, `reposts` the shares, `subscribers` the channel's subscriber count. "
        "`replies` are top comments."
    ),
}


def _accounts_brief(profiles_list):
    lines = []
    for p in profiles_list[:40]:
        who = f"@{p['handle']} — {p.get('display') or p['handle']}"
        if (p.get("bio") or "").strip():
            who += f" ({p['bio'].strip()[:90]})"
        who += f" · {short(p.get('followers'))} followers"
        if p.get("you"):
            who += " · THIS IS THE WRITER'S OWN ACCOUNT"
        lines.append(who)
    return lines


def _scenes_brief(scenes):
    lines = []
    for s in scenes[-14:]:
        when = (s.get("when_at") or s.get("opened_at") or "").strip() or "date unknown"
        summary = " ".join((s.get("summary") or s.get("brief") or "").split())[:240]
        lines.append(f"- {when} — {s.get('title') or 'Untitled'}: {summary or '(no summary)'}")
    return lines


def build_messages(world, timeline, scenes, profiles_list, platform, count=6, brief=""):
    lines = [
        f"World: {world.get('name') or '—'}",
        f"Description: {world.get('description') or '—'}",
        f"Tone: {world.get('tone') or '—'}",
        f"Rules: {world.get('rules') or '—'}",
        "",
        f"Timeline (arc): {timeline.get('title') or '—'}",
        f"Where and when: {timeline.get('location') or '—'} · {timeline.get('time') or '—'}",
    ]
    if (timeline.get("description") or "").strip():
        lines.append("Arc description: " + timeline["description"].strip()[:400])
    happened = _scenes_brief(scenes or [])
    if happened:
        lines += ["", "What has happened in this timeline (chronological — use these dates for `when`):"]
        lines += happened
    accounts = _accounts_brief(profiles_list)
    if accounts:
        lines += ["", f"Accounts on {PLATFORM_LABEL.get(platform, platform)} (post as these handles):"]
        lines += accounts
    lines += [
        "",
        f"Write {int(count)} new {PLATFORM_LABEL.get(platform, platform)} post(s) for this timeline.",
        "Rules:",
        "- Post only as handles from the accounts list, except that you may invent at most ",
        "  two new one-off onlooker handles (`origin` will be filled in) when a post needs a ",
        "  stranger's reaction; give invented handles ordinary names.",
        "- Date each post with the `when` of a scene it reacts to (copy the date text as given), ",
        "  or a date just after one. Older scenes get older posts.",
        "- Posts should reference what actually happened in this timeline's scenes, plus the ",
        "  world's places, rules and factions. Do not invent contradictions.",
        "- Give each post 0-4 replies from accounts with different voices; replies are in ",
        "  character and can be snarky, supportive, rumour-mongering or confused.",
        "- Likes and views should vary by the author's follower count: a nobody gets 3 likes, ",
        "  a famous account gets thousands.",
        "- " + PLATFORM_BRIEF.get(platform, PLATFORM_BRIEF["x"]),
    ]
    if (brief or "").strip():
        lines += ["", "The writer's specific request for this batch: " + brief.strip()[:800]]
    lines += [
        "",
        "Return exactly this JSON shape:",
        '{"posts":[{"handle":"...","when":"...","title":"...","body":"...",'
        '"media_prompt":"...","likes":0,"views":0,"reposts":0,"subscribers":0,'
        '"replies":[{"handle":"...","body":"...","likes":0}]}]}',
    ]
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


async def draft(world, timeline, scenes, profiles_list, platform, count=6, brief=""):
    messages = build_messages(world, timeline, scenes, profiles_list, platform, count, brief)
    text = await llm.complete(messages)
    data = llm._json_object(text or "")
    posts = data.get("posts") if isinstance(data, dict) else None
    if not isinstance(posts, list):
        posts = data if isinstance(data, list) else []
    return [p for p in posts if isinstance(p, dict)]


def store_batch(conn, world_id, timeline_id, platform, posts, fallback_when=""):
    """File drafted posts (plus their replies and any notes for `you`). Returns added count."""
    ensure(conn)
    added = 0
    you = you_profile(conn, timeline_id, platform)
    by_handle = {
        (p["handle"] or "").lower(): p
        for p in profiles(conn, timeline_id, platform)
    }

    def resolve(handle, fallback_display=""):
        key = (handle or "").strip().lstrip("@").lower()
        key = slug(key)
        found = by_handle.get(key)
        if found:
            return found
        if not key:
            key = "onlooker"
        count = 0
        while key in by_handle:
            count += 1
            key = f"onlooker{count}"
        pid = _create_profile(
            conn, world_id, timeline_id, platform,
            fallback_display or key.title(), handle=key, bio="", origin="extra",
            followers=_seed_count(f"{key}:{platform}", 12, 2400),
        )
        row = profile_by_id(conn, pid)
        by_handle[key] = row
        return row

    for item in posts or []:
        if not isinstance(item, dict):
            continue
        author = resolve(item.get("handle") or "", item.get("display") or "")
        when_at = " ".join(str(item.get("when") or "").split())[:120] or (fallback_when or "")
        title = " ".join(str(item.get("title") or "").split())[:200]
        body = (str(item.get("body") or "")).strip()[:4000]
        if not body and not title:
            continue
        post_id = add_post(
            conn, world_id, timeline_id, platform, author["id"],
            body=body, title=title, when_at=when_at,
            media_prompt=str(item.get("media_prompt") or "")[:1200],
            likes=_int(item.get("likes")), views=_int(item.get("views")),
            reposts=_int(item.get("reposts")), subscribers=_int(item.get("subscribers")),
        )
        added += 1
        if you:
            low = (body + " " + title).lower()
            if f"@{you['handle'].lower()}" in low:
                add_note(
                    conn, timeline_id, platform, you["id"], "mention",
                    f"@{author['handle']} mentioned you: {body[:120]}",
                    post_id=post_id, when_at=when_at,
                )
        replies = item.get("replies") if isinstance(item.get("replies"), list) else []
        for rep in replies[:6]:
            if isinstance(rep, str):
                rep = {"body": rep}
            if not isinstance(rep, dict):
                continue
            who = resolve(rep.get("handle") or "", "")
            text = (str(rep.get("body") or "")).strip()[:2000]
            if not text:
                continue
            add_reply(conn, post_id, who["id"], text, when_at=when_at,
                      likes=_int(rep.get("likes")))
            if you and author["id"] == you["id"] and who["id"] != you["id"]:
                add_note(
                    conn, timeline_id, platform, you["id"], "reply",
                    f"@{who['handle']} replied to your post: {text[:120]}",
                    post_id=post_id, when_at=when_at,
                )
    return added


# ---------- scene-prompt digest ----------


def digest(conn, timeline_id, limit=8):
    """A short read-only line of public social chatter for the scene prompt, or ''.

    Deliberately cheap: no ensure() call if the table is missing (an account that has never
    opened social must not gain it inside a chat turn), and just the newest few posts with
    their date so the model can match them to its own clock.
    """
    try:
        found = db.rows(
            conn.execute(
                "SELECT p.platform, p.title, p.body, p.when_at, p.likes, pr.handle, "
                "pr.display FROM social_post p JOIN social_profile pr ON pr.id = p.profile_id "
                "WHERE p.timeline_id = ? ORDER BY p.sort_at DESC, p.id DESC LIMIT ?",
                (timeline_id, int(limit)),
            )
        )
    except Exception:
        return ""
    if not found:
        return ""
    lines = [
        "Public social media in this timeline — what ordinary people are saying right now "
        "(chatter, not gospel: let it colour what characters say and assume, but do not "
        "quote it unless naturally fitting):"
    ]
    for p in found:
        word = {"instagram": "Instagram", "x": "X", "youtube": "YouTube"}.get(
            p.get("platform") or "", p.get("platform") or "social"
        )
        text = " ".join(
            (((p.get("title") or "") + " — " + (p.get("body") or "")) if p.get("title")
             else (p.get("body") or "")).split()
        )[:170]
        when = (p.get("when_at") or "").strip()
        stamp = f" ({when})" if when else ""
        lines.append(f"- [{word}] @{p.get('handle')}{stamp}: {text}")
    return "\n".join(lines)
