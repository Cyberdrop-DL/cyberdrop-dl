# https://specifications.freedesktop.org/basedir/0.8/

from __future__ import annotations

import os
from pathlib import Path

from cyberdrop_dl import system


def _expand(path: str) -> Path:
    return Path(path).expanduser()


def _get_env(name: str, default: str) -> Path:
    if env_val := os.environ.get(name):
        path = _expand(env_val)
        if path.is_absolute():
            return path.resolve()

    return _expand(default).resolve()


def _get_env_dirs(name: str, *defaults: str) -> tuple[Path, ...]:
    env_value = os.environ.get(name)
    paths = env_value.split(os.pathsep) if env_value else defaults
    return tuple(path.resolve() for path in map(_expand, paths) if path.is_absolute())


CACHE_HOME: Path = _get_env("XDG_CACHE_HOME", "~/.cache")
CONFIG_HOME: Path = _get_env("XDG_CONFIG_HOME", "~/.config")
DATA_HOME: Path = _get_env("XDG_DATA_HOME", "~/.local/share")
STATE_HOME: Path = _get_env("XDG_STATE_HOME", "~/.local/state")

CONFIG_DIRS: tuple[Path, ...] = _get_env_dirs("XDG_CONFIG_DIRS", "/etc/xdg")
DATA_DIRS: tuple[Path, ...] = _get_env_dirs("XDG_DATA_DIRS", "/usr/local/share/", "/usr/share/")


def set_default(app: str, mimetype: str) -> bool:
    try:
        return system.subprocess_call(["xdg-mime", "default", app, mimetype]).success
    except Exception:  # noqa: BLE001
        return False


def query_default(mimetype: str) -> str:
    cmd = "xdg-mime", "query", "default", mimetype
    return system.subprocess_call(cmd).stdout.strip()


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


if __name__ == "__main__":
    xdg_vars = {name: value for name, value in globals().items() if not name.startswith("_") and name == name.upper()}
    print(*xdg_vars.items(), sep="\n")  # noqa: T201
