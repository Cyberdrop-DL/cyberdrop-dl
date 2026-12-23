import os
import sys
from collections.abc import Iterable
from pathlib import Path
from textwrap import dedent
from typing import Annotated, Literal

from cyclopts import App
from cyclopts.exceptions import CommandCollisionError
from cyclopts.parameter import Parameter

from cyberdrop_dl import __version_patched__, xdg
from cyberdrop_dl.appdata import _appname as prog_name

type SupportedShell = Annotated[
    Literal["zsh", "bash", "fish", "powershell"] | None,
    Parameter(
        help="Shell type for completion. If not specified, attempts to auto-detect current shell",
    ),
]

_POSSIBLE_APP_NAMES = {"cyberdrop", "cyberdrop-dl"}
if __version_patched__:
    _POSSIBLE_APP_NAMES.add("cyberdrop-dl-patched")


def _cli_app_name() -> str:
    name = Path(sys.argv[0]).stem
    if name in _POSSIBLE_APP_NAMES:
        return name
    return prog_name


def _get_default_completion_path(name: str, shell: SupportedShell) -> Path:
    # custom cause cyclopts does not take into account XDG envvars
    filename = name
    match shell:
        case "zsh":
            from cyclopts.completion.install import _detect_omz_completions_dir

            folder: Path = _detect_omz_completions_dir() or Path.home() / ".zsh" / "completions"
            filename = f"_{name}"
        case "bash":
            folder = xdg.DATA_HOME / "bash-completion" / "completions"
        case "fish":
            folder = xdg.CONFIG_HOME / "fish" / "completions"
            filename = f"{name}.fish"
        case "powershell":
            from cyclopts.completion.install import powershell_profile

            profile = powershell_profile().parent
            if os.name != "nt":
                try:
                    rel_profile = profile.relative_to(Path.home() / ".config")
                except ValueError:
                    pass
                else:
                    profile = xdg.CONFIG_HOME / rel_profile

            folder = profile / "Completions"
            filename = f"{name}.ps1"

        case _:
            raise ValueError(f"Unsupported shell: {shell}")

    folder.mkdir(parents=True, exist_ok=True)
    return folder / filename


def _generate(app: App, name: str, shell: SupportedShell) -> str:
    """Generate shell completion script"""
    return app.generate_completion(prog_name=name, shell=shell).replace("_cyclopts_", "_")


def register(parent_app: App) -> None:
    app = App(name="completion", help=f"Generates/install shell completion scripts for {prog_name}")
    try:
        parent_app.command(app)
    except CommandCollisionError:
        return

    import functools

    @functools.cache
    def _generate_cached(name: str, shell: SupportedShell) -> str:
        return _generate(parent_app, name, shell)

    @app.command
    def generate(
        shell: SupportedShell = None,
    ) -> None:
        """Generate shell completion script"""
        app.console.print(_generate_cached(_cli_app_name(), shell), soft_wrap=True)

    @app.command
    def install(
        shell: SupportedShell = None,
        output: Annotated[
            Path | None,
            Parameter(
                help=dedent(f"""
                Output path for the completion script. If not specified, uses shell-specific default:
                - zsh: ~/.zsh/completions/_{prog_name}
                - bash: $XDG_DATA_HOME/bash-completion/completions/{prog_name}
                - fish: $XDG_CONFIG_HOME/fish/completions/{prog_name}.fish
                - powershell: Completions/{prog_name}.ps1 inside profile.ps1's folder
                """).strip()
            ),
        ] = None,
        *,
        add_to_startup: Annotated[
            bool,
            Parameter(
                help=dedent("""
                Adds source line to shell RC file to load completion at user login.
                For PowerShell, this is the current user's all-hosts profile (``$PROFILE.CurrentUserAllHosts``).
                """).strip()
            ),
        ] = True,
    ) -> None:
        """Install shell completion script to appropriate location"""
        if shell is None:
            from cyclopts.completion.detect import detect_shell

            shell = detect_shell()

        from cyclopts.completion.install import add_to_rc_file

        for cli_name, file in _prepare_install_paths(parent_app, shell, output):
            if add_to_startup and shell in ("bash", "zsh", "powershell"):
                add_to_rc_file(file, cli_name, shell)

            app.console.print(f"Installed '{shell}' shell completion at '{file}'")


def _prepare_install_paths(app: App, shell: SupportedShell, output: Path | None) -> Iterable[tuple[str, Path]]:
    placeholder_name = "cyberdrop-dl-placeholder".replace("-", "")
    if output is None:
        output = _get_default_completion_path(placeholder_name, shell)
        names = tuple(_custom_names(shell, output.suffix))
    else:
        names = [(prog_name, output.name)]

    output = output.resolve().absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    script = _generate(app, placeholder_name, shell)

    for cli_name, filename in names:
        file = output.with_name(filename)
        file.write_text(script.replace(placeholder_name, cli_name))
        yield cli_name, file


def _custom_names(shell: SupportedShell, suffix: str) -> Iterable[tuple[str, str]]:
    for pkg_name in sorted(_POSSIBLE_APP_NAMES):
        filename = pkg_name + suffix
        if shell == "zsh":
            filename = "_" + filename
        yield pkg_name, filename
