from __future__ import annotations

import logging
import os
import platform
import sys
from pathlib import Path

from cyberdrop_dl import _GIT_COMMIT_AT_BUILD_TIME, __app_name__, __version__, env
from cyberdrop_dl._version import is_dev_release
from cyberdrop_dl.utils import cache_first_call

__tracebackhide__ = True


logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).parent.parent


if sys.version_info < (3, 13):

    def is_gil_enabled() -> bool:
        return True


else:

    def is_gil_enabled() -> bool:
        return sys._is_gil_enabled()


if os.name == "nt":
    ADMIN_ERROR = "This process should NOT be run as administrator"
    ADMIN_NAME = "admin"

    def is_running_as_admin() -> bool:
        import ctypes

        try:
            return ctypes.windll.shell32.IsUserAnAdmin() != 0
        except Exception:  # noqa: BLE001
            return False
else:
    ADMIN_ERROR = "This process should NOT be run with 'sudo'"  # pyright: ignore[reportConstantRedefinition]
    ADMIN_NAME = "superuser"  # pyright: ignore[reportConstantRedefinition]

    def is_running_as_admin() -> bool:
        return os.geteuid() == 0


def ensure_not_running_as_admin() -> None:
    if not env.CI and is_running_as_admin():
        logger.warning(ADMIN_ERROR)


def pretty_name() -> str:
    system = platform.system()

    if system == "Linux":
        try:
            return platform.freedesktop_os_release()["PRETTY_NAME"]
        except OSError:
            pass

    if system == "Android" and sys.version_info >= (3, 13):
        ver = platform.android_ver()
        os_name = f"{system} {ver.release} "
        for component in (ver.manufacturer, ver.model, ver.device):
            if component:
                os_name += f"({component})"
        return os_name.strip()

    default = platform.platform(aliased=True, terse=True).replace("-", " ")
    if system == "Windows" and (edition := platform.win32_edition()):
        return f"{default} {edition}"
    return default


def get_info() -> dict[str, str | bool | None]:
    import sqlite3
    import ssl

    import certifi
    import wassima

    system_info = (
        {
            "prefix": sys.prefix,
            "executable": sys.executable,
            "running as": ADMIN_NAME if is_running_as_admin() else "user",
            "GIL enabled": is_gil_enabled(),
            "GIT HEAD": _git_head(),
            "GIT HEAD (wheel)": _GIT_COMMIT_AT_BUILD_TIME,
        }
        | platform.uname()._asdict()
        | {
            "architecture": str(platform.architecture()),
            "python": f"{platform.python_version()} {platform.python_implementation()}",
            "common_name": pretty_name(),
            "sqlite": sqlite3.sqlite_version,
            "certifi": certifi.__version__,
            "wassima": wassima.__version__,
            "openSSL": ssl.OPENSSL_VERSION,
        }
    )
    _ = system_info.pop("node", None)
    return system_info


def app_version_header() -> str:
    version = f"{__app_name__} [blue]v{__version__}[/blue]"
    if (is_dev_release(__version__) or env.DEBUG_MODE) and (head := git_head(short=True)):
        version += f" ([blue]{head}[/blue])"
    return version


def git_head(*, short: bool = False) -> str | None:
    head = _git_head() or _GIT_COMMIT_AT_BUILD_TIME
    if head and short:
        return head[:8]
    return head


@cache_first_call
def _git_head() -> str | None:
    if not (REPO_ROOT / ".git").is_dir():
        return None

    import subprocess

    try:
        return subprocess.run(
            ("git", "rev-parse", "HEAD"),
            capture_output=True,
            cwd=REPO_ROOT,
            timeout=0.5,
            text=True,
            check=True,
        ).stdout.strip()

    except (OSError, subprocess.SubprocessError, TimeoutError):
        pass
    return None


if __name__ == "__main__":
    print(git_head())  # noqa: T201
    print(get_info())  # noqa: T201
