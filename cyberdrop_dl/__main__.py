from __future__ import annotations

from typing import TYPE_CHECKING

from cyberdrop_dl import __version_patched__

if TYPE_CHECKING:
    import contextlib
    from collections.abc import Sequence

    from rich.console import RenderableType
    from rich.panel import Panel


_PATCHED_DEPRECATED_MSG = "The 'cyberdrop-dl-patched' package is deprecated. Please switch to 'cyberdrop-dl'"


def _error_panel(message: RenderableType, title: str = "Error") -> Panel:
    # Based on the default cyclopts panel
    from rich import box
    from rich.panel import Panel

    return Panel(
        message,
        title=title,
        box=box.ROUNDED,
        border_style="red",
        expand=True,
        title_align="left",
    )


def _run_cdl(args: Sequence[str] | None = None) -> int:
    from cyberdrop_dl import system, tracebacks

    system.ensure_not_running_as_admin()

    from cyberdrop_dl.cli import app, parse_tokens, register_lazy_modules, should_load_lazy_module
    from cyberdrop_dl.exceptions import CDLConfigRuntimeErrorsGroup, DatabaseError

    tokens = parse_tokens(args)
    if should_load_lazy_module(tokens):
        register_lazy_modules(app)

    try:
        app(tokens)
    except DatabaseError as exc:
        tb = tracebacks.from_exception(exc.with_traceback(None))
        app.console.print(_error_panel(tb))
    except CDLConfigRuntimeErrorsGroup as exc_group:
        tb = tracebacks.from_exception(exc_group)
        app.console.print(_error_panel(tb, title=exc_group.message or "Invalid Config"))
    except ValueError as exc:
        from pydantic_core import ValidationError

        if not isinstance(exc, ValidationError):
            raise
        tb = tracebacks.from_exception(exc.with_traceback(None))
        app.console.print(_error_panel(tb))
    else:
        return 0

    return 1


def _setup_console() -> contextlib.AbstractContextManager[None]:
    from cyberdrop_dl import tracebacks
    from cyberdrop_dl.logs import setup_console_logging

    tracebacks.install_exception_hook()

    return setup_console_logging()


def run_cdl(args: Sequence[str] | None = None) -> int:
    __tracebackhide__ = True
    if __version_patched__:
        import time
        import warnings

        warnings.warn(_PATCHED_DEPRECATED_MSG, FutureWarning, stacklevel=2)
        time.sleep(5)

    with _setup_console():
        return _run_cdl(args)


def main(args: Sequence[str] | None = None) -> None:
    __tracebackhide__ = True

    try:
        with _setup_console():
            if __version_patched__:
                import logging
                import time

                logging.getLogger("cyberdrop_dl").warning(_PATCHED_DEPRECATED_MSG)
                time.sleep(5)

            raise SystemExit(_run_cdl(args))

    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
