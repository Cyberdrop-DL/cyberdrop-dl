"""Async versions of some path operations"""

# ruff: noqa: A001
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from pathlib import Path
from stat import S_ISREG
from typing import IO, TYPE_CHECKING, Any, Self, overload

from cyberdrop_dl.aio._common import iterable_to_thread, to_thread
from cyberdrop_dl.constants import TempExt

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable

    from _typeshed import OpenBinaryMode, OpenTextMode


__tracebackhide__ = True


@dataclasses.dataclass(slots=True, eq=False)
class AsyncIOWrapper[AnyStr: (bytes, str)]:
    """An asynchronous context manager wrapper for a file object."""

    _coro: Awaitable[IO[AnyStr]]
    _io: IO[AnyStr] = dataclasses.field(init=False)

    def __repr__(self) -> str:
        return f"<{type(self).__name__}(io={getattr(self, '_io', None)!r})>"

    async def __aenter__(self) -> Self:
        self._io = await self._coro
        return self

    async def __aexit__(self, *_: object) -> None:
        return await asyncio.to_thread(self._io.close)

    async def __aiter__(self) -> AsyncIterator[AnyStr]:
        while line := await self.readline():
            yield line

    async def read(self, size: int = -1) -> AnyStr:
        return await asyncio.to_thread(self._io.read, size)

    async def readline(self) -> AnyStr:
        return await asyncio.to_thread(self._io.readline)

    async def readlines(self) -> list[AnyStr]:
        return await asyncio.to_thread(self._io.readlines)

    async def write(self, b: AnyStr, /) -> int:
        return await asyncio.to_thread(self._io.write, b)

    async def writelines(self, lines: Iterable[AnyStr], /) -> None:
        return await asyncio.to_thread(self._io.writelines, lines)


@to_thread
def move(src: Path, dst: Path) -> None:
    import shutil

    shutil.move(src, dst)


chmod = to_thread(Path.chmod)
exists = to_thread(Path.exists)
is_dir = to_thread(Path.is_dir)
is_file = to_thread(Path.is_file)
mkdir = to_thread(Path.mkdir)
read_bytes = to_thread(Path.read_bytes)
read_text = to_thread(Path.read_text)
resolve = to_thread(Path.resolve)
replace = to_thread(Path.replace)
stat = to_thread(Path.stat)
touch = to_thread(Path.touch)
unlink = remove = to_thread(Path.unlink)
write_bytes = to_thread(Path.write_bytes)
write_text = to_thread(Path.write_text)
rmdir = to_thread(Path.rmdir)
walk = iterable_to_thread(Path.walk)


@iterable_to_thread
def glob(path: Path, pattern: str, *, filter_fn: Callable[[Path], bool] | None = None) -> Iterable[Path]:
    return filter(filter_fn, path.glob(pattern))


@iterable_to_thread
def rglob(path: Path, pattern: str, *, filter_fn: Callable[[Path], bool] | None = None) -> Iterable[Path]:
    return filter(filter_fn, path.rglob(pattern))


@iterable_to_thread
def iterdir(path: Path, filter_fn: Callable[[Path], bool] | None = None) -> Iterable[Path]:
    return filter(filter_fn, path.iterdir())


@to_thread
def list_glob(path: Path, pattern: str, *, filter_fn: Callable[[Path], bool] | None = None) -> list[Path]:
    return list(filter(filter_fn, path.glob(pattern)))


@to_thread
def list_rglob(path: Path, pattern: str, *, filter_fn: Callable[[Path], bool] | None = None) -> list[Path]:
    return list(filter(filter_fn, path.rglob(pattern)))


@to_thread
def list_dir(path: Path, filter_fn: Callable[[Path], bool] | None = None) -> list[Path]:
    return list(filter(filter_fn, path.iterdir()))


@overload
def open(
    path: Path,
    mode: OpenBinaryMode,
    buffering: int = ...,
    encoding: str | None = ...,
    errors: str | None = ...,
    newline: str | None = ...,
) -> AsyncIOWrapper[bytes]: ...


@overload
def open(
    path: Path,
    mode: OpenTextMode = ...,
    buffering: int = ...,
    encoding: str | None = ...,
    errors: str | None = ...,
    newline: str | None = ...,
) -> AsyncIOWrapper[str]: ...


def open(  # noqa: PLR0913, PLR0917
    path: Path,
    mode: str = "r",
    buffering: int = -1,
    encoding: str | None = None,
    errors: str | None = None,
    newline: str | None = None,
) -> AsyncIOWrapper[Any]:
    coro = asyncio.to_thread(path.open, mode, buffering, encoding, errors, newline)
    return AsyncIOWrapper(coro)


async def get_size(path: Path) -> int | None:
    """If path exists and is a file, returns its size. Returns `None` otherwise"""

    # Manually parse stat result to make sure we only use 1 fs call

    try:
        stat_result = await stat(path)
    except (OSError, ValueError):
        return None
    else:
        if not S_ISREG(stat_result.st_mode):
            raise IsADirectoryError(path)
        return stat_result.st_size


@contextlib.asynccontextmanager
async def temp_dir() -> AsyncGenerator[Path]:
    import tempfile

    temp_dir = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="cdl_", ignore_cleanup_errors=True)
    try:
        yield Path(temp_dir.name)
    finally:
        await asyncio.to_thread(temp_dir.cleanup)


@contextlib.asynccontextmanager
async def temp_file(dir: Path | None = None) -> AsyncGenerator[Path]:  # noqa: A002
    import tempfile

    _, tmp_file = await asyncio.to_thread(tempfile.mkstemp, dir=dir, suffix=TempExt.PART, text=False)
    temp_path = Path(tmp_file)

    try:
        yield temp_path
    finally:
        await unlink(temp_path, missing_ok=True)
