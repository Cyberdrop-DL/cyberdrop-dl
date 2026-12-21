# Original license: BSD-3-Clause, see cyberdrop_dl/storage/trash/LICENSE
# Copyright 2017 Virgil Dupras
# Adapted from https://github.com/arsenetar/send2trash/blob/a0b16254fdb56d3df7363f52ea47f345e7a25ebd/send2trash/plat_other.py
# https://specifications.freedesktop.org/trash/1.0/

from __future__ import annotations

import datetime as dt
import errno
import logging
import os
import shutil
import stat
import urllib.parse
from pathlib import Path

from cyberdrop_dl import xdg
from cyberdrop_dl.utils import cache_first_call

logger = logging.getLogger(__name__)

UID = str(os.getuid())
HOME_TRASH = xdg.DATA_HOME / "Trash"
TRASH_INFO_SUFFIX = ".trashinfo"
TRASH_INFO_TEMPL = """[Trash Info]
Path={path}
DeletionDate={deleted}
"""


def _trash_info(src: Path, topdir: Path | None) -> str:
    src = src.resolve(strict=True)
    if topdir is not None:
        try:
            src = src.relative_to(topdir)
        except ValueError:
            pass

    return TRASH_INFO_TEMPL.format(
        path=urllib.parse.quote_from_bytes(os.fsencode(str(src))),
        deleted=dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),  # noqa: DTZ005
    )


def get_dev(path: Path) -> int:
    if not (path.is_dir() and not path.is_symlink()):
        path = path.parent
    return os.lstat(path).st_dev


def is_mount(path: Path) -> bool:
    return path.is_mount()


@cache_first_call
def home_trash_dev() -> int:
    return get_dev(HOME_TRASH.resolve(strict=True))


def _send_2_trash(src: Path, trash_dir: Path, topdir: Path | None = None, *, cross_dev: bool = False) -> None:
    files_path = trash_dir / "files"
    info_path = trash_dir / "info"
    dest_name = src.name
    unique_id = 0

    while True:
        dest_file_path = files_path / dest_name
        dest_info_path = info_path / (dest_name + TRASH_INFO_SUFFIX)
        if not (dest_file_path.exists() or dest_info_path.exists()):
            break

        unique_id += 1
        dest_name = f"{src.stem}_{unique_id}{src.suffix}"

    files_path.mkdir(0o700, exist_ok=True)
    info_path.mkdir(0o700, exist_ok=True)
    dest_info_path.write_text(_trash_info(src, topdir))
    try:
        if cross_dev:
            shutil.move(src, dest_file_path)
        else:
            src.rename(dest_file_path)
    except OSError:
        try:
            dest_info_path.unlink()
        except OSError:
            pass
        raise


def find_mount_point(path: Path) -> Path:
    path = path.resolve(strict=True)
    while not (is_mount(path) and path.is_dir()):
        parent = path.parent
        if path == parent:
            break
        path = parent
    return path


def _global_trash_dir(topdir: Path) -> Path | None:
    trash_dir = topdir / ".Trash"
    if not trash_dir.is_dir() or trash_dir.is_symlink():
        return None

    mode = os.lstat(trash_dir).st_mode
    if not mode & stat.S_ISVTX:
        return None

    trash_dir = trash_dir / UID
    try:
        trash_dir.mkdir(0o700, exist_ok=True)
    except OSError:
        return None
    else:
        return trash_dir


def _user_trash_dir(mount: Path) -> Path:
    trash_dir = mount / f".Trash-{UID}"
    trash_dir.mkdir(0o700, exist_ok=True)
    return trash_dir


def send_to_trash(path: os.PathLike[str] | str) -> None:
    path = Path(path).resolve(strict=True)
    if not os.access(path.parent, os.W_OK | os.X_OK):
        raise OSError(errno.EACCES, f"Permission denied: {path}")

    path_dev = get_dev(path)
    trash_dev = home_trash_dev()
    if path_dev == trash_dev:
        topdir = xdg.DATA_HOME
        trash_dir = HOME_TRASH
    else:
        topdir = find_mount_point(path)
        trash_dir = _global_trash_dir(topdir) or _user_trash_dir(topdir)
        trash_dev = get_dev(trash_dir)
    try:
        _send_2_trash(path, trash_dir, topdir)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise

        logger.warning("Unable to find mount trash dir for '%s', falling back to $XDG_DATA_HOME/Trash (slow)", path)
        _send_2_trash(path, HOME_TRASH, xdg.DATA_HOME, cross_dev=True)
