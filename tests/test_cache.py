import asyncio
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from cyberdrop_dl import __version__
from cyberdrop_dl.appdata import AppData
from cyberdrop_dl.cache import (
    AsyncLRUCache,
    AsyncLRUMethodWrapper,
    HashKey,
    TTLCacheAdapter,
    _async_lru_cache_no_args,
    _DiskCachedMethod,
    _normalize_key,
    cache_context,
    cached_method,
    disk_cached_method,
    make_key,
)
from cyberdrop_dl.manager import Manager
from cyberdrop_dl.utils import json


def test_cache_file_is_not_saved_outside_ctx(appdata: AppData) -> None:
    manager = Manager(appdata=appdata)
    cache_file = manager.appdata.cache_file
    manager.cache["test"] = 1
    assert manager.cache == {"test": 1}
    assert not cache_file.exists()


def test_cache_file_is_saved_in_ctx(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache_file.txt"
    cache: dict[str, Any] = {}
    with cache_context(cache_file, cache):
        cache["test"] = 1
        assert cache == {"test": 1}
        assert cache_file.is_file()

    assert cache_file.is_file()
    assert json.loads(cache_file.read_text(encoding="utf8")) == {"test": 1, "version": __version__}


def test_ttl_cache_creation() -> None:
    cache = {}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))
    assert cache == {}
    assert ttl_cache.get("account") is None
    assert cache == {"a": {"b": {}}}


def test_ttl_cache_add() -> None:
    cache = {}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))
    assert ttl_cache._lookup_path("account") == ("a", "b", "account")
    ttl_cache.save("account", 123, ttl=60)
    assert cache == {
        "a": {
            "b": {
                "account": {
                    "value": 123,
                    "ttl": 60,
                    "created_at": pytest.approx(time.time()),
                },
            },
        },
    }


def test_ttl_cache_get() -> None:
    cache = {}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))
    key, ttl = "account", 1
    ttl_cache.save(key, 123, ttl=ttl)
    assert ttl_cache[key] == 123

    with pytest.raises(KeyError):
        ttl_cache["invalid_key"]

    assert ttl_cache.get(key) == 123
    time.sleep(ttl + 0.1)
    assert ttl_cache.get(key) is None
    assert cache == {"a": {"b": {}}}
    ttl_cache[key] = "abc"
    assert ttl_cache.get(key) == "abc"
    assert ttl_cache[key] == "abc"
    assert cache == {
        "a": {
            "b": {
                key: {
                    "value": "abc",
                    "ttl": None,
                    "created_at": pytest.approx(time.time()),
                },
            },
        },
    }


def test_invalid_cache(logs: pytest.LogCaptureFixture) -> None:
    cache = {"a": [1, 2, 5]}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))

    ttl_cache["key"] = 4
    assert cache == {"a": [1, 2, 5]}
    assert ttl_cache._root == {
        "key": {
            "value": 4,
            "ttl": None,
            "created_at": pytest.approx(time.time()),
        },
    }
    assert logs.messages == ["Invalid cache entry ('a', 'b'), ignoring"]


async def test_cache_fn_no_args() -> None:
    call = 0
    cache = {}
    adapter = TTLCacheAdapter(cache, keys=("nested",))

    async def update() -> int:
        nonlocal call
        call += 1
        return call

    fn = _async_lru_cache_no_args(update, adapter)
    assert await fn() == 1
    assert await fn() == 1

    fn = _async_lru_cache_no_args(update, adapter, ttl=0.2)
    assert await fn() == 1
    assert await fn() == 1

    fn2 = _async_lru_cache_no_args(update, adapter, key="update2", ttl=0.2)
    assert await fn2() == 2
    assert await fn2() == 2
    await asyncio.sleep(0.2 + 0.1)
    assert await fn2() == 3
    assert cache == {
        "nested": {
            "update": {
                "value": 1,
                "ttl": None,
                "created_at": mock.ANY,
            },
            "update2": {
                "value": 3,
                "ttl": 0.2,
                "created_at": mock.ANY,
            },
        }
    }
    fn.clear()
    plain = cache["nested"]
    assert "update" not in plain
    assert "update2" in plain
    assert await fn() == 4


class Spy[T]:
    def __init__(self, value: T) -> None:
        self.value: T = value
        self.calls: int = 0

    async def __call__(self) -> T:
        self.calls += 1
        return self.value


async def test__async_lru_cache_w_key_concurrent_calls_execute_only_once() -> None:
    spy = Spy("test 2")

    async def factory() -> object:
        await asyncio.sleep(0.02)
        return await spy()

    factory = _async_lru_cache_no_args(factory, ttl=60)
    results = await asyncio.gather(*(factory() for _ in range(10)))
    assert len(set(results)) == 1
    assert spy.calls == 1


async def test_cache_returns_same_value_while_not_expired() -> None:
    ttl = 0.5
    spy = Spy("test 1")

    factory = _async_lru_cache_no_args(spy.__call__, ttl=ttl)
    first = await factory()
    second = await factory()

    assert first == second
    assert spy.calls == 1
    await asyncio.sleep(ttl + 0.1)
    _ = await factory()
    assert spy.calls == 2


async def test_ttl_cache_method() -> None:
    cache: dict[str, Any] = {}
    calls = 0

    class A:
        def __init__(self) -> None:
            self.cache: TTLCacheAdapter[Any] = TTLCacheAdapter(cache)

        @disk_cached_method(ttl=0.2)
        async def compute(self) -> int:
            nonlocal calls
            calls += 1
            return calls

    inst = A()
    assert type(inst.compute) is not _DiskCachedMethod
    assert await inst.compute() == 1
    assert await inst.compute() == 1
    inst.compute.clear()
    assert await inst.compute() == 2
    await asyncio.sleep(0.2 + 0.1)
    assert await inst.compute() == 3


def test_stored_ttl_is_used_when_caller_does_not_pass_one() -> None:
    cache = {}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))
    ttl_cache.save("account", 123, ttl=60)

    # No TTL passed -> the entry's own TTL applies, so this is still valid.
    assert ttl_cache["account"] == 123
    assert ttl_cache.get("account") == 123


def test_shorter_ttl_expires_an_entry_saved_with_a_longer_one() -> None:
    cache = {}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))
    # Written 10s ago under a 60s TTL, i.e. still valid by its own TTL.
    ttl_cache.save("account", 123, ttl=60)
    cache["a"]["b"]["account"]["created_at"] = time.time() - 10

    assert ttl_cache.get("account", 5) is None
    assert cache == {"a": {"b": {}}}


def test_longer_ttl_keeps_an_entry_saved_with_a_shorter_one() -> None:
    cache = {}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))
    ttl_cache.save("account", 123, ttl=5)
    cache["a"]["b"]["account"]["created_at"] = time.time() - 10

    assert ttl_cache.get("account", 60) == 123
    assert ttl_cache.get("account") is None


async def test__async_lru_cache_w_key_uses_its_own_ttl_over_the_stored_one() -> None:
    cache = {}
    adapter: TTLCacheAdapter[Any] = TTLCacheAdapter(cache)
    spy = Spy("new")

    # Simulates an entry written by an older version that used a much longer TTL.
    key = "token"
    adapter.save(key, "stale", ttl=3600)
    cache[key]["created_at"] = time.time() - 600

    new_ttl = 60
    fn = _async_lru_cache_no_args(spy, adapter, key=key, ttl=new_ttl)
    assert await fn() == "new"
    assert spy.calls == 1
    assert cache[key]["ttl"] == new_ttl


@pytest.mark.parametrize(
    ("key", "expected_parent_keys", "expected_key"),
    [
        ("key", [], "key"),
        ("parent.inner", ["parent"], "inner"),
        ("a.b.c", ["a", "b"], "c"),
    ],
)
def test_normalize_key(key: tuple[str, ...], expected_parent_keys: list[str,], expected_key: str) -> None:
    parents, real_key = _normalize_key(key)
    assert parents == expected_parent_keys
    assert real_key == expected_key


def test_ttl_child() -> None:
    cache = {}
    ttl_cache = TTLCacheAdapter(cache, ("a", "b"))
    ttl_cache["c"] = 1

    assert cache == {
        "a": {
            "b": {
                "c": {
                    "value": 1,
                    "ttl": None,
                    "created_at": mock.ANY,
                }
            }
        }
    }
    assert ttl_cache.create_child() is ttl_cache
    inner = ttl_cache.create_child("d")
    inner["f"] = 2
    assert cache == {
        "a": {
            "b": {
                "c": {
                    "value": 1,
                    "ttl": None,
                    "created_at": mock.ANY,
                },
                "d": {
                    "f": {
                        "value": 2,
                        "ttl": None,
                        "created_at": mock.ANY,
                    }
                },
            }
        }
    }


class TestHashKey:
    def test_hash_key_equality(self) -> None:
        a = HashKey((1, "hello"))
        b = HashKey((1, "hello"))

        assert a == b
        assert hash(a) == hash(b)

    def test_hash_key_inequality(self) -> None:
        assert HashKey((1,)) != HashKey((2,))
        assert HashKey((1,)) != HashKey((1, 2))

    def test_hash_key_only_equals_hash_key(self) -> None:
        key = HashKey((1,))

        assert key != (1,)
        assert key != object()


class TestMakeKey:
    def test_make_key_without_kwargs(self) -> None:
        assert make_key((1, 2)) == make_key((1, 2), {})
        assert make_key((1, 2)) != make_key((1,))

    def test_make_key_sorts_kwargs(self) -> None:
        a = make_key((), {"a": 1, "b": 2})
        b = make_key((), {"b": 2, "a": 1})

        assert a == b
        assert hash(a) == hash(b)

    def test_make_key_distinguishes_args_from_kwargs(self) -> None:
        assert make_key((1,)) != make_key((), {"a": 1})

    def test_make_key_distinguishes_kwargs_values(self) -> None:
        assert make_key((), {"a": 1}) != make_key((), {"a": 2})

    def test_make_key_ignores_argument_types_when_equal(self) -> None:
        assert make_key((1,)) == make_key((True,))


async def test_cache_miss_calls_function() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1
        return value * 2

    cached = AsyncLRUCache(fn)

    assert await cached(5) == 10
    assert calls == 1


async def test_cache_hit_does_not_call_function_again() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1
        return value * 2

    cached = AsyncLRUCache(fn)

    assert await cached(5) == 10
    assert await cached(5) == 10
    assert calls == 1


async def test_different_arguments_have_different_entries() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1
        return value * 2

    cached = AsyncLRUCache(fn)

    assert await cached(1) == 2
    assert await cached(2) == 4
    assert calls == 2


async def test_kwargs_order_does_not_affect_cache_key() -> None:
    calls = 0

    async def fn(**kwargs: int) -> int:
        nonlocal calls
        calls += 1
        return sum(kwargs.values())

    cached = AsyncLRUCache(fn)

    assert await cached(a=1, b=2) == 3
    assert await cached(b=2, a=1) == 3
    assert calls == 1


async def test_concurrent_calls_are_deduplicated() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return value * 2

    cached = AsyncLRUCache(fn)
    count = 20
    results = await asyncio.gather(*(cached(5) for _ in range(count)))

    assert results == [10] * count
    assert calls == 1


async def test_different_keys_can_run_concurrently() -> None:
    started: set[int] = set()
    release = asyncio.Event()

    async def fn(value: int) -> int:
        started.add(value)
        await release.wait()
        return value

    cached = AsyncLRUCache(fn)

    tasks = [
        asyncio.create_task(cached(1)),
        asyncio.create_task(cached(2)),
    ]

    try:
        for _ in range(100):
            if len(started) == 2:
                break
            await asyncio.sleep(0.001)

        assert started == {1, 2}
    finally:
        release.set()

    assert await asyncio.gather(*tasks) == [1, 2]


async def test_failed_call_is_not_cached() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1

        if calls == 1:
            raise ValueError("boom")

        return value

    cached = AsyncLRUCache(fn)

    with pytest.raises(ValueError, match="boom"):
        await cached(5)

    assert await cached(5) == 5
    assert calls == 2


async def test_cache_clear() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1
        return value

    cached = AsyncLRUCache(fn)

    await cached(1)
    cached.cache_clear()
    await cached(1)
    assert calls == 2


async def test_cache_clear_alias() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1
        return value

    cached = AsyncLRUCache(fn)

    await cached(1)
    cached.clear()
    await cached(1)

    assert calls == 2


async def test_get_and_save() -> None:
    async def fn(value: int) -> int:
        return value * 2

    cached = AsyncLRUCache(fn)
    assert cached.get(5) is None
    cached.save(100, 5)
    assert cached.get(5) == 100
    assert await cached(5) == 100


async def test_cached_none() -> None:
    calls = 0

    async def fn() -> None:
        nonlocal calls
        calls += 1

    cached = AsyncLRUCache(fn)
    assert await cached() is None
    assert await cached() is None
    assert calls == 1


async def test_cache_expires_after_ttl() -> None:
    calls = 0

    async def fn(value: int) -> int:
        nonlocal calls
        calls += 1
        return value

    ttl = 0.05
    cached = AsyncLRUCache(fn, ttl)

    assert await cached(1) == 1
    assert await cached(1) == 1
    assert calls == 1

    await asyncio.sleep(ttl * 2)

    assert await cached(1) == 1
    assert calls == 2


async def test_get_respects_ttl() -> None:
    async def fn(value: int) -> int:
        return value

    ttl = 0.05
    cached = AsyncLRUCache(fn, ttl)
    cached.save(123, 1)
    assert cached.get(1) == 123
    await asyncio.sleep(ttl * 2)
    assert cached.get(1) is None


async def test_method_is_cached_per_instance() -> None:
    class TestClass:
        def __init__(self) -> None:
            self.calls: int = 0

        @cached_method()
        async def calculate(self, value: int) -> int:
            self.calls += 1
            return value * 2

    a = TestClass()
    b = TestClass()

    assert await a.calculate(5) == 10
    assert await a.calculate(5) == 10
    assert a.calls == 1
    assert await b.calculate(2) == 4
    assert b.calls == 1


async def test_different_instances_have_independent_caches() -> None:
    class TestClass:
        @cached_method()
        async def calculate(self, _: int) -> object:
            return object()

    a = TestClass()
    b = TestClass()

    result_a = await a.calculate(1)
    result_b = await b.calculate(1)

    assert result_a is not result_b


async def test_different_methods_have_independent_caches() -> None:
    class TestClass:
        @cached_method()
        async def first(self) -> str:
            return "first"

        @cached_method()
        async def second(self) -> str:
            return "second"

    obj = TestClass()

    assert await obj.first() == "first"
    assert await obj.second() == "second"


async def test_same_method_name_in_different_classes() -> None:
    class First:
        @cached_method()
        async def calculate(self) -> str:
            return "first"

    class Second:
        @cached_method()
        async def calculate(self) -> str:
            return "second"

    assert await First().calculate() == "first"
    assert await Second().calculate() == "second"


async def test_descriptor_class_access() -> None:
    class TestClass:
        @cached_method()
        async def calculate(self, value: int) -> int:
            return value

    assert isinstance(TestClass.calculate, AsyncLRUMethodWrapper)

    obj = TestClass()
    assert isinstance(obj.calculate, AsyncLRUCache)


async def test_method_ttl() -> None:
    class TestClass:
        def __init__(self) -> None:
            self.calls: int = 0

        @cached_method()
        async def calculate(self) -> int:
            self.calls += 1
            return self.calls

    obj = TestClass()
    assert obj.calculate.ttl is None
    assert await obj.calculate() == 1
    assert await obj.calculate() == 1
    assert obj.calls == 1
