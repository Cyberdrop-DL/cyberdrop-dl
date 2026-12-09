from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, final, override

from cyberdrop_dl.crawlers._fluid_player import FluidPlayerCrawler
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import open_graph
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.crawlers.crawler import SupportedDomains, SupportedPaths
    from cyberdrop_dl.url_objects import ScrapeItem


@final
class Selector:
    IMAGES = "a#main_image_holder, .swiper-wrapper .swiper-slide a"
    SEARCH_RESULTS = ".item > a"


class AnySexCrawler(FluidPlayerCrawler):
    SUPPORTED_DOMAINS: ClassVar[SupportedDomains] = ("anysex.com",)
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Video": "/video/<video_id>/...",
        "Album": "/photos/<album_id>/...",
        "Photo Search": "/photos/search/...",
        "Search": "/search/...",
    }
    DOMAIN: ClassVar[str] = "anysex"
    FOLDER_DOMAIN: ClassVar[str] = "AnySex"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://anysex.com")

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case [*_, "video", video_id, _]:
                await self.video(scrape_item, video_id)
            case ["contents", _, *_]:
                await self.direct_file(scrape_item)
            case ["photos", "search", *_] if query := scrape_item.url.query.get("q"):
                query = query.replace("-", " ")
                await self.photo_search(scrape_item, query)
            case [*_, "photos", album_id, _]:
                await self.album(scrape_item, album_id)
            case ["search" as type_, *_] if query := scrape_item.url.query.get("q"):
                query = query.replace("-", " ")
                await self.collection(scrape_item, type_, query)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def photo_search(self, scrape_item: ScrapeItem, query: str) -> None:
        scrape_item.setup_as_album(self.create_title(query))
        async for soup in self.web_pager(scrape_item.url):
            urls = await self.extr_urls(soup, Selector.SEARCH_RESULTS)
            for new_item in scrape_item.create_children(urls):
                self.create_task(self.run(new_item))

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str) -> None:
        soup = await self.request_soup(scrape_item.url)
        name = open_graph.title(soup)
        title = self.create_title(f"{name} [album]")
        scrape_item.setup_as_album(title, album_id=album_id)
        urls = await self.extr_urls(soup, Selector.IMAGES)
        for new_item in scrape_item.create_children(urls):
            self.create_task(self.run(new_item))
