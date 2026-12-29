from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from cyberdrop_dl import _GIT_COMMIT_AT_BUILD_TIME, __app_name__, __version__, env
from cyberdrop_dl._version import is_dev_release
from cyberdrop_dl.utils import cache_first_call, fast_cache
from cyberdrop_dl.utils.dataclass import struct

__tracebackhide__ = True


logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).parent.parent
type CMDArg = str | Path
type CMD = Sequence[CMDArg]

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
    try:
        if not (REPO_ROOT / ".git").is_dir():
            return None

        return subprocess_call(("git", "rev-parse", "HEAD"), cwd=REPO_ROOT).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


@fast_cache
def which(program: CMDArg) -> str | None:
    return shutil.which(program)  # noqa: TID251


def subprocess_call(
    cmd: CMD,
    *,
    timeout: float = 1.0,
    cwd: os.PathLike[str] | None = None,
    expect_json: bool = False,
) -> SubprocessResult:
    exe = prepare_subprocess_exec(cmd)
    process = subprocess.run(  # noqa: TID251, UP022
        [exe.path, *exe.args],
        timeout=timeout,
        check=False,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
    )
    result = SubprocessResult(
        return_code=process.returncode,
        stdout=process.stdout.decode("utf-8", errors="ignore"),
        stderr=process.stderr.decode("utf-8", errors="ignore"),
        expect_json=expect_json,
    )
    log_subprocess_result(exe, result)
    return result


def _split_cmd(command: CMD) -> tuple[CMDArg, str, list[CMDArg]]:
    assert not isinstance(command, str), "A single string is not a valid CMD"
    program, *args = command

    path = which(program)
    if not path:
        raise ValueError(f"Unexpected program in command {command}")

    assert path
    return program, path, args


@struct
class SubprocessCMD:
    process_id: str
    name: CMDArg
    path: str
    args: list[CMDArg]


@struct
class SubprocessResult:
    return_code: int | None
    stdout: str
    stderr: str
    expect_json: bool = False

    @property
    def success(self) -> bool:
        return self.return_code == 0

    def __json__(self) -> dict[str, str | int | None]:
        stdout = self.stdout
        if self.expect_json:
            try:
                stdout = json.loads(self.stdout)
            except ValueError:
                pass

        return {
            "return_code": self.return_code,
            "stdout": stdout,
            "stderr": self.stderr,
        }

    def __str__(self) -> str:
        return str(self.__json__())


def prepare_subprocess_exec(cmd: CMD) -> SubprocessCMD:
    name, path, args = _split_cmd(cmd)
    process_id = str(uuid.uuid4())
    logger.debug("Running %s subprocess [id=%s]:\n%s", name, process_id, (path, *map(str, args)))
    return SubprocessCMD(process_id=process_id, name=name, path=path, args=args)


def log_subprocess_result(exe: SubprocessCMD, result: SubprocessResult) -> None:
    logger.debug("%s subprocess [id=%s] output:\n%s", exe.name, exe.process_id, result)


if __name__ == "__main__":
    print(git_head())  # noqa: T201
    print(get_info())  # noqa: T201
