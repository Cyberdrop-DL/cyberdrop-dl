from __future__ import annotations

from typing import TYPE_CHECKING, Concatenate, overload

import yarl
from typing_extensions import TypeIs, deprecated

from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.utils import Deduper, b64, is_blob_or_svg

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from cyberdrop_dl.url_objects import AbsoluteHttpURL

__tracebackhide__ = True

type StringContainerButNotString = list[str] | tuple[str, ...] | set[str] | frozenset[str]


def fix_query_params_encoding(link: str) -> str:
    if "?" not in link:
        return link
    parts, query_and_frag = link.split("?", 1)
    query_and_frag = query_and_frag.replace("+", "%20")
    return f"{parts}?{query_and_frag}"


def fix_multi_slashes(url: str) -> str:
    import re

    return re.sub(r"(^/|https?:/)/+", r"\1/", url, count=1)


def str_to_url(url: str) -> yarl.URL:
    if not url:
        raise ValueError("Empty URL", url)

    if is_blob_or_svg(url):
        raise ValueError(f"Invalid URL (Blob): {url}")

    clean_url = fix_multi_slashes(fix_query_params_encoding(url))
    return yarl.URL(clean_url, encoded="%" in clean_url)


def parse_http_url(
    link: yarl.URL | str,
    relative_to: AbsoluteHttpURL | None = None,
    *,
    trim: bool = True,
) -> AbsoluteHttpURL:
    """Parse a string into an absolute URL, handling relative URLs, encoding and optionally removes trailing slash (trimming)."""

    url = link if is_url(link) else str_to_url(link)
    url = resolve_url(url, relative_to)
    check_url(url)
    if not trim:
        return url
    return remove_trailing_slash(url)


def resolve_url(url: yarl.URL, origin: AbsoluteHttpURL | None) -> AbsoluteHttpURL:
    if not _is_absolute_http_url(url):
        if origin:
            url = origin.join(url)
        elif url.absolute:
            url = url.with_scheme("https")
        else:
            raise ValueError("Relative URL with no known origin", url)

    if url.absolute and not url.scheme:
        url = url.with_scheme(origin.scheme if origin else "https")
    if not _is_absolute_http_url(url):
        raise ValueError(f"Unable to parse an absolute URL from {url}")
    return url


def check_url(url: yarl.URL) -> None:
    if not url.host:
        raise ValueError("URL has no host", url)
    if "." not in url.host and url.host != "localhost":
        raise ValueError("URL has no TLD", url)


def remove_trailing_slash(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
    if url.name or url.path == "/":
        return url
    return url.parent.with_fragment(url.fragment).with_query(url.query)


def ensure_trailing_slash(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
    if not url.name or url.path == "/":
        return url
    return url.with_path((url / "").path, keep_query=True, keep_fragment=True)


def matches_any_host(url: yarl.URL, hosts: StringContainerButNotString) -> bool:
    if not url.host:
        return False

    assert not isinstance(hosts, str)
    for host in hosts:
        if host in url.host:
            return True
        if host.startswith(("https://", "http://")) and yarl.URL(host).host == url.host:
            return True

    return False


def _is_absolute_http_url(url: yarl.URL) -> TypeIs[AbsoluteHttpURL]:
    return url.absolute and url.scheme in {"http", "https"}


@deprecated("use filter_query")
def remove_query_params[T: yarl.URL](url: T, keep: tuple[str, ...]) -> T:
    return filter_query(url, keep=keep)


def is_ip_address(address: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    else:
        return True


def is_url(obj: object) -> TypeIs[yarl.URL]:
    return type(obj) is yarl.URL


@overload
def sort_query(item: Mapping[str, str]) -> list[tuple[str, str]]: ...


@overload
def sort_query[T: yarl.URL](item: T) -> T: ...


def sort_query[T: yarl.URL](item: Mapping[str, str] | T) -> list[tuple[str, str]] | T:
    if is_url(item):
        return item.with_query(sort_query(item.query))

    return sorted(item.items())


@overload
def filter_query(
    item: Mapping[str, str], keep: StringContainerButNotString = (), *, remove: StringContainerButNotString = ()
) -> list[tuple[str, str]]: ...


@overload
def filter_query[T: yarl.URL](
    item: T, keep: StringContainerButNotString = (), *, remove: StringContainerButNotString = ()
) -> T: ...


def filter_query[T: yarl.URL](
    item: Mapping[str, str] | T, keep: StringContainerButNotString = (), *, remove: StringContainerButNotString = ()
) -> list[tuple[str, str]] | T:
    """Remove keys by name

    if `remove` is supplied, remove any key with a matching name
    if `keep` is supplied, remove any key not with a matching name
    """
    if is_url(item):
        return item.with_query(filter_query(item.query, keep, remove=remove))

    assert keep or remove, "You should provide keep or remove options"
    assert not (keep and remove), "You should provide keep or remove, but not both"

    if keep:

        def should_keep(val: object) -> bool:
            return val in keep

    else:

        def should_keep(val: object) -> bool:
            return val not in remove

    return [(name, value) for name, value in item.items() if should_keep(name)]


def path_qs(url: yarl.URL) -> str:
    return url.path_qs


def path_qs_frag(url: yarl.URL) -> str:
    return f"{url.path_qs}#{url.fragment}" if url.fragment else url.path_qs


def path_frag(url: yarl.URL) -> str:
    return f"{url.path}#{url.fragment}" if url.fragment else url.path


def reverse_dns_name(host: str) -> tuple[str, ...]:
    return tuple(reversed(host.split(".")))


def is_within_domain(root_domain: str, host: str) -> bool:
    host = host.lower().removeprefix("www.")
    root_domain = root_domain.lower().removeprefix("www.")
    return (host == root_domain) or host.endswith("." + root_domain.removeprefix("."))


def _second_to_last_part(url: yarl.URL) -> str:
    match url.parts:
        case [_, *_, previous_part, _]:
            return previous_part
        case _:
            return ""


def name_from_url(url: yarl.URL) -> str:
    """Get the last part of the URL, ignoring a (single) trailing slash

    NOTE: this could still return an empty string"""
    if not url.absolute:
        return ""

    if url.name:
        return url.name
    return _second_to_last_part(url)


def suffix_from_url(url: yarl.URL) -> str:
    """Get suffix of last part of the URL, ignoring a (single) trailing slash

    NOTE: this could still return an empty string"""
    if not url.absolute:
        return ""

    if url.name:
        return url.suffix

    stem, _, suffix = _second_to_last_part(url).rpartition(".")
    return f".{suffix}" if stem and suffix else ""


def basic_auth(username: str, password: str) -> str:
    token = b64.encode(f"{username}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


class URLDeduper(Deduper[str]):
    def __init__(self, url_id: Callable[[yarl.URL], str] = str) -> None:

        def get_key(url: yarl.URL) -> str:
            return url_id(sort_query(url))

        super().__init__(get_key)

    def wrap_paginated[**P, T](
        self,
        fn: Callable[Concatenate[AbsoluteHttpURL, P], T],
    ) -> Callable[Concatenate[AbsoluteHttpURL, P], T]:

        def wrapper(url: AbsoluteHttpURL, *args: P.args, **kwargs: P.kwargs) -> T:
            if url in self:
                raise ScrapeError("Infinite pages", f"{url} was already scraped during pagination")

            return fn(url, *args, **kwargs)

        return wrapper
