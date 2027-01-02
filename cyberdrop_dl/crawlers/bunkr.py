from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Unpack, final, override, reveal_type

from aiohttp import ClientConnectorError

from cyberdrop_dl import aio
from cyberdrop_dl.cache import async_lru_cache
from cyberdrop_dl.constants import FileExt
from cyberdrop_dl.crawlers import Registry
from cyberdrop_dl.crawlers.crawler import API, Crawler, DownloadConfig, SupportedDomains, SupportedPaths, auto_task_id
from cyberdrop_dl.exceptions import DDOSGuardError, ScrapeError
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, open_graph
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from bs4 import BeautifulSoup

    from cyberdrop_dl.network import HttpMethod
    from cyberdrop_dl.network.request import RequestParams
    from cyberdrop_dl.url_objects import ScrapeItem


_HOST_OPTIONS: frozenset[str] = frozenset(("bunkr.site", "bunkr.cr", "bunkr.ph"))
_find_js_vars = re.compile(r'var\s+(\w+)\s*=\s*(".*?"|\'.*?\'|[^;]+);', re.DOTALL).findall
known_bad_hosts: set[str] = set()


@final
class Selector:
    ALBUM_FILES = "script:-soup-contains('window.albumFiles ='), script:-soup-contains('window.albumFiles=')"
    DOWNLOAD_BTN = "a.btn.ic-download-01"
    SERVER_UNDER_MAINTENANCE = "h2:-soup-contains('Server under maintenance')"
    JS_VARS = "script:-soup-contains-own('var jsCDN')"
    ALBUM_FROM_FILE = "h2.files-album a[href*='/a/']"


@HTTPConfig(rate_limit=(5, 1))
@DownloadConfig(server_lock=True, delay=2)
class BunkrCrawler(Crawler):
    SUPPORTED_DOMAINS: ClassVar[SupportedDomains] = ("bunkr",)
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Album": "/a/<album_id>",
        "Video": "/v/<slug>",
        "File": (
            "/f/<slug>",
            "/d/<slug>",
            "/i/<slug>",
        ),
        "Stream redirect": "/<slug>",
    }

    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://bunkr.cr")
    DOMAIN: ClassVar[str] = "bunkr"
    OLD_DOMAINS: ClassVar[tuple[str, ...]] = (
        "bunkr.black",
        "bunkr.su",
        "bunkr.is",
        "bunkr.la",
        "bunkr.se",
        "bunkrr.su",
    )

    @staticmethod
    @override
    def __db_path__(url: AbsoluteHttpURL, /) -> str:
        if "thumbs" in url.parts:
            return url.path
        return "/" + url.name

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = _fix_domain(url)
        match url.parts[1:]:
            case ["v" | "d" | "i", js_slug]:
                return url.origin() / "f" / js_slug
            case _:
                return url

    def __post_init__(self) -> None:
        self.api: BunkrAPI = BunkrAPI.from_crawler(self)

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["file", file_id] if scrape_item.url.host == self.api.DL_ENDPOINT.host:
                await self.file_by_id(scrape_item, file_id)
            case ["f", _]:
                await self.file(scrape_item)
            case ["a", album_id]:
                await self.album(scrape_item, album_id)
            case ["v" | "d" | "i", _]:
                await self.follow_redirect(scrape_item)
            case [_] if _is_stream_redirect(scrape_item.url.host):
                await self.follow_redirect(scrape_item)
            case _:
                raise ValueError

    @override
    async def request_redirect(
        self, url: AbsoluteHttpURL, method: HttpMethod = "GET", **kwargs: Unpack[RequestParams]
    ) -> AbsoluteHttpURL:
        return await self.api.request_redirect(url, method, **kwargs)

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str, file_slug: str | None = None) -> None:
        album, downloaded = await aio.gather(
            self.api.album_by_url(scrape_item.url),
            self.get_completed_by_album(album_id),
        )
        scrape_item.setup_as_album(self.create_title(album.name, album_id), album_id=album_id)

        if file_slug:
            file = album.files.get(file_slug)
            if file is None:
                raise ScrapeError(404, f"No file with slug '{file_slug}' existing in album {album_id}")
            files = [file]
        else:
            files = album.files.values()

        origin = scrape_item.url.origin()
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            for file in files:
                # This is not the real src but our custom __db_path__ will resolve it to the same db entry
                if self.parse_url(file.cdnEndpoint) in downloaded:
                    continue

                new_item = scrape_item.create_child(origin / "f" / file.slug)
                tg.create_task(self._file_task(new_item, file))
                scrape_item.add_children()
                await sleep()

    @override
    @classmethod
    def _get_normalized_referers(cls, referer: AbsoluteHttpURL) -> list[AbsoluteHttpURL]:
        if not cls.is_subdomain(referer):
            referer = referer.with_host(cls.PRIMARY_URL.host)

        return super()._get_normalized_referers(referer)

    @error_handling_wrapper
    async def file_by_id(self, scrape_item: ScrapeItem, file_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        dl = await self.api.download(file_id)
        cdn_url = self.PRIMARY_URL / "f" / dl.src.name
        if await self.check_complete_from_referer(cdn_url):
            return

        if self.config.filters.files.thumbnails:
            dl = await self.api.download_from_url(cdn_url)

        await self._download_file(scrape_item, dl)

    @error_handling_wrapper
    async def file(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        dl = await self.api.download_from_url(scrape_item.url)
        await self._download_file(scrape_item, dl)

    @auto_task_id
    @error_handling_wrapper
    async def _file_task(self, scrape_item: ScrapeItem, file: File) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        scrape_item.uploaded_at = self.parse_date(file.timestamp, "%H:%M:%S %d/%m/%Y")
        is_video = file.extension.lower() == "video" or AbsoluteHttpURL(file.name).suffix.lower() in FileExt.VIDEO
        if is_video and self.config.filters.files.thumbnails:
            # Get proper 'grid' thumbnail of videos
            dl = await self.api.download_from_url(scrape_item.url)
        else:
            dl = dataclasses.replace(await self.api.download(file.id), thumbnail=self.parse_url(file.thumbnail))

        await self._download_file(scrape_item, dl)

    async def _download_file(self, scrape_item: ScrapeItem, dl: FileDownload) -> None:
        referer = scrape_item.url
        src = dl.src
        if not self.is_subdomain(referer):
            referer = referer.with_host(self.PRIMARY_URL.host)

        if await self.check_complete(src, referer):
            return

        if dl.album_id and scrape_item.is_loose_file:
            album_name = await self.api.album_name(dl.album_id)
            scrape_item.setup_as_album(self.create_title(album_name, dl.album_id), album_id=dl.album_id)

        name = src.query.get("n") or dl.name or src.name
        src = src.update_query(n=name)
        filename, ext = self.get_filename_and_ext(name, assume_ext=".mp4")
        await self.handle_file(
            src,
            scrape_item,
            name,
            ext,
            custom_filename=filename,
            referer=referer,
            debrid_link=lambda: self.api.sign(src),
            thumbnail=dl.thumbnail and _fix_thumb(dl.thumbnail),
        )


@HTTPConfig(
    headers={
        "Referer": "https://dl.bunkr.cr/",
        "Origin": "https://dl.bunkr.cr",
    }
)
class BunkrAPI(API):
    DL_ENDPOINT: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://dl.bunkr.cr/api/_001_v2")
    sign_endpoint: AbsoluteHttpURL = AbsoluteHttpURL("https://sign-1sze5u7f.cdn.cr/sign")
    _known_good_host: ClassVar[str | None] = None

    def __post_init__(self) -> None:
        self._parse_files: Callable[[str], Iterable[File]] = _make_album_parser()
        self._redirect_lock: asyncio.Lock = asyncio.Lock()
        self._startup_lock: asyncio.Lock = asyncio.Lock()
        reveal_type(self.album_name)

    async def sign(self, src: AbsoluteHttpURL) -> AbsoluteHttpURL:
        api_url = self.sign_endpoint.with_query(path=src.path)
        resp = await self.request_json(api_url)
        return src.with_query(token=resp["token"], ex=resp["ex"])

    async def download(self, file_id: str | int) -> FileDownload:
        resp = await self.request_json(self.DL_ENDPOINT, json={"id": str(file_id)})
        url = self.parse_url(resp["mediafiles"]).with_path(resp["path"])
        return FileDownload(src=url, name=resp.get("original"))

    async def download_from_url(self, url: AbsoluteHttpURL) -> FileDownload:
        html = await self.request_html_lenient(url)
        soup = await css.asoup(html)
        try:
            await css.aselect(soup, Selector.SERVER_UNDER_MAINTENANCE)
        except css.SelectorError:
            pass
        else:
            raise ScrapeError("Bunkr Maintenance", "Server under maintenance")

        thumb = open_graph.get_image(soup)

        try:
            js_vars = await asyncio.to_thread(_extract_cdn_vars, soup)
        except css.SelectorError:
            dl_url = await css.aselect(soup, Selector.DOWNLOAD_BTN, "href")
            file_id = name_from_url(self.parse_url(dl_url))
            dl = await self.download(file_id)
        else:
            thumb = js_vars.get("videoCoverUrl") or thumb
            if sign_url := js_vars.get("signUrl"):
                self.sign_endpoint = self.parse_url(sign_url)
            dl = FileDownload(src=self.parse_url(js_vars["jsCDN"]), name=open_graph.title(soup))

        if thumb:
            dl = dataclasses.replace(dl, thumbnail=self.parse_url(thumb))

        try:
            album = await css.aselect(soup, Selector.ALBUM_FROM_FILE, "href")
        except css.SelectorError:
            pass
        else:
            album_id = name_from_url(self.parse_url(album, url))
            dl = dataclasses.replace(dl, album_id=album_id)

        return dl

    async def file(self, file_id: str) -> SimpleFile:
        url = self.DL_ENDPOINT.origin() / "file" / file_id
        soup = await self.request_soup(url)
        name = await css.aselect(soup, "script[data-v]", "data-v")
        try:
            script = await css.aselect_text(soup, "script:-soup-contains-own('ogname')")
        except css.SelectorError:
            original = None
        else:
            original = _extract_js_vars(script)["ogname"] or None

        return SimpleFile(
            id=int(file_id),
            name=name,
            original=original,
            extension=Path(name).suffix,
            cdnEndpoint=f"/{name}",
        )

    @async_lru_cache()
    async def album_name(self, album_id: str) -> str:
        origin = self.origin
        if BunkrCrawler.is_subdomain(origin):
            origin = self.PRIMARY_URL
        url = origin / "a" / album_id
        html = await self.request_html_lenient(url)
        return open_graph.title(await css.asoup(html))

    async def album_by_url(self, url: AbsoluteHttpURL) -> Album:
        html = await self.request_html_lenient(url.with_query(advanced=1))
        soup = await css.asoup(html)
        files = await css.aselect_text(soup, Selector.ALBUM_FILES)
        album_id = name_from_url(url)
        album_name = open_graph.title(soup)
        self.album_name.save(album_id, album_name)
        return Album(
            id=album_id,
            name=album_name,
            files={f.slug: f for f in self._parse_files(files)},
        )

    async def request_html_lenient(self, url: AbsoluteHttpURL) -> str:
        """Request HTML with re-trying logic to use multiple hosts.

        We retry with a new host until we find one that's not DNS blocked nor DDoS-Guard protected

        If we find one, keep a reference to it and use it for all future requests"""

        if self._known_good_host:
            return await self.request_html(url.with_host(self._known_good_host))

        async with self._startup_lock:
            if url.host not in known_bad_hosts and (html := await self._try_request_html(url)):
                return html

            for host in _HOST_OPTIONS - known_bad_hosts:
                if html := await self._try_request_html(url.with_host(host)):
                    return html

        # everything failed, do the request with the original URL to throw an exception
        return await self.request_html(url)

    async def _try_request_html(self, url: AbsoluteHttpURL) -> str | None:
        try:
            async with self.request(url) as resp:
                html = await resp.html()

        except (ClientConnectorError, DDOSGuardError):
            known_bad_hosts.add(url.host)
            if not _HOST_OPTIONS - known_bad_hosts:
                raise
        else:
            if not self._known_good_host:
                type(self)._known_good_host = resp.url.host
            if url.query.get("advanced") and url.query != resp.url.query:
                html = await self.request_html(resp.url.with_query(url.query))
            return html

    @override
    async def request_redirect(
        self, url: AbsoluteHttpURL, method: HttpMethod = "GET", **kwargs: Unpack[RequestParams]
    ) -> AbsoluteHttpURL:
        try:
            return await super().request_redirect(url, method, **kwargs)
        except (ClientConnectorError, DDOSGuardError):
            if BunkrCrawler.is_subdomain(url):
                raise

            if not self._known_good_host:
                async with self._redirect_lock:
                    if not self._known_good_host:
                        await self.request_html_lenient(url)

            assert self._known_good_host
            return await super().request_redirect(url.with_host(self._known_good_host), method, **kwargs)


@struct
class SimpleFile:
    id: int
    name: str
    original: str | None
    extension: str
    cdnEndpoint: str  # noqa: N815


@struct
class File(SimpleFile):
    slug: str
    type: str
    size: int
    timestamp: str
    thumbnail: str


@struct
class FileDownload:
    src: AbsoluteHttpURL
    name: str | None = None
    thumbnail: AbsoluteHttpURL | None = None
    album_id: str | None = None


@struct
class Album:
    id: str
    name: str
    files: dict[str, File]


def _make_album_parser() -> Callable[[str], Generator[File]]:
    translation_map = {f" {field.name}: ": f'"{field.name}": ' for field in dataclasses.fields(File)}
    pattern = re.compile("|".join(sorted(translation_map.keys(), key=len, reverse=True)))

    def translate(text: str) -> str:
        return pattern.sub(lambda m: translation_map[m.group(0)], text.replace("\\'", "'")).strip()

    def decode(content: str) -> Generator[File]:
        file: dict[str, Any]
        for file in json.loads(content):
            file.setdefault("cdnEndpoint", "/" + file["name"])
            yield File(**file)

    def parse(album_js: str) -> Generator[File]:
        content = translate(album_js[album_js.find("=") + 1 : album_js.rfind("];")])
        return decode(content.rstrip(",") + "]")

    return parse


def _fix_thumb(thumb: AbsoluteHttpURL) -> AbsoluteHttpURL | None:
    name = Path(thumb.name)
    if len(name.suffixes) < 2:
        return thumb
    *_, file_ext, thumb_ext = name.suffixes
    if "grid" in file_ext:
        return thumb
    if file_ext.casefold() not in FileExt.MEDIA:
        return None
    return thumb.with_name(name.stem).with_suffix(thumb_ext)


def _is_stream_redirect(host: str) -> bool:
    first_subdomain = host.split(".", maxsplit=1)[0]
    prefix, _, number = first_subdomain.partition("cdn")
    if not prefix and number.isdigit():
        return True
    return any(part in host for part in ("cdn12", "cdn-")) or host == "cdn.bunkr.ru"


def _extract_cdn_vars(soup: BeautifulSoup) -> dict[str, str]:
    return _extract_js_vars(css.select_text(soup, Selector.JS_VARS))


def _extract_js_vars(script: str) -> dict[str, str]:
    return {k: _fix_encoding(v).strip("\"'") for k, v in _find_js_vars(script)}


def _fix_encoding(val: str) -> str:
    # Double-quoted page vars are JSON strings, so decode every escape, not just `\/`
    if val.startswith('"'):
        try:
            return json.loads(val)
        except ValueError:
            pass
    return val.replace(r"\/", "/")


@Registry.database.referer_fix_for(BunkrCrawler)
def fix_db_referer(referer: str) -> str:
    url = BunkrCrawler.transform_url(AbsoluteHttpURL(referer))
    if BunkrCrawler.is_subdomain(url):
        return str(url)

    return str(url.with_host(BunkrCrawler.PRIMARY_URL.host))


def _fix_domain(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
    if url.host == "get.bunkrr.su":
        return url.with_host("dl.bunkr.cr")
    if url.host in BunkrCrawler.OLD_DOMAINS:
        return url.with_host(BunkrCrawler.PRIMARY_URL.host)
    return url
