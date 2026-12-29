from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any, ClassVar, Self

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.errors import error_handling_wrapper
from cyberdrop_dl.utils.urls import URLDeduper

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterable

    from cyberdrop_dl.url_objects import ScrapeItem


class GirlsReleasedCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Model": "/model/<model_id>/<model_name>",
        "Set": "/set/<set_id>",
        "Site": "/site/<site>",
        "Site x Model": "/site/<site>/model/<model_id>/<model_name>",
    }
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.girlsreleased.com")
    DOMAIN: ClassVar[str] = "girlsreleased"
    FOLDER_DOMAIN: ClassVar[str] = "GirlsReleased"
    DEFAULT_POST_TITLE_FORMAT: ClassVar[str] = "{id} - {title}"

    def __post_init__(self) -> None:
        self.api: GirlsReleasedAPI = GirlsReleasedAPI.from_crawler(self)

    @property
    def separate_posts(self) -> bool:
        return True

    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["set", set_id]:
                await self.set(scrape_item, set_id)
            case ["site", domain]:
                await self.site(scrape_item, domain)
            case ["site", domain, "model", model_id, model_name]:
                model = Model(id=int(model_id), name=model_name)
                await self.site(scrape_item, domain, model)
            case ["model", model_id, model_name]:
                model = Model(id=int(model_id), name=model_name)
                await self.model(scrape_item, model)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def set(self, scrape_item: ScrapeItem, set_id: str) -> None:
        img_set = await self.api.set(set_id)
        title = self.create_separate_post_title(img_set.name, set_id, None)
        title = self.create_title(title, set_id)
        scrape_item.setup_as_album(title, album_id=set_id)
        self.create_eager_task(self.write_metadata(scrape_item, f"set_{set_id}", set))
        for image in img_set.images:
            url = self.parse_url(image.src)
            new_scrape_item = scrape_item.create_child(url)
            self.handle_external_links(new_scrape_item, reset=False)
            scrape_item.add_children()

    @error_handling_wrapper
    async def model(self, scrape_item: ScrapeItem, model: Model) -> None:
        title = self.create_title(f"{model.name} [model]")
        scrape_item.setup_as_profile(title)
        sets = self.api.sets_by_model(model.id)
        await self._iter_sets(scrape_item, sets)

    @error_handling_wrapper
    async def site(self, scrape_item: ScrapeItem, site: str, model: Model | None = None) -> None:
        scrape_item.setup_as_profile(self.create_title(f"{site} [site]"))
        if model:
            scrape_item.append_folders(f"{model.name} [model]")
            model_id = model.id
        else:
            model_id = None

        sets = self.api.sets_by_site(site, model_id=model_id)
        await self._iter_sets(scrape_item, sets)

    async def _iter_sets(self, scrape_item: ScrapeItem, sets: AsyncIterable[SetMetadata]) -> None:
        sleep = aio.periodic_sleep(10)
        async with aio.maybe_aclosing(sets):
            async for img_set in sets:
                new_item = scrape_item.create_child(self.PRIMARY_URL / "set" / str(img_set.id))
                new_item.uploaded_at = img_set.uploaded_at
                self.create_task(self.run(new_item))
                scrape_item.add_children()
                await sleep()


@struct
class Set:
    id: int
    name: str | None
    site: str
    images: tuple[Image, ...]
    models: tuple[Model, ...]

    @classmethod
    def parse(cls, img_set: list[Any]) -> Self:
        set_id, title, _, site, images, models = img_set
        return cls(
            id=int(set_id),
            name=title,
            site=site,
            images=tuple(map(Image.parse, images)),
            models=tuple(map(Model.parse, models)),
        )


@struct
class SetMetadata:
    id: int
    name: str | None
    uploaded_at: int
    site: str
    models: tuple[Model, ...]
    thumb: str

    @classmethod
    def parse(cls, set_meta: list[Any]) -> Self:
        set_id, name, _, timestamp, site, _, _, _, thumb, models = set_meta
        return cls(
            id=int(set_id),
            name=name,
            site=site,
            uploaded_at=int(timestamp),
            thumb=thumb,
            models=tuple(map(Model.parse, models)),
        )


@struct
class Image:
    id: int
    src: str
    thumb: str
    name: str

    @classmethod
    def parse(cls, img: list[Any]) -> Self:
        img_id, _, _, src, thumb, name = img
        return cls(id=int(img_id), src=src, thumb=thumb, name=name)


@struct
class Model:
    id: int
    name: str

    @classmethod
    def parse(cls, model: list[Any]) -> Self:
        model_id, name = model
        return cls(id=int(model_id), name=name)


class GirlsReleasedAPI(API):
    ENTRYPOINT: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://www.girlsreleased.com/api/0.3")

    async def set(self, set_id: str) -> Set:
        api_url = self.ENTRYPOINT / "set" / set_id
        resp = await self.request_json(api_url)
        return Set.parse(resp["set"])

    def sets_by_model(self, model_id: str | int) -> AsyncGenerator[SetMetadata]:
        url = self.ENTRYPOINT / f"sets/model/{model_id}"
        return self.pager(url)

    def sets_by_site(self, site: str, *, model_id: int | str | None = None) -> AsyncGenerator[SetMetadata]:
        api_base = self.ENTRYPOINT / "sets/site" / site
        if model_id:
            api_base = api_base / "model" / str(model_id)

        return self.pager(api_base)

    async def pager(self, api_base: AbsoluteHttpURL, *, per_page: int = 100) -> AsyncGenerator[SetMetadata]:
        request_json = URLDeduper().wrap_paginated(self.request_json)
        api_url = api_base / "page/0"
        for page in itertools.count(0):
            api_url = api_url.with_name(str(page))
            sets: list[list[int]] = (await request_json(api_url))["sets"]

            for set_meta in sets:
                yield SetMetadata.parse(set_meta)

            if len(sets) < per_page:
                break
