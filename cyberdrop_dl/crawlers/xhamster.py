from __future__ import annotations

import itertools
import json
from enum import IntEnum
from typing import TYPE_CHECKING, Any, ClassVar, Final, Self, final, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.mediaprops import Resolution
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import decode_custom_base, extr_text, next_or_error, traversal
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import URLDeduper

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Iterable

    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    VIDEO = "a.video-thumb__image-container"
    GALLERY = "[data-gallery-id] > a[href]"
    NEXT_PAGE = "a[data-page='next']"


_B64_ALPHABET = "mK5kEwoGMevnTQcqLdYz-jt394J6xy_10hSIPAROBW8lCUrZiHVDp2gNufsbX7aF"
_KEY = 1237489019
_ORDER = [4, 5, 1, 0, 2, 3]


def _decrypt_url(raw_url: str) -> str:
    if raw_url.startswith(("http", "/")):
        return raw_url

    url_bytes = b"".join(_unpack_url_bytes(raw_url))
    seed = int.from_bytes(url_bytes[-4:], byteorder="little") ^ _KEY
    algo_id = _ORDER[(_math_imul(seed, 0xE8980BA3) >> 16) % 6]
    return URLDecoder(algo_id, seed + _KEY).decode(url_bytes)


def _unpack_url_bytes(url: str) -> Iterable[bytes]:
    for chunk in (url[i : i + 4] for i in range(0, len(url), 4)):
        value = decode_custom_base(chunk.ljust(4, _B64_ALPHABET[0]), _B64_ALPHABET).to_bytes(3, "big")
        yield value[: len(chunk) - 1]


def _parse_url(raw_url: str) -> AbsoluteHttpURL:
    try:
        url = _decrypt_url(raw_url)
    except (ValueError, LookupError):
        raise ScrapeError(422, f"Unknown encrypted URL: {raw_url}") from None
    return XhamsterCrawler.parse_url(url)


@HTTPConfig(rate_limit=(4, 1))
class XhamsterCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Video": (
            "/videos/<slug>-<video_id>",
            "/shorts/<slug>-<video_id>",
        ),
        "User": (
            "/users/<user_name>",
            "/users/profiles/<user_name>",
        ),
        "User Videos": "/users/<user_name>/videos",
        "User Galleries": "/users/<user_name>/photos",
        "Creator": "/creators/<creator_name>",
        "Creator Videos": "/creators/<creator_name>/exclusive",
        "Creator Galleries": "/creators/<creator_name>/photos",
        "Gallery": "/photos/gallery/<gallery_name_or_id>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://xhamster.com")
    NEXT_PAGE_SELECTOR: ClassVar[str] = Selector.NEXT_PAGE
    DOMAIN: ClassVar[str] = "xhamster"
    FOLDER_DOMAIN: ClassVar[str] = "xHamster"

    def __post_init__(self) -> None:
        self.api: XHamsterAPI = XHamsterAPI.from_crawler(self)

    @classmethod
    @override
    def check_host_match(cls, host: str) -> bool:
        return super().check_host_match(host) and "xhamsterlive" not in host

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["photos", "gallery", _]:
                await self.gallery(scrape_item)
            case ["videos" | "shorts", slug]:
                video_id = slug.rpartition("-")[-1]
                await self.video(scrape_item, video_id)
            case ["users" | "creators" as kind, name, *rest]:
                match rest:
                    case []:
                        await self.profile(scrape_item, kind, name)
                    case ["photos"]:
                        await self.profile(scrape_item, kind, name, videos=False)
                    case ["videos"] if kind == "users":
                        await self.profile(scrape_item, kind, name, photos=False)
                    case ["exclusive"] if kind == "creators":
                        await self.profile(scrape_item, kind, name, photos=False)
                    case _:
                        raise ValueError
            case _:
                raise ValueError

    @override
    @classmethod
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = super().transform_url(url)
        match url.parts[1:]:
            case ["photos", "gallery", name, *rest] if rest:
                return url.origin() / "photos/gallery" / name
            case ["users", "profiles", name]:
                return url.origin() / "users" / name
            case _:
                return url

    @error_handling_wrapper
    async def profile(
        self,
        scrape_item: ScrapeItem,
        kind: str,
        username: str,
        *,
        photos: bool = True,
        videos: bool = True,
    ) -> None:
        user = await self.api.user(kind, username)
        scrape_item.setup_as_profile(self.create_title(f"{user.name} [user]"))

        for scrape, part, selector, name in [
            (videos, "videos", Selector.VIDEO, "videos"),
            (photos, "photos", Selector.GALLERY, "galleries"),
        ]:
            if not scrape:
                continue

            async for soup in self.web_pager(user.page_url / part):
                urls = await self.extr_urls(soup, selector)
                for new_item in scrape_item.create_children(urls):
                    new_item.append_folders(name)
                    self.create_task(self.run(new_item))

    @error_handling_wrapper
    async def gallery(self, scrape_item: ScrapeItem) -> None:
        initials = await self.api.get_window_initials(scrape_item.url)
        gallery = Gallery.parse(initials)
        scrape_item.setup_as_album(self.create_title(f"{gallery.title} [gallery]", gallery.id), album_id=gallery.id)
        scrape_item.uploaded_at = gallery.created
        downloaded = await self.get_completed_by_album(gallery.id)

        async def images() -> AsyncGenerator[Image]:
            for img in gallery.images:
                yield img

            for next_page in itertools.count(2):
                if next_page > gallery.n_pages:
                    break

                next_page_url = scrape_item.url / str(next_page)
                initials = await self.api.get_window_initials(next_page_url)
                for img in Gallery.parse(initials).images:
                    yield img

        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            async for index, img in aio.aenumerate(images(), start=1):
                if img.src in downloaded:
                    continue

                tg.create_task(self._image(scrape_item.create_child(img.url), img, index))
                scrape_item.add_children()
                await sleep()

    @error_handling_wrapper
    async def _image(self, scrape_item: ScrapeItem, img: Image, index: int) -> None:
        _, ext = self.get_filename_and_ext(img.src.name)
        stem = f"{str(index).zfill(3)} - {img.src.name.removesuffix(ext)}"
        await self.handle_file(
            img.src,
            scrape_item,
            img.src.name,
            ext,
            custom_filename=self.create_custom_filename(stem, ext, file_id=str(img.id)),
        )

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem, video_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        initials = await self.api.get_window_initials(scrape_item.url)
        video = _parse_video(initials, video_id)
        scrape_item.uploaded_at = video.created
        m3u8 = debrid_link = None

        if video.mp4_formats:
            best_format = max(video.mp4_formats)
            debrid_link = best_format.url
            vcodec = best_format.codec.name.lower()
            res = best_format.resolution

        elif video.hls_formats:
            best_format = max(video.hls_formats)
            vcodec = best_format.codec.name.lower()
            m3u8, info = await self.request_m3u8(best_format.url)
            res = info.resolution if info else _res_from_url(best_format.url)

        else:
            self.log.warning("Unable to parse any video formats from player config. Trying to get default video")
            src = await self._default_video(scrape_item.url)
            m3u8, info = await self.request_m3u8_playlist(src)
            res, vcodec = info.resolution, info.codecs.video

        await self.handle_file(
            scrape_item.url,
            scrape_item,
            video.id + (ext := ".mp4"),
            ext,
            custom_filename=self.create_custom_filename(
                video.title,
                ext,
                file_id=video.id,
                video_codec=vcodec,
                resolution=res,
            ),
            m3u8=m3u8,
            debrid_link=debrid_link,
            thumbnail=video.thumb,
            metadata=video,
        )

    async def _default_video(self, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        soup = await self.request_soup(url)
        for src in self.iter_urls(soup, "link[rel=preload][href]"):
            if src.suffix == ".m3u8" and src.host == "video-nss.xhcdn.com":
                return src
        raise ScrapeError(422, "Unable to find any video source")


class XHamsterAPI(API):
    def __post_init__(self) -> None:
        self._seen_hosts: set[str] = set()

    def disable_ai_title_translations(self, url: AbsoluteHttpURL) -> None:
        if url.host in self._seen_hosts:
            return
        self.client.cookies.update_cookies({"lang": "en", "video_titles_translation": "0"}, url.origin())
        self._seen_hosts.add(url.host)

    async def get_window_initials(self, url: AbsoluteHttpURL) -> dict[str, Any]:
        self.disable_ai_title_translations(url)
        content = await self.request_text(url)
        return json.loads(extr_text(content, "window.initials=", ";</script>"))

    async def user(self, type_: str, name: str) -> User:
        web_page_url = self.origin / type_ / name
        initials = await self.get_window_initials(web_page_url)

        _, info = traversal.find_obj(initials, "id", "name", validate={"modelName": "userModel"})
        if page := info.get("pageURL"):
            web_page_url = self.parse_url(page, self.origin)

        # every creator is an user, but not every user is a creator
        # the creator's name and the user_name are different for the same account
        # we will ignore the creator's name and always use the user_name

        return User(name=info.get("displayName") or info["name"], page_url=web_page_url)


@struct
class User:
    name: str
    page_url: AbsoluteHttpURL


class Codec(IntEnum):
    H264 = 1
    H265 = 2
    AV1 = 3


@struct(order=True)
class Format:
    resolution: Resolution
    codec: Codec
    url: AbsoluteHttpURL


@struct
class Video:
    id: str
    title: str
    created: int
    hls_formats: tuple[Format, ...]
    mp4_formats: tuple[Format, ...]
    thumb: str | None


@struct
class Gallery:
    id: str
    title: str
    created: int
    images: tuple[Image, ...] = ()
    n_pages: int = 1

    @classmethod
    def parse(cls, initials: dict[str, Any]) -> Self:
        gallery: dict[str, Any] = initials["galleryPage"]
        crumbs = gallery["breadCrumbsProps"]["breadCrumbs"]
        info = gallery["infoProps"]
        author = info["authorInfoProps"]
        return cls(
            id=str(gallery["id"]),
            title=crumbs[-1]["name"],
            created=author["createdDate"],
            images=tuple(map(Image.parse, gallery["photoItems"])),
            n_pages=gallery["paginationProps"]["lastPageNumber"],
        )


@struct
class Image:
    id: int
    src: AbsoluteHttpURL
    url: AbsoluteHttpURL
    alt: str | None = None

    @classmethod
    def parse(cls, photo: dict[str, Any]) -> Self:
        return cls(
            id=photo["id"],
            src=XhamsterCrawler.parse_url(photo["imgSrc"]),
            url=XhamsterCrawler.parse_url(photo["link"]),
            alt=photo.get("alt") or None,
        )


def _parse_video(initials: dict[str, Any], video_id: str | None = None) -> Video:
    try:
        video: dict[str, Any] = initials.get("videoModel") or initials["videoPageComponent"]["videoInfo"]["videoInfo"]
    except LookupError:
        # shorts
        video = initials["layoutPage"]["momentProps"]

    hls_sources: list[Format] = []
    mp4_sources: list[Format] = []

    for name, allow_mp4 in [
        ("xplayerSettings2", True),
        ("xplayerSettings", False),
    ]:
        xplayer_sources: dict[str, Any] = initials.get(name, {}).get("sources", {}) or {}

        for src in _parse_xplayer_sources(xplayer_sources):
            if src.url.suffix == ".m3u8":
                hls_sources.append(src)
            elif allow_mp4:
                mp4_sources.append(src)

    video_id = video.get("idHashSlug") or video.get("videoIdHashSlug") or video_id
    assert video_id
    return Video(
        id=video_id,
        title=video["title"],
        created=video.get("created") or video["addTime"],
        hls_formats=tuple(sorted(hls_sources)),
        mp4_formats=tuple(sorted(mp4_sources)),
        thumb=video.get("thumbURL") or video.get("posterUrl"),
    )


def _parse_xplayer_sources(xplayer_sources: dict[str, Any]) -> Iterable[Format]:  # noqa: C901
    if not xplayer_sources:
        return

    seen_urls: URLDeduper = URLDeduper()

    def parse_format(format_dict: dict[str, str], codec: str) -> Generator[Format]:
        for key in ("url",):
            url = format_dict.get(key)
            if not url:
                continue

            quality = format_dict.get("quality") or format_dict.get("label")
            if quality == "auto":
                quality = None

            try:
                url = _parse_url(url)
            except ScrapeError as e:
                XhamsterCrawler.get_logger().warning(e.message)
                continue

            if url in seen_urls:
                continue

            res = Resolution.parse(quality)
            if res == Resolution.unknown():
                res = _res_from_url(url)

            yield Format(resolution=res, codec=Codec[codec.upper()], url=url)

    standard_sources: dict[str, list[dict[str, Any]]] = xplayer_sources.get("standard", {})
    for codec, formats_list in standard_sources.items():
        for format_dict in formats_list:
            yield from parse_format(format_dict, codec)

    hls_sources: dict[str, dict[str, str]] = xplayer_sources.get("hls", {})
    for codec, format_dict in hls_sources.items():
        yield from parse_format(format_dict, codec)


def _res_from_url(url: AbsoluteHttpURL) -> Resolution:
    for p in url.parts:
        if p.startswith("multi="):
            best = next_or_error(reversed(p.split(",")), "multi stream")
            return Resolution.parse(best.partition(":")[0])

    return Resolution.unknown()


# Decoding logic from https://github.com/yt-dlp/yt-dlp/blob/518fb6b14aceebb8c674a93946150ae71ff01b06/yt_dlp/extractor/xhamster.py#L28


def _ensure_signed_32int(int32: int) -> int:
    unsigned_32_bit = int32 & 0xFFFFFFFF
    if unsigned_32_bit >= 0x80000000:
        return unsigned_32_bit - 0x100000000
    return unsigned_32_bit


def _math_imul(a: int, b: int) -> int:
    return (a * b) & 0xFFFFFFFF


def _rotate_l(s: int, n: int) -> int:
    n %= 32
    return ((s << n) | (s >> (32 - n))) & 0xFFFFFFFF


class URLDecoder:
    _M32: Final = 0xFFFFFFFF

    def __init__(self, algo_id: int, seed: int) -> None:
        try:
            self._algorithm: Callable[[int], int] = getattr(self, f"_algo{algo_id}")
        except AttributeError:
            raise ScrapeError(422, f'Unknown algorithm ID "{algo_id}"') from None
        self._state: int = _ensure_signed_32int(seed)

    def _algo0(self, s: int) -> int:
        s = self._state = (s + 0x8164D35D) & self._M32
        e = _math_imul(s ^ (s >> 15), 0x37C82373)
        e = _math_imul(e ^ (e >> 13), 0x0A4955D1)
        return e ^ (e >> 16)

    def _algo1(self, s: int) -> int:
        s = self._state = (_math_imul(s, 0xC2569A5D) + 0x0299B133) & self._M32
        return (s ^ (s >> 17)) >> (((s >> 28) + 8) % 32)

    def _algo2(self, s: int) -> int:
        s = self._state = (s + 0x697D0BB7) & self._M32
        e = (s ^ (s << 7)) & self._M32
        return _math_imul(e ^ (e >> 11), 0xFB43A483) >> 19

    def _algo3(self, s: int) -> int:
        s = self._state = (s + 0xE5939839) & self._M32
        e = ((_rotate_l(s, 11) ^ s) + 0x2965C351) & self._M32
        return _math_imul(e ^ (e >> 12), 0x0228CE65) >> 21

    def _algo4(self, s: int) -> int:
        s = self._state = (_math_imul(s, 0xAADAD1E9) + 0xEC5E86A1) & self._M32
        return _rotate_l(s ^ (s >> 13), 32 - (s >> 27))

    def _algo5(self, s: int) -> int:
        s = self._state = (s + 0xA645B893) & self._M32
        e = _math_imul(s, 0x6A077C9D)
        e = _math_imul(e ^ (e >> 16), 0xD6EA4269)
        return ((e ^ (e >> 12)) + (s >> 7)) >> 8

    def __next__(self) -> int:
        return self._algorithm(self._state) & 0xFF

    def decode(self, url_bytes: bytes) -> str:
        out = bytes(b ^ next(self) for b in url_bytes[:-4])[:-1]
        return out.decode("utf8")
