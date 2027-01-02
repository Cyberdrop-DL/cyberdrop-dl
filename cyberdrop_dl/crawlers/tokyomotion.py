from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, final, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedPaths, auto_task_id
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, open_graph
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from bs4 import BeautifulSoup

    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    ALBUM = 'a[href^="/album/"]'
    ALBUM_NAME = ".panel-heading > .pull-left"
    ALBUM_PHOTO = "img[id^='album_photo_']"

    IMAGE = "img.img-responsive-mw"
    VIDEO = "a[href^='/video/']"


class TokyoMotionCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Albums": (
            "/user/<user>/albums/",
            "/album/<album_id>",
        ),
        "Photo": (
            "/photo/<photo_id>",
            "/user/<user>/favorite/photos",
        ),
        "Playlist": "/user/<user>/favorite/videos",
        "Profiles": "/user/<user>",
        "Search Results": "/search?...",
        "Video": "/video/<video_id>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.tokyomotion.net")
    NEXT_PAGE_SELECTOR: ClassVar[str] = "a.prevnext"
    DOMAIN: ClassVar[str] = "tokyomotion"

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        return super().transform_url(url).without_query_params("page")

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        url = scrape_item.url
        match url.parts[1:]:
            case ["video", video_id, *_]:
                await self.video(scrape_item, video_id)
            case ["photo", _]:
                await self.photo(scrape_item)
            case ["album", album_id, *_]:
                await self.album(scrape_item, album_id)
            case ["user", user, *_]:
                title = self.create_title(f"{user} [user]")
                scrape_item.setup_as_profile(title)
                await self.profile(scrape_item)
            case ["search"] if (
                (query := url.query.get("search_query"))
                and (query_type := url.query.get("search_type"))
                and query_type != "users"
            ):
                await self.search(scrape_item, query, query_type)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem, video_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        scrape_item.url = scrape_item.url.with_path(f"video/{video_id}")
        if await self.check_complete_from_referer(scrape_item.url):
            return

        html = await self.request_html(scrape_item.url)
        video = await _extr_video(html, video_id)
        await self.handle_file(
            video.hd or video.sd,
            scrape_item,
            video_id,
            ext := ".mp4",
            custom_filename=self.create_custom_filename(video.title, ext, file_id=video_id),
            metadata=video,
            thumbnail=video.thumb,
        )

    @error_handling_wrapper
    async def photo(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_soup(scrape_item.url)
        _check_private(soup)
        src = css.select(soup, Selector.IMAGE, "src")
        await self.direct_file(scrape_item, self.parse_url(src))

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str) -> None:
        soup, pages = await aio.peek_next(self._web_pager(scrape_item.url))
        title = css.select_text(soup, Selector.ALBUM_NAME)
        scrape_item.setup_as_album(self.create_title(title, album_id), album_id=album_id)

        async for soup in pages:
            await self._iter_album_images(scrape_item, soup)

    async def _iter_album_images(self, scrape_item: ScrapeItem, soup: BeautifulSoup) -> None:
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            for img in await _extr_album_images(soup):
                tg.create_task(self.direct_file(scrape_item, img))
                await sleep()

    @error_handling_wrapper
    async def profile(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[3:]:
            case ["favorite", "videos"]:
                scrape_item.setup_as_album("favorite")
                scrape_item.append_folders("videos")
                await self.crawl_children(scrape_item, Selector.VIDEO)

            case ["videos"]:
                scrape_item.setup_as_album("videos")
                await self.crawl_children(scrape_item, Selector.VIDEO)

            case ["favorite", "photos"]:
                scrape_item.setup_as_album("favorite")
                scrape_item.append_folders("photos")
                async for soup in self._web_pager(scrape_item.url):
                    await self._iter_album_images(scrape_item, soup)

            case ["photos"]:
                scrape_item.setup_as_album("photos")
                async for soup in self._web_pager(scrape_item.url):
                    await self._iter_album_images(scrape_item, soup)

            case ["albums"]:
                scrape_item.setup_as_album("albums")
                await self.crawl_children(scrape_item, Selector.ALBUM)

            case []:
                for path in ("albums", "favorite/photos", "videos", "favorite/videos"):
                    new_item = scrape_item.create_child(scrape_item.url / path)
                    self.create_task(self._profile_page(new_item))
                    scrape_item.add_children()
            case _:
                raise ScrapeError("Unknown URL path")

    _profile_page = auto_task_id(profile)

    @error_handling_wrapper
    async def search(self, scrape_item: ScrapeItem, query: str, query_type: str) -> None:
        title = f"{query} [{query_type} search]"
        scrape_item.setup_as_album(self.create_title(title))
        selector = Selector.ALBUM if query_type == "photos" else Selector.VIDEO
        await self.crawl_children(scrape_item, selector)

    @error_handling_wrapper
    async def crawl_children(self, scrape_item: ScrapeItem, selector: str) -> None:
        async for soup in self._web_pager(scrape_item.url):
            urls = await self.extr_urls(soup, selector)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item))

    async def _web_pager(self, url: AbsoluteHttpURL) -> AsyncIterator[BeautifulSoup]:
        is_fist_page: bool = True
        async for soup in self.web_pager(url):
            if is_fist_page:
                _check_private(soup)
                is_fist_page = False
            yield soup


def _check_private(soup: BeautifulSoup) -> None:
    if "This is a private" in soup.get_text():
        raise ScrapeError(401, "Private - Requires being friends with the owner")


@struct
class Video:
    id: str
    title: str
    thumb: AbsoluteHttpURL
    previews: tuple[AbsoluteHttpURL, ...]
    hd: AbsoluteHttpURL | None
    sd: AbsoluteHttpURL


@aio.to_thread
def _extr_video(html: str, video_id: str) -> Video:
    if "This is a private" in html:
        raise ScrapeError(401, "Private - Requires being friends with the owner")

    soup = css.soup(html)
    # This is a template and soupsive won't recurse into it unless we make it the current root tag
    # https://facelessuser.github.io/soupsieve/faq/#how-does-template-handling-work
    sources = css.select(soup, "#playback-sources")
    hd = css.select_or_none(sources, "source[title='HD']", "src")
    sd = css.select(sources, "source[title='SD']", "src")
    thumb = TokyoMotionCrawler.parse_url(open_graph.image(soup))

    return Video(
        id=video_id,
        title=open_graph.title(soup),
        thumb=thumb,
        previews=tuple(thumb.with_name(f"{i}.jpg") for i in range(1, 21)),
        hd=TokyoMotionCrawler.parse_url(hd) if hd else None,
        sd=TokyoMotionCrawler.parse_url(sd),
    )


@aio.to_thread
def _extr_album_images(soup: BeautifulSoup) -> list[AbsoluteHttpURL]:
    return [
        TokyoMotionCrawler.parse_url(link.replace("/tmb/", "/"))
        for link in css.iselect(soup, Selector.ALBUM_PHOTO, "src")
    ]
