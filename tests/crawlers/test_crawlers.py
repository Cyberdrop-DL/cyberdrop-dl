from __future__ import annotations

import re
from collections.abc import Callable, Generator, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

import tests
from cyberdrop_dl.crawlers.crawler import CrawlerInfo, _SupportedDomains, compose_ep_name
from cyberdrop_dl.scrape_mapper import ScrapeMapper
from cyberdrop_dl.url_objects import AbsoluteHttpURL, MediaItem, ScrapeItem
from cyberdrop_dl.utils import json
from cyberdrop_dl.utils.urls import parse_http_url

from . import test_cases

if TYPE_CHECKING:
    from cyberdrop_dl.crawlers.crawler import Crawler
    from cyberdrop_dl.manager import Manager
    from tests.crawlers.test_cases import Result


REPO_ROOT = Path(tests.__file__).parent.parent


def _crawler_mock(func: str = "handle_media_item") -> mock._patch[mock.AsyncMock]:
    return mock.patch(f"cyberdrop_dl.crawlers.crawler.Crawler.{func}", new_callable=mock.AsyncMock)


_TEST_DATA: test_cases.TestData = {}


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if not _TEST_DATA:
        _TEST_DATA.update(test_cases.load_cases())

    if "test_case" in metafunc.fixturenames:
        valid_domains = set(_TEST_DATA)
        domains_to_tests: list[str] = getattr(metafunc.config, "test_crawlers_domains", [])
        for domain in domains_to_tests:
            assert domain in valid_domains, f"{domain = } is not a valid or has not tests defined"

        cases = {domain: cases for domain, cases in _TEST_DATA.items() if domain in domains_to_tests}
        all_test_cases = test_cases.parse_cases(cases)
        metafunc.parametrize("test_case", all_test_cases, ids=lambda case: case.test_id)


@pytest.mark.crawler_test_case
async def test_crawler(running_manager: Manager, test_case: test_cases.CrawlerTestCase) -> None:
    if test_case.skip:
        pytest.skip(reason=test_case.skip if isinstance(test_case.skip, str) else "")

    running_manager.config.network.flaresolverr = AbsoluteHttpURL("http://localhost:8191")

    if test_case.args:
        running_manager._config = running_manager.config | running_manager.config.parse_args(test_case.args)

    with _crawler_mock() as func:
        async with ScrapeMapper(running_manager)() as scrape_mapper:
            await running_manager.http_client.load_cookie_files([REPO_ROOT / "cookies.txt"])
            await scrape_mapper.run()
            cls = next(
                (crawler for crawler in scrape_mapper.crawlers.values() if test_case.domain == crawler.DOMAIN),
                None,
            )
            assert cls, f"{test_case.domain} is not a valid crawler domain. Test case is invalid"
            crawler = scrape_mapper._factory(cls)
            await crawler.__async_init__()
            item = ScrapeItem.from_url(crawler.parse_url(test_case.url))
            item.download_folder = running_manager.config.download_folder
            await crawler.run(item)

    results: list[MediaItem] = sorted((call.args[0] for call in func.call_args_list), key=lambda x: str(x.url))
    count = test_case.count or len(test_case.results)
    _assert_n_results(test_case, len(results))
    if count:
        func.assert_awaited()
        _validate_results(test_case, results)


def _assert_n_results(test_case: test_cases.CrawlerTestCase, n_results: int) -> None:
    count = test_case.count or len(test_case.results)
    if isinstance(count, Sequence):
        assert n_results in count
    else:
        assert count == n_results


class _NOT_NONE:  # noqa: N801, PLW1641
    def __eq__(self, other: object) -> bool:
        return other is not None

    def __ne__(self, other: object) -> bool:
        return other is None

    def __repr__(self) -> str:
        return "<NOT_NONE>"


NOT_NONE = _NOT_NONE()


def _sort_expected(test_case: test_cases.CrawlerTestCase) -> list[tuple[tuple[str, int], Result]]:

    gen = (((case["url"], idx), case) for idx, case in enumerate(test_case.results, 1))

    return sorted(gen, key=lambda x: x[1][test_case.sort_by])


def _validate_results(test_case: test_cases.CrawlerTestCase, results: list[MediaItem]) -> None:
    expected_results = _sort_expected(test_case)
    results = sorted(results, key=lambda x: getattr(x, test_case.sort_by))
    for (index, expected), media_item in zip(expected_results, results, strict=False):
        for attr_name, expected_value in expected.items():
            result_value = getattr(media_item, attr_name)
            if attr_name == "metadata" and result_value:
                result_value = json.loads(json.dumps(result_value))

            _compare_values(attr_name, index, _normalize_expected_value(expected_value), result_value)


def _normalize_expected_value(expected_value: Any) -> Any:
    match expected_value:
        case "ANY":
            return mock.ANY
        case "NOT_NONE":
            return NOT_NONE
        case tuple() | list():
            return type(expected_value)(map(_normalize_expected_value, expected_value))
        case dict():
            return {k: _normalize_expected_value(v) for k, v in expected_value.items()}
        case _:
            return expected_value


def _compare_values(attr_name: str, index: tuple[str, int], expected_value: Any, result_value: Any) -> None:
    if isinstance(result_value, Path):
        result_value = result_value.as_posix()
    if type(result_value) is AbsoluteHttpURL:
        result_value = str(result_value)

    match expected_value:
        case type():
            msg = f"{attr_name} for result#{index} is {type(result_value)!r}, expected {expected_value!r}"
            assert isinstance(result_value, expected_value), msg

        case str() if expected_value.startswith("re:"):
            expected_value = expected_value.removeprefix("re:")
            msg = f"{attr_name} for result#{index} is different, {result_value = } does not match {expected_value!r}"
            assert re_search(expected_value, result_value), msg

        case dict():
            assert isinstance(result_value, dict)
            assert len(result_value) >= len(expected_value)
            assert set(expected_value).issubset(result_value)

            for key, item_a in expected_value.items():
                item_b = result_value[key]
                _compare_values(f"{attr_name}[{key}]", index, item_a, item_b)

        case tuple() | list():
            assert isinstance(result_value, (tuple, list))
            assert len(result_value) == len(expected_value)

            for idx, (item_a, item_b) in enumerate(zip(expected_value, result_value, strict=True)):
                _compare_values(f"{attr_name}[{idx}]", index, item_a, item_b)

        case _:
            assert expected_value == result_value, f"{attr_name} for result#{index} is different"


def _re_search(expected: str, result: object) -> re.Match[str] | None:
    try:
        return re.search(expected, str(result))
    except re.error:
        pass


def re_search(expected: str, result: str) -> re.Match[str] | None:
    return _re_search(expected, result) or _re_search(re.escape(expected), result)


@pytest.mark.parametrize(
    ("url", "filename"),
    [
        (
            "https://techdigitalspace.com/wp-content/uploads/2025/11/Valve-Steam-Machine-2.jpg",
            "Valve-Steam-Machine-2.jpg",
        ),
        (
            "https://simpcity.su/attachments/273974549_106860831858568_7219174579013873561_n-jpg.40743",
            "273974549_106860831858568_7219174579013873561_n.jpg",
        ),
        (
            "https://storage.googleapis.com/gweb-uniblog-publish-prod/images/Android_14-Hero_image-P8P.width-1300.png",
            "Android_14-Hero_image-P8P.width-1300.png",
        ),
    ],
)
async def test_direct_http_crawler(running_manager: Manager, url: str, filename: str) -> None:
    test_case = test_cases.CrawlerTestCase(domain="no_crawler", url=url, results=[{"url": url, "filename": filename}])

    with _crawler_mock() as func:
        async with ScrapeMapper(running_manager)() as scrape_mapper:
            crawler = scrape_mapper._direct_http
            await scrape_mapper.run()
            item = ScrapeItem(
                url=parse_http_url(test_case.url),
                download_folder=running_manager.config.download_folder,
            )
            await crawler.fetch(item)

    results: list[MediaItem] = sorted((call.args[0] for call in func.call_args_list), key=lambda x: str(x.url))
    func.assert_awaited()
    _validate_results(test_case, results)


def test_invalid_crawler_modules_should_raise_import_error() -> None:
    from cyberdrop_dl.crawlers import Registry

    with pytest.raises(ImportError, match="Could not import crawlers from module"):
        Registry._import_module("cyberdrop_dl.crawler.fake_crawler_12345")


def test_public_methods_have_error_handling_wrapper() -> None:
    import inspect

    from cyberdrop_dl.crawlers import Registry
    from cyberdrop_dl.crawlers.crawler import Crawler
    from cyberdrop_dl.utils.errors import is_error_wrapped

    def returns_none(func: Callable[..., Any]) -> bool:
        return_ = inspect.signature(func).return_annotation
        return return_ == "None" or return_ is type(None)

    def public_methods(cls: type) -> Iterable[tuple[str, Callable[..., Any]]]:
        return (
            (name, method)
            for name, method in inspect.getmembers(cls, predicate=inspect.isfunction)
            if not name.startswith("_")
        )

    base_methods = {name for name, _ in public_methods(Crawler)}

    def unsafe_public_methods(cls: type) -> Generator[str]:
        return (
            name
            for name, method in public_methods(cls)
            if name not in base_methods and not is_error_wrapped(method) and returns_none(method)
        )

    errors: list[Exception] = []
    for crawler in sorted(Registry.get_crawlers(generic=True), key=lambda x: x.__name__):
        unwrapped_methods = sorted(unsafe_public_methods(crawler))
        if unwrapped_methods:
            errors.append(ValueError(crawler.__name__, unwrapped_methods))

    if errors:
        exc = BaseExceptionGroup("Some crawler has unsafe public methods that could crash CDL", errors)
        exc.add_note("Wrap them with @error_handling_wrapper or make them private")
        raise exc


def test_load_test_data() -> None:
    test_data = test_cases.load_cases()
    assert len(test_data) > 20
    assert "dropbox" in test_data
    dropbox = test_data["dropbox"]
    assert type(dropbox) is test_cases.TestCaseModule
    assert len(dropbox.cases) == 4

    for case in dropbox.cases:
        assert type(case) is dict
        assert "url" in case


@pytest.mark.parametrize(
    ("season", "ep", "name", "expected"),
    [
        (20, 34, "episode a", "S20E034 - episode a"),
        (9, 2, "episode b", "S09E002 - episode b"),
        (2, 4, None, "S02E004"),
        (None, 2, None, "E002"),
        (None, None, "episode d", "episode d"),
        (120, 0, "episode e", "S120E000 - episode e"),
    ],
)
def test_compose_ep_name(season: int | None, ep: int | None, name: str | None, expected: str) -> None:
    name = compose_ep_name(season, ep, name)
    assert name == expected


def test_compose_ep_name_raise_value_error_if_empty() -> None:
    with pytest.raises(ValueError):
        compose_ep_name(None, None, "")


def test_generic_crawlers_have_no_supported_domains() -> None:
    from cyberdrop_dl.crawlers import Registry

    for crawler in Registry.get_crawlers(concrete=False, generic=True):
        assert type(crawler.SUPPORTED_DOMAINS) is _SupportedDomains
        assert not crawler.SUPPORTED_DOMAINS, f"Generic crawler {crawler.NAME} should not have supported domains"


def test_concrete_crawlers_have_supported_domains() -> None:
    from cyberdrop_dl.crawlers import Registry

    for crawler in Registry.get_crawlers(concrete=True, generic=False):
        assert type(crawler.SUPPORTED_DOMAINS) is _SupportedDomains
        assert crawler.SUPPORTED_DOMAINS, f"Concrete crawler {crawler.NAME} should have supported domains"


def test_crawlers_supported_domains_do_not_overlap() -> None:
    from cyberdrop_dl.crawlers import Registry

    supported: dict[str, type[Crawler]] = {}

    for crawler in Registry.get_crawlers():
        for domain in crawler.SUPPORTED_DOMAINS:
            other = supported.get(domain)
            assert other is None, f"domain {domain!r} is supported by {other.NAME} and {crawler.NAME}"
            supported[domain] = crawler


def test_crawlers_wiki_sites_do_not_overlap() -> None:
    from cyberdrop_dl.commands.supported_sites import _gen_crawlers_info

    supported: dict[str, CrawlerInfo] = {}

    for info in _gen_crawlers_info():
        domain = info.wiki_site or info.site
        other = supported.get(domain)
        assert other is None, f"domain {domain!r} is supported by {other} and {info}"
        supported[domain] = info
