from cyclopts.core import App

from cyberdrop_dl import context, logs
from cyberdrop_dl.commands import CLIarguments, scrape
from cyberdrop_dl.config import Config, _BaseConfig

app = App(name="extract", show=False)


# TODO: This is not public API yet. We need to
# - make the format of `--dump-json` standard
# - add some way to share cookies with the extrernal downloaders
# - redirect all console logging to stderr instead of disabling it
@app.default
def extract(
    *urls_or_files: scrape.FileOrURL,
    inputs: scrape.Inputs | None = None,
    cli_args: CLIarguments | None = None,
    cli_overrides: _BaseConfig | None = None,
) -> None:
    """Extract download URLs

    Output extracted file info in the same format as `--dump-json`, to download those files with external tools
    UI and console logging will be disabled
    """

    source = inputs.choose_source() if inputs else None
    config = Config.parse_args(["--no-back-pressure", "--ui", "disabled"])
    overrides = (config | cli_overrides) if cli_overrides else config
    with (
        logs.disable_console_logging(),
        context.enter(context.EXTRACT_ONLY, True),
        scrape.prepare_manager(cli_args, overrides)() as manager,
    ):
        scrape.scrape(manager, source or urls_or_files)
