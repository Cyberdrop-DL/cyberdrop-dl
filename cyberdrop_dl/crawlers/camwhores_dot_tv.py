from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, final

from cyberdrop_dl.crawlers._kvs import KernelVideoSharingCrawler, KVSAjaxPagination, KVSThumbGenerator
from cyberdrop_dl.url_objects import AbsoluteHttpURL, ScrapeItem
from cyberdrop_dl.utils import css
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.crawlers.crawler import SupportedPaths


@final
class Selector:
    TITLE = ".main-container .headline h1"
    VIDEOS = ".list-videos .item a"


@KVSThumbGenerator("180x135")
class CamwhoresTVCrawler(KernelVideoSharingCrawler, ensure_trailing_slash=True):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Search": "/search/<query>/",
        "Category": "/categories/<name>/",
        "Tag": "/tags/<name>/",
        "Video": "/videos/<id>/<slug>",
    }

    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.camwhores.tv")
    DOMAIN: ClassVar[str] = "camwhores.tv"

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:-1]:
            case ["categories" | "tags" as type_, _]:
                await self.search(scrape_item, type_)
            case ["search" as type_, query]:
                await self.search(scrape_item, type_, query)
            case ["videos", _, _]:
                await self.video(scrape_item)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def search(self, scrape_item: ScrapeItem, type_: str, query: str | None = None) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        soup = await self.request_soup(scrape_item.url)
        title = self._clean_title(css.select_text(soup, Selector.TITLE))
        title = self.create_title(f"{title} [{type_}]")
        scrape_item.setup_as_album(title)

        urls = await self.extr_urls(soup, Selector.VIDEOS)
        for new_item in scrape_item.create_children(urls):
            self.create_task(self.run(new_item, check_referer=True))

        await self._iter_extra_pages(scrape_item, type_, query)

    async def _iter_extra_pages(self, scrape_item: ScrapeItem, type_: str, query: str | None = None) -> None:
        if type_ == "search":
            block_id, from_name = "list_videos_videos_list_search_result", "from_videos"
        else:
            block_id, from_name = "list_videos_common_videos_list", "from"

        async for soup in self.ajax_api.pager(
            scrape_item.url,
            settings=KVSAjaxPagination(
                block_id=block_id,
                sort_by="post_date",
                q=query,
            ),
            from_params=from_name,
        ):
            urls = await self.extr_urls(soup, Selector.VIDEOS)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item, check_referer=True))
