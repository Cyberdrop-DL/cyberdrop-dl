from __future__ import annotations

import base64
import codecs
import itertools
import json
from enum import IntEnum
from typing import TYPE_CHECKING, Any, ClassVar, Self, final, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.mediaprops import Resolution
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import b64_pad, extr_text, next_or_error, traversal, xor_decrypt
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import URLDeduper, parse_http_url

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from cyberdrop_dl.url_objects import ScrapeItem

_PRIMARY_URL = AbsoluteHttpURL("https://xhamster.com/")
_ALLOW_AV1 = False
_DECRYPTION_KEY = b"xh7999"


@final
class Selector:
    VIDEO = "a.video-thumb__image-container"
    GALLERY = "[data-gallery-id] > a[href]"
    NEXT_PAGE = "a[data-page='next']"


def _decrypt_url(raw_url: str) -> str | None:
    if raw_url.startswith(("http", "/")):
        hex_string = AbsoluteHttpURL(raw_url).parts[1].partition(",")[0]
        decoded = _decrypt_url(hex_string)
        if decoded:
            return raw_url.replace(hex_string, decoded)
        return raw_url

    if _is_hex(raw_url):
        return _decode_hex_url(raw_url)

    try:
        decoded_url = base64.b64decode(b64_pad(raw_url))
        if decoded_url.startswith(b"xor_"):
            return xor_decrypt(decoded_url[4:], _DECRYPTION_KEY)
        if decoded_url.startswith(b"rot13_"):
            return codecs.decode(decoded_url[6:].decode(), "rot_13")
    except ValueError:
        pass


def _parse_url(b64_url: str) -> AbsoluteHttpURL:
    url = _decrypt_url(b64_url)
    if not url:
        raise ScrapeError(422, f"Unknown encrypted URL: {b64_url}")
    return parse_http_url(url, relative_to=_PRIMARY_URL)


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
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = _PRIMARY_URL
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
                for new_item in self.iter_children(scrape_item, soup, selector):
                    new_item.append_folders(name)
                    self.create_task(self.run(new_item))

    @error_handling_wrapper
    async def gallery(self, scrape_item: ScrapeItem) -> None:
        initials = await self.api.get_window_initials(scrape_item.url)
        gallery = Gallery.parse(initials)
        scrape_item.setup_as_album(self.create_title(f"{gallery.title} [gallery]", gallery.id), album_id=gallery.id)
        scrape_item.uploaded_at = gallery.created
        downloaded = await self.get_completed_by_album(gallery.id)

        async def images():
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

        if video.best_mp4:
            debrid_link = video.best_mp4.url
            vcodec = video.best_mp4.codec.name.lower()
            res = video.best_mp4.resolution

        elif video.best_hls:
            vcodec = video.best_hls.codec.name.lower()
            m3u8, info = await self.request_m3u8_playlist(video.best_hls.url)
            res = info.resolution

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
    AV1 = 3 if _ALLOW_AV1 else 0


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
    best_hls: Format | None
    best_mp4: Format | None
    thumb: str | None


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
        best_hls=max(hls_sources, default=None),
        best_mp4=max(mp4_sources, default=None),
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


def _ensure_signed_32int(int32: int) -> int:
    unsigned_32_bit = int32 & 0xFFFFFFFF
    if unsigned_32_bit >= 0x80000000:
        return unsigned_32_bit - 0x100000000
    return unsigned_32_bit


def _make_decoder(algo: int, seed: int) -> Callable[[], int]:  # noqa: C901, PLR0915
    current_step = seed
    if algo == 1:

        def decode_next() -> int:
            nonlocal current_step
            current_step = _ensure_signed_32int(current_step * 1664525) + 1013904223
            return current_step & 255

    elif algo == 2:

        def decode_next() -> int:
            nonlocal current_step

            current_step &= 0xFFFFFFFF
            current_step ^= (current_step << 13) & 0xFFFFFFFF
            current_step ^= (current_step >> 17) & 0xFFFFFFFF
            current_step ^= (current_step << 5) & 0xFFFFFFFF
            current_step = _ensure_signed_32int(current_step)

            return current_step & 255

    elif algo == 3:

        def decode_next() -> int:
            nonlocal current_step
            val = current_step = (current_step + 2654435769) & 0xFFFFFFFF
            val ^= val >> 16
            val = (val * 2246822519) & 0xFFFFFFFF
            val ^= val >> 13
            val = (val * 3266489917) & 0xFFFFFFFF
            val ^= val >> 16

            return val & 255

    elif algo == 4:

        def decode_next() -> int:
            nonlocal current_step
            val = current_step = _ensure_signed_32int(current_step + 0x6D2B79F5)
            val = _ensure_signed_32int((val << 7) | ((val & 0xFFFFFFFF) >> 25))
            val = _ensure_signed_32int(val + 0x9E3779B9)
            val = _ensure_signed_32int(val ^ ((val & 0xFFFFFFFF) >> 11))
            val = _ensure_signed_32int(val * 0x27D4EB2D)
            return 255 & val

    elif algo == 5:

        def decode_next() -> int:
            nonlocal current_step

            current_step = _ensure_signed_32int(current_step ^ (current_step << 7))
            current_step = _ensure_signed_32int(current_step ^ ((current_step & 0xFFFFFFFF) >> 9))
            current_step = _ensure_signed_32int(current_step ^ (current_step << 8))
            current_step = _ensure_signed_32int(current_step + 0xA5A5A5A5)
            return current_step

    elif algo == 6:

        def decode_next() -> int:
            nonlocal current_step

            val = current_step * _ensure_signed_32int(0x2C9277B5)
            current_step = _ensure_signed_32int(val + _ensure_signed_32int(0xAC564B05))
            val = _ensure_signed_32int(current_step ^ ((current_step & 0xFFFFFFFF) >> 18))
            shift = (current_step & 0xFFFFFFFF) >> 27 & 31
            return _ensure_signed_32int((val & 0xFFFFFFFF) >> shift)

    elif algo == 7:

        def decode_next() -> int:
            nonlocal current_step

            current_step = _ensure_signed_32int(current_step + _ensure_signed_32int(0x9E3779B9))
            val = _ensure_signed_32int(current_step ^ (current_step << 5))
            val = _ensure_signed_32int(val * _ensure_signed_32int(0x7FEB352D))
            val = _ensure_signed_32int(val ^ ((val & 0xFFFFFFFF) >> 15))
            return _ensure_signed_32int(val * _ensure_signed_32int(0x846CA68B))

    else:
        raise ValueError(f"Unknown crypto algo: {algo}")

    return decode_next


def _is_hex(hex_string: str) -> bool:
    try:
        int(hex_string, 16)
    except ValueError:
        return False
    else:
        return True


def _decode_hex_url(encrypted_url: str) -> str:
    array = bytearray.fromhex(encrypted_url)
    algo = array[0]
    seed = _ensure_signed_32int(array[1] | (array[2] << 8) | (array[3] << 16) | (array[4] << 24))
    try:
        decode_next = _make_decoder(algo, seed)
    except ValueError:
        raise ValueError(f"Unknown encrypted URL {encrypted_url} with {algo = } and {seed = }") from None
    decoded_array = bytearray([(array[idx + 5] ^ decode_next()) & 255 for idx in range(len(array) - 5)])
    return decoded_array.decode("utf-8")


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
