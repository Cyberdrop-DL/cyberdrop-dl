# https://specifications.freedesktop.org/basedir/0.8/

from __future__ import annotations

import os
import posixpath
import subprocess
from pathlib import Path


def _expand(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).expanduser().resolve()


def _dirs(name: str, *defaults: str) -> tuple[Path, ...]:
    try:
        paths = os.environ[name].split(os.pathsep)
    except KeyError:
        paths = defaults

    return tuple(Path(path) for path in paths if posixpath.isabs(path))


CACHE_HOME: Path = _expand("XDG_CACHE_HOME", "~/.cache")
CONFIG_HOME: Path = _expand("XDG_CONFIG_HOME", "~/.config")
DATA_HOME: Path = _expand("XDG_DATA_HOME", "~/.local/share")
STATE_HOME: Path = _expand("XDG_STATE_HOME", "~/.local/state")

CONFIG_DIRS: tuple[Path, ...] = _dirs("XDG_CONFIG_DIRS", "/etc/xdg")
DATA_DIRS: tuple[Path, ...] = _dirs("XDG_DATA_DIRS", "/usr/local/share/", "/usr/share/")


def set_default(app: str, mimetype: str) -> bool:
    return subprocess.call(["xdg-mime", "default", app, mimetype]) == 0


def query_default(mimetype: str) -> str:
    cmd = "xdg-mime", "query", "default", mimetype
    process = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return process.stdout.strip()


def set_default_if_none(mimetype: str, *, fallback_mimetype: str = "text/plain") -> bool:
    """
    Ensures `mimetype` has a default XDG app, falling back to whatever app is currently set for 'fallback_mimetype'

    Returns `True` if a default app is now associated, `False` if setting the default failed
    """

    if query_default(mimetype):
        return True

    fallback_app = query_default(fallback_mimetype)
    if not fallback_app:
        return False

    return set_default(fallback_app, mimetype)
