from __future__ import annotations

import base64
import dataclasses
from typing import TYPE_CHECKING, ClassVar, override

from cyberdrop_dl import aio, env
from cyberdrop_dl.constants import FileExt
from cyberdrop_dl.crawlers import Registry
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedDomains, SupportedPaths
from cyberdrop_dl.exceptions import DDOSGuardError, DownloadError, ScrapeError
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import b64_pad, css, extr_text
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    import bs4

    from cyberdrop_dl.url_objects import ScrapeItem


_HOMEPAGE_CATCH_ALL = "/s21/FHVZKQyAZlIsrneDAsp.jpeg"


@Registry.database.fix_referer
@HTTPConfig(rate_limit=(3, 1))
class FileditchCrawler(Crawler):
    SUPPORTED_DOMAINS: ClassVar[SupportedDomains] = "theditch.st", "fileditch", "fileditchhot.st"
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "File / Embed": (
            "/file.php?f=<file_id>",
            "/beta123/<file_id>/<name>",
            "/temp/<file_id>/<name>",
            "/alpha7/<file_id>/<name>",
        ),
        "Short URL": "https://theditch.st/<short_id>",
        "Hotlink": "https://fileditchhot.st/<path>...",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://fileditchfiles.me")
    OLD_DOMAINS: ClassVar[tuple[str, ...]] = ("embedditch.st",)
    DOMAIN: ClassVar[str] = "fileditch"

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        url = scrape_item.url
        match url.parts[1:]:
            case [_, _, *_]:
                if url.host == "fileditchhot.st":
                    await self.hotlink_file(scrape_item)
                else:
                    await self.file(scrape_item)
            case [_] if url.host == "theditch.st":
                await self.short_url(scrape_item)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def short_url(self, scrape_item: ScrapeItem) -> None:
        soup = await self.request_soup(scrape_item.url)
        with scrape_item.track_changes:
            scrape_item.url = self.parse_url(css.select(soup, "a#fd-go", "href"))

        self.create_eager_task(self.run(scrape_item))

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = super().transform_url(url)
        if url.name == "file.php" and (path := url.query.get("f")):
            return url.with_path(path)
        return url.without_query_params("fdrh")

    @error_handling_wrapper
    async def file(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete(scrape_item.url):
            return

        file = await self.request_download(scrape_item.url)
        await self._file(scrape_item, file)

    @error_handling_wrapper
    async def hotlink_file(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete(scrape_item.url):
            return

        url = scrape_item.url
        file = File(
            name=url.name,
            path=url.path,
            url=url.with_host(self.PRIMARY_URL.host),
            src=url,
            uploaded=None,
            thumb=None,
        )
        await self._file(scrape_item, file)

    @error_handling_wrapper
    async def _file(self, scrape_item: ScrapeItem, file: File) -> None:
        if file.path == _HOMEPAGE_CATCH_ALL:
            raise ScrapeError(422)

        if file.uploaded:
            scrape_item.uploaded_at = self.parse_iso_date(file.uploaded)
        filename, ext = self.get_filename_and_ext(file.name)
        await self.handle_file(
            file.url,
            scrape_item,
            file.name,
            ext,
            debrid_link=file.src,
            thumbnail=file.thumb,
            custom_filename=filename,
        )

    async def request_download(self, url: AbsoluteHttpURL) -> File:
        resp = None
        if url.suffix.lower() in FileExt.VIDEO:
            # Try embeds first, they have no CF turnstile
            try:
                resp = await self.flaresolverr_request(url.with_host("embedditch.st"), wait=env.FILEDITCH_WAIT)
            except (DDOSGuardError, DownloadError):
                pass

        resp = resp or await self.flaresolverr_request(url, wait=env.FILEDITCH_WAIT)
        soup = await resp.soup()
        src = _extract_dl_url(soup)
        return File(
            name=src.name if src.query else url.name,
            path=_file_path(src),
            url=url,
            src=src,
            uploaded=css.select(soup, ".pathline .up", "title").replace("UTC", "Z"),
            thumb=_extr_thumb(soup),
        )


@dataclasses.dataclass(slots=True, frozen=True)
class File:
    name: str
    path: str
    url: AbsoluteHttpURL
    src: AbsoluteHttpURL
    uploaded: str | None
    thumb: str | None


@FileditchCrawler.__http_config__
class FileditchAlbumsCrawler(Crawler, wiki_site="FileditchAlbums"):
    # Keep this as a separate class. Site changes domains frequently
    # Let the scrape mapper dispatch to the best matching domain
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Album": "/<album_id>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://fileditchalbums.st")
    DOMAIN: ClassVar[str] = "fileditchalbums"
    FOLDER_DOMAIN: ClassVar[str] = FileditchCrawler.FOLDER_DOMAIN
    NEXT_PAGE_SELECTOR: ClassVar[str] = "a[rel=next]:-soup-contains('›')"  # noqa: RUF001

    def __post_init__(self) -> None:
        self.update_cookies({"fda_pp": 120})  # items per page

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        return super().transform_url(url).without_query_params("p", "page")

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case [album_id]:
                await self.album(scrape_item, album_id)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str) -> None:
        soup, pages = await aio.peek_next(self.web_pager(scrape_item.url))
        name = self.create_title(await css.aselect_text(soup, "h1.title"))
        scrape_item.setup_as_album(name, album_id=album_id)
        sleep = aio.periodic_sleep(10)
        async for soup in pages:
            urls = await self.extr_urls(soup, ".grid article.card > a.thumb[href]")
            for new_item in scrape_item.create_children(urls):
                self.handle_embed(new_item)
                scrape_item.add_children()
                await sleep()


def _extr_thumb(soup: bs4.Tag) -> str | None:
    try:
        return extr_text(css.select(soup, ".vposter[style]", "style"), "background-image:url(", ")").strip("'")
    except (css.SelectorError, ValueError):
        pass


def _file_path(url: AbsoluteHttpURL) -> str:
    for params in [("md5", "expires"), ("exp", "sig")]:
        if all(map(url.query.get, params)):
            return url.path

    if not url.query and len(url.parts) == 2:
        # https://<node>/<token>, token = urlsafe_b64("<expires>:<sig>:<n>/<path>") without padding
        try:
            token = base64.urlsafe_b64decode(b64_pad(url.name)).decode()
            expires, sig, path = token.split(":", 2)
        except ValueError:
            pass
        else:
            if expires.isdecimal() and sig and "/" in path:
                return "/" + path.partition("/")[-1]

    raise ScrapeError(422, f"Unable to extract a valid download URL. Found: {url}")


def _extract_dl_url(soup: bs4.Tag) -> AbsoluteHttpURL:
    if soup.select_one(".gone-path"):
        raise ScrapeError(410)

    for form in css.iselect(soup, "form:has(input[type='hidden'])"):
        if form.select_one("button.lang"):  # language form
            continue

        raise DDOSGuardError("Flaresolverr failed proof of work challenge")

    return FileditchCrawler.parse_url(css.select(soup, "a.btn[download]", "href"))
