from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any, ClassVar, override

from cyberdrop_dl import aio, env
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css
from cyberdrop_dl.utils.dataclass import deserialize, struct
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from cyberdrop_dl.url_objects import ScrapeItem


class FindrCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Album": "/albums/<album_id>",
        "Search albums": (
            "/search?q=<query>",
            "/api/albums/search?q=<query>",
        ),
        "Search files": (
            "/search?q=<query>&view=files",
            "/api/search?q=<query>",
        ),
    }
    DOMAIN: ClassVar[str] = "findr.to"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://findr.to")

    def __post_init__(self) -> None:
        self.api: FindrAPI = FindrAPI.from_crawler(self)

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        query = scrape_item.url.query
        match scrape_item.url.parts[1:]:
            case ["albums", album_id] | ["api", "albums", album_id]:
                await self.album(scrape_item, album_id)
            case ["search"] if search := query.get("q"):
                if query.get("view") == "files":
                    await self.files(scrape_item, search)
                else:
                    await self.albums(scrape_item, search)
            case ["api", "albums", "search"] if search := query.get("q"):
                await self.albums(scrape_item, search)
            case ["api", "search"] if search := query.get("q"):
                await self.files(scrape_item, search)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def files(self, scrape_item: ScrapeItem, search_query: str) -> None:
        scrape_item.setup_as_profile(self.create_title(f"{search_query} [files]"))
        sleep = aio.periodic_sleep(10)
        async for file in self.api.search_files(scrape_item.url.query):
            self.handle_external_links(scrape_item.create_child(self.parse_url(file.source_link)))
            scrape_item.add_children()
            await sleep()

    @error_handling_wrapper
    async def albums(self, scrape_item: ScrapeItem, search_query: str) -> None:
        scrape_item.setup_as_profile(self.create_title(f"{search_query} [albums]"))
        sleep = aio.periodic_sleep(10)
        async for album in self.api.album.search(scrape_item.url.query):
            self.handle_external_links(scrape_item.create_child(self.parse_url(album.original_url)))
            scrape_item.add_children()
            await sleep()

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str) -> None:
        scrape_item.setup_as_profile("")
        album = await self.api.album(album_id)

        if album.provider in self.api.PROVIDERS_W_COLLECTIONS:
            collections, links = await aio.gather(
                self.api.album.collections(album_id),
                self.api.album.links(album_id),
                fail_fast=False,
            )
            children = itertools.chain(collections, links)

        elif env.FINDR_IGNORE_SOURCE:
            children = await self.api.album.links(album_id)
        else:
            children = [album.original_url]

        sleep = aio.periodic_sleep(10)
        self.create_eager_task(self.write_metadata(scrape_item, f"album_{album_id}", album))
        for child in children:
            self.handle_external_links(scrape_item.create_child(self.parse_url(child)))
            scrape_item.add_children()
            await sleep()


@struct
class File:
    id: int
    filename: int
    file_size_bytes: int
    source_link: str
    created_at: str
    album_name: str | None = None
    album_id: int | None = None


@struct
class Album:
    id: int
    name: str
    original_url: str
    file_count: int
    created_at: str
    updated_at: str
    provider: str


class FindrAPI(API):
    ENTRYPOINT: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://findr.to/api")
    COMMON_QUERY_PARAMS: ClassVar[tuple[str, ...]] = "q", "page", "limit", "sort", "mode"
    FILES_QUERY_PARAMS: ClassVar[tuple[str, ...]] = *COMMON_QUERY_PARAMS, "ext"
    PROVIDERS_W_COLLECTIONS: ClassVar[tuple[str, ...]] = ("simpcity",)

    def __post_init__(self) -> None:
        self.album: FindrAlbumEndpoint = FindrAlbumEndpoint(self)

    async def pager(self, url: AbsoluteHttpURL) -> AsyncGenerator[dict[str, Any]]:
        page = int(url.query.get("page", 1))
        while True:
            resp = await self.request_json(url)
            yield resp
            if not resp.get("has_more"):
                break
            page += 1
            url = url.update_query(page=page)

    async def search_files(self, query: Mapping[str, str]) -> AsyncGenerator[File]:
        query = _filter_query(
            query,
            self.FILES_QUERY_PARAMS,
            query_map={
                "max_size_bytes": "maxSizeMb",
                "min_size_bytes": "minSizeMb",
                "sort": "fileSort",
            },
        )
        url = (self.ENTRYPOINT / "search").with_query(query)
        async for resp in self.pager(url):
            for file in resp["files"]:
                yield deserialize(File, file)


class FindrAlbumEndpoint(API.Endpoint[FindrAPI]):
    async def __call__(self, album_id: str) -> Album:
        resp = await self.api.request_json(self.api.ENTRYPOINT / "albums" / album_id)
        return deserialize(Album, resp)

    async def collections(self, album_id: str) -> list[AbsoluteHttpURL]:
        html = await self.api.request_html(self.api.PRIMARY_URL / "albums" / album_id)
        return await _extr_collections(html)

    async def links(self, album_id: str) -> list[AbsoluteHttpURL]:
        url = self.api.ENTRYPOINT / "albums" / album_id / "links"
        content = await self.api.request_text(url)

        def parse(url: str) -> AbsoluteHttpURL | None:
            try:
                if url:
                    return self.api.parse_url(url)
            except ValueError:
                return None
            return None

        return list(filter(None, map(parse, content.strip().splitlines())))

    async def files(self, album_id: str) -> AsyncGenerator[File]:
        url = (self.api.ENTRYPOINT / "albums" / album_id).with_query(limit=100)
        for page in itertools.count(1):
            resp = await self.api.request_json(url.update_query(page=page))
            for file in resp["files"]:
                yield deserialize(File, file)

            if resp["total_pages"] <= page:
                break

    async def search(self, query: Mapping[str, str]) -> AsyncGenerator[Album]:
        query = _filter_query(
            query,
            self.api.COMMON_QUERY_PARAMS,
            query_map={
                "max_files": "maxFiles",
                "min_files": "minFiles",
                "sort": "albumSort",
            },
        )
        url = (self.api.ENTRYPOINT / "albums/search").with_query(query)
        async for resp in self.api.pager(url):
            for album in resp["albums"]:
                yield deserialize(Album, album)


def _filter_query(query: Mapping[str, str], keys: tuple[str, ...], query_map: Mapping[str, str]) -> dict[str, str]:
    new_query = {k: value for k in keys if (value := query.get(k))}
    for name, alias in query_map.items():
        if value := query.get(name) or query.get(alias):
            new_query.setdefault(name, value)

    new_query.setdefault("sort", "date_desc")
    new_query.setdefault("limit", "100")
    return new_query


@aio.to_thread
def _extr_collections(html: str) -> list[AbsoluteHttpURL]:
    soup = css.soup(html)
    if not soup.select_one("[role=tablist][aria-label='Thread content']"):
        return []
    return list(FindrCrawler.iter_urls(soup, "[id^='album-'] a[href^='/albums/']"))
