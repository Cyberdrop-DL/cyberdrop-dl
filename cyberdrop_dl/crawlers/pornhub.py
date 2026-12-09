from __future__ import annotations

import contextlib
import json
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, TypedDict, Unpack, final, override

from cyberdrop_dl import aio
from cyberdrop_dl.cache import cached_method
from cyberdrop_dl.crawlers.crawler import API, Crawler, DownloadConfig, SupportedPaths, auto_task_id
from cyberdrop_dl.exceptions import DownloadError, ScrapeError
from cyberdrop_dl.mediaprops import Resolution
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, dates, extr_text, json_ld, next_or_error
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator, Iterable

    from bs4 import BeautifulSoup

    from cyberdrop_dl.constants import HttpMethod
    from cyberdrop_dl.network.request import RequestParams
    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    FLASHVARS = "script:-soup-contains-own('var flashvars_')"
    GIF = "div#js-gifToWebm"
    NEXT_PAGE = "li.page_next a"
    PHOTO = "div#photoImageSection img"
    VIDEO_DATA = "script:-soup-contains-own('video_date_published')"

    @final
    class Playlist:
        TITLE = "h1.playlistTitle"
        VIDEOS = "ul#videoPlaylist a.linkVideoThumb"

    @final
    class Album:
        FROM_PHOTO = "div#thumbSlider > h2 > a"
        TITLE = "h1[class*=photoAlbumTitle]"

    @final
    class Profile:
        NAME = ".topProfileHeader h1[itemprop=name], .profileUserName [title], div.title h1"
        VIDEOS = "div.container a.linkVideoThumb"
        GIFS = "#moreData li.gifLi a"
        ALBUMS = "#moreData.photosAlbumsListing a"


@DownloadConfig(impersonate=True)
class PornHubCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Album": "/album/<album_id>",
        "Channel": "/channel/<name>",
        "Gif": "/gif/<gif_id>",
        "Photo": "/photo/<photo_id>",
        "Playlist": "/playlist/<playlist_id>",
        "Profile": (
            "/users/<name>",
            "/model/<name>",
            "/pornstar/<name>",
        ),
        "Profile videos": (
            "/users/<name>/videos",
            "/model/<name>/videos",
            "/pornstar/<name>/videos",
        ),
        "Profile uploaded videos": (
            "/users/<name>/videos/upload",
            "/model/<name>/videos/upload",
            "/pornstar/<name>/videos/upload",
        ),
        "Profile clips": (
            "/users/<name>/clips",
            "/model/<name>/clips",
            "/pornstar/<name>/clips",
        ),
        "Profile albums": (
            "/users/<name>/photos",
            "/model/<name>/photos",
            "/pornstar/<name>/photos",
        ),
        "Profile gifs": (
            "/users/<name>/gifs",
            "/model/<name>/gifs",
            "/pornstar/<name>/gifs",
        ),
        "Video": (
            "/embed/<video_id>",
            "/view_video.php?viewkey=<video_id>",
        ),
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.pornhub.com")
    NEXT_PAGE_SELECTOR: ClassVar[str] = Selector.NEXT_PAGE
    DOMAIN: ClassVar[str] = "pornhub"
    FOLDER_DOMAIN: ClassVar[str] = "PornHub"

    def __post_init__(self) -> None:
        self.api: PornHubAPI = PornHubAPI.from_crawler(self)
        self.update_cookies(
            dict.fromkeys(
                (
                    "age_verified",
                    "accessPH",
                    "accessAgeDisclaimerPH",
                    "accessAgeDisclaimerUK",
                    "expiredEnterModalShown",
                ),
                2,
            )
        )

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case [
                "user" | "users" | "channel" | "channels" | "model" | "models" | "pornstar" | "pornstars" as type_,
                name,
                *_,
            ]:
                await PornHubProfileCrawler(self, Profile(type_, name), scrape_item).fetch()
            case ["album", album_id]:
                await self.album(scrape_item, album_id)
            case ["playlist", playlist_id]:
                await self.playlist(scrape_item, playlist_id)
            case ["photo", photo_id]:
                await self.photo(scrape_item, photo_id)
            case ["gif", gif_id]:
                await self.gif(scrape_item, gif_id)
            case ["embed", video_id]:
                await self.video(scrape_item, video_id)
            case ["view_video.php"] if video_id := scrape_item.url.query.get("viewkey"):
                await self.video(scrape_item, video_id)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str) -> None:
        album = await self.api.album(album_id)
        scrape_item.setup_as_album(self.create_title(album.name, album.id), album_id=album.id)
        downloaded = await self.get_completed_by_album(album.id)
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            async for photo in self.api.album_photos(album.id):
                if photo.canonical_url in downloaded:
                    continue

                web_url = self.PRIMARY_URL / "photo" / photo.id
                new_item = scrape_item.create_child(web_url)
                tg.create_task(self._photo(new_item, photo))
                scrape_item.add_children()
                await sleep()

    @error_handling_wrapper
    async def photo(self, scrape_item: ScrapeItem, photo_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_soup(scrape_item.url)
        src = css.select(soup, Selector.PHOTO, "src")
        album = _extr_album(soup)
        scrape_item.setup_as_album(self.create_title(album.name, album.id), album_id=album.id)
        await self._photo(scrape_item, Photo.from_src(photo_id, self.parse_url(src)))

    @error_handling_wrapper
    async def gif(self, scrape_item: ScrapeItem, gif_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_soup(scrape_item.url)
        gif = css.select(soup, Selector.GIF)
        src = next_or_error(
            filter(None, (css.attr_or_none(gif, attr) for attr in ("data-mp4", "data-fallback", "data-webm"))),
            "GIF source",
        )
        scrape_item.uploaded_at = json_ld.upload_date(soup)
        await self._photo(scrape_item, Photo.from_src(gif_id, self.parse_url(src)))

    @error_handling_wrapper
    async def _photo(self, scrape_item: ScrapeItem, photo: Photo) -> None:
        filename, ext = self.get_filename_and_ext(photo.name, assume_ext=".jpg")
        await self.handle_file(
            photo.canonical_url,
            scrape_item,
            photo.original_name,
            ext,
            custom_filename=filename,
            debrid_link=photo.src,
        )

    @error_handling_wrapper
    async def playlist(self, scrape_item: ScrapeItem, playlist_id: str) -> None:
        playlist, downloded = await aio.gather(self.api.playlist(playlist_id), self.get_completed_by_album(playlist_id))
        title = self.create_title(playlist, playlist_id)
        scrape_item.setup_as_album(f"{title} [playlist]", album_id=playlist_id)

        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            for video_id in await self.api.playlist_videos(playlist_id):
                url = self.PRIMARY_URL / "embed" / video_id
                if url in downloded:
                    continue

                tg.create_task(self._video_task(scrape_item.create_child(url), video_id))
                scrape_item.add_children()
                await sleep()

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem, video_id: str) -> None:
        embed_url = self.PRIMARY_URL / "embed" / video_id

        if await self.check_complete(embed_url):
            return

        await self._video(scrape_item, video_id)

    async def _video(self, scrape_item: ScrapeItem, video_id: str) -> None:
        video = await self.api.video(video_id)
        scrape_item.uploaded_at = video.uploaded_at
        src = max(f for f in video.formats if f.format == "hls")
        m3u8_url = self.parse_url(src.url)
        view_url = self.PRIMARY_URL.joinpath("view_video.php").with_query(viewkey=video_id)
        headers = {"Referer": str(view_url)}
        for retry in (True, False):
            try:
                m3u8, _ = await self.request_m3u8_playlist(m3u8_url, headers=headers, impersonate=True)
            except DownloadError as e:
                if e.status != 410:
                    raise
                if retry:
                    continue
                raise ScrapeError(403, "HLS download blocked by site") from None

        scrape_item.url = view_url
        filename = self.create_custom_filename(video.title, ext := ".mp4", file_id=video_id, resolution=src.resolution)
        await self.handle_file(
            self.PRIMARY_URL / "embed" / video_id,
            scrape_item,
            video.title,
            ext,
            custom_filename=filename,
            m3u8=m3u8,
            thumbnail=video.thumb,
        )

    _video_task = auto_task_id(error_handling_wrapper(_video))


@struct(kw_only=False)
class PornHubProfileCrawler:
    crawler: PornHubCrawler
    profile: Profile
    item: ScrapeItem

    async def fetch(self) -> None:
        async with self.crawler.catch_errors(self.item):
            match self.item.url.parts[3:]:
                case ["videos" | "clips", *_]:
                    await self.pages(Selector.Profile.VIDEOS)
                case ["gifs", *_]:
                    await self.pages(Selector.Profile.GIFS)
                case ["photos", *_]:
                    await self.pages(Selector.Profile.ALBUMS)
                case []:
                    await self.dispatch()
                case _:
                    raise ScrapeError.unknown_url()

    async def dispatch(self) -> None:
        await self._init()
        for path in self.crawler.config.crawlers.pornhub.profile_paths:
            new_item = self.item.create_child(self.profile.url / path)
            self.crawler.create_task(self.crawler.run(new_item))
            self.item.add_children()

    async def pages(self, selector: str) -> None:
        await self._init()
        self.item.append_folders(*filter(None, self.item.url.parts[3:]))
        await self._iter_pages(selector)

    async def _init(self) -> None:
        if self.profile in self.item.markers:
            return

        soup = await self.crawler.request_soup(self.profile.url)
        name = await css.aselect_text(soup, Selector.Profile.NAME, decompose="span")
        title = self.crawler.create_title(f"{name} [{self.profile.type.removesuffix('s')}]")
        self.item.setup_as_profile(title)
        self.item.markers.append(self.profile)

    async def _iter_pages(self, selector: str) -> None:
        sleep = aio.periodic_sleep(10)
        async for soup in self.crawler.web_pager(self.item.url):
            urls = await self.crawler.extr_urls(soup, selector)
            for new_item in self.item.create_children(urls):
                self.crawler.create_task(self.crawler.run(new_item))
                await sleep()


@struct(kw_only=False)
class Profile:
    type: str
    name: str

    @property
    def url(self) -> AbsoluteHttpURL:
        return PornHubCrawler.PRIMARY_URL / self.type / self.name


@struct(order=True)
class Photo:
    id: str
    src: AbsoluteHttpURL

    name: str
    original_name: str
    canonical_url: AbsoluteHttpURL

    @classmethod
    def from_src(cls, photo_id: str, src: AbsoluteHttpURL) -> Self:
        original_name = src.name.rpartition(")")[-1]
        name = original_name.removeprefix("original_")
        return cls(
            id=photo_id,
            src=src,
            original_name=original_name,
            name=name,
            canonical_url=src.with_name(name),
        )


@struct(order=True)
class Album:
    id: str
    name: str


class Media(TypedDict):
    height: int
    width: int
    format: Literal["hls", "mp4"]
    videoUrl: str
    quality: str | int | list[str]


@struct(order=True)
class Format:
    resolution: Resolution
    format: Literal["hls", "mp4"]
    url: str


@struct(order=True)
class Video:
    id: str
    title: str
    thumb: str | None
    uploaded_at: float | None
    formats: tuple[Format, ...]


class PornHubAPI(API):
    @cached_method(ttl=600)
    async def csrf_token(self) -> str:
        soup = await self.request_soup(self.PRIMARY_URL)
        return css.select(soup, "input[data-token]", "data-token")

    @override
    async def request_soup(
        self, url: AbsoluteHttpURL, /, method: HttpMethod = "GET", **kwargs: Unpack[RequestParams]
    ) -> BeautifulSoup:
        soup = await super().request_soup(url, method, **kwargs)
        try:
            token = css.select(soup, "input[data-token]", "data-token")
        except css.SelectorError:
            pass
        else:
            self.csrf_token.save(token)
        return soup

    async def album(self, album_id: str) -> Album:
        url = self.PRIMARY_URL / "album" / album_id
        soup = await self.request_soup(url, impersonate="firefox")
        return Album(id=album_id, name=css.select_text(soup, Selector.Album.TITLE))

    async def album_photos(self, album_id: str) -> AsyncGenerator[Photo]:
        url = self.PRIMARY_URL / "api/v1/album" / album_id / "show_album_json"
        resp: dict[str, Any] = await self.request_json(url.with_query(token=await self.csrf_token()))
        photos: dict[str, dict[str, Any]] = resp["photos"]
        for photo_id, photo in photos.items():
            yield Photo.from_src(photo_id, self.parse_url(photo["img_large"]))

    async def video(self, video_id: str) -> Video:
        page_url = self.PRIMARY_URL.joinpath("view_video.php").with_query(viewkey=video_id)
        html = await self.request_html(page_url)
        return await _extract_video(html, video_id)

    async def playlist(self, playlist_id: str) -> str:
        url = self.PRIMARY_URL / "playlist" / playlist_id
        soup = await self.request_soup(url)
        return css.select_text(soup, Selector.Playlist.TITLE)

    async def playlist_videos(self, playlist_id: str) -> list[str]:
        api_url = self.PRIMARY_URL / "api/v2/playlist" / playlist_id / "videos"
        resp = await self.request_json(api_url.with_query(token=await self.csrf_token()))
        return [video["vkey"] for video in resp["videos"]]


def _extr_album(soup: BeautifulSoup) -> Album:
    album = css.select(soup, Selector.Album.FROM_PHOTO)
    url: str = css.attr(album, "href")
    return Album(id=url.rpartition("/")[-1], name=css.text(album))


def _extr_flashvars(soup: BeautifulSoup) -> dict[str, Any]:
    flashvars: str = css.select_text(soup, Selector.FLASHVARS)
    payload = extr_text(flashvars, "{", "};").strip()
    return json.loads("{" + payload + "}")


def _extr_upload_date(soup: BeautifulSoup) -> float | None:
    with contextlib.suppress(css.SelectorError):
        return json_ld.upload_date(soup)

    # Unlisted videos have no ld+json, but still have this date-only field
    with contextlib.suppress(css.SelectorError, ValueError):
        script = css.select_text(soup, Selector.VIDEO_DATA)
        raw_date = extr_text(script, "'video_date_published' : '", "'")
        return dates.parse_format(f"{raw_date}+0000", "%Y%m%d%z").timestamp()

    return None


def _parse_formats(medias: Iterable[Media]) -> Generator[Format]:
    for media in medias:
        quality = media["quality"]
        res = None
        if not isinstance(quality, list):
            try:
                quality = int(quality)
            except ValueError:
                pass

            try:
                res = Resolution.parse(quality)
            except ValueError:
                pass

        res = res or Resolution(media["height"], media["width"])

        yield Format(url=media["videoUrl"], format=media["format"], resolution=res)


def _check_video_is_available(soup: BeautifulSoup, html: str) -> None:
    if soup.select_one("section.noVideo"):
        raise ScrapeError(HTTPStatus.NOT_FOUND)

    if (
        soup.select_one(".geoBlocked > h1:-soup-contains('page is not available')")
        or "This content is unavailable in your country" in html
    ):
        raise ScrapeError(HTTPStatus.FORBIDDEN, "Video is geo restricted")

    if (
        "Video has been flagged for verification in accordance with our trust and safety policy" in html
        or "Video has been removed at the request of" in html
    ):
        raise ScrapeError(HTTPStatus.UNAVAILABLE_FOR_LEGAL_REASONS)

    if (
        soup.select_one("div.removed")
        or "This video has been removed" in html
        or "This video is currently unavailable" in html
    ):
        raise ScrapeError(HTTPStatus.GONE)


@aio.to_thread
def _extract_video(html: str, video_id: str) -> Video:
    soup = css.soup(html)
    _check_video_is_available(soup, html)
    flashvars = _extr_flashvars(soup)
    if flashvars.get("video_unavailable_country", "false") != "false":
        raise ScrapeError(HTTPStatus.FORBIDDEN, "Video is geo restricted")

    return Video(
        id=video_id,
        title=flashvars["video_title"],
        thumb=flashvars.get("image_url"),
        formats=tuple(_parse_formats(flashvars["mediaDefinitions"])),
        uploaded_at=_extr_upload_date(soup),
    )
