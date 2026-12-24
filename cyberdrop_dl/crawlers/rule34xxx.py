from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, final, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedPaths
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, extr_text
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    CONTENT = "div[class=image-list] span a"
    DATE = "li:-soup-contains('Posted: ')"
    IMAGE_OR_VIDEO = "img#image, video source"


class Rule34XXXCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "File": "?id=...",
        "Tag": "?tags=...",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://rule34.xxx")
    NEXT_PAGE_SELECTOR: ClassVar[str] = "a[alt=next]"
    DOMAIN: ClassVar[str] = "rule34.xxx"
    FOLDER_DOMAIN: ClassVar[str] = "Rule34XXX"

    def __post_init__(self) -> None:
        self.update_cookies({"resize-original": "1"})

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        if tags := scrape_item.url.query.get("tags"):
            await self.tag(scrape_item, tags)
        elif scrape_item.url.query.get("id"):
            await self.file(scrape_item)
        else:
            raise ValueError

    @error_handling_wrapper
    async def tag(self, scrape_item: ScrapeItem, tags: str) -> None:
        soup, pages = await aio.peek_next(self.web_pager(scrape_item.url, relative_to=scrape_item.url))
        title = self.create_title(tags.strip())
        scrape_item.setup_as_album(title)

        async for soup in pages:
            urls = await self.extr_urls(soup, Selector.CONTENT)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item))

    @error_handling_wrapper
    async def file(self, scrape_item: ScrapeItem) -> None:
        soup = await self.request_soup(scrape_item.url)
        date = await css.aselect_text(soup, Selector.DATE)
        date = extr_text(date, "Posted: ", "by")
        scrape_item.uploaded_at = self.parse_iso_date(date)
        src = await css.aselect(soup, Selector.IMAGE_OR_VIDEO, "src")
        await self.direct_file(scrape_item, self.parse_url(src))
