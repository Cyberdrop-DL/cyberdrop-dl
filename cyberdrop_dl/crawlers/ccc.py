from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, TypedDict, cast, override

from cyberdrop_dl import aio
from cyberdrop_dl.crawlers.crawler import API, Crawler, SupportedPaths
from cyberdrop_dl.exceptions import ScrapeError
from cyberdrop_dl.mediaprops import ISO639Subtitle, Resolution
from cyberdrop_dl.network.http import HTTPConfig
from cyberdrop_dl.url_objects import AbsoluteHttpURL
from cyberdrop_dl.utils.dataclass import deserialize, struct
from cyberdrop_dl.utils.errors import error_handling_wrapper

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cyberdrop_dl.url_objects import ScrapeItem


class ChaosComputerClubCrawler(Crawler):
    SUPPORTED_PATHS: ClassVar[SupportedPaths] = {
        "Video": "/v/<slug>",
        "Conference": "/c/<acronym>",
    }
    DOMAIN: ClassVar[str] = "ccc"
    FOLDER_DOMAIN: ClassVar[str] = "CCC"
    PRIMARY_URL: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://media.ccc.de")

    @classmethod
    @override
    def transform_url(cls, url: AbsoluteHttpURL) -> AbsoluteHttpURL:
        url = super().transform_url(url)
        match url.parts[1:]:
            case [_, *_, "oembed"]:
                return url.parent
            case _:
                return url

    def __post_init__(self) -> None:
        self.api: ChaosComputerClubAPI = ChaosComputerClubAPI.from_crawler(self)

    @override
    async def fetch(self, scrape_item: ScrapeItem) -> None:
        match scrape_item.url.parts[1:]:
            case ["v", slug]:
                await self.event(scrape_item, slug)
            case ["c", acronym] | ["public", "conferences", acronym]:
                await self.conference(scrape_item, acronym)
            case _:
                raise ValueError

    @error_handling_wrapper
    async def conference(self, scrape_item: ScrapeItem, acronym: str) -> None:
        conference = await self.api.conference(acronym)
        acronym = conference["acronym"]
        scrape_item.setup_as_album(self.create_title(conference["title"]))
        self.create_eager_task(self.write_metadata(scrape_item, f"conference_{acronym}", conference))
        self.create_eager_task(self.handle_thumb(conference.get("logo_url"), conference["title"], scrape_item, "logo"))
        sleep = aio.periodic_sleep(10)
        for event in conference["events"]:
            url = self.parse_url(event["frontend_link"])
            self.create_task(self.run(scrape_item.create_child(url)))
            await sleep()

    @error_handling_wrapper
    async def event(self, scrape_item: ScrapeItem, slug: str) -> None:
        event = await self.api.event(slug)
        recs = event["recordings"]
        event_id = event["guid"]
        name = event["title"]
        thumb = event.get("poster_url") or event["thumb_url"]
        scrape_item.setup_as_post(self.create_title(name, event_id), album_id=event_id)
        scrape_item.uploaded_at = self.parse_iso_date(event["release_date"])

        async with aio.non_cancelling_taskgroup() as tg:
            tg.create_task(self.write_metadata(scrape_item, f"event_{event_id}", event))
            tg.create_task(self.handle_thumb(thumb, name, scrape_item, "poster"))
            # TODO: add config options to choose what gets downloaded
            if recs.videos:
                best_score = max(map(_video_score, recs.videos))
                # videos with different languages will have the same score. Download all of them
                for video in recs.videos:
                    if _video_score(video) != best_score:
                        continue
                    src = self.parse_url(video.recording_url)
                    ext = self.get_filename_and_ext(src.name).suffix
                    tg.create_task(
                        self.handle_file(
                            src,
                            scrape_item,
                            name,
                            ext,
                            custom_filename=self.create_custom_filename(
                                name,
                                ext,
                                resolution=video.resolution,
                                video_codec="vp9" if video.codec == "webm" else video.codec,
                                audio_codec="-".join(video.language),
                            ),
                            metadata=video,
                        )
                    )
            elif recs.audios:
                # only download audios if we have no video
                # download the biggest size of each available codec
                for acodec, audios in _group_audios(recs.audios).items():
                    _size, audio = max(audios.items())
                    src = self.parse_url(audio.recording_url)
                    ext = self.get_filename_and_ext(src.name).suffix
                    tg.create_task(
                        self.handle_file(
                            src,
                            scrape_item,
                            name,
                            ext,
                            custom_filename=self.create_custom_filename(name, ext, audio_codec=acodec),
                            metadata=audio,
                        )
                    )
            else:
                raise ScrapeError.no_content("audio or video recordings")

            tg.create_task(self.handle_subs_v2(scrape_item, name, map(_parse_sub, recs.subtitles)))


@HTTPConfig(rate_limit=(1, 2))
class ChaosComputerClubAPI(API):
    ENTRYPOINT: ClassVar[AbsoluteHttpURL] = AbsoluteHttpURL("https://api.media.ccc.de/public")

    async def event(self, slug_or_event_id: str | int) -> EventWRecordings:
        url = self.ENTRYPOINT / f"events/{slug_or_event_id}"
        resp: dict[str, Any] = await self.request_json(url)
        resp["recordings"] = recs = _parse_recordings(resp.get("recordings", ()))
        if recs.unknown:
            self.log.warning("Found unsupported recording types, ignoring...\n %s", recs.unknown)
        return cast("EventWRecordings", cast("object", resp))

    async def conference(self, acronym: str) -> Conference:
        url = self.ENTRYPOINT / "conferences" / acronym
        resp: dict[str, Any] = await self.request_json(url)
        return cast("Conference", cast("object", resp))


class Event(TypedDict):
    guid: str
    title: str
    slug: str
    link: str
    date: str
    release_date: str
    updated_at: str
    thumb_url: str | None
    poster_url: str | None
    frontend_link: str


class EventWRecordings(Event):
    recordings: Recordings


@struct
class Recording:
    codec: str | None
    resolution: Resolution | None
    label: str
    language: tuple[str, ...]
    mime_type: str
    length: int | None
    filename: str
    updated_at: str
    size: int | None
    recording_url: str
    url: str


@struct
class Recordings:
    videos: tuple[Recording, ...]
    audios: tuple[Recording, ...]
    subtitles: tuple[Recording, ...]
    unknown: tuple[Recording, ...]


class Conference(TypedDict):
    acronym: str
    title: str
    logo_url: str | None
    events: list[Event]


def _video_score(video: Recording) -> tuple[Resolution, int, int]:
    assert video.resolution
    codec_score = ("webm", "h264", "av1").index(video.codec)
    return video.resolution, len(video.language), codec_score


def _group_audios(audios: Iterable[Recording]) -> dict[str, dict[int, Recording]]:
    audio_map: dict[str, dict[int, Recording]] = {}
    for audio in audios:
        assert audio.codec
        assert audio.size is not None
        codec_map = audio_map.setdefault(audio.codec, {})
        assert audio.size not in codec_map
        codec_map[audio.size] = audio

    return audio_map


def _parse_sub(sub: Recording) -> ISO639Subtitle:
    assert len(sub.language) == 1
    return ISO639Subtitle(url=sub.recording_url, lang_code=sub.language[0], name=sub.label)


def _parse_recordings(recordings: Iterable[dict[str, Any]]) -> Recordings:
    subs, audio, video, unk = [], [], [], []
    for data in recordings:
        rec = deserialize(
            Recording,
            data,
            language=tuple(data["language"].split("-")),
            resolution=Resolution.from_dict(data) if data.get("width") else None,
            codec=(data.get("folder") or "").partition("-")[0] or None,
        )
        kind = rec.mime_type.partition("/")[0]
        if kind == "audio":
            audio.append(rec)
        elif kind == "video":
            assert rec.resolution is not None, "found video with no resolution"
            video.append(rec)
        elif kind == "text":
            assert rec.length is None, "found subtitle with length"
            subs.append(rec)
        else:
            unk.append(rec)

    return Recordings(subtitles=tuple(subs), audios=tuple(audio), videos=tuple(video), unknown=tuple(unk))
