from __future__ import annotations

import base64
import itertools
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, ClassVar, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedDomains, SupportedPaths, URLConfig, auto_task_id
from cyberdrop_dl.crawlers.vk import full_res_img
from cyberdrop_dl.crawlers.vk.api import VKAPI
from cyberdrop_dl.crawlers.vk.types import (
    Album,
    Audio,
    AudioPlaylist,
    File,
    Format,
    Graffiti,
    Link,
    Photo,
    PhotoSize,
    Post,
    Video,
)
from cyberdrop_dl.exceptions import DownloadError, ScrapeError
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import b64_pad
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import is_ip_address, remove_query_params

if TYPE_CHECKING:
    from collections.abc import AsyncIterable

    from cyberdrop_dl.url_objects import ScrapeItem


_PAGES_TYPES = (
    "album",
    "albums",
    "audio_playlist",
    "audio",
    "audios",
    "clip",
    "club",
    "doc",
    "event",
    "id",
    "market",
    "page",
    "photo",
    "post",
    "product",
    "public",
    "topic",
    "video",
    "videos",
    "wall",
    "wpt",
)

INNER_PAGES = {
    "about",
    "audio",
    "away.php",
    "blog",
    "clips",
    "feed",
    "games",
    "groups",
    "jobs",
    "join",
    "legal",
    "login",
    "mobile",
    "products",
    "services",
    "technology",
    "terms",
    "video",
}

_PAGE_REGEX = rf"^(?P<type>{'|'.join(map(re.escape, _PAGES_TYPES))})(?P<owner_id>-?\d+)(?:_(?P<item_id>\d+))?"


def remove_tracking_params(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
    return url.without_query_params("pl", "fromTrackCode")


def remove_ip_params(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
    return url.with_query(
        sorted(
            (k, v)
            for k, v in url.query.items()
            if k not in {"tkn", "urls"} and not is_ip_address(v) and not is_ip_address(k)
        )
    )


class VKBaseCrawler(Crawler, is_abc=True):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Video": (
            "/clip<owner_id>_<video_id>",
            "/video<owner_id>_<video_id>?list=<access_key>",
            "/video_ext.php?oid=<owner_id>&id=<video_id>",
            "/playlist/<owner_id>_<playlist_id>/video<owner_id>_<video_id>",
        ),
    }
    DOMAIN: ClassVar[str] = "vk"
    FOLDER_DOMAIN: ClassVar[str] = "VK"
    DEFAULT_POST_TITLE_FORMAT: ClassVar[str] = "{date} [{id}]"

    @staticmethod
    @override
    def __db_path__(url: AbsoluteHttpURL, /) -> str:
        url = remove_ip_params(remove_tracking_params(url))
        query = url.query
        match url.parts[1:]:
            case ["getVideoPreview" as thumb, *_]:
                return f"/{thumb}?id={url.query['id']}"
            case [] | [""] if (sub_id := query.get("subId")) and (vid := query.get("id")):
                return f"vksubtitle://{VKVideoCrawler.PRIMARY_URL.host}?vid={vid}&subId={sub_id}"
            case [slug] if re.match(_PAGE_REGEX, slug):
                return remove_query_params(url, keep=("list",)).path_qs
            case ["s", "v1", *__]:
                return url.path_qs
            case _:
                return str(url)

    def __post_init__(self) -> None:
        for host in self.SUPPORTED_DOMAINS:
            self.update_cookies(
                {"remixlang": 3, "remixage18": 1},
                self.PRIMARY_URL.with_host(host),
            )
        self.api: VKAPI = VKAPI.from_crawler(self)

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = full_res_img(remove_tracking_params(super().transform_url(url)))  # TODO: support playlists

        match url.parts[1:]:
            case ["video_ext.php"] if (owner_id := url.query.get("oid")) and (vid := url.query.get("id")):
                url = VKVideoCrawler.PRIMARY_URL / f"video{owner_id}_{vid}"
            case [slug]:
                if slug.startswith("@") and "vkvideo" in url.host:
                    url = url / "all"
                if slug.startswith(("video", "clip")):
                    url = url.with_host(VKVideoCrawler.PRIMARY_URL.host)

            case ["playlist", _, slug] if slug.startswith(("video", "clip")):
                url = url.with_host(VKVideoCrawler.PRIMARY_URL.host).with_path(slug, keep_query=True)
            case ["clips", username]:
                url = VKVideoCrawler.PRIMARY_URL / f"@{username}" / "clips"
            case ["video", username] if username.startswith("@"):
                url = VKVideoCrawler.PRIMARY_URL / username / "all"
            case _:
                pass

        return url


class VKVideoCrawler(VKBaseCrawler, wiki_site="VKVideo"):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = VKBaseCrawler.SUPPORTED_PATHS | {
        "User / Group videos": (
            "@<owner_screen_name>",
            "@<owner_screen_name>/clips",
            "@<owner_screen_name>/all",
            "@<owner_screen_name>/donut",
        ),
        "Playlist": "/playlist/<owner_id>_<playlist_id>",
    }
    SUPPORTED_DOMAINS: ClassVar[SupportedDomains] = "vkvideo.ru", "vkvideo.com"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://vkvideo.ru")

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case [owner, "clips" | "all" | "donut" as kind]:
                kind = "videos" if kind == "all" else kind
                await self.owner_videos(scrape_item, owner.removeprefix("@"), kind)
            case ["playlist", slug] if "_" in slug:
                owner_id, _, playlist_id = slug.partition("_")
                await self.playlist(scrape_item, owner_id, playlist_id)
            case [slug] if m := re.match(_PAGE_REGEX, slug):
                match m.groups():
                    case ["clip" | "video", str(owner_id), str(video_id)]:
                        await self.video(scrape_item, owner_id, video_id)
                    case _:
                        raise ValueError
            case _:
                raise ValueError

    @error_handling_wrapper
    async def playlist(self, scrape_item: ScrapeItem, owner_id: str, playlist_id: str) -> None:
        owner, play = await aio.gather(
            self.api.resolve_owner(owner_id), self.api.get_playlist(owner_id, playlist_id), fail_fast=False
        )
        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        title = self.create_title(f"{play.title or play.slug} [playlist]", play.slug)
        scrape_item.append_folders(title)
        await self._iter_videos(scrape_item, self.api.get_playlist_videos(owner_id, playlist_id))

    @error_handling_wrapper
    async def owner_videos(self, scrape_item: ScrapeItem, owner_id: str, kind: str) -> None:
        owner = await self.api.resolve_owner(owner_id)
        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        scrape_item.append_folders(kind)
        await self._iter_videos(scrape_item, self.api.get_videos(scrape_item.url))

    async def _iter_videos(self, scrape_item: ScrapeItem, videos: AsyncIterable[Video]) -> None:
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            async for video in videos:
                url = self.PRIMARY_URL / video.web_path
                if video.access_key:
                    url = url.update_query(list=video.access_key)
                tg.create_task(self.video_task(scrape_item.create_child(url), video))
                scrape_item.add_children()
                await sleep()

    @error_handling_wrapper
    async def video(self, scrape_item: ScrapeItem, owner_id: str, video_id: str) -> None:
        if await self.check_complete(scrape_item.url):
            return

        video = await self.api.get_video(owner_id, video_id, access_key=scrape_item.url.query.get("list"))
        await self._video(scrape_item, video)

    @auto_task_id
    @error_handling_wrapper
    async def video_task(self, scrape_item: ScrapeItem, video: Video) -> None:
        if await self.check_complete(scrape_item.url):
            return

        await self._video(scrape_item, video)

    async def _video(self, scrape_item: ScrapeItem, video: Video) -> None:
        scrape_item.uploaded_at = video.date
        title = video.title or video.description or video.prefix
        if video.embed:
            new_item = scrape_item.create_child(self.parse_url(video.embed))
            new_item.setup_as_album(self.create_title(title, video.slug, force_album_id=True))
            self.handle_embed(new_item)
            return

        if not video.formats:
            if video.restriction:
                raise ScrapeError(403, video.restriction)
            raise ScrapeError(422, f"No valid HLS or MP4 formats found for {video.web_path}")

        best_fmt = max(video.formats, key=Format.score)
        m3u8 = info = debrid_url = None
        if best_fmt.hls:
            m3u8, info = await self.request_m3u8(best_fmt.url)
        else:
            debrid_url = best_fmt.url

        filename = self.create_custom_filename(
            title,
            ext := ".mp4",
            file_id=video.slug,
            resolution=info.resolution if info else best_fmt.height,
        )
        await self.handle_file(
            scrape_item.url,
            scrape_item,
            title,
            ext,
            m3u8=m3u8,
            custom_filename=filename,
            thumbnail=video.thumb,
            debrid_link=debrid_url,
            metadata=video,
        )
        await self.handle_subs_v2(scrape_item, filename, video.subs)


@URLConfig(allow_empty_path=True)
class VKCrawler(VKBaseCrawler, wiki_site="VK"):
    SUPPORTED_DOMAINS: ClassVar[SupportedDomains] = ("vk.ru", "vk.com", ".userapi.com", "vk.me")
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = VKBaseCrawler.SUPPORTED_PATHS | {
        "User / Group wall": (
            "/id<owner_id>",
            "/public<owner_id>",
            "/@<owner_screen_name>",
            "/album<owner_id>_00",
        ),
        "User / Group clips": (
            "/id<owner_id>#section=short_videos",
            "/public<owner_id>#section=short_videos",
            "/@<owner_screen_name>#section=short_videos",
        ),
        "User / Group videos": (
            "/id<owner_id>#section=videos",
            "/public<owner_id>#section=videos",
            "/@<owner_screen_name>#section=videos",
            "/videos<owner_id>",
            "/videos/@username",
            "/clips/username",
        ),
        "Album": "/album<owner_id>_<album_id>",
        "Post": "/wall<owner_id>_<wall_id>",
        "Photo": "/photo<owner_id>_<photo_id>",
        "Audio": "/audio<owner_id>_<audio_id>",
        "Audio Playlist": "/audio_playlist<owner_id>_<playlist_id>",
        "Redirect": (
            "/?to=<base64_url>",
            "/away.php?to=<url>",
        ),
        "Direct images": ".userapi.com/...",
    }

    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://vk.com")
    OLD_DOMAINS: ClassVar[tuple[str, ...]] = (
        "vk.cc",
        "m.vk.ru",
        "m.vk.com",
        "mkv.com",
        "vkontakte.ru",
        "vkontakte.com",
    )

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        url = scrape_item.url
        if "vkvideo" in url.host:
            self.handle_external_links(scrape_item)

        elif url.host.endswith(".userapi.com"):
            await self.direct_file(scrape_item)

        else:
            match url.parts[1:]:
                case [] | ["away.php"] if to := url.query.get("to"):
                    self.redirect(scrape_item, to)
                case [slug] if slug not in INNER_PAGES:
                    if m := re.match(_PAGE_REGEX, slug):
                        await self._match_page(scrape_item, m.groups())
                    else:
                        await self.wall(scrape_item, slug)
                case _:
                    raise ValueError

    async def _match_page(self, scrape_item: ScrapeItem, page: tuple[str | None, ...]) -> None:
        match page:
            case ["doc" | "albums" | "photos", *_]:  # TODO: add support for these
                raise ValueError
            case ["id" | "wall", str(owner_id), None]:
                await self.wall(scrape_item, owner_id)
            case ["public" | "club", str(owner_id), None]:
                await self.wall(scrape_item, f"-{owner_id.removeprefix('-')}")
            case ["videos", str(owner_id), None]:  # redirects to https://vkvideo.ru/@<username>
                await self.follow_redirect(scrape_item)
            case ["album", str(owner_id), str(album_id)]:
                if album_id == "00":
                    await self.wall(scrape_item, owner_id)
                else:
                    await self.album(scrape_item, owner_id, album_id)
            case [str(kind), str(owner_id), str(item_id)] if fn := {
                "photo": self.photo,
                "audio": self.audio,
                "audio_playlist": self.audio_playlist,
                "wall": self.post,
            }.get(kind):
                await fn(scrape_item, owner_id, item_id)
            case _:
                raise ValueError

    @error_handling_wrapper
    def redirect(self, scrape_item: ScrapeItem, to: str) -> None:
        url = to if to.startswith("http") else base64.urlsafe_b64decode(b64_pad(to)).decode("utf8")
        self.handle_external_links(scrape_item.create_child(self.parse_url(url)))

    @error_handling_wrapper
    async def audio(self, scrape_item: ScrapeItem, owner_id: str, audio_id: str) -> None:
        if await self.check_complete(scrape_item.url):
            return

        owner = await self.api.resolve_owner(owner_id)
        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        audio = await self.api.audio.get(owner_id, audio_id, access_key=scrape_item.url.query.get("list"))
        await self._audio(scrape_item, audio)

    @error_handling_wrapper
    async def photo(self, scrape_item: ScrapeItem, owner_id: str, photo_id: str) -> None:
        if await self.check_complete(scrape_item.url):
            return

        owner = await self.api.resolve_owner(owner_id)
        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        photo = await self.api.legacy.get_photo(owner_id, photo_id, list_id=scrape_item.url.query.get("list"))
        await self._photo(scrape_item, photo)

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, owner_id: str, album_id: str) -> None:
        owner = await self.api.resolve_owner(owner_id)
        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        album = Album(id=int(album_id), owner_id=int(owner_id))
        await self._album(scrape_item, album)

    @error_handling_wrapper
    async def _album(self, scrape_item: ScrapeItem, album: Album) -> None:
        title = self.create_title(album.title or album.web_path, album.slug)
        scrape_item.append_folders(title)
        await self._iter_photos_legacy(scrape_item, album.web_path)

    @error_handling_wrapper
    async def post(self, scrape_item: ScrapeItem, owner_id: str, post_id: str) -> None:
        owner = await self.api.resolve_owner(owner_id)
        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        post = await self.api.get_post(owner_id, post_id)
        await self._post(scrape_item, post)

    @error_handling_wrapper
    async def wall(self, scrape_item: ScrapeItem, owner_id: str) -> None:
        owner = await self.api.resolve_owner(owner_id)
        domain = str(
            f"@{owner.screen_name}" if owner.screen_name else 0 - owner.id if owner.type == "page" else owner.id
        )
        match scrape_item.url.fragment.partition("="):
            case ["section", _, "short_videos"]:
                url = VKVideoCrawler.PRIMARY_URL / domain / "clips"
            case ["section", _, "videos"]:
                url = VKVideoCrawler.PRIMARY_URL / domain / "all"
            case _:
                url = None

        if url:
            with scrape_item.track_changes:
                scrape_item.url = url
                self.handle_external_links(scrape_item)
                return

        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            async for post in self.api.get_wall(owner_id, filter_=self.config.crawlers.vk.wall_filter):
                url = self.PRIMARY_URL / f"wall{post.owner_id}_{post.id}"
                tg.create_task(self._post_task(scrape_item.create_child(url), post))
                scrape_item.add_children()
                await sleep()

    @error_handling_wrapper
    async def _post(self, scrape_item: ScrapeItem, post: Post) -> None:  # noqa: C901
        title = self.create_separate_post_title(None, str(post.slug), post.date)
        scrape_item.setup_as_post(title)
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            tg.create_task(self.write_metadata(scrape_item, f"wall{post.owner_id}_{post.id}", post))
            for attach in post.attachments:
                type_ = attach["type"]
                data = attach[type_]
                match type_:
                    case "photo":
                        photo = Photo.parse(data)
                        url = self.PRIMARY_URL / photo.web_path
                        tg.create_task(self._photo_task(scrape_item.create_child(url), photo))

                    case "video":
                        # These videos have no "files" details
                        url = VKVideoCrawler.PRIMARY_URL / Video.parse(data).web_path
                        self.handle_external_links(scrape_item.create_child(url))

                    case "audio_playlist":
                        play = AudioPlaylist.parse(data)
                        url = self.PRIMARY_URL / play.web_path
                        tg.create_task(self._audio_playlist_task(scrape_item.create_child(url), play))

                    case "audio":
                        audio = Audio.parse(data)
                        url = self.PRIMARY_URL / audio.web_path
                        tg.create_task(self._audio_task(scrape_item.create_child(url), audio))

                    case "doc":
                        file = File.parse(data)
                        url = self.PRIMARY_URL / file.web_path
                        tg.create_task(self._file_task(scrape_item.create_child(url), file))

                    case "graffiti":
                        url = Graffiti.parse(data).best()
                        tg.create_task(self.direct_file(scrape_item, url))

                    case "link":
                        url = self.parse_url(Link.parse(data).url)
                        self.handle_external_links(scrape_item.create_child(url))

                    case "album":
                        album = Album.parse(data)
                        url = self.PRIMARY_URL / album.web_path
                        tg.create_task(self._album_task(scrape_item.create_child(url), album))

                    case "app" | "pool" | "page" | "market" | "market_album" | "sticker":
                        continue

                    case _:  # TODO: support 'pretty_cards' and 'event'
                        self.log.warning("Unknown attachment type: %s", attach)
                        continue

                scrape_item.add_children()
                await sleep()

    async def _select_best_src(self, photo: Photo) -> PhotoSize:
        for option in sorted(photo.sources, key=PhotoSize.score, reverse=True)[:3]:
            try:
                async with self.request(option.url, "HEAD") as _:
                    ...
            except DownloadError as e:
                if e.status != 404:
                    raise
                self.log.warning("Unable to get image [type %s] for photo %s, skipping...", option.type, photo.slug)
            else:
                return option

        raise ScrapeError(404, "None of the image sources are available")

    @error_handling_wrapper
    async def _file(self, scrape_item: ScrapeItem, file: File) -> None:
        src = self.parse_url(file.url)
        _, ext = self.get_filename_and_ext(src.name)
        await self.handle_file(
            scrape_item.url,
            scrape_item,
            src.name,
            ext,
            custom_filename=self.create_custom_filename(file.web_path, ext),
            metadata=file,
            debrid_link=src,
            uploaded_at=file.date,
        )

    @error_handling_wrapper
    async def _photo(self, scrape_item: ScrapeItem, photo: Photo) -> None:
        best = await self._select_best_src(photo)
        _, ext = self.get_filename_and_ext(best.url.name, assume_ext=".jpg")
        await self.handle_file(
            scrape_item.url,
            scrape_item,
            best.url.name,
            ext,
            custom_filename=self.create_custom_filename(photo.web_path, ext, video_codec=best.type),
            metadata=photo,
            debrid_link=best.url,
            uploaded_at=photo.date,
        )

    @error_handling_wrapper
    async def audio_playlist(self, scrape_item: ScrapeItem, owner_id: str, playlist_id: str) -> None:
        owner = await self.api.resolve_owner(owner_id)
        scrape_item.setup_as_profile(self.create_title(owner.full_name))
        play = await self.api.audio.get_playlist(owner_id, playlist_id, access_key=scrape_item.url.query.get("list"))
        await self._audio_playlist(scrape_item, play)

    @error_handling_wrapper
    async def _audio_playlist(self, scrape_item: ScrapeItem, play: AudioPlaylist) -> None:
        title = self.create_title(f"{play.title or play.slug} [playlist]", play.slug)
        scrape_item.append_folders(title)

        async with aio.non_cancelling_taskgroup() as tg:
            tg.create_task(self.write_metadata(scrape_item, play.web_path, play))
            if play.thumb:
                tg.create_task(self.direct_file(scrape_item, play.thumb.best()))

            audio_ids = await self.api.audio.get_ids(play.owner_id, play.id, play.access_key)

            sleep = aio.periodic_sleep(10)
            for entities in itertools.batched(audio_ids, 50):
                for audio in await self.api.audio.get_many(*entities):
                    new_item = scrape_item.create_child(self.PRIMARY_URL / audio.web_path)
                    tg.create_task(self._audio_task(new_item, audio))
                    scrape_item.add_children()
                    await sleep()

    @error_handling_wrapper
    async def _audio(self, scrape_item: ScrapeItem, audio: Audio) -> None:
        if not audio.url:  # The msg is the VK error on their site.
            raise ScrapeError(
                HTTPStatus.UNAVAILABLE_FOR_LEGAL_REASONS,
                "Track unavailable. This was the decision of the artist or their representative",
            )
        name = f"{audio.artist} - {audio.title}" if audio.artist else audio.title
        src = self.parse_url(audio.url)
        _, ext = self.get_filename_and_ext(src.name, assume_ext=".mp3")
        await self.handle_file(
            scrape_item.url,
            scrape_item,
            name,
            ext,
            custom_filename=self.create_custom_filename(name, ext, file_id=audio.web_path),
            metadata=audio,
            debrid_link=src,
            uploaded_at=audio.date,
        )

    async def _iter_photos_legacy(self, scrape_item: ScrapeItem, list_id: str) -> None:
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            async for photo in self.api.legacy.get_photos(list_id):
                new_item = scrape_item.create_child(self.PRIMARY_URL / photo.web_path)
                tg.create_task(self._photo_task(new_item, photo))
                scrape_item.add_children()
                await sleep()

    _file_task = auto_task_id(_file)
    _post_task = auto_task_id(_post)
    _photo_task = auto_task_id(_photo)
    _album_task = auto_task_id(_album)
    _audio_task = auto_task_id(_audio)
    _audio_playlist_task = auto_task_id(_audio_playlist)
