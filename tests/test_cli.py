from pathlib import Path

import pytest
from cyclopts import App
from cyclopts.exceptions import RepeatArgumentError, ValidationError

from cyberdrop_dl import __app_name__, __version__, env
from cyberdrop_dl.__main__ import run_cdl
from cyberdrop_dl.cli import make_app, register_lazy_modules, should_load_lazy_module
from cyberdrop_dl.commands import CLIarguments
from cyberdrop_dl.commands.report import generate_report
from cyberdrop_dl.config import Config

app = App(result_action="return_value", print_error=False, exit_on_error=False, suppress_keyboard_interrupt=False)


@app.default()
def parse_cli_args(*, cli: CLIarguments | None = None) -> CLIarguments | None:
    return cli


@pytest.mark.parametrize(
    ("command", "text"),
    [
        ("--help", "Bulk asynchronous downloader for multiple file hosts"),
        ("show", f"{__app_name__} supported sites"),
    ],
)
def test_command_by_console_output(capsys: pytest.CaptureFixture[str], command: str, text: str) -> None:
    try:
        run_cdl(command.split())
    except SystemExit:
        pass
    output = capsys.readouterr().out
    assert text in output


def test_report() -> None:
    report = generate_report()

    for value in __app_name__, __version__, "aiohttp", "GIL enabled":
        assert value in report


def test_cli_args_parsing(tmp_cwd: Path) -> None:
    cli = app([])
    assert cli is None
    config_yaml = Path("test_file.yaml")

    with pytest.raises(ValidationError, match="does not exist"):
        _ = app(["--config-file", config_yaml.name])

    config_text = config_yaml.with_suffix(".txt")
    config_text.touch()
    with pytest.raises(ValidationError, match='does not match one of supported extensions \\{"yaml", "yml"\\}'):
        _ = app(["--config-file", config_text.name])

    config_yaml.touch()
    config_yaml = config_yaml.with_suffix(".yaml")
    cli = app(["--config-file", config_yaml.name])
    assert type(cli) is CLIarguments
    assert cli.config_file == tmp_cwd / config_yaml
    assert cli.database_file is None
    assert cli.cache_file is None
    cli = app(["-c", config_yaml.name])
    assert cli.config_file == tmp_cwd / config_yaml


def test_custom_bool_parsing() -> None:
    config = Config.parse_args("--jdownloader")
    assert config.jdownloader.enabled
    config = Config.parse_args("--no-jdownloader")
    assert not config.jdownloader.enabled
    config = Config.parse_args("--jdownloader.no-enabled")
    assert not config.jdownloader.enabled
    config = Config.parse_args("--sort")
    assert config.sort.enabled
    config = Config.parse_args("--no-sort")
    assert not config.sort.enabled


def test_cli_multi_args() -> None:
    config = Config.parse_args(["--skip-hosts", "a", "b", "c"])
    assert config.filters.skip_hosts == {"a", "b", "c"}

    with pytest.raises(RepeatArgumentError):
        Config.parse_args(["--skip-hosts", "a", "--skip-hosts", "b", "c"])


def test_lazy_loaded_retry_cmd() -> None:
    cmd = ["retry", "all"]
    app = make_app()
    app.print_error = False
    with pytest.raises(SystemExit) as exc:
        app.parse_args(cmd)
    assert exc.value.args == (2,)

    assert should_load_lazy_module(cmd) is True
    assert should_load_lazy_module(["test"]) is True

    try:
        env.IS_PYTEST = False
        assert should_load_lazy_module(["test"]) is False
        assert should_load_lazy_module(cmd) is True
    finally:
        env.IS_PYTEST = True

    register_lazy_modules(app)
    app.parse_args(cmd)


def test_extract_does_not_show_up_in_help(capsys: pytest.CaptureFixture[str]) -> None:
    from cyberdrop_dl.cli import app

    try:
        run_cdl(["--help"])
    except SystemExit:
        pass
    output = capsys.readouterr().out
    assert "extract" in app
    assert "extract" not in output
