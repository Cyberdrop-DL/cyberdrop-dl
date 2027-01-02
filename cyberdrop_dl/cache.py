from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
import time
import types
from collections.abc import Awaitable, Callable
from types import CoroutineType
from typing import TYPE_CHECKING, Any, Concatenate, Generic, Protocol, Self, TypedDict, cast, final, overload, override

from typing_extensions import Sentinel, TypeVar

from cyberdrop_dl import __app_name__, __version__, aio
from cyberdrop_dl.constants import MISSING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping
    from pathlib import Path
    from types import CoroutineType


logger = logging.getLogger(__name__)
_IN_MEMORY_CACHE: dict[str, Any] = {}


class CachedAsyncFunc[T](Protocol):
    def __call__(self) -> CoroutineType[Any, Any, T]: ...

    def clear(self) -> None: ...

    def get(self) -> T | None: ...

    def save(self, val: T) -> None: ...


class _CachedValue[T](TypedDict):
    value: T
    ttl: float | None
    created_at: float


def _load_cache(content: str) -> dict[str, Any]:
    if not content:
        return {}
    data = json.loads(content)
    if type(data) is not dict:
        raise TypeError("Cache content should be a JSON map")
    return data


def _dump_cache(cache_file: Path, cache: dict[str, Any]) -> None:
    cache["version"] = __version__
    cache_file.write_text(json.dumps(cache, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf8")


@contextlib.contextmanager
def cache_context(cache_file: Path, cache: dict[str, Any]) -> Generator[None]:
    # TODO: Add a background task to dump cache to disk every 5 minutes
    try:
        content = cache_file.read_text(encoding="utf8")
    except FileNotFoundError:
        cache_file.parent.mkdir(exist_ok=True, parents=True)
        cache_file.touch()
    else:
        try:
            cache.update(_load_cache(content))
        except (json.JSONDecodeError, TypeError) as e:
            error = RuntimeError(f"Unable to read cache file at '{cache_file}'")
            error.add_note(f"Cache is corrupted. Run `{__app_name__} cache clear` to delete the file")
            raise error from e
    try:
        yield
    finally:
        _dump_cache(cache_file, cache)


_T = TypeVar("_T", default=str)
_R = TypeVar("_R", default=Any)


@dataclasses.dataclass(slots=True)
class TTLCacheAdapter(Generic[_T, _R]):
    _cache: dict[_T, Any]
    _keys: tuple[_T, ...] = ()
    __root: dict[_T, _CachedValue[_R]] = dataclasses.field(init=False, repr=False)

    def __has_expired(self, value: _CachedValue[Any], ttl: float | Sentinel | None = MISSING) -> bool:
        """Check expiry against `ttl`, falling back to the TTL stored in the entry.

        Callers that know the current TTL should pass it. The stored value is only a snapshot of
        what the TTL was when the entry was written, so trusting it means a shorter TTL never
        applies to entries that already exist.
        """
        effective_ttl: float | None = value["ttl"] if ttl is MISSING else cast("float | None", ttl)
        if effective_ttl is None:
            return False
        return time.time() - value["created_at"] >= effective_ttl

    def create_child(self, *keys: _T) -> Self:
        if not keys:
            return self
        return type(self)(self._root, keys)

    def _lookup_path(self, *keys: _T) -> tuple[_T, ...]:
        return *self._keys, *keys

    @property
    def _root(self) -> dict[_T, _CachedValue[_R]]:
        try:
            return self.__root
        except AttributeError:
            root = self._cache
            for key in self._keys:
                try:
                    root = root.setdefault(key, {})
                except (KeyError, TypeError, ValueError, AttributeError):
                    logger.exception(f"Invalid cache entry {self._lookup_path()}, ignoring")
                    root = {}
                    break

            self.__root = root
            return self.__root

    def __getitem__(self, key: _T, /) -> _R:
        return self.get_value(key)

    def get_value(self, key: _T, ttl: float | None = MISSING) -> _R:
        """Same as `self[key]`, but `ttl` (when given) overrides the one stored in the entry."""
        cache_hit = self._get(key, ttl)
        if cache_hit is MISSING:
            raise KeyError(key)
        return cache_hit["value"]

    def _has_expired(self, key: _T, cache_hit: _CachedValue[_R], ttl: float | Sentinel | None = MISSING) -> bool:
        try:
            return self.__has_expired(cache_hit, ttl)
        except (KeyError, TypeError, ValueError, AttributeError):
            logger.exception(f"Invalid cache entry {self._lookup_path(key)}, ignoring")
            return True

    def _get(self, key: _T, ttl: float | Sentinel | None = MISSING) -> _CachedValue[_R] | MISSING:  # pyright: ignore[reportInvalidTypeForm]
        try:
            cache_hit = self._root[key]
        except KeyError:
            return MISSING

        if self._has_expired(key, cache_hit, ttl):
            del self[key]
            return MISSING
        return cache_hit

    def __delitem__(self, key: _T) -> None:
        del self._root[key]

    def get(self, key: _T, ttl: float | Sentinel | None = MISSING) -> _R | None:
        cache_hit = self._get(key, ttl)
        return None if cache_hit is MISSING else cache_hit["value"]

    def save(self, key: _T, value: _R, *, ttl: float | None = None) -> None:
        """NOTE: cached values MUST be JSON serializable"""
        self._root[key] = {
            "value": value,
            "ttl": ttl,
            "created_at": time.time(),
        }

    def __setitem__(self, key: _T, value: _R) -> None:
        """NOTE: cached values MUST be JSON serializable"""
        self.save(key, value, ttl=None)

    def discard(self, key: _T) -> None:
        try:
            del self[key]
        except KeyError:
            return


def _ttl_from_callable[T](fn: Callable[..., Awaitable[T]]) -> TTLCacheAdapter[str, T]:
    *parts, _ = ".".join([fn.__module__, fn.__qualname__]).split(".")
    return TTLCacheAdapter(_IN_MEMORY_CACHE, tuple(parts))


class _HasTTLCache[T](Protocol):
    @property
    def cache(self) -> TTLCacheAdapter[str, T]: ...


type _SupportsDiskCacheCallable[T] = Callable[[_HasTTLCache[Any]], Awaitable[T]]


class _CachedMethod[T, R]:
    """Use as a method decorator."""

    def __init__(self, fn: Callable[[Any], Awaitable[R]], key: tuple[str, ...] | str | None, ttl: float | None) -> None:
        self.wrapped: Callable[[Any], Awaitable[R]] = fn
        self.__doc__ = fn.__doc__
        self.name: str = fn.__name__
        self.key: tuple[str, ...] | str = key or fn.__name__
        self.ttl: float | None = ttl
        self._cached_fn: CachedAsyncFunc[R] | None = None

    def _get_cache(self, inst: T) -> TTLCacheAdapter[str, R]:  # pyright: ignore[reportUnusedParameter]
        raise NotImplementedError

    @overload
    def __get__(self, inst: None, owner: type[object] | None = None) -> Self: ...

    @overload
    def __get__(self, inst: T, owner: type[object] | None = None) -> CachedAsyncFunc[R]: ...

    def __get__(self, inst: T | None, owner: type[object] | None = None) -> CachedAsyncFunc[R] | Self:
        if inst is None:
            return self

        if self._cached_fn is None:
            bound_method = types.MethodType(self.wrapped, inst)
            self._cached_fn = _async_lru_cache_no_args(bound_method, self._get_cache(inst), key=self.key, ttl=self.ttl)

        return self._cached_fn


@final
class HashKey:
    __slots__ = "_hash", "_values"

    def __init__(self, values: tuple[Any, ...]) -> None:
        self._values: tuple[Any] = values
        self._hash: int = hash(values)

    @override
    def __hash__(self) -> int:
        return self._hash

    @override
    def __eq__(self, other: object, /) -> bool:
        if type(other) is not HashKey:
            return NotImplemented
        return self._values == other._values


_KWARGS_MARKER = Sentinel("_KWARGS_MARKER")


def make_key(args: tuple[Any, ...], kwargs: Mapping[str, Any] | None = None) -> HashKey:
    """This is NOT the same logic as lru_cache
    - We sort the kwargs
    - We always ignore types"""
    if not kwargs:
        return HashKey(args)

    return HashKey((*args, _KWARGS_MARKER, *sorted(kwargs.items())))


@dataclasses.dataclass(frozen=True, eq=False)
class AsyncLRUCache[**P, R]:
    """Like functools.lru_cache but for async callables

    Params for `fn` must be hashable"""

    fn: Callable[P, Awaitable[R]]
    ttl: float | None = None
    cache: TTLCacheAdapter[HashKey, R] = dataclasses.field(default_factory=lambda: TTLCacheAdapter({}))
    locks: aio.WeakAsyncLocks[HashKey] = dataclasses.field(default_factory=aio.WeakAsyncLocks)

    def __setitem__(self, key: HashKey, value: R) -> None:
        self.cache.save(key, value, ttl=self.ttl)

    async def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        key = make_key(args, kwargs)
        with contextlib.suppress(LookupError):
            return self.cache.get_value(key, self.ttl)

        async with self.locks[key]:
            with contextlib.suppress(LookupError):
                return self.cache.get_value(key, self.ttl)

            self[key] = result = await self.fn(*args, **kwargs)
            return result

    def get(self, *args: P.args, **kwargs: P.kwargs) -> R | None:
        key = make_key(args, kwargs)
        return self.cache.get(key, self.ttl)

    def save(self, value: R, *args: P.args, **kwargs: P.kwargs) -> None:
        key = make_key(args, kwargs)
        self[key] = value

    # stdlib.lru_cache API
    def cache_clear(self) -> None:
        self.cache._root.clear()

    def clear(self) -> None:
        return self.cache_clear()


class AsyncLRUMethodWrapper[T, **P, R]:
    def __init__(self, method: Callable[Concatenate[T, P], Awaitable[R]], ttl: float | None) -> None:
        self.method: Callable[Concatenate[T, P], Awaitable[R]] = method
        self.ttl: float | None = ttl
        self.__doc__ = method.__doc__

    @overload
    def __get__(self, inst: None, owner: type[object] | None = None) -> Self: ...

    @overload
    def __get__(self, inst: T, owner: type[object] | None = None) -> AsyncLRUCache[P, R]: ...

    def __get__(self, inst: T | None, owner: type[object] | None = None) -> Self | AsyncLRUCache[P, R]:
        if inst is None:
            return self

        name = f"_async_lru_.{self.method.__name__}_{id(self)}"
        cached_method: AsyncLRUCache[P, R] | None = getattr(inst, name, None)
        if cached_method is None:
            bound_method: Callable[P, Awaitable[R]] = types.MethodType(self.method, inst)
            cached_method = AsyncLRUCache(bound_method, ttl=self.ttl)
            setattr(inst, name, cached_method)

        return cached_method


def async_lru_cache[T, **P, R](
    ttl: float | None = None,
) -> Callable[[Callable[Concatenate[T, P], Awaitable[R]]], AsyncLRUMethodWrapper[T, P, R]]:

    def wrapper(method: Callable[Concatenate[T, P], Awaitable[R]]) -> AsyncLRUMethodWrapper[T, P, R]:
        return AsyncLRUMethodWrapper(method, ttl=ttl)

    return wrapper


class _InMemoryCachedMethod[R](_CachedMethod[object, R]):
    @override
    def _get_cache(self, inst: object) -> TTLCacheAdapter[str, R]:
        return _ttl_from_callable(self.wrapped)


class _DiskCachedMethod[R](_CachedMethod[_HasTTLCache[Any], R]):
    @override
    def _get_cache(self, inst: _HasTTLCache[Any]) -> TTLCacheAdapter[str, R]:
        return inst.cache


def _normalize_key(key: tuple[str, ...] | str) -> tuple[list[str], str]:
    keys = key
    if isinstance(keys, str):
        keys = keys.split(".")

    *parent_keys, key = keys
    return parent_keys, key


def _async_lru_cache_no_args[T](
    fn: Callable[[], Awaitable[T]],
    cache: TTLCacheAdapter[Any, T] | None = None,
    *,
    key: tuple[str, ...] | str | None = None,
    ttl: float | None = None,
) -> CachedAsyncFunc[T]:

    parent_keys, key = _normalize_key(key or fn.__name__)
    cache = (cache or _ttl_from_callable(fn)).create_child(*parent_keys)
    lock = asyncio.Lock()

    @functools.wraps(fn)
    async def wrapper() -> T:
        with contextlib.suppress(KeyError):
            return cache.get_value(key, ttl)

        async with lock:
            with contextlib.suppress(KeyError):
                return cache.get_value(key, ttl)

            value = await fn()
            cache.save(key, value, ttl=ttl)
            return value

    call = cast("CachedAsyncFunc[T]", cast("object", wrapper))
    call.clear = lambda: cache.discard(key)
    call.get = lambda: cache.get(key, ttl)
    call.save = lambda val: cache.save(key, val, ttl=ttl)
    return call


def cached_method[T](
    key: tuple[str, ...] | str | None = None, *, ttl: float | None = None
) -> Callable[[Callable[[Any], Coroutine[Any, Any, T]]], _InMemoryCachedMethod[T]]:
    """Keep the last result of this method in memory until TTL expires

    TTL == None -> never expires"""

    def wrapper(method: Callable[[object], Awaitable[T]]) -> _InMemoryCachedMethod[T]:
        return _InMemoryCachedMethod(method, key, ttl)

    return wrapper


def disk_cached_method[T](
    key: tuple[str, ...] | str | None = None, *, ttl: float | None = None
) -> Callable[[Callable[[Any], Coroutine[Any, Any, T]]], _DiskCachedMethod[T]]:
    """Keep the last result of this method in memory until TTL expires

    Cached values will persist across runs (saved to cache.json file)"""

    def wrapper(method: _SupportsDiskCacheCallable[T]) -> _DiskCachedMethod[T]:
        return _DiskCachedMethod(method, key, ttl)

    return wrapper
