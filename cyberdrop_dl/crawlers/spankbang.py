from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any, ClassVar, final, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedPaths
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.mediaprops import Resolution
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL, ScrapeItem
from cyberdrop_dl.utils import css, extr_text, json
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url

if TYPE_CHECKING:
    from collections.abc import Generator

    from bs4 import BeautifulSoup

    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    STREAM_DATA = ".main-container script:-soup-contains('var stream_data')"
    PLAYLIST_TITLE = "[data-testid=playlist-title]"
    NEXT_PAGE = ".pagination li.next > a[href]"

    VIDEO_REMOVED = "#video_removed, .video_removed"
    VIDEOS = ", ".join(
        f"{tid} {selector}"
        for tid, selector in itertools.product(
            (
                "#search_v2",
                "#search_page",
            ),
            (
                ".js-video-item > a[href*='/playlist/']",
                ".js-video-item > a[href*='/video/']",
            ),
        )
    )


@struct
class Video:
    id: str
    stream_id: str
    stream_key: str
    title: str
    thumb: str | None
    formats: tuple[Format, ...]


@struct
class Format:
    resolution: Resolution
    url: AbsoluteHttpURL
    name: str
    hls: bool

    def score(self) -> tuple[Resolution, bool]:
        return (self.resolution, not self.hls)


@HTTPConfig(impersonate="firefox", rate_limit=(2, 5))
class SpankBangCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Playlist": "/<playlist_id>/playlist/...",
        "Profile": (
            "/profile/<user>",
            "/profile/<user>/videos",
        ),
        "Video": (
            "/<video_id>/video",
            "/<video_id>/embed",
            "/play/<video_id>",
            "<playlist_id>-<video_id>/playlist/...",
        ),
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://spankbang.com")
    DOMAIN: ClassVar[str] = "spankbang"
    FOLDER_DOMAIN: ClassVar[str] = "SpankBang"
    NEXT_PAGE_SELECTOR: ClassVar[str] = Selector.NEXT_PAGE

    def __post_init__(self) -> None:
        self.update_cookies({"country": "US", "age_pass": 1})

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case [playlist_id, "playlist", _, _page]:
                await self.playlist(scrape_item, playlist_id)
            case [video_id, "video" | "embed" | "play", *_]:
                await self.video(scrape_item, video_id)
            case ["profile", user, "videos"]:
                await self.profile(scrape_item, user)
            case ["s", query, *_]:
                await self.search(scrape_item, query)
            case [id_, "playlist", _]:
                playlist_id, _, video_id = id_.partition("-")
                if video_id:
                    await self.video(scrape_item, video_id)
                else:
                    await self.playlist(scrape_item, playlist_id)
            case _:
                raise ValueError

    @override
    @classmethod
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = super().transform_url(url).with_host(cls.PRIMARY_URL.host)
        match url.parts[1:]:
            case ["profile", _]:
                return url / "videos"
            case _:
                return url

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem, video_id: str) -> None:
        # old referer logic. video_id may be canonical (unique per video) or relative (different on each playlist)
        old_db_url = self.PRIMARY_URL / video_id / "video"
        if await self.check_complete_from_referer(old_db_url):
            return

        async with self.request(scrape_item.url) as resp:
            if await self.check_complete_from_referer(resp.url):
                return

            if "video" not in resp.url.parts:
                raise ScrapeError(404)

            scrape_item.url = resp.url
            video_id = resp.url.parts[1]
            html = await resp.text()

        video = await _parse_video(html, video_id)
        old_db_url2 = self.PRIMARY_URL / video.stream_id / "video"
        if old_db_url2 != old_db_url and await self.check_complete_from_referer(old_db_url2):
            return

        await self._video(scrape_item, video)

    async def _video(self, scrape_item: ScrapeItem, video: Video) -> None:
        best_format = max(video.formats, key=Format.score)
        assert best_format.hls is False
        name = name_from_url(best_format.url)
        await self.handle_file(
            best_format.url,
            scrape_item,
            video.title,
            ext := self.get_filename_and_ext(name).suffix,
            custom_filename=self.create_custom_filename(
                video.title,
                ext,
                file_id=video.id,
                resolution=best_format.resolution,
            ),
            metadata=video,
            thumbnail=video.thumb,
        )

    @error_handling_wrapper
    async def playlist(self, scrape_item: ScrapeItem, playlist_id: str) -> None:
        soup, pages = await aio.peek_next(self.web_pager(scrape_item.url))
        name = await css.aselect_text(soup, Selector.PLAYLIST_TITLE)
        if (trash := name.casefold().rfind(" playlist")) != -1:
            name = name[:trash].strip()

        title = self.create_title(f"{name} [playlist]", playlist_id)
        scrape_item.setup_as_album(title, album_id=playlist_id)

        async for soup in pages:
            await self._iter_videos(scrape_item, soup)

    @error_handling_wrapper
    async def search(self, scrape_item: ScrapeItem, query: str) -> None:
        scrape_item.setup_as_album(self.create_title(f"{query} [search]"))
        async for soup in self.web_pager(scrape_item.url):
            await self._iter_videos(scrape_item, soup)

    @error_handling_wrapper
    async def profile(self, scrape_item: ScrapeItem, user: str) -> None:
        scrape_item.setup_as_profile(self.create_title(f"{user} [user]"))
        async for soup in self.web_pager(scrape_item.url):
            await self._iter_videos(scrape_item, soup)

    async def _iter_videos(self, scrape_item: ScrapeItem, soup: BeautifulSoup) -> None:
        sleep = aio.periodic_sleep(10)
        urls = await self.extr_urls(soup, Selector.VIDEOS)
        for new_item in scrape_item.create_children(urls):
            self.create_task(self.run(new_item, check_referer=True))
            await sleep()


@aio.to_thread
def _parse_video(html: str, display_id: str) -> Video:
    # The title of the video is localized
    # soup should be from the main english site
    soup = css.soup(html)
    if soup.select_one(Selector.VIDEO_REMOVED) or "This video is no longer available" in html:
        raise ScrapeError(410)

    title_tag = css.select(soup, "div#video h1")
    stream_js_text = css.select_text(soup, Selector.STREAM_DATA)
    stream_data = json.load_js_obj(extr_text(stream_js_text, "stream_data = ", ";"))
    return Video(
        id=display_id,
        formats=tuple(sorted(_parse_formats(stream_data), key=Format.score)),
        thumb=stream_data.get("cover_image"),
        stream_id=extr_text(stream_js_text, "ana_video_id = ", ";").strip("'"),
        stream_key=css.select(soup, "[data-streamkey]", "data-streamkey"),
        title=css.attr_or_none(title_tag, "title") or css.text(title_tag),
    )


def _parse_formats(stream_data: dict[str, Any]) -> Generator[Format]:
    for name, options in stream_data.items():
        if not (options and type(options) is list):
            continue

        if "mpd" in name or name == "m3u8":
            continue

        if name.startswith("m3u8_"):
            res = name.partition("m3u8_")[-1]
            hls = True
        else:
            res = name
            hls = False

        try:
            resolution = Resolution.parse(res)
        except ValueError:
            continue

        yield Format(url=SpankBangCrawler.parse_url(options[-1]), hls=hls, resolution=resolution, name=name)
