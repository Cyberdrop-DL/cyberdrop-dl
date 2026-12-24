from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, final

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedPaths
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    GALLERY_TITLE = "h1.gal-title"
    GALLERY_IMAGES = ".gal-tiles > a"
    IMAGE = "a.img-photo"


class ImxToCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Image": (
            "/i/<image_id>",
            "/u/i/...",
        ),
        "Thumbnail": (
            "/t/...",
            "/u/t/",
        ),
        "Gallery": "/g/<gallery_id>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://imx.to")
    OLD_DOMAINS: ClassVar[tuple[str, ...]] = ("imx.yt",)
    DOMAIN: ClassVar[str] = "imx.to"
    NEXT_PAGE_SELECTOR: ClassVar[str] = "nav a[rel=next]"

    async def __async_post_init__(self) -> None:
        self.update_cookies({"continue": 1})

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["g", gallery_id]:
                await self.gallery(scrape_item, gallery_id)
            case ["i", _]:
                await self.image(scrape_item)
            case _:
                raise ValueError

    @classmethod
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        match url.parts[1:]:
            case ["u" | "i" | "t", _, _, *_]:
                return cls.PRIMARY_URL / "i" / Path(url.name).stem
            case _:
                return url

    @error_handling_wrapper
    async def image(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_soup(
            scrape_item.url,
            method="POST",
            data={"imgContinue": "Continue to image ... "},
        )
        image = css.select(soup, Selector.IMAGE)
        name = css.attr(image, "title")
        src = self.parse_url(css.attr(image, "href"))
        filename, ext = self.get_filename_and_ext(name)
        await self.handle_file(src, scrape_item, name, ext, custom_filename=filename)

    @error_handling_wrapper
    async def gallery(self, scrape_item: ScrapeItem, album_id: str) -> None:
        soup, pages = await aio.peek_next(self.web_pager(scrape_item.url))
        name = css.select_text(soup, Selector.GALLERY_TITLE)
        scrape_item.setup_as_album(self.create_title(name, album_id), album_id=album_id)

        async for soup in pages:
            urls = await self.extr_urls(soup, Selector.GALLERY_IMAGES)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item))
