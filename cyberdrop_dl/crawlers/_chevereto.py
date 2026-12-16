from __future__ import annotations

import asyncio
import urllib.parse
from typing import TYPE_CHECKING, Any, ClassVar, final

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, URLConfig
from cyberdrop_dl.exceptions import PasswordProtectedError
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, json, open_graph
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url

if TYPE_CHECKING:
    from collections.abc import Generator

    from bs4 import BeautifulSoup

    from cyberdrop_dl.url_objects import AbsoluteHttpURL, ScrapeItem


@final
class Selector:
    ITEM_DESCRIPTION = "p[class*=description-meta]"
    ITEM = "a.image-container"
    NEXT_PAGE = "a[data-pagination=next]"
    DATE = css.Selector(
        ", ".join(
            f"p[class*=description-meta]:-soup-contains('{name}') span"
            for name in (
                "Uploaded",
                "Added to",
            )
        ),
        attribute="title",
    )

    MAIN_IMAGE = css.Selector("div#image-viewer img", "src")


@URLConfig(trim=False)
class CheveretoCrawler(Crawler, is_generic=True):
    SUPPORTED_PATHS: ClassVar[dict[str, str | tuple[str, ...]]] = {
        "Album": (
            "/a/<id>",
            "/a/<name>.<id>",
            "/album/<id>",
            "/album/<name>.<id>",
        ),
        "Category": "/category/<name>",
        "Image": (
            "/img/<id>",
            "/img/<name>.<id>",
            "/image/<id>",
            "/image/<name>.<id>",
        ),
        "Profile": "/<user_name>",
        "Video": (
            "/video/<id>",
            "/video/<name>.<id>",
            "/videos/<id>",
            "/videos/<name>.<id>",
        ),
        "Direct links": "",
    }
    NEXT_PAGE_SELECTOR: ClassVar[str] = Selector.NEXT_PAGE
    CHEVERETO_SUPPORTS_VIDEO: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        if not cls.CHEVERETO_SUPPORTS_VIDEO:
            cls.SUPPORTED_PATHS = paths = cls.SUPPORTED_PATHS.copy()  # type: ignore[reportIncompatibleVariableOverride]  # pyright: ignore[reportConstantRedefinition]
            _ = paths.pop("Video", None)
        super().__init_subclass__(**kwargs)

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        if self.is_subdomain(scrape_item.url):
            return await self.direct_file(scrape_item)

        match scrape_item.url.parts[1:]:
            case ["a" | "album" | "category", album_slug]:
                await self.album(scrape_item, _id(album_slug))
            case ["img" | "image" | "video" | "videos", _]:
                await self.media(scrape_item)
            case ["images", _, *_]:
                await self.direct_file(scrape_item)
            case [_, "albums"]:
                await self.profile(scrape_item, albums=True)
            case [_]:
                await self.profile(scrape_item)
            case _:
                raise ValueError

    @final
    @staticmethod
    def thumb_to_src(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        new_name = url.name
        for trash in (".md.", ".th.", ".fr."):
            new_name = new_name.replace(trash, ".", 1)
        if new_name != url.name:
            return url.with_name(new_name)
        return url

    @classmethod
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = super().transform_url(url)
        match url.parts[1:]:
            case ["a" | "album" as part, album_slug, "sub"]:
                return url.with_path(f"{part}/{album_slug}", keep_query=True)
            case ["img" | "image" | "video" | "videos" as part, slug]:
                return url.with_path(f"{part}/{_id(slug)}", keep_query=True)
            case _:
                return url

    async def _get_final_album_url(self, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        if "category" in url.parts:
            return url

        # We need the full URL (aka "/<name>.<id>") to fetch sub albums
        for _ in range(3):
            if "." in name_from_url(url):
                break

            url = await self.request_redirect(url)

        return url

    @error_handling_wrapper
    async def profile(self, scrape_item: ScrapeItem, *, albums: bool = False) -> None:
        soup, pages = await aio.peek_next(self.web_pager(_sort_by_new(scrape_item.url), trim=False))
        name = open_graph.title(soup)
        scrape_item.setup_as_profile(self.create_title(name))

        async for soup in pages:
            if albums:
                urls = await self.extr_urls(soup, Selector.ITEM)
                for sub_album in scrape_item.create_children(urls):
                    self.create_task(self.run(sub_album))

                continue

            await self._iter_album_files(scrape_item, soup)

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str) -> None:
        scrape_item.url = await self._get_final_album_url(scrape_item.url)
        soup, pages = await aio.peek_next(self.web_pager(_sort_by_new(scrape_item.url), trim=False))
        if soup.select_one("form"):
            await pages.aclose()
            await self._unlock_pw_protected_album(scrape_item, soup)
            scrape_item.url = await self._get_final_album_url(scrape_item.url)
            soup, pages = await aio.peek_next(self.web_pager(_sort_by_new(scrape_item.url), trim=False))

        title = open_graph.get_title(soup) or open_graph.description(soup)
        scrape_item.setup_as_album(self.create_title(title, album_id), album_id=album_id)

        async for soup in pages:
            await self._iter_album_files(scrape_item, soup, album_id)

        sleep = aio.periodic_sleep(10)
        async for soup in self.web_pager(_sort_by_new(scrape_item.url / "sub"), trim=False):
            urls = await self.extr_urls(soup, Selector.ITEM)
            for sub_album in scrape_item.create_children(urls):
                self.create_task(self.run(sub_album))
                await sleep()

    async def _iter_album_files(
        self, scrape_item: ScrapeItem, soup: BeautifulSoup, album_id: str | None = None
    ) -> None:
        downloaded = await self.get_completed_by_album(album_id) if album_id else None
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            for web_url, src_url in await self._extract_album_files(soup):
                if downloaded and src_url in downloaded:
                    continue

                new_item = scrape_item.create_child(web_url)
                tg.create_task(self.direct_file(new_item, src_url))
                scrape_item.add_children()
                await sleep()

    async def _unlock_pw_protected_album(self, scrape_item: ScrapeItem, soup: BeautifulSoup) -> None:
        if not scrape_item.password:
            raise PasswordProtectedError

        soup = await self.request_soup(
            _sort_by_new(scrape_item.url / ""),
            method="POST",
            data={
                "auth_token": css.select(soup, "[name=auth_token]", "value"),
                "content-password": scrape_item.password,
            },
        )

        if soup.select_one("form"):
            raise PasswordProtectedError(message="Wrong password")

    @error_handling_wrapper
    async def direct_file(
        self,
        scrape_item: ScrapeItem,
        /,
        url: AbsoluteHttpURL | None = None,
        assume_ext: str | None = None,
        *,
        filename: str | None = None,
    ) -> None:
        link = self.thumb_to_src(url or scrape_item.url)
        await super().direct_file(scrape_item, link, assume_ext, filename=filename)

    @error_handling_wrapper
    async def media(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_soup(scrape_item.url)
        link_str = open_graph.get_video(soup) or open_graph.get_image(soup)
        if not link_str or "loading.svg" in link_str:
            link_str = css.select(soup, Selector.MAIN_IMAGE)

        src = self.parse_url(link_str)
        scrape_item.uploaded_at = self.parse_iso_date(css.select(soup, Selector.DATE))
        await self.direct_file(scrape_item, src)

    async def _extract_album_files(self, soup: BeautifulSoup) -> list[tuple[AbsoluteHttpURL, AbsoluteHttpURL]]:
        def parse() -> Generator[tuple[AbsoluteHttpURL, AbsoluteHttpURL]]:
            for item in css.iselect(soup, ".list-item[data-object]"):
                web_url = self.parse_url(css.select(item, "a.image-container", "href"))
                encoded_data = css.attr(item, "data-object")
                data = json.loads(urllib.parse.unquote(encoded_data))
                src_url = self.parse_url(data["image"]["url"])
                yield self.transform_url(web_url), src_url

        return await asyncio.to_thread(lambda: list(parse()))


def _id(slug: str) -> str:
    return slug.rsplit(".", maxsplit=1)[-1]


def _sort_by_new(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
    init_page = int(url.query.get("page") or 1)
    if url.name:
        url /= ""
    return url.with_query(sort="date_desc", page=init_page)
