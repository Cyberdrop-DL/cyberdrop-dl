from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self, Unpack, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths, auto_task_id
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils.dataclass import deserialize, struct
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from cyberdrop_dl.constants import HttpMethod
    from cyberdrop_dl.network.request import RequestParams
    from cyberdrop_dl.url_objects import ScrapeItem


class ThirstPicsCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Image": (
            "/i/<id>.<ext>",
            "/t/<id>.<ext>",
            "/v/<id>.<ext>",
            "/p/<page_id>",
        ),
        "Album": "/a/<album_id>",
    }
    DOMAIN: ClassVar[str] = "thirstpics"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://thirstpics.cc")

    def __post_init__(self) -> None:
        self.api: ThirstPicsAPI = ThirstPicsAPI.from_crawler(self)

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = super().transform_url(url)
        match url.parts[1:]:
            case ["i" | "t" | "v", slug]:
                return cls.PRIMARY_URL / "v" / Path(slug).stem
            case _:
                return url

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["v", _]:
                await self.follow_redirect(scrape_item)
            case ["p", image_id]:
                await self.image(scrape_item, image_id)
            case ["a", album_id]:
                await self.album(scrape_item, album_id)
            case _:
                raise ValueError

    @override
    async def sniff_ext(
        self, url: AbsoluteHttpURL, /, method: HttpMethod | None = None, **kwargs: Unpack[RequestParams]
    ) -> str:
        return await self._sniff_ext(url, method, **kwargs)

    @error_handling_wrapper
    async def image(self, scrape_item: ScrapeItem, image_id: str) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        image = await self.api.image(image_id)
        await self._image(scrape_item, image)

    async def _image(self, scrape_item: ScrapeItem, image: Image) -> None:
        name = image.originalName or image.filename
        scrape_item.uploaded_at = self.parse_iso_date(image.createdAt)
        _, ext = self.get_filename_and_ext(name, mime_type=image.mimeType, assume_ext=None)
        await self.handle_file(
            image.urls.direct,
            scrape_item,
            name,
            ext,
            metadata=image,
            thumbnail=image.urls.thumb,
            debrid_link=image.urls.direct.with_query(bytes=1),
        )

    @error_handling_wrapper
    async def album(self, scrape_item: ScrapeItem, album_id: str) -> None:
        (album, images), completed = await aio.gather(self.api.album(album_id), self.get_completed_by_album(album_id))
        scrape_item.setup_as_album(self.create_title(album.title, album_id), album_id=album_id)

        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            tg.create_task(self.write_metadata(scrape_item, f"album_{album_id}", album))
            for image in images:
                if image.urls.direct in completed:
                    continue
                new_item = scrape_item.create_child(image.urls.page)
                tg.create_task(self._image_task(new_item, image))
                await sleep()

    _image_task = auto_task_id(error_handling_wrapper(_image))


# ruff: noqa: N815
@struct
class Image:
    id: str
    filename: str
    originalName: str | None
    mimeType: str
    sizeBytes: int
    width: int
    height: int
    createdAt: str
    visibility: str
    hasPassword: bool
    urls: Urls

    @classmethod
    def parse(cls, img: dict[str, Any]) -> Self:

        def required_url(name: str) -> AbsoluteHttpURL:
            value = img.get(f"{name}Url") or img.get(name)
            if not value:
                raise KeyError(f"{name}Url")
            return ThirstPicsCrawler.parse_url(value)

        def optional_url(name: str) -> AbsoluteHttpURL | None:
            value = img.get(f"{name}Url") or img.get(name)
            return ThirstPicsCrawler.parse_url(value) if value else None

        return deserialize(
            cls,
            img,
            urls=Urls(
                page=required_url("page"),
                profile=optional_url("profile"),
                preview=required_url("preview"),
                direct=required_url("direct"),
                thumb=required_url("thumb"),
                viewer=required_url("viewer"),
            ),
        )


@struct
class Urls:
    page: AbsoluteHttpURL
    profile: AbsoluteHttpURL | None
    preview: AbsoluteHttpURL
    direct: AbsoluteHttpURL
    thumb: AbsoluteHttpURL
    viewer: AbsoluteHttpURL


@struct
class Owner:
    id: str
    username: str

    parse = classmethod(deserialize)


@struct
class Album:
    id: str
    title: str
    description: str | None
    coverFilename: str
    visibility: str
    createdAt: str
    updatedAt: str
    imageCount: int
    owner: Owner


class ThirstPicsAPI(API):
    ENTRYPOINT: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://thirstpics.cc/api/public")

    async def image(self, image_id: str) -> Image:
        url = self.ENTRYPOINT / "images" / image_id
        resp = await self.request_json(url)
        return Image.parse(resp["image"])

    async def album(self, album_id: str) -> tuple[Album, list[Image]]:
        url = self.ENTRYPOINT / "albums" / album_id
        resp = await self.request_json(url)
        album = deserialize(Album, resp["album"], owner=Owner.parse(resp["owner"]))
        images = [Image.parse(i) for i in resp["images"]]
        return album, images
