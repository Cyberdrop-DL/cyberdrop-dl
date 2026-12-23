from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cyberdrop_dl.cli import make_app, register_lazy_modules
from cyberdrop_dl.commands import completion

if TYPE_CHECKING:
    from pathlib import Path

    from cyclopts.core import App


def full_app() -> App:
    from cyberdrop_dl.cli import app

    new_app = make_app()
    for cmd in app:
        if not cmd.startswith("-"):
            new_app.command(app[cmd], name=cmd)

    register_lazy_modules(new_app)
    return new_app


app = full_app()


def test_generate_script_cache() -> None:
    completion._generate_completion_script.cache_clear()
    for program in ("cyberdrop", "cyberdrop-dl"):
        completion.generate_script(app, program, "bash")

    info = completion._generate_completion_script.cache_info()
    assert info.misses == 1
    assert info.hits == 1
    assert info.currsize == 1

    completion.generate_script(app, "cyberdrop", "zsh")
    info = completion._generate_completion_script.cache_info()
    assert info.misses == 2
    assert info.hits == 1
    assert info.currsize == 2

    completion.generate_script(app, "cyberdrop-dl", "zsh")
    info = completion._generate_completion_script.cache_info()
    assert info.misses == 2
    assert info.hits == 2
    assert info.currsize == 2


def test_completion_cmd_is_registered() -> None:
    assert "completion" in app


def test_zsh_does_not_include_cyclopts_prefix() -> None:
    content = completion.generate_script(app, completion.CYBERDROP_DL, "zsh")
    assert "_cyclopts_" not in content


def test_no_output_creates_2_completion_files() -> None:
    out = {f.prog_name: f for f in completion._prepare_completion_paths(app, "bash", None)}
    assert len(out) == 2
    assert set(out) == {"cyberdrop", "cyberdrop-dl"}
    content = None
    for file in out.values():
        new_content = file.script
        assert new_content
        assert new_content != content
        content = new_content


def test_output_creates_1_completion_file(tmp_path: Path) -> None:
    file = tmp_path / "here.sh"
    out = tuple(completion._prepare_completion_paths(app, "bash", file))
    assert len(out) == 1
    assert out[0].prog_name == "cyberdrop-dl"
    assert out[0].script


def test_outputs_zsh_have_underscore_prefix() -> None:
    out = tuple(completion._prepare_completion_paths(app, "zsh", None))
    assert len(out) == 2
    for target in out:
        assert target.file.name.startswith("_")


@pytest.mark.parametrize(
    ("shell", "suffix", "expected"),
    [
        ("bash", "", ("cyberdrop", "cyberdrop-dl")),
        ("bash", ".sh", ("cyberdrop.sh", "cyberdrop-dl.sh")),
        ("bash", ".cmd", ("cyberdrop.cmd", "cyberdrop-dl.cmd")),
        ("zsh", "", ("_cyberdrop", "_cyberdrop-dl")),
        ("zsh", ".sh", ("_cyberdrop.sh", "_cyberdrop-dl.sh")),
        ("powershell", "", ("cyberdrop", "cyberdrop-dl")),
        ("powershell", ".ps1", ("cyberdrop.ps1", "cyberdrop-dl.ps1")),
    ],
)
def test_custom_script_name(shell: completion.SupportedShell, suffix: str, expected: tuple[str, ...]) -> None:
    out = dict(completion._custom_script_names(shell, suffix))
    assert tuple(out) == ("cyberdrop", "cyberdrop-dl")
    assert tuple(out.values()) == expected
