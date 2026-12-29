from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, ClassVar, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers import Registry
from cyberdrop_dl.crawlers.crawler import Crawler, SupportedPaths
from cyberdrop_dl.network import etag
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils import css
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import name_from_url

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cyberdrop_dl.url_objects import ScrapeItem


etag.register(etag.ETag("5c4fb843-ece", "PixHost Removed Image", HTTPStatus.GONE))


@Registry.database.fix_referer
class PixHostCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Gallery": "/gallery/<gallery_id>",
        "Image": "/show/<image_id>",
        "Thumbnail": "/thumbs/..",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://pixhost.cc")
    DOMAIN: ClassVar[str] = "pixhost"
    FOLDER_DOMAIN: ClassVar[str] = "PixHost"
    OLD_DOMAINS: ClassVar[tuple[str, ...]] = ("pixhost.org", "pixhost.to")

    def __post_init__(self) -> None:
        self.update_cookies({"pixhost_age_verified": 1, "lang": "en"})

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = super().transform_url(url)
        match url.parts[1:]:
            case ["thumbs" | "images" as kind, _, *_] if cls.is_subdomain(url):
                new_path = url.path.replace(f"/{kind}/", "/show/")
                return cls.PRIMARY_URL.with_path(new_path)
            case _:
                return url

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["gallery", gallery_id]:
                await self.gallery(scrape_item, gallery_id)
            case ["show", _, *_]:
                await self.image(scrape_item)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def gallery(self, scrape_item: ScrapeItem, album_id: str) -> None:
        html, completed = await aio.gather(self.request_html(scrape_item.url), self.get_completed_by_album(album_id))
        gallery = await _extr_gallery(html, album_id)
        title = self.create_title(
            gallery.title,
            album_id,
            force_album_id=gallery.title.casefold() == "untitled gallery",
        )
        scrape_item.setup_as_album(title, album_id=album_id)
        sleep = aio.periodic_sleep(10)
        async with aio.non_cancelling_taskgroup() as tg:
            for weburl, image in gallery.images.items():
                if image.src in completed:
                    continue

                tg.create_task(self._image_task(scrape_item.create_child(weburl), image))
                scrape_item.add_children()
                await sleep()

    @error_handling_wrapper
    async def image(self, scrape_item: ScrapeItem) -> None:
        if await self.check_complete_from_referer(scrape_item.url):
            return

        soup = await self.request_html(scrape_item.url)
        image = await _extr_img(soup)
        await self._image(scrape_item, image)

    async def _image(self, scrape_item: ScrapeItem, image: Image) -> None:
        _, ext = self.get_filename_and_ext(image.src.name)
        if not scrape_item.album_id:
            scrape_item.album_id = image.gallery_id
        await self.handle_file(
            image.src,
            scrape_item,
            image.name,
            ext,
            custom_filename=self.create_custom_filename(image.name, ext),
            metadata=image,
        )

    _image_task = error_handling_wrapper(_image)


def _thumb_to_src(url: AbsoluteHttpURL) -> AbsoluteHttpURL:
    # https://t100.pixhost.to/thumbs/491/538303440_005.jpg -> https://img100.pixhost.to/images/491/538303440_005.jpg
    thumb_server_id = url.host.split(".", 1)[0].split("t")[-1]
    img_host = f"img{thumb_server_id}.{PixHostCrawler.PRIMARY_URL.host}"
    new_path = url.path.replace("/thumbs/", "/images/")
    return url.with_host(img_host).with_path(new_path)


@struct
class Image:
    name: str
    src: AbsoluteHttpURL
    gallery_id: str | None
    meta: dict[str, str]


@struct
class Gallery:
    id: str
    title: str
    images: dict[AbsoluteHttpURL, Image]


@aio.to_thread
def _extr_img(html: str) -> Image:
    show = css.select(css.soup(html), "#show")

    def get_meta() -> Iterable[tuple[str, str]]:
        for span in css.iselect(css.select(show, ".image-meta"), "span"):
            cls = max(css.select(span, "i").attrs["class"])
            if cls == "fa-arrows-alt":
                name = "resolution"
            elif cls == "fa-file-image-o":
                name = "type"
            elif cls == "fa-hdd-o":
                name = "size"
            else:
                continue
            yield name, css.text(span)

    if gal_url := css.select_or_none(show, ".show-gallery a", "href"):
        gallery_id = name_from_url(PixHostCrawler.parse_url(gal_url))
    else:
        gallery_id = None

    return Image(
        name=css.select_text(show, ".show-title h1"),
        src=PixHostCrawler.parse_url(css.select(show, "img#image", "src")),
        meta=dict(get_meta()),
        gallery_id=gallery_id,
    )


@aio.to_thread
def _extr_gallery(html: str, gallery_id: str) -> Gallery:
    gallery = css.select(css.soup(html), "#gallery")

    def images() -> Iterable[tuple[AbsoluteHttpURL, Image]]:
        for aimg in css.iselect(gallery, ".images > a"):
            url = css.attr(aimg, "href")
            img = css.select(aimg, "img")
            thumb = PixHostCrawler.parse_url(css.attr(img, "src"))
            yield (
                PixHostCrawler.parse_url(url),
                Image(
                    name=css.attr(img, "alt"),
                    src=_thumb_to_src(thumb),
                    meta={},
                    gallery_id=gallery_id,
                ),
            )

    return Gallery(
        id=gallery_id,
        title=css.select_text(gallery, ".gallery-heading-row h1").strip(),
        images=dict(images()),
    )
