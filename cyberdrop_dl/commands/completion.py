from __future__ import annotations

import dataclasses
import functools
import logging
import os
import sys
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING, Annotated, Literal

from cyclopts import App
from cyclopts.exceptions import CommandCollisionError
from cyclopts.parameter import Parameter

from cyberdrop_dl import __version_patched__, xdg
from cyberdrop_dl.appdata import _appname as prog_name

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = logging.getLogger(__name__)

_POSSIBLE_APP_NAMES = {"cyberdrop", "cyberdrop-dl"}
if __version_patched__:
    _POSSIBLE_APP_NAMES.add("cyberdrop-dl-patched")

type SupportedShell = Annotated[
    Literal["zsh", "bash", "fish", "powershell"] | None,
    Parameter(
        help="Shell type for completion. If not specified, attempts to auto-detect current shell",
    ),
]


def _cli_app_name() -> str:
    name = Path(sys.argv[0]).stem
    if name in _POSSIBLE_APP_NAMES:
        return name
    return prog_name


def _help(text: str) -> Parameter:
    return Parameter(help=dedent(text).strip())


def _powershell_profile() -> Path:
    "Current user's all-hosts profile (`$PROFILE.CurrentUserAllHosts`)"
    from cyclopts.completion.install import powershell_profile

    profile = powershell_profile()
    if os.name != "nt":
        try:
            rel_profile = profile.relative_to(Path.home() / ".config")
        except ValueError:
            pass
        else:
            profile = xdg.CONFIG_HOME / rel_profile

    return profile


def _powershell_quote(text: str) -> str:
    from cyclopts.completion.powershell import _ps_string

    return _ps_string(text)


def _oh_my_zsh_completions_dir() -> Path | None:
    from cyclopts.completion.install import _detect_omz_completions_dir

    return _detect_omz_completions_dir()


def _get_default_completion_path(name: str, shell: SupportedShell) -> Path:
    # custom cause cyclopts does not take into account XDG
    filename = name
    match shell:
        case "zsh":
            folder: Path = _oh_my_zsh_completions_dir() or Path.home() / ".zsh" / "completions"
            filename = f"_{name}"
        case "bash":
            folder = xdg.DATA_HOME / "bash-completion" / "completions"
        case "fish":
            folder = xdg.CONFIG_HOME / "fish" / "completions"
            filename = f"{name}.fish"
        case "powershell":
            folder = _powershell_profile().parent / "Completions"
            filename = f"{name}.ps1"

        case _:
            raise ValueError(f"Unsupported shell: {shell}")

    folder.mkdir(parents=True, exist_ok=True)
    return folder / filename


@dataclasses.dataclass(slots=True, frozen=True, order=True, kw_only=True)
class _RCFileTarget:
    shell: Literal["bash", "zsh", "powershell"]
    prog_name: str
    file: Path
    cmd: str
    comment: str
    script_path: Path


def _add_to_rc_file(target: _RCFileTarget) -> bool:
    """Add completion configuration to shell's RC file.

    For bash, adds a source line to load the completion script.
    For zsh, adds the completion directory to fpath so compinit can find it.
    For PowerShell, adds a dot-source line to the current user's all-hosts profile.
    """

    shell = target.shell
    rc_file = target.file.resolve()
    # Windows PowerShell 5.1 reads a BOM-less profile as ANSI.
    content, encoding = _read_rc_file(
        rc_file,
        default_encoding="utf-8-sig" if shell == "powershell" else "utf-8",
    )
    if shell == "zsh" and str(target.script_path.parent) in content and "fpath=" in content:
        return False

    if target.cmd in content:
        return False

    if shell == "zsh":
        # Prepend to ensure fpath is set before any compinit call
        content = f"{target.comment}\n{target.cmd}\n{content}"
    else:
        if content and not content.endswith("\n"):
            content += "\n"
        content += f"{target.comment}\n{target.cmd}\n"

    _write_rc_file(rc_file, content, encoding=encoding)
    return True


def _read_rc_file(path: Path, *, default_encoding: str) -> tuple[str, str]:
    from cyclopts.completion.install import _read_text

    return _read_text(path, default_encoding)


def _write_rc_file(path: Path, content: str, *, encoding: str) -> None:
    from cyclopts.completion.install import _codec_errors

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode(encoding, errors=_codec_errors(encoding)))


def _prepare_rc_file_install(
    script_path: Path, name: str, shell: Literal["bash", "zsh", "powershell"]
) -> _RCFileTarget | None:

    name = name.replace("\r", " ").replace("\n", " ")

    match shell:
        case "bash":
            return _RCFileTarget(
                shell=shell,
                prog_name=name,
                file=Path.home() / ".bashrc",
                cmd=f'[ -f "{script_path}" ] && . "{script_path}"',
                comment=f"# Load {name} completion",
                script_path=script_path,
            )

        case "zsh":
            if _oh_my_zsh_completions_dir():
                return None

            return _RCFileTarget(
                shell=shell,
                prog_name=name,
                file=Path.home() / ".zshrc",
                cmd=f"fpath=({script_path.parent} $fpath)",
                comment=f"# {name} completions",
                script_path=script_path,
            )

        case "powershell":
            # Windows PowerShell 5.1 reads a BOM-less profile as ANSI, so keep the line ASCII.
            quoted = _powershell_quote(str(script_path))
            return _RCFileTarget(
                shell=shell,
                prog_name=name,
                file=_powershell_profile(),
                cmd=f"if (Test-Path -LiteralPath {quoted}) {{ . {quoted} }}",
                comment=f"# Load {name} completion",
                script_path=script_path,
            )

        case _:
            raise NotImplementedError


def _custom_script_names(shell: SupportedShell, suffix: str) -> Iterable[tuple[str, str]]:
    for pkg_name in sorted(_POSSIBLE_APP_NAMES):
        filename = pkg_name + suffix
        if shell == "zsh":
            filename = "_" + filename
        yield pkg_name, filename


@dataclasses.dataclass(slots=True, frozen=True, order=True, kw_only=True)
class _CompletionTarget:
    prog_name: str
    file: Path
    script: str


def _prepare_completion_paths(app: App, shell: SupportedShell, output: Path | None) -> Iterable[_CompletionTarget]:

    if output is None:
        output = _get_default_completion_path(prog_name, shell)
        names = tuple(_custom_script_names(shell, output.suffix))
    else:
        names = [(prog_name, output.name)]

    output = output.resolve().absolute()
    output.parent.mkdir(parents=True, exist_ok=True)

    for cli_name, filename in names:
        yield _CompletionTarget(
            prog_name=cli_name,
            script=create_completion_script(app, cli_name, shell),
            file=output.with_name(filename),
        )


class _AppProxy:
    def __init__(self, app: App) -> None:
        self.app: App = app

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _AppProxy):
            return NotImplemented
        return self.app is other.app

    def __hash__(self) -> int:
        return id(self.app)


@functools.cache
def _generate(proxy: _AppProxy, /, name: str, shell: SupportedShell) -> str:
    return proxy.app.generate_completion(prog_name=name, shell=shell).replace("_cyclopts_", "_")


def create_completion_script(app: App, /, name: str, shell: SupportedShell) -> str:
    placeholder_name = "cyberdrop-dl-placeholder".replace("-", "")
    script = _generate(_AppProxy(app), placeholder_name, shell)
    return script.replace(placeholder_name, name)


def generate(
    app: App,
    /,
    shell: SupportedShell = None,
) -> None:
    """Generate shell completion script"""
    script = create_completion_script(app, _cli_app_name(), shell)
    app.console.print(script, soft_wrap=True)


def install(
    app: App,
    /,
    shell: SupportedShell = None,
    output: Annotated[
        Path | None,
        _help(f"""
        Output path for the completion script. If not specified, uses shell-specific default:
        - zsh: ~/.zsh/completions/_{prog_name}
        - bash: $XDG_DATA_HOME/bash-completion/completions/{prog_name}
        - fish: $XDG_CONFIG_HOME/fish/completions/{prog_name}.fish
        - powershell: Completions/{prog_name}.ps1 inside profile.ps1's folder
        """),
    ] = None,
    *,
    add_to_rc_file: Annotated[
        bool,
        _help("""
        Adds source line to shell's RC file ('$PROFILE.CurrentUserAllHosts' for powershell).
        This will load the completions at user login
        """),
    ] = True,
) -> None:
    """Install shell completion script to appropriate location"""
    if shell is None:
        from cyclopts.completion.detect import detect_shell

        shell = detect_shell()

    rc_targets: list[_RCFileTarget] = []
    for completion in _prepare_completion_paths(app, shell, output):
        completion.file.write_text(completion.script)

        logger.info("Installed '%s' completion at '%s'", shell, completion.file)
        if not (add_to_rc_file and shell in ("bash", "zsh", "powershell")):
            continue

        rc_target = _prepare_rc_file_install(completion.file, completion.prog_name, shell)
        if rc_target is not None:
            rc_targets.append(rc_target)

    for rc_target in rc_targets:
        if _add_to_rc_file(rc_target):
            logger.info("Added '%s' startup command to '%s'", rc_target.prog_name, rc_target.file)
        else:
            logger.warning("'%s' startup command already exists in '%s'", rc_target.prog_name, rc_target.file)


def register(app: App) -> None:
    compl = App(name="completion", help=f"Generates/install shell completion scripts for {prog_name}")
    try:
        app.command(compl)
    except CommandCollisionError:
        return

    from types import MethodType

    compl.command(MethodType(generate, app))
    compl.command(MethodType(install, app))
