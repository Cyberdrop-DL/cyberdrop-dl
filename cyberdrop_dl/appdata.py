from __future__ import annotations

import dataclasses
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, final

from cyberdrop_dl import __app_name__, env, xdg
from cyberdrop_dl.constants import MODE_755
from cyberdrop_dl.utils import cache_first_call

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)


@cache_first_call
def _windows_appdata() -> Path:
    # Detect the real path when running in sandboxed interpreter (ex: UWP Python)
    # https://github.com/Cyberdrop-DL/cyberdrop-dl/issues/1700#issuecomment-4317561031
    # https://learn.microsoft.com/en-us/windows/msix/desktop/flexible-virtualization#default-msix-behavior

    appdata = Path(os.environ["APPDATA"]) / __app_name__
    appdata.mkdir(mode=MODE_755, parents=True, exist_ok=True)
    anchor = appdata / "cdl.anchor"
    anchor.touch()
    try:
        _win_appdata = anchor.resolve(strict=True).parent
    finally:
        anchor.unlink(missing_ok=True)

    if appdata != _win_appdata:
        logger.warning("Windows virtualized path detected at '%s'. Real destination: '%s'", appdata, _win_appdata)
    try:
        _win_appdata.rmdir()
    except OSError:
        pass
    return _win_appdata


def _resolve(path: Path) -> Path:
    return path.expanduser().resolve().absolute()


@cache_first_call
def default_app_dirs() -> AppDirs:
    app_dirs = _default_app_dir()
    logs_folder = "Logs" if os.name == "nt" else "logs"
    object.__setattr__(app_dirs, "logs", app_dirs.logs / logs_folder)
    return app_dirs


def default() -> AppData:
    return AppData.from_dirs(default_app_dirs())


@final
@dataclasses.dataclass(slots=True, frozen=True, kw_only=True)
class AppDirs:
    cache: Path
    config: Path
    data: Path
    logs: Path

    @staticmethod
    def from_path(path: Path) -> AppDirs:
        return AppDirs(
            cache=path,
            config=path,
            data=path,
            logs=path,
        )

    @staticmethod
    def default() -> AppDirs:
        # TODO: remove this in v11
        return default_app_dirs()

    def __iter__(self) -> Iterator[tuple[str, Path]]:
        for field in dataclasses.fields(self):
            yield field.name, getattr(self, field.name)

    def __json__(self) -> dict[str, str]:
        return {k: str(v) for k, v in self}


def _default_app_dir() -> AppDirs:
    if "pytest" in sys.modules:
        import atexit
        import tempfile

        temp = tempfile.TemporaryDirectory(prefix="cdl_", delete=True, ignore_cleanup_errors=True)
        atexit.register(temp.cleanup)
        return AppDirs.from_path(Path(temp.name))

    if env.APPDATA_FOLDER:
        return AppDirs.from_path(_resolve(Path(env.APPDATA_FOLDER)))

    if os.name == "nt":
        return AppDirs.from_path(_windows_appdata())

    return AppDirs(
        cache=_resolve(xdg.CACHE_HOME) / __app_name__,
        config=_resolve(xdg.CONFIG_HOME) / __app_name__,
        data=_resolve(xdg.DATA_HOME) / __app_name__,
        logs=_resolve(xdg.STATE_HOME) / __app_name__,
    )


@final
@dataclasses.dataclass(slots=True, frozen=True, kw_only=True)
class AppData:
    config_file: Path
    cache_file: Path
    db_file: Path
    logs_folder: Path

    __iter__ = AppDirs.__iter__
    __json__ = AppDirs.__json__

    @staticmethod
    def create(
        *,
        config_file: Path | None = None,
        cache_file: Path | None = None,
        db_file: Path | None = None,
    ) -> AppData:
        default = AppData.default()

        def resolve(path: Path | None) -> Path | None:
            return _resolve(path) if path else None

        return AppData(
            config_file=resolve(config_file) or default.config_file,
            cache_file=resolve(cache_file) or default.cache_file,
            db_file=resolve(db_file) or default.db_file,
            logs_folder=default.logs_folder,
        )

    @staticmethod
    def default() -> AppData:
        # TODO: remove this in v11
        return default()

    @staticmethod
    def from_dirs(app_dirs: AppDirs) -> AppData:
        return AppData(
            config_file=app_dirs.config / "config.yaml",
            cache_file=app_dirs.cache / "cache.json",
            db_file=app_dirs.data / "cyberdrop.db",
            logs_folder=app_dirs.logs,
        )

    def mkdirs(self) -> None:
        for folder in {
            self.config_file.parent,
            self.cache_file.parent,
            self.db_file.parent,
            self.logs_folder,
        }:
            folder.mkdir(mode=MODE_755, parents=True, exist_ok=True)


if __name__ == "__main__":
    print(default_app_dirs().__json__())  # noqa: T201
