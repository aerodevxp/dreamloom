"""Scheduled SQLite backups beside the account databases.

Dreamloom serves several accounts, each with its own database under `users/<name>/`. Every
one of those is the one thing in the app that cannot be rebuilt: worlds, casts, histories.
So they are copied on their own out of band, into a `backups/` directory at the top of the
data volume (so a copy survives a rebuild the same way the accounts do), using SQLite's own
online backup API — which is safe while the app is writing, unlike copying the file.

Naming is `worlds-<account>-YYYYmmdd-HHMMSS.db` in UTC. Old copies past the retention window
are pruned after each run, so the directory does not grow without limit.
"""

import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import tenancy

log = logging.getLogger("uvicorn.error")

PREFIX = "worlds-"
SUFFIX = ".db"


def _backup_dir():
    return Path(tenancy.DATA_DIR) / "backups"


def directory():
    """The folder every account's copies live in, for the settings page."""
    return _backup_dir()


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def path_for(slug_name, stamp=None):
    return _backup_dir() / (PREFIX + (slug_name or "") + "-" + (stamp or _stamp()) + SUFFIX)


def list_backups(slug_name=None):
    """Newest first. (name, path, size, mtime). Optionally only one account's copies."""
    folder = _backup_dir()
    if not folder.is_dir():
        return []
    pattern = PREFIX + ((slug_name + "-") if slug_name else "") + "*" + SUFFIX
    found = []
    for p in sorted(folder.glob(pattern), reverse=True):
        try:
            st = p.stat()
            found.append((p.name, p, st.st_size, st.st_mtime))
        except OSError:
            continue
    return found


def _accounts():
    """Every account slug with a database to back up."""
    found = []
    users = Path(tenancy.USERS_DIR)
    if users.is_dir():
        for d in sorted(users.iterdir()):
            if d.is_dir() and (d / "worlds.db").is_file():
                found.append(d.name)
    if not found and Path(tenancy.LEGACY_DB).is_file():
        found.append("")
    return found


def _copy_one(slug_name, keep_days):
    """Copy one account's database and prune that account's stale copies."""
    folder = _backup_dir()
    folder.mkdir(parents=True, exist_ok=True)
    src_path = tenancy.db_path(slug_name)
    target = path_for(slug_name)
    if target.exists():
        target = target.with_name(target.stem + "-" + str(int(datetime.now().timestamp())) + SUFFIX)

    src = sqlite3.connect(str(src_path), timeout=30)
    dest = sqlite3.connect(str(target))
    try:
        with dest:
            src.backup(dest)
    finally:
        dest.close()
        src.close()

    log.info("database backed up to %s", target)

    k = int(keep_days or 0)
    if k > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=k)
        for _name, path, _size, mtime in list_backups(slug_name):
            try:
                when = datetime.fromtimestamp(mtime, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                continue
            if when < cutoff:
                try:
                    path.unlink()
                    log.info("pruned old backup %s", path.name)
                except OSError:
                    log.warning("could not prune %s", path)
    return target


def _newest_mtime(slug_name):
    """The mtime of that account's newest backup, or 0.0 when it has none."""
    newest = 0.0
    for _name, _path, _size, mtime in list_backups(slug_name):
        newest = max(newest, float(mtime or 0))
    return newest


def due(interval_hours, now=None):
    """Accounts whose newest backup is older than `interval_hours`, or which have none.

    Due is judged per account rather than from the newest file anywhere in the folder:
    backups are written per account (`worlds-<account>-…`), so one account's fresh copy — or
    a manual "Backup now" — must not suppress every other account's scheduled backup. The
    legacy single-user backup carries no account slug and is judged the same way.
    """
    now = time.time() if now is None else float(now)
    cutoff = now - max(0.0, float(interval_hours or 0)) * 3600
    out = []
    for one in _accounts():
        newest = _newest_mtime(one)
        if not newest or newest <= cutoff:
            out.append(one)
    return out


def run(keep_days=14, slug=None):
    """Take a backup now and prune anything older than `keep_days`.

    With `slug` set, copies just that account. Without it, copies every account with a
database — which is what the scheduler and the "Backup now" button both want. Returns
the list of paths written. Raises only when a copy itself cannot be made — pruning a stale
file is best-effort and never turns a successful backup into a failure.
    """
    slugs = [slug] if slug is not None else _accounts()
    written = []
    for one in slugs:
        written.append(_copy_one(one, keep_days))
    return written
