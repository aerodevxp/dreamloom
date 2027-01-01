"""Which account's files a request is working on.

Dreamloom used to serve one person out of one SQLite file at the top of the data directory.
It serves several now: each account owns a directory of its own under ``users/<name>/``
holding its database and its thumbnails, and a control store beside them holds the accounts
themselves plus the handful of settings an install shares.

The active account is a ContextVar rather than an argument threaded through every function,
because the database path is read in a hundred places — ``db.session()`` above all — and none
of them is about tenancy in the slightest. The auth middleware sets it once per request; a
background job is spawned with a copy of the context, so a turn keeps writing to the account
that asked for it long after the request that queued it has returned.

A ContextVar that is unset means the *default* path — the single-user layout — which is what
`users.bootstrap()` migrates away from on first boot. Nothing in a request should ever see it
unset, but a maintenance script run by hand can still point at the old file.
"""

import contextvars
import os
import re
from pathlib import Path

DB_PATH = os.environ.get("DB_PATH", "data/worlds.db")

# The data directory is wherever the mounted volume put the database.
DATA_DIR = Path(DB_PATH).parent

# Accounts, one directory each. The name doubles as a directory name, so it is restricted to
# what every filesystem agrees about and no more.
USERS_DIR = DATA_DIR / "users"

# The account list and the settings everyone shares. Not inside any account's database: a
# backup of one person's worlds must not carry the other accounts' password hashes.
CONTROL_DB = DATA_DIR / "control.db"

# The single-user layout, before accounts. `users.bootstrap()` moves both of these under the
# first account on the first boot of the multi-user code, and never creates them again.
LEGACY_DB = DATA_DIR / "worlds.db"
LEGACY_THUMBS = DATA_DIR / "thumbs"

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")

_active = contextvars.ContextVar("dreamloom_user", default=None)


def slug(name):
    """The directory an account lives in. Case is the only normalisation."""
    return (name or "").strip().lower()


def valid_name(name):
    return bool(NAME_RE.fullmatch((name or "").strip()))


def current():
    """The account slug serving this request, or None for the default path."""
    return _active.get()


def activate(slug_name):
    """Switch the whole task to one account. Returns a token for `reset`."""
    return _active.set(slug_name)


def reset(token):
    _active.reset(token)


def dir_for(slug_name):
    return USERS_DIR / (slug_name or "")


def db_path(slug_name=None):
    """The SQLite file for an account (defaulting to the one serving this request)."""
    who = current() if slug_name is None else slug_name
    if not who:
        return LEGACY_DB
    return dir_for(who) / "worlds.db"


def thumb_dir(slug_name=None):
    """Where that account's image files live, beside its database."""
    who = current() if slug_name is None else slug_name
    if not who:
        return LEGACY_THUMBS
    return dir_for(who) / "thumbs"
