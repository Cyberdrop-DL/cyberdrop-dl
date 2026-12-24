from __future__ import annotations

import json
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar, final

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedPaths, URLConfig
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, extr_text, json_ld
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url, remove_trailing_slash

if TYPE_CHECKING:
    from bs4 import BeautifulSoup, Tag

    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    VIDEOS = ".media-listing-grid .titlevideospot a"
    USER_NAME = "h1.username"
    PLAYLIST_VIDEOS = "a.playlist-video-item__thumbnail"
    JS_PLAYER = "script:-soup-contains('var playerConfig =')"
    LOGIN_REQUIRED = "div.loginLinks:-soup-contains('To watch this video please')"
    ALBUM_IMAGES = "div.gallery-detail div.imgItem[data-image-id] > a"
    TITLE = ".content-title-row h1"
    GALLERY_ALBUM = "#ajax-profile-content .galItem[data-gallery-id] > a"
    NEXT_PAGE = ".pagination a.rightKey"


class CollectionType(StrEnum):
    ALBUM = "album"
    MODEL = "model"
    PLAYLIST = "playlist"
    SEARCH = "search"
    PROFILE = "profile"


MEDIA_SELECTOR_MAP = {
    CollectionType.MODEL: Selector.VIDEOS,
    CollectionType.SEARCH: Selector.VIDEOS,
    CollectionType.PLAYLIST: Selector.PLAYLIST_VIDEOS,
    CollectionType.PROFILE: Selector.ALBUM_IMAGES,
}

TITLE_SELECTOR_MAP = {
    CollectionType.ALBUM: Selector.TITLE,
    CollectionType.MODEL: Selector.USER_NAME,
    CollectionType.PLAYLIST: "h1",
    CollectionType.SEARCH: "h1",
    CollectionType.PROFILE: Selector.USER_NAME,
}

TITLE_TRASH = "Shemale Porn Videos - Trending"


@HTTPConfig(rate_limit=(3, 10), impersonate=True)
@URLConfig(trim=False)
class AShemaleTubeCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Playlist": "/playlists/...",
        "Video": "/videos/...",
        "Model": (
            "/creators/...",
            "/model/...",
            "/pornstars/...",
        ),
        "User": "/profiles/...",
    }
    DOMAIN: ClassVar[str] = "ashemaletube"
    FOLDER_DOMAIN: ClassVar[str] = "aShemaleTube"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.ashemaletube.com")
    NEXT_PAGE_SELECTOR: ClassVar[str] = Selector.NEXT_PAGE

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match remove_trailing_slash(scrape_item.url).parts[1:]:
            case ["videos", video_id, *_]:
                await self.video(scrape_item, video_id)
            case ["playlists", _playlist_id, *_]:
                await self.collection(scrape_item, CollectionType.PLAYLIST)
            case ["search", *_] if "q" in scrape_item.url.query:
                await self.collection(scrape_item, CollectionType.SEARCH)
            case ["images", *_]:
                await self.direct_file(scrape_item, scrape_item.url.with_query(None))
            case ["pics", _id, _slug, *rest]:
                if rest:
                    await self.image(scrape_item)
                else:
                    await self.album(scrape_item)
            case ["creators" | "profiles" | "pornstars" | "model", _, *rest]:
                match rest:
                    case ["galleries", *_]:
                        await self.gallery(scrape_item)
                    case _:
                        await self.collection(scrape_item, CollectionType.MODEL)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def gallery(self, scrape_item: ScrapeItem) -> None:
        async for soup in self.web_pager(scrape_item.url):
            urls = await self.extr_urls(soup, Selector.GALLERY_ALBUM)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item))

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem) -> None:
        soup, pages = await aio.peek_next(self.web_pager(scrape_item.url))
        name = await self._create_collection_title(soup, CollectionType.ALBUM)
        scrape_item.setup_as_album(name)

        sleep = aio.periodic_sleep(10)
        async for soup in pages:
            urls = await self.extr_urls(soup, Selector.ALBUM_IMAGES)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item, check_referer=True))
                await sleep()

    @error_handling_wrapper
    async def collection(self, scrape_item: ScrapeItem, collection_type: CollectionType) -> None:
        soup, pages = await aio.peek_next(self.web_pager(scrape_item.url))
        collection_title = await self._create_collection_title(soup, collection_type)
        if collection_type == CollectionType.MODEL:
            scrape_item.setup_as_profile(collection_title)
        else:
            scrape_item.setup_as_album(collection_title)

        found_videos = False
        sleep = aio.periodic_sleep(10)
        selector = MEDIA_SELECTOR_MAP[collection_type]
        async for soup in pages:
            urls = await self.extr_urls(soup, selector)
            for new_item in scrape_item.create_children(urls):
                found_videos = True
                self.create_task(self.run(new_item))
                await sleep()

        if not found_videos:
            raise ScrapeError.no_content("videos")

    async def _create_collection_title(self, soup: BeautifulSoup, collection_type: CollectionType) -> str:
        collection_title: str = await css.aselect_text(soup, TITLE_SELECTOR_MAP[collection_type])
        collection_title = collection_title.replace(TITLE_TRASH, "").strip()
        return self.create_title(f"{collection_title} [{collection_type}]")

    @error_handling_wrapper
    async def image(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        html = await self.request_html(scrape_item.url)
        img = await _extr_main_img(html)
        name = name_from_url(img.src)
        if name == "no-photo.svg":
            raise ScrapeError(404)

        filename, ext = self.get_filename_and_ext(name)
        await self.handle_file(
            img.src,
            scrape_item,
            name,
            ext,
            custom_filename=self.create_custom_filename(filename, ext, file_id=img.id),
            metadata=img,
        )

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem, video_id: str) -> None:
        canonical_url = self.PRIMARY_URL / "videos" / video_id
        if await self.check_complete_from_referer(canonical_url):
            return

        soup = await self.request_soup(scrape_item.url)
        if soup.select_one(Selector.LOGIN_REQUIRED):
            raise ScrapeError(401)

        scrape_item.uploaded_at = json_ld.upload_date(soup, validate={"@type": "VideoObject"})
        title = css.select_text(soup, Selector.TITLE)
        scrape_item.url = canonical_url
        m3u8, info = await self.request_m3u8_playlist(await _extr_hls_src(soup))

        await self.handle_file(
            canonical_url,
            scrape_item,
            title,
            ext := ".mp4",
            custom_filename=self.create_custom_filename(title, ext, file_id=video_id, resolution=info.resolution),
            m3u8=m3u8,
        )


@aio.to_thread
def _extr_hls_src(soup: BeautifulSoup) -> AbsoluteHttpURL:
    player = css.select_text(soup, Selector.JS_PLAYER)
    sources = extr_text(player, "sources: ", "aspectRatio").strip().strip(",")
    sources_data = json.loads(sources)
    return AShemaleTubeCrawler.parse_url(sources_data["hlsAuto"])


@struct
class Image:
    id: str
    gallery_id: str
    src: AbsoluteHttpURL


@aio.to_thread
def _extr_main_img(html: str) -> Image:
    soup = css.soup(html)
    img = css.select(soup, ".main-content .imgItem")
    src = css.select(img, ".image-box img", "src")

    return Image(
        id=css.attr(img, "data-image-id"),
        gallery_id=css.attr(img, "data-gallery-id"),
        src=AShemaleTubeCrawler.parse_url(src).with_query(None),
    )


@aio.to_thread
def _extr_img_src(img_tag: Tag) -> AbsoluteHttpURL:
    if image := img_tag.select_one(".image-box img"):
        src = css.attr(image, "src")
    else:
        style = css.select(img_tag, "a", "style")
        src = extr_text(style, "url('", "');")

    return AShemaleTubeCrawler.parse_url(src).with_query(None)
