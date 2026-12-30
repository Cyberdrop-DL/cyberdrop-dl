from __future__ import annotations

import json
import random
import time
from typing import TYPE_CHECKING, Any, ClassVar, NotRequired, TypedDict, cast, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths, auto_task_id
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, dates
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping

    from cyberdrop_dl.url_objects import ScrapeItem


@Crawler.db_path_builder("path_qs_frag")
class BandcampCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Album": "/album/<slug>",
        "Song": "/track/<slug>",
    }
    DOMAIN: ClassVar[str] = "bandcamp"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://bandcamp.com")

    def __post_init__(self) -> None:
        formats = self.config.crawlers.bandcamp.formats
        get_scores = _create_score_fn(formats)
        self._best_score: Callable[[str], int] = lambda x: max(get_scores(x))
        self.api: BandcampAPI = BandcampAPI.from_crawler(self)

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["track", _, *_]:
                await self.track(scrape_item)
            case ["album", _, *_]:
                await self.album(scrape_item)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem) -> None:
        album = await self.api.album(scrape_item.url)
        scrape_item.setup_as_album(self.create_title(album["title"]))
        origin = scrape_item.url.origin()

        sleep = aio.periodic_sleep(10)
        for track in album["trackinfo"]:
            if track.get("duration"):
                web_url = self.parse_url(track["title_link"], origin)
                new_item = scrape_item.create_child(web_url)
                self.create_task(self._song_task(new_item, track))
                scrape_item.add_children()
                await sleep()

    @error_handling_wrapper
    async def track(self, scrape_item: ScrapeItem, fallback_track_info: Mapping[str, Any] | None = None) -> None:
        track = await self.api.track(scrape_item.url, fallback_track_info)
        await self._track(scrape_item, track)

    _song_task = auto_task_id(track)

    async def _track(self, scrape_item: ScrapeItem, track: Track) -> None:
        scrape_item.upload_date = dates.parse_http(track["publish_date"])
        best_format = await self._get_best_format(track)
        full_name = f"{track['artist']} - {track['title']}{best_format.ext}"
        filename, ext = self.get_filename_and_ext(full_name)
        db_url = scrape_item.url.with_query(None).with_fragment(best_format.name)
        stat = await self.api.stat(best_format.url)
        await self.handle_file(
            db_url,
            scrape_item,
            full_name,
            ext,
            debrid_link=self.parse_url(stat["retry_url"]),
            custom_filename=filename,
            metadata=track,
        )

    async def _get_best_format(self, track: Track) -> Format:
        dl_fmts = {}
        if free_download := track.get("free_download"):
            free_dl_url = self.parse_url(free_download)
            if free_dl_url.query.get("type") == "track":
                dl_fmts = await self.api.get_free_dls(free_dl_url)

        stream_fmts = dict(_parse_formats(track.get("file") or {}))
        formats = dl_fmts or stream_fmts
        if not formats:
            raise ScrapeError(402, "No streaming or download formats available (purchase only)")

        best_fmt = formats[max(formats, key=self._best_score)]
        best_fmt_id = ("download." if dl_fmts else "streaming.") + best_fmt.name
        self.log.debug(
            "Selected format '%s' for track %s. Available formats:\n%s",
            best_fmt_id,
            track["id"],
            {"download": dl_fmts, "streaming": stream_fmts},
        )
        return best_fmt


@struct
class Format:
    ext: str
    codec: str
    url: str
    name: str


class Track(TypedDict):
    id: int
    track_id: int
    artist: str
    title: str
    free_download: str | None
    publish_date: str
    file: dict[str, str] | None
    title_link: str
    duration: NotRequired[float]


class Album(TypedDict):
    title: str
    trackinfo: list[Track]


class BandcampAPI(API):
    async def _get_page_info(self, url: AbsoluteHttpURL, name: str = "tralbum") -> dict[str, Any]:
        soup = await self.request_soup(url)
        attr_name = f"data-{name}"
        return json.loads(await css.aselect(soup, f"[{attr_name}]", attr_name))

    async def track(self, url: AbsoluteHttpURL, fallback_track_info: Mapping[str, Any] | None = None) -> Track:
        album = await self._get_page_info(url)
        track = (album["trackinfo"][0] if album.get("trackinfo") else fallback_track_info) or {}
        current: dict[str, Any] = album["current"]
        artist = current.get("artist") or album["artist"]
        assert artist

        return cast(
            "Track",
            cast(
                "object",
                {
                    **track,
                    "free_download": album.get("freeDownloadPage"),
                    "publish_date": current["publish_date"],
                    "artist": artist,
                    "title": (current.get("title") or track["title"]).removeprefix(f"{artist} - "),
                },
            ),
        )

    async def album(self, url: AbsoluteHttpURL) -> Album:
        album = await self._get_page_info(url)
        album["title"] = album["current"]["title"]
        return cast("Album", cast("object", album))

    async def stat(self, download_url: str) -> dict[str, str]:
        rand = int(time.time() * 1000 * random.random())
        stat_url = self.parse_url(download_url.replace("/download/", "/statdownload/")).update_query({".rand": rand})
        stat = await self.request_text(stat_url)
        return json.loads(stat[stat.find("{") : stat.rfind("}") + 1])

    async def get_free_dls(self, free_download_url: AbsoluteHttpURL) -> dict[str, Format]:
        blob = await self._get_page_info(free_download_url, "blob")
        formats: dict[str, dict[str, str]] = blob["download_items"][0]["downloads"]

        # Add any possible format we do not know about
        for fmt in blob["download_formats"]:
            _EXT_MAP[_parse_codec(fmt["name"])] = fmt["file_extension"]

        return dict(_parse_formats(formats))


_EXT_MAP = {
    "mp3": ".mp3",
    "flac": ".flac",
    "aac": ".m4a",
    "vorbis": ".ogg",
    "alac": ".m4a",
    "wav": ".wav",
    "aiff": ".aiff",
}


def _create_score_fn(formats: tuple[str, ...]) -> Callable[[str], Generator[int]]:
    def scores(name: str) -> Generator[int]:
        for idx, fmt in enumerate(reversed(formats)):
            if fmt in name.casefold():
                yield idx
        yield -1

    return scores


def _parse_codec(name: str) -> str:
    return name.partition("-")[0].lower()


def _parse_formats(formats: Mapping[str, str | dict[str, str]]) -> Iterable[tuple[str, Format]]:
    for name, fmt in formats.items():
        codec = _parse_codec(name)
        yield (
            name,
            Format(
                url=fmt["url"] if isinstance(fmt, dict) else fmt,
                ext=_EXT_MAP.get(codec) or f".{codec}",
                codec=codec,
                name=name,
            ),
        )
