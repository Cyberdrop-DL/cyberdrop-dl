from __future__ import annotations

import asyncio
import dataclasses
from typing import TYPE_CHECKING, Self, cast

from cyberdrop_dl.constants import MISSING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator


__tracebackhide__ = True


def to_thread[**P, R](fn: Callable[P, R]) -> Callable[P, Coroutine[None, None, R]]:
    """Convert a blocking callable into an async callable that runs in another thread"""

    async def async_run(*args: P.args, **kwargs: P.kwargs) -> R:
        return await asyncio.to_thread(fn, *args, **kwargs)

    return async_run


@dataclasses.dataclass(slots=True, eq=False)
class AsyncIteratorWrapper[T]:
    _coro: Awaitable[Iterable[T]]
    _iterator: Iterator[T] | None = dataclasses.field(default=None, init=False)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> T:
        if self._iterator is None:
            self._iterator = iter(await self._coro)
        value = await asyncio.to_thread(next, self._iterator, MISSING)
        if value is MISSING:
            raise StopAsyncIteration from None

        return cast("T", value)


def iterable_to_thread[**P, R](fn: Callable[P, Iterable[R]]) -> Callable[P, AsyncIteratorWrapper[R]]:
    def async_iter(*args: P.args, **kwargs: P.kwargs) -> AsyncIteratorWrapper[R]:
        return AsyncIteratorWrapper(to_thread(fn)(*args, **kwargs))

    return async_iter
