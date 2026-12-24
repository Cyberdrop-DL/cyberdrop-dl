from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Concatenate, Never, Protocol, cast, final, overload

import aiohttp.client_exceptions
import mega.errors
import yarl
from pydantic import ValidationError

from cyberdrop_dl.exceptions import CDLAppError, CDLBaseError, ScrapeError, create_error_msg, get_origin

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
    from pathlib import Path

    from cyberdrop_dl.downloader.http import Downloader
    from cyberdrop_dl.manager import Manager
    from cyberdrop_dl.url_objects import MediaItem, ScrapeItem

    class _HasManager(Protocol):
        manager: Manager


logger = logging.getLogger(__name__)

_ERROR_WRAPPER_ATTR = "__cdl_error_wrapped__"
__tracebackhide__ = True


def is_error_wrapped(method: object) -> bool:
    return getattr(method, _ERROR_WRAPPER_ATTR, False)


def _mark_as_safe[T](fn: T) -> T:
    setattr(fn, _ERROR_WRAPPER_ATTR, True)
    return fn


def _clean_curl_error(e: object) -> str:
    return str(e).partition(". See https://curl.se/")[0]


try:
    from curl_cffi.requests import exceptions as curl_exceptions
except ImportError:
    _curl_context: Callable[[], contextlib.AbstractContextManager[None]] = contextlib.nullcontext

else:

    @contextlib.contextmanager
    def _curl_context() -> Generator[None]:
        try:
            yield
        except curl_exceptions.Timeout as e:
            log_msg = _clean_curl_error(repr(e))
            raise CDLAppError("Timeout", log_msg) from None
        except curl_exceptions.DNSError as e:
            log_msg = _clean_curl_error(repr(e))
            raise CDLAppError("Client Connector Error", log_msg) from None
        except curl_exceptions.RequestException as e:
            log_msg = _clean_curl_error(e)
            raise CDLAppError(f"Curl Error ({e.code})", log_msg) from None


try:
    from wreq import exceptions as wreq_exceptions
except ImportError:
    _wreq_context: Callable[[], contextlib.AbstractContextManager[None]] = contextlib.nullcontext

else:

    @contextlib.contextmanager
    def _wreq_context() -> Generator[None]:
        try:
            yield

        except wreq_exceptions.TimeoutError as e:
            raise CDLAppError("Timeout", repr(e)) from None
        except (
            wreq_exceptions.ConnectionResetError,
            wreq_exceptions.TlsError,
            wreq_exceptions.ProxyConnectionError,
            wreq_exceptions.ConnectionError,
            wreq_exceptions.RedirectError,
            wreq_exceptions.UpgradeError,
        ) as e:
            raise CDLAppError(type(e).__name__, repr(e)) from None
        except (
            wreq_exceptions.BodyError,
            wreq_exceptions.BuilderError,
            wreq_exceptions.DecodingError,
            wreq_exceptions.RequestError,
        ) as e:
            raise CDLAppError(type(e).__name__, repr(e)) from e


@contextlib.contextmanager
def _aiohttp_context() -> Generator[None]:
    try:
        yield
    except aiohttp.client_exceptions.TooManyRedirects as e:
        ui_failure = "Too Many Redirects"
        info = {
            "url": str(e.request_info.real_url),
            "history": tuple(str(r.real_url) for r in e.history),
        }
        raise CDLAppError(ui_failure, f"{ui_failure}\n{info}") from None
    except aiohttp.client_exceptions.ClientConnectorError as e:
        raise CDLAppError("Client Connector Error", str(e)) from None


@contextlib.contextmanager
def _exc_group_context() -> Generator[None]:
    try:
        yield

    except ExceptionGroup as e:
        first = e.exceptions[0]
        ui_error = None
        if e.message:
            if "unhandled errors in a TaskGroup" not in e.message:
                ui_error = e.message
            elif len(e.exceptions) == 1:
                raise first from None

        ui_error = ui_error or getattr(first, "ui_failure", None) or str(first)
        raise CDLAppError(ui_error, str(e)) from e.with_traceback(None)


_MEGA_HTTP_CODES = Final = {
    -4: HTTPStatus.TOO_MANY_REQUESTS,
    -16: HTTPStatus.FORBIDDEN,
    **dict.fromkeys((-8, -9), HTTPStatus.GONE),
    **dict.fromkeys((-17, -24, -401), 509),
}


@contextlib.contextmanager
def _mega_nz_context() -> Generator[None]:
    try:
        yield

    except mega.errors.FileSystemError as e:
        nodes = [{"id": node.id, "parent_id": node.parent_id} for node in e.nodes]
        raise CDLAppError(create_error_msg(422), f"{e}\n{nodes}", csv_msg=str(e)) from None

    except mega.errors.RequestError as e:
        if e.code and (http_code := _MEGA_HTTP_CODES.get(e.code)):
            ui_failure = create_error_msg(http_code)
        else:
            ui_failure = f"MegaNZ Error [{e.code}]"

        raise CDLAppError(ui_failure, f"{ui_failure} {e.message}") from None

    except mega.errors.MegaNzError as e:
        raise CDLAppError("MegaNZ Error", str(e)) from None


@contextlib.contextmanager
def _pydantic_context() -> Generator[None]:
    try:
        yield
    except ValidationError as e:
        ui_failure = create_error_msg(422)
        log_msg = str(e).partition("For further information")[0].strip()
        raise CDLAppError(ui_failure, log_msg) from e


@contextlib.contextmanager
def _builtin_context() -> Generator[None]:
    try:
        yield
    except NotImplementedError as e:
        raise CDLAppError("NotImplemented") from e
    except LookupError as e:
        raise ScrapeError(422, repr(e)) from e
    except TimeoutError as e:
        raise CDLAppError("Timeout", repr(e)) from None


@contextlib.contextmanager
def _combined_error_context() -> Generator[None]:
    with (
        _builtin_context(),
        _pydantic_context(),
        _aiohttp_context(),
        _curl_context(),
        _wreq_context(),
        _mega_nz_context(),
        _exc_group_context(),
    ):
        yield


class _AppError(Exception):
    def __init__(self, exc: CDLAppError, origin: Path | yarl.URL | None, url: yarl.URL | str) -> None:
        self.app: CDLAppError = exc
        self.origin: Path | yarl.URL | None = origin
        self.url: yarl.URL | str = url
        super().__init__()


@contextlib.contextmanager
def _app_error_ctx(self: _HasManager, item: ScrapeItem | MediaItem | yarl.URL) -> Generator[None]:
    try:
        yield
    except _AppError as e:
        e.origin = e.origin or get_origin(item)
        if getattr(self, "log_prefix", False):
            self, item = cast("Downloader", self), cast("MediaItem", item)
            _log_dl_error(self, e, item)
        else:
            item = cast("ScrapeItem | yarl.URL", item)
            _log_scrape_error(self, e, item)


@contextlib.contextmanager
def _rewrite_exc_ctx(item: ScrapeItem | MediaItem | yarl.URL) -> Generator[None]:
    if getattr(item, "is_segment", False):
        with contextlib.suppress(Exception):
            yield
        return

    url: yarl.URL = item if type(item) is yarl.URL else item.url  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]
    app_error = origin = exc = None
    real_url: yarl.URL | str = ""
    try:
        with _combined_error_context():
            yield
    except CDLBaseError as e:
        app_error = CDLAppError(e.ui_failure, str(e))
        origin = e.origin
        real_url = getattr(e, "url", None) or real_url
        exc = e.__cause__
    except CDLAppError as e:
        app_error = e
        exc = e.__cause__
    except Exception as e:  # noqa: BLE001
        exc = e
        app_error = CDLAppError.from_unknown_exc(e)

    if app_error is not None:
        raise _AppError(app_error, origin, real_url or url) from exc


@contextlib.contextmanager
def _blocking_error_handling_context(self: _HasManager, item: ScrapeItem | MediaItem | yarl.URL) -> Generator[None]:
    with _app_error_ctx(self, item), _rewrite_exc_ctx(item):
        yield


@contextlib.asynccontextmanager
async def error_handling_context(self: _HasManager, item: ScrapeItem | MediaItem | yarl.URL) -> AsyncGenerator[None]:
    try:
        yield
    except Exception as e:  # noqa: BLE001

        def handle(e: Exception) -> Never:
            with _rewrite_exc_ctx(item):
                raise e from e.__cause__

        with _app_error_ctx(self, item):
            await asyncio.to_thread(handle, e)


def _log_scrape_error(self: _HasManager, error: _AppError, item: ScrapeItem | yarl.URL) -> None:
    logger.error("Scrape Failed: %s (%s)", error.url, error.app.msg, exc_info=error.__cause__)
    parents = getattr(item, "parents", None)
    self.manager.scrape_mapper.logs.write_scrape_error(
        error.url,
        error.app.csv_msg,
        error.origin,
        parent=parents[-1] if parents else None,
    )
    self.manager.scrape_mapper.tui.scrape_errors.add(error.app.ui_error)


def _log_dl_error(self: Downloader, error: _AppError, item: MediaItem) -> None:
    logger.error(
        "%s Failed: %s (%s) \n -> Referer: %s",
        self.log_prefix,
        item.url,
        error.app.msg,
        item.referer,
        exc_info=error.__cause__,
    )
    self.manager.scrape_mapper.logs.write_download_error(
        item.url,
        item.referer,
        error.app.csv_msg,
        error.origin,
        parent=item.parents[-1] if item.parents else None,
    )
    self.manager.scrape_mapper.tui.files.stats.failed += 1
    self.manager.scrape_mapper.tui.download_errors.add(error.app.ui_error)


@overload
def error_handling_wrapper[HasManagerT: _HasManager, Origin: ScrapeItem | MediaItem | yarl.URL, **P, R](
    func: Callable[Concatenate[HasManagerT, Origin, P], R],
) -> Callable[Concatenate[HasManagerT, Origin, P], R]: ...


@overload
def error_handling_wrapper[HasManagerT: _HasManager, Origin: ScrapeItem | MediaItem | yarl.URL, **P, R](
    func: Callable[Concatenate[HasManagerT, Origin, P], Coroutine[None, None, R]],
) -> Callable[Concatenate[HasManagerT, Origin, P], Coroutine[None, None, R]]: ...


def error_handling_wrapper[HasManagerT: _HasManager, Origin: ScrapeItem | MediaItem | yarl.URL, **P, R](
    func: Callable[Concatenate[HasManagerT, Origin, P], R | Coroutine[None, None, R]],
) -> Callable[Concatenate[HasManagerT, Origin, P], R | Coroutine[None, None, R]]:
    """Wrapper handles errors for url scraping."""

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(self: HasManagerT, item: Origin, *args: P.args, **kwargs: P.kwargs) -> R:
            async with error_handling_context(self, item):
                return await func(self, item, *args, **kwargs)

        return _mark_as_safe(async_wrapper)

    @functools.wraps(func)
    def wrapper(self: HasManagerT, item: Origin, *args: P.args, **kwargs: P.kwargs) -> R:
        with _blocking_error_handling_context(self, item):
            result = func(self, item, *args, **kwargs)
            assert not inspect.isawaitable(result)
            return result

    return _mark_as_safe(wrapper)


@final
class OnExceptionCallback:
    def __init__(self, cb: Callable[[BaseException], None]) -> None:
        self.cb = cb

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        if exc_val is not None:
            self.cb(exc_val)

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        if exc_val is not None:
            self.cb(exc_val)
