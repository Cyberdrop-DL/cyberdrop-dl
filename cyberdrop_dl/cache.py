from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import time
import types
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Concatenate, Generic, Protocol, Self, TypedDict, cast, final, overload, override

from typing_extensions import Sentinel, TypeVar

from cyberdrop_dl import __app_name__, __version__, aio
from cyberdrop_dl.constants import MISSING
from cyberdrop_dl.signature import dataclass_repr

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Generator, Mapping
    from pathlib import Path


_T = TypeVar("_T", default=str)
_R = TypeVar("_R", default=Any)
_KWARGS_MARKER = Sentinel("_KWARGS_MARKER")
logger = logging.getLogger(__name__)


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


@final
@dataclass_repr("_values")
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


def make_key(args: tuple[Any, ...], kwargs: Mapping[str, Any] | None = None) -> HashKey:
    """This is NOT the same logic as lru_cache
    - We sort the kwargs
    - We always ignore types"""
    if not kwargs:
        return HashKey(args)

    return HashKey((*args, _KWARGS_MARKER, *sorted(kwargs.items())))


@dataclass_repr("_cache", "_keys")
class TTLCacheAdapter(Generic[_T, _R]):
    def __init__(self, cache: dict[_T, Any], keys: tuple[_T, ...] = ()) -> None:
        self._cache: dict[_T, Any] = cache
        self._keys: tuple[_T, ...] = keys
        self.__root: dict[_T, _CachedValue[_R]] | None = None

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

    def __resolve_root(self) -> dict[_T, Any]:
        root = self._cache
        for key in self._keys:
            try:
                root = root.setdefault(key, {})
            except (KeyError, TypeError, ValueError, AttributeError):
                logger.exception(f"Invalid cache entry {self._lookup_path()}, ignoring")
                return {}

        return root

    @property
    def _root(self) -> dict[_T, _CachedValue[_R]]:
        if self.__root is None:
            self.__root = self.__resolve_root()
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
        self._root[key] = {
            "value": value,
            "ttl": ttl,
            "created_at": time.time(),
        }

    def __setitem__(self, key: _T, value: _R) -> None:
        self.save(key, value, ttl=None)

    def discard(self, key: _T) -> None:
        try:
            del self[key]
        except KeyError:
            return


@dataclasses.dataclass(frozen=True, eq=False)
class _AsyncLRUCache[**P, R, KeyT: str | HashKey]:
    """Like functools.lru_cache but for async callables

    Params for `fn` must be hashable"""

    fn: Callable[P, Awaitable[R]]
    ttl: float | None = None
    cache: TTLCacheAdapter[KeyT, R] = dataclasses.field(default_factory=lambda: TTLCacheAdapter({}))
    locks: aio.WeakAsyncLocks[KeyT] = dataclasses.field(default_factory=aio.WeakAsyncLocks)

    def __post_init__(self) -> None: ...

    def __setitem__(self, key: KeyT, value: R) -> None:
        self.cache.save(key, value, ttl=self.ttl)

    def _make_key(self, *args: P.args, **kwargs: P.kwargs) -> KeyT:
        raise NotImplementedError

    async def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        key = self._make_key(*args, **kwargs)
        with contextlib.suppress(LookupError):
            return self.cache.get_value(key, self.ttl)

        async with self.locks[key]:
            with contextlib.suppress(LookupError):
                return self.cache.get_value(key, self.ttl)

            self[key] = result = await self.fn(*args, **kwargs)
            return result

    def get(self, *args: P.args, **kwargs: P.kwargs) -> R | None:
        key = self._make_key(*args, **kwargs)
        return self.cache.get(key, self.ttl)

    def save(self, value: R, *args: P.args, **kwargs: P.kwargs) -> None:
        key = self._make_key(*args, **kwargs)
        self[key] = value

    # stdlib.lru_cache API
    def cache_clear(self) -> None:
        self.cache._root.clear()

    def clear(self) -> None:
        return self.cache_clear()


class AsyncLRUCache[**P, R](_AsyncLRUCache[P, R, HashKey]):
    @override
    def _make_key(self, *args: P.args, **kwargs: P.kwargs) -> HashKey:
        return make_key(args, kwargs)


@dataclass_repr("_method", "_ttl", "_name")
class AsyncLRUMethodWrapper[T, **P, R]:
    def __init__(self, method: Callable[Concatenate[T, P], Awaitable[R]], ttl: float | None) -> None:
        self._method: Callable[Concatenate[T, P], Awaitable[R]] = method
        self._ttl: float | None = ttl
        self._name: str = f"_async_lru_.{method.__name__}_{id(self)}"
        self.__doc__ = method.__doc__

    @overload
    def __get__(self, inst: None, owner: type[object] | None = None) -> Self: ...

    @overload
    def __get__(self, inst: T, owner: type[object] | None = None) -> AsyncLRUCache[P, R]: ...

    def __get__(self, inst: T | None, owner: type[object] | None = None) -> Self | AsyncLRUCache[P, R]:
        if inst is None:
            return self

        cached_method: AsyncLRUCache[P, R] | None = getattr(inst, self._name, None)
        if cached_method is None:
            bound_method: Callable[P, Awaitable[R]] = types.MethodType(self._method, inst)
            cached_method = AsyncLRUCache(bound_method, ttl=self._ttl)
            setattr(inst, self._name, cached_method)

        return cached_method


class _HasTTLCache[T](Protocol):
    @property
    def cache(self) -> TTLCacheAdapter[str, T]: ...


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
) -> _AsyncLRUCache[[], T, str]:

    parent_keys, key = _normalize_key(key or fn.__name__)
    if cache is None:
        cache = TTLCacheAdapter({})

    class SingleKeyAsyncLRUCache[R](_AsyncLRUCache[[], R, str]):
        # Use the key as-is to make sure the cache is JSONable
        @override
        def _make_key(self) -> str:
            return key

        @override
        def cache_clear(self) -> None:
            # Do not clear the entire cache, just our entry
            self.cache.discard(key)

    return SingleKeyAsyncLRUCache(fn, ttl, cache=cache.create_child(*parent_keys))


@dataclass_repr("_method", "_ttl", "_key", "_name")
class _DiskCachedMethod[T: _HasTTLCache[Any], R]:
    """Use as a method decorator."""

    def __init__(
        self, method: Callable[[Any], Awaitable[R]], key: tuple[str, ...] | str | None, ttl: float | None
    ) -> None:
        self._method: Callable[[Any], Awaitable[R]] = method
        self._key: tuple[str, ...] | str = key or method.__name__
        self._ttl: float | None = ttl
        self._name: str = f"_cached_method_.{method.__name__}_{id(self)}"
        self.__doc__ = method.__doc__

    def _get_cache(self, inst: T, /) -> TTLCacheAdapter[str, R]:
        return inst.cache

    @overload
    def __get__(self, inst: None, owner: type[object] | None = None) -> Self: ...

    @overload
    def __get__(self, inst: T, owner: type[object] | None = None) -> _AsyncLRUCache[[], R, str]: ...

    def __get__(self, inst: T | None, owner: type[object] | None = None) -> _AsyncLRUCache[[], R, str] | Self:
        if inst is None:
            return self

        cached_method: _AsyncLRUCache[[], R, str] | None = getattr(inst, self._name, None)
        if cached_method is None:
            bound_method: Callable[[], Awaitable[R]] = types.MethodType(self._method, inst)
            cache = self._get_cache(inst)
            cached_method = _async_lru_cache_no_args(bound_method, cache, key=self._key, ttl=self._ttl)
            setattr(inst, self._name, cached_method)

        return cached_method


def cached_method[T, **P, R](
    ttl: float | None = None,
) -> Callable[[Callable[Concatenate[T, P], Awaitable[R]]], AsyncLRUMethodWrapper[T, P, R]]:
    """Like `functools.lru_cache` but for async callables

    - `self` is ignored from params
    - Each instance will have its own unique cache
    - Params in the method must be hashable

    Multiple concurrent calls with the same args will only execute the inner method once.
    """

    def wrapper(method: Callable[Concatenate[T, P], Awaitable[R]]) -> AsyncLRUMethodWrapper[T, P, R]:
        return AsyncLRUMethodWrapper(method, ttl=ttl)

    return wrapper


def disk_cached_method[T: _HasTTLCache[Any], R](
    key: tuple[str, ...] | str | None = None, *, ttl: float | None = None
) -> Callable[[Callable[[T], Coroutine[Any, Any, R]]], _DiskCachedMethod[T, R]]:
    """Keep the last result of this method in memory until TTL expires

    Cached values will persist across runs (saved to `cache.json` file)

    Only works with methods that take no arguments (other that `self`)"""

    def wrapper(method: Callable[[T], Awaitable[R]]) -> _DiskCachedMethod[T, R]:
        return _DiskCachedMethod(method, key, ttl)

    return wrapper
