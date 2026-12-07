from __future__ import annotations

import itertools
import random
from typing import TYPE_CHECKING, ClassVar, TypedDict, override

from cyberdrop_dl import aio
from cyberdrop_dl.cache import cached_method, disk_cached_method
from cyberdrop_dl.constants import CDL_USER_AGENT
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.exceptions import LoginError
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils.dataclass import deserialize, struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Iterable

    from cyberdrop_dl.url_objects import ScrapeItem


@HTTPConfig(rate_limit=(4, 1), headers={"User-Agent": CDL_USER_AGENT})
class NHentaiCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Tag": (
            "/tag/<slug>",
            "/parody/<slug>",
            "/group/<slug>",
            "/character/<slug>",
            "/artist/<slug>",
        ),
        "Collection": (
            "/favorites",
            "/search?q=<query>",
        ),
        "Gallery": "/g/<gallery_id>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://nhentai.net")
    DOMAIN: ClassVar[str] = "nhentai.net"
    FOLDER_DOMAIN: ClassVar[str] = "nHentai"

    def __post_init__(self) -> None:
        self.api: NHentaiAPI = NHentaiAPI.from_crawler(self)
        self.update_cookies({"age_verified": 1})

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["artist" | "tag" | "group" | "character" | "parody" as tag_type, name]:
                await self.tag(scrape_item, tag_type, name)
            case ["g", gid]:
                await self.gallery(scrape_item, gid)
            case ["user", "favorites"]:
                await self.favorites(scrape_item)
            case ["search"] if query := scrape_item.url.query.get("q"):
                await self.search(scrape_item, query)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def tag(self, scrape_item: ScrapeItem, tag_type: str, name: str) -> None:
        tag = await self.api.tag(tag_type, name)
        scrape_item.setup_as_album(self.create_title(f"{tag.name} [{tag_type}]"))
        self.create_eager_task(self.write_metadata(scrape_item, f"tag {tag.id}", tag))

        galleries = self.api.galleries_tagged(
            tag_id=tag.id,
            sort=scrape_item.url.query.get("sort"),
            init_page=scrape_item.url.query.get("page"),
        )
        await self._iter_galleries(scrape_item, galleries)

    @error_handling_wrapper
    async def search(self, scrape_item: ScrapeItem, query: str) -> None:
        scrape_item.setup_as_album(self.create_title(f"{query} [search]"))
        galleries = self.api.search(
            query,
            sort=scrape_item.url.query.get("sort"),
            init_page=scrape_item.url.query.get("page"),
        )
        await self._iter_galleries(scrape_item, galleries)

    @error_handling_wrapper
    async def favorites(self, scrape_item: ScrapeItem) -> None:
        scrape_item.setup_as_profile(self.create_title("favorites"))
        galleries = self.api.favorites(
            query_filter=scrape_item.url.query.get("q"),
            init_page=scrape_item.url.query.get("page"),
        )
        await self._iter_galleries(scrape_item, galleries)

    async def _iter_galleries(self, scrape_item: ScrapeItem, gallery_pages: AsyncIterator[Iterable[int]]) -> None:
        sleep = aio.periodic_sleep(10)
        async with aio.maybe_aclosing(gallery_pages):
            async for galleries in gallery_pages:
                for gid in galleries:
                    url = self.PRIMARY_URL / f"g/{gid}"
                    self.create_task(self.run(scrape_item.create_child(url)))
                    await sleep()

    @error_handling_wrapper
    async def gallery(self, scrape_item: ScrapeItem, gallery_id: str) -> None:
        gallery = await self.api.gallery(gallery_id)

        titles = gallery["title"]
        title: str = titles.get("english") or titles.get("japanese") or titles["pretty"]
        scrape_item.setup_as_album(self.create_title(title, gallery_id), album_id=gallery_id)
        scrape_item.uploaded_at = gallery["upload_date"]

        cdns = await self.api.cdns()
        cover = random.choice(cdns.thumbs) / gallery["cover"]["path"]

        padding = max(3, len(str(gallery["num_pages"])))
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            tg.create_task(self.handle_thumb(cover, "0".zfill(padding), scrape_item, suffix="cover"))
            tg.create_task(self.write_metadata(scrape_item, f"gallery_{gallery_id}", gallery))
            for index, page in enumerate(gallery["pages"], 1):
                src = random.choice(cdns.images) / page["path"]
                name = name_from_url(src)
                tg.create_task(
                    self.handle_file(
                        src,
                        scrape_item,
                        name,
                        ext := self.get_filename_and_ext(name).suffix,
                        custom_filename=self.create_custom_filename(str(index).zfill(padding), ext),
                        metadata=page,
                    )
                )
                scrape_item.add_children()
                await sleep()


@struct
class CDNs:
    images: tuple[AbsoluteHttpURL, ...]
    thumbs: tuple[AbsoluteHttpURL, ...]


class Image(TypedDict):
    path: str
    width: int
    height: int


class Gallery(TypedDict):
    id: int
    media_id: str
    title: dict[str, str]
    upload_date: int
    num_pages: int
    cover: Image
    thumbnail: Image
    pages: list[Image]


@struct
class Tag:
    id: str
    type: str
    name: str
    slug: str
    url: str
    count: str
    description: str | None = None
    is_community: bool | None = None


@struct
class RateLimits:
    gallery: aio.RateLimiter
    tag: aio.RateLimiter
    galleries_tagged: aio.RateLimiter
    search: aio.RateLimiter
    favorites: aio.RateLimiter


class NHentaiAPI(API):
    # https://nhentai.net/api/v2/docs
    ENTRYPOINT: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://nhentai.net/api/v2")

    def auth_headers(self) -> dict[str, str]:
        if token := self.client.get_cookies(NHentaiCrawler.PRIMARY_URL).get("access_token"):
            return {"Authorization": f"User {token}"}
        return {}

    def __post_init__(self) -> None:
        if self.auth_headers():
            self.limits: RateLimits = RateLimits(
                gallery=aio.RateLimiter.w_no_burst(45, 60),
                tag=aio.RateLimiter.w_no_burst(30, 60),
                galleries_tagged=aio.RateLimiter.w_no_burst(30, 60),
                search=aio.RateLimiter.w_no_burst(20, 60),
                favorites=aio.RateLimiter.w_no_burst(20, 60),
            )
        else:
            self.limits = RateLimits(
                gallery=aio.RateLimiter.w_no_burst(20, 60),
                tag=aio.RateLimiter.w_no_burst(15, 60),
                galleries_tagged=aio.RateLimiter.w_no_burst(15, 60),
                search=aio.RateLimiter.w_no_burst(10, 60),
                favorites=aio.RateLimiter.w_no_burst(10, 60),
            )

    @disk_cached_method(key="cdns", ttl=86_400 * 15)
    async def _get_cdns(self) -> dict[str, list[str]]:
        return await self.request_json(self.ENTRYPOINT / "cdn")

    @cached_method()
    async def cdns(self) -> CDNs:
        cdns = await self._get_cdns()
        return CDNs(
            images=tuple(map(self.parse_url, cdns["image_servers"])),
            thumbs=tuple(map(self.parse_url, cdns["thumb_servers"])),
        )

    async def gallery(self, gid: str) -> Gallery:
        url = self.ENTRYPOINT / "galleries" / gid
        async with self.limits.gallery:
            return await self.request_json(url, headers=self.auth_headers())

    async def tag(self, tag_type: str, slug: str) -> Tag:
        url = self.ENTRYPOINT / "tags" / tag_type / slug
        async with self.limits.tag:
            resp = await self.request_json(url, headers=self.auth_headers())

        return deserialize(Tag, resp)

    def galleries_tagged(
        self, tag_id: str, *, sort: str | None = "date", init_page: str | int | None = 1
    ) -> AsyncGenerator[list[int]]:
        sort = sort or "date"
        url = (self.ENTRYPOINT / "galleries/tagged").with_query(tag_id=tag_id, sort=sort)
        return aio.apply_limiter(self.limits.galleries_tagged)(self._pager(url, init_page=init_page))

    def search(
        self, query: str, *, sort: str | None = "date", init_page: str | int | None = 1
    ) -> AsyncGenerator[list[int]]:
        sort = sort or "date"
        url = (self.ENTRYPOINT / "search").with_query(query=query, sort=sort)
        return aio.apply_limiter(self.limits.search)(self._pager(url, init_page=init_page))

    def favorites(self, query_filter: str | None = None, init_page: str | int | None = 1) -> AsyncGenerator[list[int]]:
        if not self.auth_headers():
            raise LoginError("No cookies provided to download favorites")

        url = self.ENTRYPOINT / "favorites"
        if query_filter:
            url = url.update_query(q=query_filter)

        return aio.apply_limiter(self.limits.favorites)(self._pager(url, init_page=init_page))

    async def _pager(self, url: AbsoluteHttpURL, init_page: str | int | None = 1) -> AsyncGenerator[list[int]]:
        init_page = int(init_page or 1)
        headers = self.auth_headers()

        for page in itertools.count(init_page):
            resp = await self.request_json(url.update_query(page=page), headers=headers)
            yield [g["id"] for g in resp["result"]]
            if page >= resp["num_pages"]:
                break
