from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any, ClassVar, cast, override

from cyberdrop_dl import aio
from cyberdrop_dl.cache import cached_method
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.mediaprops import Resolution
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import extr_text
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url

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

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["photos", user, "albums", photoset_id, *_]:
                await self.photoset(scrape_item, user, photoset_id)
            case ["photos", user, photo_id, *_]:
                scrape_item.url = self.PRIMARY_URL / "photos" / user / photo_id
                await self.photo(scrape_item, photo_id)
            case _:
                raise ValueError

    @override
    async def __async_post_init__(self) -> None:
        self.api: FlickrAPI = FlickrAPI.from_crawler(self)
        async with self.catch_errors(self.api.ENDPOINT), self.disable_on_error("Unable to get public API key"):
            await self.api.api_key()

    @error_handling_wrapper
    async def photoset(self, scrape_item: ScrapeItem, user: str, photoset_id: str) -> None:
        photoset, pages = await aio.peek_next(self.api.photoset(photoset_id))
        title = self.create_title(_flatten_prop(photoset["title"]), photoset_id)
        scrape_item.setup_as_album(title, album_id=photoset_id)

        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg, aio.maybe_aclosing(pages):
            tg.create_task(self.write_metadata(scrape_item, photoset_id, photoset))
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
        name: str = _flatten_prop(photo["title"]) or photo["media"]
        source = await self.api.get_source(photo)
        name = name_from_url(source)
        await self.handle_file(
            source,
            scrape_item,
            name,
            ext := self.get_filename_and_ext(name).suffix,
            custom_filename=self.create_custom_filename(name, ext, file_id=photo["id"]),
            metadata=photo,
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

    async def method(self, method: str, **params: Any) -> dict[str, Any]:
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
        resp = await self.method("photos.getInfo", photo_id=photo_id)
        return resp["photo"]

    async def get_source(self, photo: dict[str, Any]) -> AbsoluteHttpURL:
        if original := photo.get("url_o"):
            return self.parse_url(original)
        if photo["media"] == "video":
            return await self.video_source(photo["id"], photo["secret"])
        return await self.photo_source(
            photo["id"],
            large_sizes_token=photo.get("large_sizes_token"),
        )

    async def photo_source(self, photo_id: str, large_sizes_token: str | None = None) -> AbsoluteHttpURL:
        sizes: list[dict[str, Any]] = []
        if large_sizes_token:
            resp = await self.method("photos.getLargeSizes", photo_id=photo_id, large_sizes_token=large_sizes_token)
            sizes.extend(resp["sizes"]["size"])
        else:
            self.log.warning(
                "Unable to get large sizes for image %s. Downloaded image will be limited to 1024p", photo_id
            )

        if not sizes:
            resp = await self.method("photos.getSizes", photo_id=photo_id)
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
        resp = await self.method("video.getStreamInfo", photo_id=video_id, secret=secret)
        streams: dict[str, str] = {s["type"]: _flatten_prop(s) for s in resp["streams"]["stream"]}
        best_src = max(streams, key=_parse_resolution)
        return self.parse_url(streams[best_src])

    async def photoset(self, photoset_id: str) -> AsyncGenerator[dict[str, Any]]:
        for page in itertools.count(1):
            resp = await self.method(
                "photosets.getPhotos",
                photoset_id=photoset_id,
                page=page,
                extras="date_upload,media,url_o",
            )
            data = resp["photoset"]
            yield data
            if page >= data["pages"]:
                break


def _flatten_prop[T](prop: dict[str, T] | T) -> T:
    if isinstance(prop, dict) and "_content" in prop:
        return prop["_content"]
    return cast("T", prop)


def _parse_resolution(stream_name: str) -> Resolution:
    if stream_name == "orig":
        return Resolution.highest()
    try:
        return Resolution.parse(stream_name)
    except ValueError:
        return Resolution.unknown()
