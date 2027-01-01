"""Accounts and the install-wide settings that everyone shares.

Two tables in `control.db`, beside the account directories rather than inside any one
of them:

  * `account` — one row per login: the slug (which is also its directory name),
    an optional display name, a salted password hash, and an admin flag.
  * `shared` — the model, generation and backup settings. They describe the
    install's upstream (one model server, one image server), so they are set once
    and apply to every account; each account's own `setting` table still holds its
    display preferences.

The first boot of the multi-user code has no accounts at all. `bootstrap()` then
seeds one from the single-user install that came before it — the old APP_USER /
APP_PASSWORD — and moves the old `worlds.db` and `thumbs/` under that account, so an
existing install opens with its worlds intact under the same login.

Passwords are PBKDF2-HMAC-SHA256 with a per-user salt (stdlib only, no new
dependency). An account with an empty hash is a *passwordless* account: any
password is accepted for that name, which is the cheap shared-device case "users
that need a password get their own".
"""

import hashlib
import hmac
import logging
import os
import secrets
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import tenancy

log = logging.getLogger("uvicorn.error")

CONTROL_DB = tenancy.CONTROL_DB

TABLES = """
CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    display TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS shared (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""

ITERATIONS = 120_000


def connect():
    Path(CONTROL_DB).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CONTROL_DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def session():
    conn = connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


# ---------- passwords ----------


def hash_password(password):
    """A salted PBKDF2 hash, or '' for a passwordless account."""
    password = password or ""
    if not password:
        return ""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt}${dk.hex()}"


def check_password(stored, password):
    """True when `password` matches `stored`; a blank hash accepts anything."""
    if not (stored or "").strip():
        return True
    try:
        algo, iters, salt, hexdigest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", (password or "").encode("utf-8"), bytes.fromhex(salt), int(iters)
        )
        return hmac.compare_digest(dk.hex(), hexdigest)
    except (ValueError, TypeError):
        return False


# ---------- accounts ----------


def _public(row):
    """An account row without its hash, safe to hand a template."""
    out = dict(row or {})
    out["has_password"] = bool(out.get("password"))
    out.pop("password", None)
    return out


def list_accounts():
    try:
        with session() as conn:
            found = conn.execute("SELECT * FROM account ORDER BY is_admin DESC, name").fetchall()
    except sqlite3.Error:
        return []
    return [_public(r) for r in found]


def get(name):
    """One account row (hash included), by slugified name, or None."""
    slug_name = tenancy.slug(name)
    if not slug_name:
        return None
    try:
        with session() as conn:
            row = conn.execute("SELECT * FROM account WHERE name = ?", (slug_name,)).fetchone()
    except sqlite3.Error:
        return None
    return dict(row) if row else None


def current_public():
    """The signed-in account without its hash, or None."""
    row = get(tenancy.current()) if tenancy.current() else None
    return _public(row) if row else None


def is_admin(name=None):
    row = get(name if name is not None else tenancy.current())
    return bool(row and row.get("is_admin"))


def count():
    try:
        with session() as conn:
            return conn.execute("SELECT COUNT(*) FROM account").fetchone()[0]
    except sqlite3.Error:
        return 0


def verify(name, password):
    """The account row for a valid login, or None."""
    row = get(name)
    if not row:
        return None
    if not check_password(row.get("password"), password or ""):
        return None
    return row


def create(name, display="", password="", admin=False):
    """Add an account and give it an empty database of its own."""
    slug_name = tenancy.slug(name)
    if not tenancy.valid_name(slug_name):
        raise ValueError(
            "A user name is 1-32 letters, digits, dots, dashes or underscores, starting "
            "with a letter or digit."
        )
    if get(slug_name):
        raise ValueError("That user already exists.")
    with session() as conn:
        conn.execute(
            "INSERT INTO account (name, display, password, is_admin) VALUES (?, ?, ?, ?)",
            (slug_name, (display or slug_name).strip()[:60], hash_password(password),
             1 if admin else 0),
        )
    # A fresh account starts with an initialized (empty) database and a thumb directory,
    # so the first request it serves does not have to create either.
    token = tenancy.activate(slug_name)
    try:
        from . import db
        db.init_db()
        tenancy.thumb_dir(slug_name).mkdir(parents=True, exist_ok=True)
    finally:
        tenancy.reset(token)
    log.info("account created: %s%s", slug_name, " (admin)" if admin else "")
    return slug_name


def set_password(name, password):
    slug_name = tenancy.slug(name)
    with session() as conn:
        conn.execute(
            "UPDATE account SET password = ? WHERE name = ?",
            (hash_password(password), slug_name),
        )


def set_display(name, display):
    with session() as conn:
        conn.execute(
            "UPDATE account SET display = ? WHERE name = ?",
            (display.strip()[:60], tenancy.slug(name)),
        )


def set_admin(name, admin):
    with session() as conn:
        conn.execute(
            "UPDATE account SET is_admin = ? WHERE name = ?",
            (1 if admin else 0, tenancy.slug(name)),
        )


def remove(name):
    """Delete the account row. Its database stays on disk under users/<name>/."""
    with session() as conn:
        conn.execute("DELETE FROM account WHERE name = ?", (tenancy.slug(name),))
    log.info("account removed: %s (data kept)", tenancy.slug(name))


def admins():
    return [a for a in list_accounts() if a.get("is_admin")]


# ---------- shared settings ----------


def shared_rows():
    try:
        with session() as conn:
            return {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM shared")
                if (r["value"] or "") != ""
            }
    except sqlite3.Error:
        return {}


def save_shared(values):
    """Write the given key/value pairs; a blank value deletes the override."""
    if not values:
        return
    with session() as conn:
        for key, value in values.items():
            if value:
                conn.execute(
                    "INSERT INTO shared (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
            else:
                conn.execute("DELETE FROM shared WHERE key = ?", (key,))


def clear_shared():
    with session() as conn:
        return conn.execute("DELETE FROM shared").rowcount


# ---------- first boot: adopt the single-user install ----------


def _legacy_settings():
    """APP_USER / APP_PASSWORD as the old install had them, from its database then env."""
    found = {}
    legacy = Path(tenancy.LEGACY_DB)
    if legacy.is_file():
        try:
            conn = sqlite3.connect(str(legacy))
            for key, value in conn.execute("SELECT key, value FROM setting"):
                if (value or "").strip():
                    found[key] = value.strip()
            conn.close()
        except sqlite3.Error:
            log.warning("could not read the old database's settings during migration")
    name = found.get("APP_USER") or os.environ.get("APP_USER") or "admin"
    password = found.get("APP_PASSWORD") or os.environ.get("APP_PASSWORD") or "changeme"
    return tenancy.slug(name) or "admin", password, found


def bootstrap():
    """Create the control store on first boot and adopt the single-user install.

    Idempotent: once an account exists this only makes sure the tables are there.
    """
    Path(CONTROL_DB).parent.mkdir(parents=True, exist_ok=True)
    with session() as conn:
        conn.executescript(TABLES)
        if conn.execute("SELECT COUNT(*) FROM account").fetchone()[0]:
            return

        name, password, legacy = _legacy_settings()
        if not tenancy.valid_name(name):
            name = "admin"
        conn.execute(
            "INSERT INTO account (name, display, password, is_admin) VALUES (?, ?, ?, 1)",
            (name, name, hash_password(password)),
        )
        log.info("bootstrap: created first account %r from the single-user install", name)

        # Move the old database and pictures under that account. `shutil.move` across a
        # rename on the same volume is cheap; a directory that already has a user database
        # is left alone (a restart after a partial migration must not clobber it).
        target_dir = tenancy.dir_for(name)
        target_dir.mkdir(parents=True, exist_ok=True)
        legacy_db = Path(tenancy.LEGACY_DB)
        user_db = tenancy.db_path(name)
        if legacy_db.is_file() and not user_db.exists():
            shutil.move(str(legacy_db), str(user_db))
            log.info("bootstrap: moved %s -> %s", legacy_db, user_db)
            for side in ("-wal", "-shm"):
                extra = Path(str(legacy_db) + side)
                if extra.exists():
                    extra.unlink()
        legacy_thumbs = Path(tenancy.LEGACY_THUMBS)
        user_thumbs = tenancy.thumb_dir(name)
        if legacy_thumbs.is_dir() and not user_thumbs.exists():
            shutil.move(str(legacy_thumbs), str(user_thumbs))
            log.info("bootstrap: moved %s -> %s", legacy_thumbs, user_thumbs)

        # Split the old settings table: the install-wide keys move to the control store,
        # the display ones stay behind in the user's own database.
        from . import settings
        shared = {
            key: value for key, value in legacy.items()
            if key in settings.SPEC and key not in settings.USER_KEYS
        }
        if shared:
            for key, value in shared.items():
                conn.execute(
                    "INSERT INTO shared (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
            log.info("bootstrap: moved %d shared setting(s) into the control store", len(shared))

    if legacy and user_db.exists():
        try:
            conn = sqlite3.connect(str(user_db))
            with conn:
                for key in shared:
                    conn.execute("DELETE FROM setting WHERE key = ?", (key,))
                for key in ("APP_USER", "APP_PASSWORD"):
                    conn.execute("DELETE FROM setting WHERE key = ?", (key,))
            conn.close()
        except sqlite3.Error:
            log.warning("could not tidy the migrated user database's settings table")

    # The account's database is either the moved one or a fresh empty one.
    token = tenancy.activate(name)
    try:
        from . import db
        db.init_db()
        user_thumbs.mkdir(parents=True, exist_ok=True)
    finally:
        tenancy.reset(token)
    return name
