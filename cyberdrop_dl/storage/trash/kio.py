# Original license: BSD-3-Clause, see cyberdrop_dl/storage/trash/LICENSE
# Copyright 2026 Hardcoded Software (http://www.hardcoded.net)
# Adapted from https://github.com/glubsy/send2trash/blob/712b19285aed17b33b72797dcb43c6edc244411e/send2trash/plat_kio.py

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from cyberdrop_dl.utils import cache_first_call


@cache_first_call
def _client() -> str | None:
    for name in ("kioclient6", "kioclient5", "kioclient"):
        if cmd := shutil.which(name):
            return cmd


def _is_kde() -> bool:
    if os.environ.get("KDE_FULL_SESSION", "").lower() == "true":
        return True

    for name in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION"):
        value = os.environ.get(name, "").lower()
        if value and ("kde" in value or "plasma" in value):
            return True
    return False


def is_available() -> bool:
    if not _is_kde():
        return False

    client = _client()
    if not client:
        return False

    try:
        subprocess.check_call(
            [client, "stat", "trash:/"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return False
    return True


def send_2_trash(path: os.PathLike[str] | str) -> None:
    uri = Path(path).resolve(strict=True).as_uri()
    client = _client()
    assert client
    result = subprocess.run(
        (client, "move", uri, "trash:/"),
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return

    message = (result.stderr or result.stdout or "").strip()
    if not message:
        message = f"{client} exited with status {result.returncode}"
    raise OSError(message)
