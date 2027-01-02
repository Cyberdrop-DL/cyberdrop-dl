from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, final

from cyberdrop_dl.crawlers._kvs import KernelVideoSharingCrawler, KVSAjaxPagination, KVSThumbGenerator
from cyberdrop_dl.crawlers.crawler import URLConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.crawlers.crawler import SupportedPaths
    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    TITLE = ".main-container .headline h1"
    VIDEOS = ".list-videos .item a"


@KVSThumbGenerator("320x180")
@URLConfig(trim=False)
class ThotHubCrawler(KernelVideoSharingCrawler, ensure_trailing_slash=True):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Album": "/albums/<id>/<name>",
        "Image": "/get_image/...",
        "Video": "/videos/<id>/<slug>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://thothub.to")
    DOMAIN: ClassVar[str] = "thothub"
    FOLDER_DOMAIN: ClassVar[str] = "ThotHub"

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:-1]:
            case ["albums", album_id, _]:
                await self.album(scrape_item, album_id)
            case ["videos", _, _]:
                await self.video(scrape_item)
            case ["categories" | "tags" as type_, _]:
                await self.search(scrape_item, None, type_)
            case ["search" as type_, query]:
                await self.search(scrape_item, query, type_)
            case ["get_image", _, *_]:
                await self.direct_file(scrape_item)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def search(self, scrape_item: ScrapeItem, query: str | None, type_: str = "") -> None:
        soup = await self.request_soup(scrape_item.url)
        title = self._clean_title(css.select_text(soup, Selector.TITLE))
        title = self.create_title(f"{title} [{type_}]")
        scrape_item.setup_as_album(title)

        urls = await self.extr_urls(soup, Selector.VIDEOS)
        for new_item in scrape_item.create_children(urls):
            self.create_task(self.run(new_item))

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
                self.create_task(self.run(new_item))
