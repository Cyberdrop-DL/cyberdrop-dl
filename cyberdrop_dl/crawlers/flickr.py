from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any, ClassVar

from cyberdrop_dl import aio
from cyberdrop_dl.cache import cached_method
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.mediaprops import Resolution
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import extr_text
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable

    from cyberdrop_dl.url_objects import ScrapeItem


class FlickrCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Photo": "/photos/<user_nsid>/<photo_id>/...",
        "Album": "/photos/<user_nsid>/albums/<photoset_id>/...",
    }

    DOMAIN: ClassVar[str] = "flickr"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.flickr.com")

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["photos", user, "albums", photoset_id, *_]:
                await self.photoset(scrape_item, user, photoset_id)
            case ["photos", user, photo_id, *_]:
                scrape_item.url = self.PRIMARY_URL / "photos" / user / photo_id
                await self.photo(scrape_item, photo_id)
            case _:
                raise ValueError

    async def __async_post_init__(self) -> None:
        self.api: FlickrAPI = FlickrAPI.from_crawler(self)
        async with self.catch_errors(self.api.ENDPOINT), self.disable_on_error("Unable to get public API key"):
            await self.api.api_key()

    @error_handling_wrapper
    async def photoset(self, scrape_item: ScrapeItem, user: str, photoset_id: str) -> None:
        title: str = ""
        first_page, pages = await aio.peek_next(self.api.photoset(photoset_id))
        name = first_page["title"]
        title = self.create_title(name["_content"] if isinstance(name, dict) else name, photoset_id)
        scrape_item.setup_as_album(title, album_id=photoset_id)

        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            tg.create_task(self.write_metadata(scrape_item, photoset_id, first_page))
            async for page in pages:
                for photo in page["photo"]:
                    web_url = self.PRIMARY_URL / "photos" / user / photo["id"]
                    new_item = scrape_item.create_child(web_url)
                    tg.create_task(self._photo(new_item, photo))
                    scrape_item.add_children()
                    await sleep()

    @error_handling_wrapper
    async def photo(self, scrape_item: ScrapeItem, photo_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        photo = await self.api.photo(photo_id)
        await self._photo(scrape_item, photo)

    @error_handling_wrapper
    async def _photo(self, scrape_item: ScrapeItem, photo: dict[str, Any]) -> None:
        scrape_item.uploaded_at = int(photo.get("dateuploaded") or photo["dateupload"])
        title = photo["title"]
        name: str = (title["_content"] if isinstance(title, dict) else title) or photo["media"]
        source = await self._get_source(photo)
        await self.handle_file(
            source,
            scrape_item,
            name,
            source.suffix,
            custom_filename=self.create_custom_filename(name, source.suffix, file_id=photo["id"]),
            metadata=photo,
        )

    async def _get_source(self, photo: dict[str, Any]) -> AbsoluteHttpURL:
        if original := photo.get("url_o"):
            return self.parse_url(original)
        if photo["media"] == "video":
            return await self.api.video_source(photo["id"], photo["secret"])
        return await self.api.photo_source(
            photo["id"],
            large_sizes_token=photo.get("large_sizes_token"),
        )


class FlickrAPI(API):
    ENDPOINT: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://api.flickr.com/services/rest")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(api_key={self.api_key.get()!r})"

    @cached_method()
    async def api_key(self) -> str:
        prints = self.PRIMARY_URL / "photos/jillblack33"
        text = await self.request_text(prints)
        return extr_text(text, 'flickr.api.site_key = "', '"')

    async def _request(self, method: str, **params: Any) -> dict[str, Any]:
        api_url = self.ENDPOINT.with_query(
            method="flickr." + method,
            format="json",
            nojsoncallback=1,
            api_key=await self.api_key(),
        )
        if params:
            api_url = api_url.update_query(params)

        return await self.request_json(api_url)

    async def photo(self, photo_id: str) -> dict[str, Any]:
        resp = await self._request("photos.getInfo", photo_id=photo_id)
        return resp["photo"]

    async def photo_source(self, photo_id: str, large_sizes_token: str | None = None) -> AbsoluteHttpURL:
        sizes: list[dict[str, Any]] = []
        if large_sizes_token:
            resp = await self._request("photos.getLargeSizes", photo_id=photo_id, large_sizes_token=large_sizes_token)
            sizes.extend(resp["sizes"]["size"])
        else:
            self.log.warning(
                "Unable to get large sizes for image %s. Downloaded image will be limited to 1024p", photo_id
            )

        if not sizes:
            resp = await self._request("photos.getSizes", photo_id=photo_id)
            sizes.extend(resp["sizes"]["size"])

        if not sizes:
            raise ScrapeError(204, "Unable to find any image source")

        def parse_sizes() -> Iterable[tuple[Resolution, str]]:
            for img in sizes:
                res = Resolution.from_dict(img)
                yield res, img["source"]

        _, best_src = max(parse_sizes())
        return self.parse_url(best_src)

    async def video_source(self, video_id: str, secret: str) -> AbsoluteHttpURL:
        resp = await self._request("video.getStreamInfo", photo_id=video_id, secret=secret)
        streams: dict[str, str] = {s["type"]: s["_content"] for s in resp["streams"]["stream"]}
        best_src = max(streams, key=_parse_resolution)
        return self.parse_url(streams[best_src])

    async def photoset(self, photoset_id: str) -> AsyncGenerator[dict[str, Any]]:
        for page in itertools.count(1):
            data = (
                await self._request(
                    "photosets.getPhotos",
                    photoset_id=photoset_id,
                    page=page,
                    extras="date_upload,media,url_o",
                )
            )["photoset"]
            yield data
            if page >= data["pages"]:
                break


def _parse_resolution(stream_name: str) -> Resolution:
    if stream_name == "orig":
        return Resolution.highest()
    try:
        return Resolution.parse(stream_name)
    except ValueError:
        return Resolution.unknown()
