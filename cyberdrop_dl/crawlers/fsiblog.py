from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, final

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedPaths, URLConfig, auto_task_id
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css, json_ld
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    IMAGES = ".gallery a.gallery__item"
    NEXT_PAGE = "a.next"
    ARTICLE = ".elementor-post__title a"


@URLConfig(allow_empty_path=True)
class FSIBlogCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Posts": "/<category>/<title>",
        "Search": "?s=<query>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.fsiblogmms.com")
    DOMAIN: ClassVar[str] = "fsiblog.com"
    FOLDER_DOMAIN: ClassVar[str] = "FSIBlog"
    OLD_DOMAINS: ClassVar[tuple[str, ...]] = (
        "fsiblog.com",
        "fsiblog1.com",
        "fsiblog2.com",
        "fsiblog3.com",
        "fsiblog4.com",
        "fsiblog.club",
        "fsiblog1.club",
        "fsiblog2.club",
        "fsiblog3.club",
        "fsiblog4.club",
        "fsiblog5.com",
        "fsiblogxx.com",
        "fsiblog5.club",
    )
    DEFAULT_POST_TITLE_FORMAT: ClassVar[str] = "{date:%Y-%m-%d} - {title}"
    NEXT_PAGE_SELECTOR: ClassVar[str] = Selector.NEXT_PAGE

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case [_, _]:
                await self.post(scrape_item)
            case [] if query := scrape_item.url.query.get("s"):
                await self.search(scrape_item, query)
            case _:
                raise ValueError

    @property
    def separate_posts(self) -> bool:
        return True

    @error_handling_wrapper
    async def post(self, scrape_item: ScrapeItem) -> None:
        soup = await self.request_soup(scrape_item.url)

        _, meta = json_ld.find(soup, "datePublished")
        name = meta["name"].rpartition("-")[0]
        scrape_item.uploaded_at = date = self.parse_iso_date(meta["datePublished"])
        title = self.create_separate_post_title(name, None, date)
        scrape_item.setup_as_album(self.create_title(title))

        found = False
        async with aio.non_cancelling_taskgroup() as tg:
            try:
                video = json_ld.find(soup, validate={"@type": "VideoObject"})
            except css.SelectorError:
                pass
            else:
                link = self.parse_url(video[1]["contentUrl"])
                tg.create_task(self.direct_file(scrape_item, link))
                found = True

            for image in self.iter_urls(soup, Selector.IMAGES):
                tg.create_task(self.direct_file(scrape_item, image))
                found = True

            if not found:
                raise ScrapeError(204, "Did not find any video or image on the page")

    @error_handling_wrapper
    async def search(self, scrape_item: ScrapeItem, query: str) -> None:
        title = self.create_title(query)
        scrape_item.setup_as_album(title)
        async for soup in self.web_pager(scrape_item.url):
            urls = await self.extr_urls(soup, Selector.ARTICLE)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self._post_task(new_item))

    _post_task = auto_task_id(post)
