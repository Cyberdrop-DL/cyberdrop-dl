from __future__ import annotations

import dataclasses
import json
from enum import IntEnum
from typing import TYPE_CHECKING, Any, ClassVar, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths, auto_task_id
from cyberdrop_dl.exceptions import DDOSGuardError, ScrapeError
from cyberdrop_dl.mediaprops import ISO639Subtitle, Resolution
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, m3u8, traversal
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import parse_http_url, remove_query_params

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator, Iterable

    import yarl
    from bs4 import BeautifulSoup

    from cyberdrop_dl.url_objects import ScrapeItem


class LiveStatus(IntEnum):
    NOT_LIVE = 0
    LIVE_ENDED = 1
    CURRENTLY_LIVE = 2


class FormatType(IntEnum):
    HLS = 1
    WEBM = 2
    MP4 = 3


@dataclasses.dataclass(slots=True, frozen=True, order=True)
class Metadata:
    bitrate: int = 0
    size: int = 0
    w: int = 0
    h: int = 0


@dataclasses.dataclass(slots=True, frozen=True, order=True, kw_only=True)
class Format:
    resolution: Resolution
    is_single_file: bool  # for formats with the same resolution, give priority to non hls
    bitrate: int
    size: int
    type: FormatType  #  On formats where everything else is the same, choose mp4 over webm
    url: AbsoluteHttpURL
    m3u8: m3u8.Rendition | None = None


@dataclasses.dataclass(slots=True, frozen=True)
class Video:
    id: str
    title: str
    upload_date: str
    permalink: AbsoluteHttpURL
    formats: tuple[Format, ...]
    subtitles: tuple[ISO639Subtitle, ...]
    thumb: str | None = None

    @property
    def permalink_id(self) -> str:
        return self.permalink.name.partition("-")[0]


@HTTPConfig(impersonate="firefox", rate_limit=(8, 1))
class RumbleCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Channel": "/c/<name>",
        "Channel videos": "/c/<name>/videos",
        "Channel shorts": "/c/<name>/shorts",
        "User": "/user/<name>",
        "User videos": "/user/<name>/videos",
        "User shorts": "/user/<name>/shorts",
        "Video": "<video_id>-<video-title>.html",
        "Short": "/shorts/<short_id>",
        "Embed": "/embed/<video_id>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://rumble.com")
    DOMAIN: ClassVar[str] = "rumble"
    NEXT_PAGE_SELECTOR: ClassVar[str] = "nav a[href*='page=']:has(svg)"

    def __post_init__(self) -> None:
        self.api: RumbleAPI = RumbleAPI.from_crawler(self)

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["embed", video_id] if video_id.startswith("v"):
                await self.embed(scrape_item, video_id)
            case ["shorts", video_id]:
                await self.short(scrape_item, video_id)
            case [slug] if slug.startswith("v") and slug.endswith(".html"):
                await self.video(scrape_item)
            case ["c" | "user", user_name, "shorts"]:
                await self.channel_shorts(scrape_item, user_name)
            case ["c" | "user", user_name, "videos"]:
                await self.channel_videos(scrape_item, user_name)
            case ["c" | "user", _user_name]:
                await self.channel(scrape_item)
            case _:
                raise ValueError

    @override
    @classmethod
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        return remove_query_params(super().transform_url(url), keep=("page",))

    @override
    @classmethod
    def parse_url(
        cls, url: yarl.URL | str, /, relative_to: AbsoluteHttpURL | None = None, *, trim: bool | None = None
    ) -> AbsoluteHttpURL:
        return remove_query_params(super().parse_url(url, relative_to, trim=trim), keep=("page",))

    @error_handling_wrapper
    async def channel(self, scrape_item: ScrapeItem) -> None:
        for part in ("shorts", "videos"):
            self.create_task(self.run(scrape_item.create_child(scrape_item.url / part)))

    @error_handling_wrapper
    async def channel_videos(self, scrape_item: ScrapeItem, name: str) -> None:
        scrape_item.setup_as_album(self.create_title(name))
        await self._iter_videos(scrape_item)

    @error_handling_wrapper
    async def channel_shorts(self, scrape_item: ScrapeItem, name: str) -> None:
        scrape_item.setup_as_album(self.create_title(name))
        scrape_item.append_folders("shorts")
        await self._iter_videos(scrape_item)

    async def _iter_videos(self, scrape_item: ScrapeItem) -> None:
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            async for soup in self.pager(scrape_item.url):
                found_videos: bool = False
                for video in map(_parse_video_obj, _find_video_objs(soup)):
                    found_videos = True
                    new_item = scrape_item.create_child(video.permalink)
                    tg.create_task(self.video_task(new_item, video))
                    scrape_item.add_children()
                    await sleep()

                if found_videos:
                    continue

                # Fallback if we made the request with Flaresolverr. Video objects in the HTML are destroyed after JS loads
                urls = await self.extr_urls(soup, "rum-video-thumbnail a")
                for new_item in scrape_item.create_children(urls):
                    self.create_task(self.run(new_item))
                    scrape_item.add_children()
                    await sleep()

    async def pager(self, url: AbsoluteHttpURL) -> AsyncGenerator[BeautifulSoup]:
        current_page = int(url.query.get("page", 1))
        while True:
            soup = await self.request_soup(url)
            yield soup
            pagination = await css.aiselect(soup, self.NEXT_PAGE_SELECTOR, "href")
            if not pagination:
                return

            url = self.parse_url(pagination[-1])
            new_page = int(url.query["page"])
            if new_page <= current_page:
                return
            current_page = new_page

    @error_handling_wrapper
    async def short(self, scrape_item: ScrapeItem, short_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        try:
            video = await self.api.short(short_id)
        except (ScrapeError, DDOSGuardError):
            video = await self.api.resolve(scrape_item.url)

        await self._video(scrape_item, video)

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        video = await self.api.resolve(scrape_item.url)
        await self._video(scrape_item, video)

    @error_handling_wrapper
    async def embed(self, scrape_item: ScrapeItem, embed_id: str) -> None:
        video = await self.api.embed(embed_id)
        if await self.check_complete_from_referer(video.permalink):
            return
        await self._video(scrape_item, video)

    @error_handling_wrapper
    @auto_task_id
    async def video_task(self, scrape_item: ScrapeItem, video: Video) -> None:
        if await self.check_complete_from_referer(video.permalink):
            return

        await self._video(scrape_item, video)

    async def _video(self, scrape_item: ScrapeItem, video: Video) -> None:
        best_format = max(await self._resolve_formats(video.formats))
        if best_format.m3u8:
            ext = ".mp4"
        else:
            _, ext = self.get_filename_and_ext(best_format.url.name)

        video_name = self.create_custom_filename(
            video.title,
            ext,
            file_id=video.permalink_id,
            resolution=best_format.resolution,
        )
        scrape_item.uploaded_at = self.parse_iso_date(video.upload_date)
        scrape_item.url = video.permalink
        await self.handle_file(
            best_format.url,
            scrape_item,
            f"{video.title}{ext}",
            ext,
            custom_filename=video_name,
            m3u8=best_format.m3u8,
            thumbnail=video.thumb,
        )

        self.handle_subs(scrape_item, video_name, video.subtitles)

    async def _resolve_formats(self, formats: Iterable[Format]) -> list[Format]:
        async def resolve_m3u8(fmt: Format) -> Format:
            if fmt.is_single_file:
                return fmt

            m3u8, info = await self.request_m3u8_playlist(fmt.url)
            return dataclasses.replace(
                fmt,
                resolution=info.resolution,
                m3u8=m3u8,
                bitrate=info.stream_info.bandwidth or 0,
            )

        return await aio.map(resolve_m3u8, formats, task_limit=10)


class RumbleAPI(API):
    async def embed(self, embed_id: str) -> Video:
        api_url = (self.PRIMARY_URL / "embedJS/u3").with_query(request="video", ver=2, v=embed_id)
        video: dict[str, Any] = await self.request_json(api_url)

        if video.get("live") == LiveStatus.CURRENTLY_LIVE:
            raise ScrapeError.live_stream()

        thumb = max(video.get("t", ()), key=lambda t: t["w"], default=None)
        return Video(
            id=embed_id,
            upload_date=video["pubDate"],
            title=css.unescape(video["title"]),
            permalink=self.parse_url(video["l"]),
            formats=tuple(_parse_embed_formats(video.get("ua") or {})),
            subtitles=tuple(_parse_subs(video.get("cc") or {})),
            thumb=thumb and thumb["i"],
        )

    async def short(self, short_id: str) -> Video:
        soup = await self.request_soup(self.PRIMARY_URL / "shorts" / short_id)
        for obj in _find_video_objs(soup):
            if obj.get("permalink_id") == short_id:
                return _parse_video_obj(obj)

        raise ScrapeError(422, "Unable to find short data")

    async def embed_id(self, video_url: AbsoluteHttpURL) -> str:
        oembed_url = (self.PRIMARY_URL / "api/Media/oembed.json").with_query(url=str(video_url))
        resp = await self.request_json(oembed_url)
        soup = await css.asoup(resp["html"])
        return self.parse_url(css.select(soup, "iframe", "src")).name

    async def resolve(self, permalink: AbsoluteHttpURL) -> Video:
        embed_id = await self.embed_id(permalink)
        return await self.embed(embed_id)


def _parse_video_obj(short: dict[str, Any]) -> Video:
    return Video(
        id=short["permalink_id"],
        upload_date=short["upload_date"],
        title=css.unescape(short["title"]),
        permalink=RumbleCrawler.parse_url(short["url"]),
        formats=tuple(_parse_video_obj_formats(short["videos"])),
        subtitles=(),
        thumb=short.get("thumb"),
    )


def _find_video_objs(soup: BeautifulSoup) -> Generator[dict[str, Any]]:
    for script in css.iselect_text(
        soup,
        selector="script[type='application/json'], script[type='application/ld+json']",
        contains="object_type",
    ):
        for _, obj in traversal.find_objs(
            json.loads(script),
            validate={
                "object_type": "video",
            },
        ):
            yield obj


def _filter_formats[T](fmts: Iterable[tuple[str, T]]) -> Generator[tuple[FormatType, T]]:
    for type_, fmt in fmts:
        if type_ in {"audio", "tar", "timeline"}:
            continue

        try:
            f_type = FormatType[type_.upper()]
        except KeyError:
            raise ScrapeError(422, f"Video has an unknown format type: {type_}") from None

        yield f_type, fmt


def _parse_video_obj_formats(formats: Iterable[dict[str, Any]]) -> Generator[Format]:
    for type_, fmt in _filter_formats((fmt["type"], fmt) for fmt in formats):
        is_hls = type_ is FormatType.HLS
        yield Format(
            resolution=Resolution.unknown() if is_hls else Resolution.parse(fmt["resolution"]),
            is_single_file=not is_hls,
            bitrate=fmt.get("bitrate_kbps", 0),
            size=0,
            type=type_,
            url=parse_http_url(fmt["url"]),
        )


def _parse_embed_formats(formats: dict[str, list[dict[str, Any]] | dict[str, dict[str, Any]]]) -> Generator[Format]:
    for type_, format_options in _filter_formats(formats.items()):
        pairs = ((None, f) for f in format_options) if isinstance(format_options, list) else format_options.items()
        for height, fmt in pairs:
            meta = Metadata(**(fmt.get("meta") or {}))
            if meta.w and meta.h:
                res = Resolution(meta.w, meta.h)

            elif height and height != "auto":
                res = Resolution.parse(height)

            else:
                res = Resolution.unknown()

            yield Format(
                resolution=res,
                is_single_file=type_ is not FormatType.HLS,
                bitrate=meta.bitrate,
                size=meta.size,
                type=type_,
                url=parse_http_url(fmt["url"]),
            )


def _parse_subs(subs: dict[str, dict[str, str]]) -> Generator[ISO639Subtitle]:
    for code, sub in subs.items():
        yield ISO639Subtitle(
            url=sub["path"],
            lang_code=code.replace("-auto", ".auto"),
            name=sub.get("language"),
        )
