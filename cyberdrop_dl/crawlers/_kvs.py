"""Kernel Video Sharing, https://www.kernel-video-sharing.com"""

from __future__ import annotations

import asyncio
import itertools
import re
from typing import TYPE_CHECKING, Any, ClassVar, Literal, final

import yarl

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths, URLConfig
from cyberdrop_dl.exceptions import DownloadError, ScrapeError
from cyberdrop_dl.mediaprops import Resolution
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.utils import css, extr_text, json_ld, open_graph
from cyberdrop_dl.utils.dataclass import ConfigDataclass, DictDataclass, struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url, parse_http_url

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator, Iterable, Sequence

    from bs4 import BeautifulSoup

    from cyberdrop_dl.url_objects import AbsoluteHttpURL, ScrapeItem


@struct(frozen=False)
class KVSVideo:
    id: str
    title: str
    url: AbsoluteHttpURL
    resolution: Resolution
    uploaded_at: int | None = None


@struct(kw_only=False)
class KVSThumbGenerator(ConfigDataclass):
    """Auto generate thumbnails for sites running an old KVS version

    To know if this works for a site, put your mouse over any video in the homepage or the 'related videos' section.
    If you see an slideshow of images instead of a video preview, it should work.

    Get the value of 'resolution' from the network requests triggered by the mouse over
    """

    __attr_name__: ClassVar[str] = "_KVS_THUMBS"
    resolution: str  # ex: 320x180
    suffix: str = ".jpg"
    count: int = 6

    def generate(self, preview: AbsoluteHttpURL, count: int | None = None) -> Iterable[AbsoluteHttpURL]:
        base = preview.parent
        count = count if count is not None else self.count
        for idx in range(1, count + 1):
            yield base / f"{self.resolution}/{idx}{self.suffix}"

    def extract(
        self, crawler: Crawler, soup: BeautifulSoup, video: KVSVideo | None = None
    ) -> tuple[str, AbsoluteHttpURL, Iterable[AbsoluteHttpURL]]:
        preview = crawler.parse_url(open_graph.image(soup))
        title = (video and video.title) or css.rstrip_domain(open_graph.title(soup), crawler.DOMAIN)
        video_id = (video and video.id) or preview.parent.name
        if not video_id.isdigit():
            raise ScrapeError(422, "Unable to get video id")

        filename = crawler.create_custom_filename(title, ".mp4", file_id=video_id)
        counts = [int(css.attr(t, "data-cnt")) for t in soup.select("img[data-cnt]")]
        return (
            filename,
            preview,
            self.generate(preview, min(counts) if counts else None),
        )


@final
class Selector:
    UNAUTHORIZED = "div.video-holder:-soup-contains('This video is a private video')"
    FLASHVARS = "script:-soup-contains('video_id:')"
    USER_NAME = "div.headline > h2"
    IMAGE = "div.photo-holder > img"
    THUMBNAILS = "a.tumbpu"

    @final
    class Album:
        NAME = "div.headline > h1"
        IMAGES = "div.album-list > a, .images a"
        ID = "script:-soup-contains('album_id')"

    @final
    class Videos:
        PUBLIC = "div#list_videos_public_videos_items"
        PRIVATE = "div#list_videos_private_videos_items"
        TITLE = "div#list_videos_common_videos_list h1"


@HTTPConfig(rate_limit=(6, 5))
class KernelVideoSharingCrawler(Crawler, is_abc=True):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Albums": "/albums/<album_name>",
        "Image": "/albums/<album_name>/<image_name>",
        "Search": "/search/?q=<query>",
        "Categories": "/categories/<name>",
        "Tags": "/tags/<name>",
        "Videos": "/videos/<slug>",
        "Members": "/members/<member_id>",
        "Members favorites": "/members/<member_id>/favourite_videos",
    }
    NEXT_PAGE_SELECTOR: ClassVar[str] = "li.pagination-next > a"
    THUMBNAIL_SELECTOR: ClassVar[str] = Selector.THUMBNAILS
    _KVS_THUMBS: KVSThumbGenerator | None = None

    def __init_subclass__(cls, *, ensure_trailing_slash: bool = False, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if ensure_trailing_slash:
            cls.transform_url = cls.transform_kvs_url
            _ = URLConfig(trim=False)(cls)

    def __post_init__(self) -> None:
        self.ajax_api: KVSAjaxAPI = KVSAjaxAPI.from_crawler(self)

    @final
    @classmethod
    def transform_kvs_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        return cls.ensure_trailing_slash(super().transform_url(url))

    @final
    @classmethod
    def ensure_trailing_slash(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        if url.name:
            return url / ""
        return url

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["categories" | "tags" as type_, name]:
                await self.collection(scrape_item, name, type_)
            case ["search", query]:
                await self.search(scrape_item, query)
            case ["members", member_id, "public_videos" | "favourite_videos" | "private_videos", *_]:
                await self.profile(scrape_item, member_id, entire_profile=False)
            case ["members", member_id] | ["members", member_id, ""]:
                await self.profile(scrape_item, member_id, entire_profile=True)
            case ["videos" | "video", _, *_]:
                await self.video(scrape_item)
            case ["albums" | "album", _]:
                await self.album(scrape_item)
            case ["albums" | "album", _, _, *_]:
                await self.picture(scrape_item)
            case _:
                if query := scrape_item.url.query.get("q"):
                    return await self.search(scrape_item, query)
                raise ValueError

    @classmethod
    def _clean_title(cls, title: str) -> str:
        if title.startswith("New Videos Tagged"):
            title = title.partition("Showing")[0].partition("Tagged with")[-1].strip()
        elif title.startswith(trash := "New Videos for: ") or title.startswith(trash := "Videos for: "):  # noqa: PIE810
            title = title.partition(trash)[-1]
        else:
            title = title.partition("New Videos")[0].strip()

        title, _, rest = title.rpartition(", Page")
        return title or rest

    @classmethod
    def _collection_title(cls, soup: BeautifulSoup) -> str:
        return cls._clean_title(css.select_text(soup, Selector.Videos.TITLE))

    @error_handling_wrapper
    async def search(self, scrape_item: ScrapeItem, query: str) -> None:
        title = self.create_title(f"{query} [search]")
        scrape_item.setup_as_album(title)
        await self._iter_videos(scrape_item)

    @error_handling_wrapper
    async def collection(self, scrape_item: ScrapeItem, name: str, type_: str) -> None:
        title = f"{name} [{'tag' if type_ == 'tags' else 'category'}]"
        title = self.create_title(title)
        scrape_item.setup_as_album(title)
        await self._iter_videos(scrape_item)

    @error_handling_wrapper
    async def profile(self, scrape_item: ScrapeItem, member_id: str, *, entire_profile: bool = False) -> None:
        profile_url = scrape_item.url.origin() / "members" / member_id
        soup = await self.request_soup(profile_url)
        profile = await _extract_profile(soup)
        scrape_item.setup_as_profile(self.create_title(f"{profile.name} [user]"))

        if not entire_profile:
            await self._iter_videos(scrape_item, scrape_item.url)
            return

        for should_scrape, path in [
            (profile.has_public_videos, "public_videos"),
            (profile.has_private_videos, "private_videos"),
        ]:
            if should_scrape:
                await self._iter_videos(scrape_item, profile_url / path)

    async def _iter_videos(self, scrape_item: ScrapeItem, url: AbsoluteHttpURL | None = None) -> None:
        async for soup in self.web_pager(url or scrape_item.url):
            urls = await self.extr_urls(soup, self.THUMBNAIL_SELECTOR)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item, check_referer=True))

    def _extract_upload_date(self, soup: BeautifulSoup) -> float | None:
        if date_str := _extract_upload_date(soup):
            return self.parse_iso_date(date_str)

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_soup(scrape_item.url)
        video = None
        try:
            video = await asyncio.to_thread(extract_kvs_video, self, soup)
            scrape_item.uploaded_at = self._extract_upload_date(soup)
            await self._video(scrape_item, video)
        finally:
            # Download thumbs even from private videos
            if self.config.filters.files.thumbnails and self._KVS_THUMBS:
                try:
                    filename, preview, thumbs = self._KVS_THUMBS.extract(self, soup, video)
                except ScrapeError:
                    pass
                else:
                    for kind, urls in zip(
                        ["preview", "thumb"],
                        [[preview], thumbs],
                        strict=True,
                    ):
                        await self.handle_thumbs(urls, filename, scrape_item, suffix=kind)

    async def _video(self, scrape_item: ScrapeItem, video: KVSVideo) -> None:
        name = name_from_url(video.url)
        filename, ext = self.get_filename_and_ext(name)

        await self.handle_file(
            scrape_item.url,
            scrape_item,
            filename,
            ext,
            custom_filename=self.create_custom_filename(
                video.title,
                ext,
                file_id=video.id,
                resolution=video.resolution,
            ),
            debrid_link=video.url,
        )

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str | None = None) -> None:
        soup = await self.request_soup(scrape_item.url)
        album_id = album_id or _extract_album_id(soup)
        name = css.select_text(soup, Selector.Album.NAME)
        title = self.create_title(f"{name} [album]", album_id)
        scrape_item.setup_as_album(title, album_id=album_id)
        urls = await self.extr_urls(soup, Selector.Album.IMAGES)
        for new_item in scrape_item.create_children(urls):
            self.create_task(self.run(new_item))

    @error_handling_wrapper
    async def picture(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_soup(scrape_item.url)
        src = css.select(soup, Selector.IMAGE, "src")
        await self.direct_file(scrape_item, self.parse_url(src))


class KVSAjaxAPI(API):
    async def pager(
        self,
        url: AbsoluteHttpURL,
        *,
        settings: KVSAjaxPagination,
        from_params: tuple[str, ...] | str = ("from",),
        init_page: int = 1,
    ) -> AsyncIterator[BeautifulSoup]:
        if isinstance(from_params, str):
            from_params = (from_params,)

        url = url.update_query(settings.__json__())
        for page in itertools.count(init_page):
            try:
                soup = await self.request_soup(url.update_query(dict.fromkeys(from_params, page)))
            except DownloadError as e:
                if e.status == 404:
                    break
                raise

            yield soup


@struct
class KVSAjaxPagination:
    block_id: str
    function: str = "get_block"
    mode: str = "async"
    sort_by: str = "post_date"
    is_private: Literal[0, 1] = 0
    q: str | None = None

    __iter__ = DictDataclass.__iter__

    def __json__(self) -> dict[str, str | int]:
        return {k: v for k, v in self if v is not None}


def extract_kvs_video(cls: Crawler, soup: BeautifulSoup) -> KVSVideo:
    if soup.select_one(Selector.UNAUTHORIZED):
        raise ScrapeError(401, "Private video")

    try:
        kt_player_url = yarl.URL(css.select(soup, "script[src*='/kt_player.js?v=']", "src"))
    except (ValueError, css.SelectorError):
        pass
    else:
        cls.get_logger().debug(f"Found KVS player version {kt_player_url.query['v']}")

    script = css.select_text(soup, Selector.FLASHVARS)
    video = _parse_video_vars(script)
    if not video.title:
        title = open_graph.get_title(soup) or css.page_title(soup)
        assert title
        video.title = css.rstrip_domain(title, cls.DOMAIN)
    if date_str := _extract_upload_date(soup):
        video.uploaded_at = cls.parse_iso_date(date_str)
    return video


def _extract_upload_date(soup: BeautifulSoup) -> str | None:
    try:
        return open_graph.get_video_release_date(soup) or json_ld.find_attr(soup, "uploadDate")
    except (LookupError, ValueError, css.SelectorError):
        # Human date parsing was removed from parse_date. This fallback
        # no longer supports relative strings like "2 hours ago".
        return None


# URL de-obfuscation code for kvs, adapted from yt-dlp
# https://github.com/yt-dlp/yt-dlp/blob/e1847535e28788414a25546a45bebcada2f34558/yt_dlp/extractor/generic.py


_HASH_LENGTH = 32
_match_video_url_keys = re.compile(r"^video_(?:url|alt_url\d*)$").match
_find_flashvars = re.compile(r"(\w+):\s*'([^']*)'").findall


def _parse_video_vars(video_vars: str) -> KVSVideo:
    flashvars: dict[str, str] = dict(_find_flashvars(video_vars))
    resolution, url = max(_parse_formats(flashvars))
    return KVSVideo(
        id=flashvars["video_id"],
        title=flashvars.get("video_title", ""),
        url=url,
        resolution=resolution,
    )


def _parse_formats(flashvars: dict[str, str]) -> Generator[tuple[Resolution, AbsoluteHttpURL]]:
    url_keys = list(filter(_match_video_url_keys, flashvars.keys()))
    license_token = _get_license_token(flashvars["license_code"])
    parse_resolution = Resolution.make_parser()
    for key in url_keys:
        url_str = flashvars[key]
        if not ("/get_file/" in url_str or "/get_stream/" in url_str):
            continue
        quality = flashvars.get(f"{key}_text")
        resolution = Resolution.highest() if quality in {"HQ", "Best Quality"} else parse_resolution(quality)
        url = _deobfuscate_url(url_str, license_token)
        yield resolution, url


def _get_license_token(license_code: str) -> tuple[int, ...]:
    license_code = license_code.removeprefix("$")
    license_values = [int(char) for char in license_code]
    modlicense = license_code.replace("0", "1")
    middle = len(modlicense) // 2
    fronthalf = int(modlicense[: middle + 1])
    backhalf = int(modlicense[middle:])
    modlicense = str(4 * abs(fronthalf - backhalf))[: middle + 1]

    return tuple(
        (license_values[index + offset] + current) % 10
        for index, current in enumerate(map(int, modlicense))
        for offset in range(4)
    )


def _deobfuscate_url(video_url_str: str, license_token: Sequence[int]) -> AbsoluteHttpURL:
    raw_url_str = video_url_str.removeprefix("function/0/")
    url = parse_http_url(raw_url_str, trim=False)
    is_obfuscated = raw_url_str != video_url_str
    if not is_obfuscated:
        return url

    checksum, tail = url.parts[3][:_HASH_LENGTH], url.parts[3][_HASH_LENGTH:]
    indices = list(range(_HASH_LENGTH))

    # Swap indices of hash according to the destination calculated from the license token
    accum = 0
    for src in reversed(range(_HASH_LENGTH)):
        accum += license_token[src]
        dest = (src + accum) % _HASH_LENGTH
        indices[src], indices[dest] = indices[dest], indices[src]

    new_parts = list(url.parts)
    new_parts[3] = "".join(checksum[index] for index in indices) + tail
    return url.with_path("/".join(new_parts[1:]), keep_query=True, keep_fragment=True)


@struct
class Profile:
    name: str
    has_public_videos: bool
    has_private_videos: bool


@aio.to_thread
def _extract_profile(soup: BeautifulSoup) -> Profile:
    return Profile(
        name=css.select_text(soup, Selector.USER_NAME).partition("'s Profile")[0].strip().removesuffix("'s Page"),
        has_public_videos=bool(soup.select_one(Selector.Videos.PUBLIC)),
        has_private_videos=bool(soup.select_one(Selector.Videos.PRIVATE)),
    )


def _extract_album_id(soup: BeautifulSoup) -> str | None:
    try:
        js_text = css.select_text(soup, Selector.Album.ID)
        return extr_text(js_text, "params['album_id'] =", ";")
    except (css.SelectorError, ValueError):
        return None


@URLConfig(trim=False)
class GenericKVSCrawler(KernelVideoSharingCrawler, is_generic=True):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Video": (
            "/video/<slug>",
            "/videos/<slug>",
        )
    }

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["videos" | "video", _, *_]:
                await self.video(scrape_item)
            case _:
                raise ValueError
