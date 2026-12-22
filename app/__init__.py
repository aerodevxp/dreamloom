"""App identity, shown next to the brand so it is obvious which build is on
screen: the short git hash when one is findable, otherwise the newest
source-file timestamp, which also works inside the container where the code
arrives by volume mount and there is no .git."""

import datetime
import pathlib
import subprocess

VERSION = "0.4.0"


def _git_hash():
    try:
        root = pathlib.Path(__file__).resolve().parent.parent
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3, check=True,
        ).stdout.strip()
        return out or None
    except Exception:
        return None


def _newest_stamp():
    try:
        here = pathlib.Path(__file__).resolve().parent
        newest = max(here.rglob("*.py"), key=lambda p: p.stat().st_mtime)
        stamp = datetime.datetime.fromtimestamp(newest.stat().st_mtime)
        return stamp.strftime("%Y%m%d-%H%M")
    except Exception:
        return "unknown"


def _build_version():
    h = _git_hash()
    if h:
        return "v%s (%s)" % (VERSION, h)
    return "v%s (%s)" % (VERSION, _newest_stamp())


APP_VERSION = _build_version()
