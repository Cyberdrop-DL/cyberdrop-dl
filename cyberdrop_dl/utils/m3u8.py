from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Generator
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Self, final

import m3u8.model
from m3u8 import M3U8 as _M3U8
from m3u8 import Media, Playlist
from m3u8.mixins import BasePathMixin, GroupedBasePathMixin

from cyberdrop_dl.exceptions import DownloadError, ScrapeError
from cyberdrop_dl.mediaprops import Codecs, Resolution
from cyberdrop_dl.signature import dataclass_repr, vars_repr
from cyberdrop_dl.url_objects import ExtraInfo
from cyberdrop_dl.utils import next_or_error
from cyberdrop_dl.utils.dataclass import DictDataclass, struct
from cyberdrop_dl.utils.urls import ensure_trailing_slash, parse_http_url

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Iterator, Mapping
    from pathlib import Path

    from m3u8.model import InitializationSection, Segment

    from cyberdrop_dl.url_objects import AbsoluteHttpURL

logger = logging.getLogger(__name__)


BasePathMixin.__repr__ = GroupedBasePathMixin.__repr__ = vars_repr

__tracebackhide__ = True


type SegmentSections = dict[tuple[str | None, str | None] | None, list[InitializationSection | Segment]]


class MediaType(StrEnum):
    audio = "AUDIO"
    video = "VIDEO"
    subtitles = "SUBTITLES"
    closed_captions = "CLOSED-CAPTIONS"


class MediaList(list[Media]):
    def filter_by(
        self,
        type: MediaType | str | None = None,  # noqa: A002
        group_id: str | None = None,
        language: str | None = None,
        name: str | None = None,
    ) -> Generator[Media]:
        assert any(value is not None for value in (type, group_id, language, name))
        attrs = {name: value for name, value in locals().items() if value is not None and name != "self"}
        for media in self:
            if all(getattr(media, name) == value for name, value in attrs.items()):
                yield media

    def filter(
        self,
        type: MediaType | str | None = None,  # noqa: A002
        group_id: str | None = None,
        language: str | None = None,
        name: str | None = None,
    ) -> MediaList:
        return MediaList(self.filter_by(type, group_id, language, name))

    def get_default(self) -> Media | None:
        if self:
            autoselect = None
            for media in self:
                if media.default == "YES":
                    return media
                if media.autoselect == "YES" and autoselect is None:
                    autoselect = media
            return autoselect


@struct
class MediaURLs:
    video: AbsoluteHttpURL
    audio: AbsoluteHttpURL | None
    subtitle: AbsoluteHttpURL | None

    def as_tuple(self) -> tuple[AbsoluteHttpURL, AbsoluteHttpURL | None, AbsoluteHttpURL | None]:
        return self.video, self.audio, self.subtitle

    def with_query(self, query: Mapping[str, Any]) -> MediaURLs:
        return MediaURLs(
            video=self.video.with_query(query),
            audio=self.audio and self.audio.with_query(query),
            subtitle=self.subtitle and self.subtitle.with_query(query),
        )

    def __json__(self) -> dict[str, str | None]:
        def url_or_none(a: AbsoluteHttpURL | None) -> str | None:
            return None if a is None else str(a)

        return {k: url_or_none(v) for k, v in DictDataclass.__iter__(self)}


@struct(kw_only=False)
class Rendition:
    video: M3U8
    audio: M3U8 | None
    subtitle: M3U8 | None

    def __iter__(self) -> Iterator[M3U8 | None]:
        yield from (self.video, self.audio, self.subtitle)


@final
@struct
class StreamInfo:
    """Exactly the same as m3u8.model.StreamInfo but as a dataclass, to support sorting rendition groups with the same resolution but different bitrates (bandwidth)"""

    bandwidth: int | None
    closed_captions: Any | None
    average_bandwidth: int | None
    program_id: int | None
    resolution: tuple[int, int] | None
    codecs: str | None
    audio: str | None
    video: str | None
    subtitles: str | None
    frame_rate: float | None
    video_range: str | None
    hdcp_level: str | None
    pathway_id: str | None
    stable_variant_id: str | None
    req_video_layout: str | None

    __str__ = m3u8.model.StreamInfo.__str__
    __iter__ = DictDataclass.__iter__

    def sort_key(self) -> tuple[float, float]:
        return (self.bandwidth or self.average_bandwidth or 0), self.frame_rate or 0


@struct
class RenditionDetails:
    resolution: Resolution
    stream_info: StreamInfo
    codecs: Codecs
    media: MediaList
    urls: MediaURLs

    def sort_key(self) -> tuple[Resolution, float, float]:
        return self.resolution, *self.stream_info.sort_key()

    def __json__(self) -> dict[str, Any]:
        return {"stream": dict(self.stream_info), "urls": self.urls.__json__()}

    @staticmethod
    def from_playlist(playlist: Playlist) -> RenditionDetails:
        assert playlist.uri

        def get_url(m3u8_obj: Playlist | Media) -> AbsoluteHttpURL:
            return parse_http_url(m3u8_obj.absolute_uri, trim=False)

        video_url = get_url(playlist)
        subtitle_url = audio_url = None

        stream_info = StreamInfo(**vars(playlist.stream_info))
        resolution = _parse_stream_resolution(stream_info, video_url)
        codecs = Codecs.parse(playlist.stream_info.codecs or "")
        media = MediaList(playlist.media)

        if audio_group_id := playlist.stream_info.audio:
            audio = next_or_error(media.filter_by(type=MediaType.audio, group_id=audio_group_id), "M3U8 audio group")
            audio_url = get_url(audio)

        if subtitle_group_id := playlist.stream_info.subtitles:
            subtitle = next_or_error(
                media.filter_by(type=MediaType.subtitles, group_id=subtitle_group_id), "M3U8 subtitle group"
            )
            subtitle_url = get_url(subtitle)

        media_urls = MediaURLs(video=video_url, audio=audio_url, subtitle=subtitle_url)

        return RenditionDetails(
            resolution=resolution,
            stream_info=stream_info,
            codecs=codecs,
            media=media,
            urls=media_urls,
        )


def _parse_stream_resolution(stream_info: StreamInfo, video_url: AbsoluteHttpURL) -> Resolution:
    if stream_info.resolution is not None:
        return Resolution(*stream_info.resolution)
    try:
        return get_resolution_from_url(video_url)
    except RuntimeError:
        if stream_info.bandwidth is None:
            raise ValueError("Stream has no resolution or bandwidth information") from None
        return Resolution.unknown()


class Encryption(StrEnum):
    AES_128 = "AES-128"


@struct
class HLSKey:
    method: Encryption
    uri: AbsoluteHttpURL
    iv: bytes

    @classmethod
    def get(cls, data: Mapping[str, Any]) -> Self | None:
        key = data.get(ExtraInfo.HLS_DECRYPT_INFO)
        if type(key) is cls:
            return key

    @classmethod
    def parse(cls, seg: m3u8.model.Segment | m3u8.model.InitializationSection, idx: int) -> Self | None:
        if isinstance(seg, m3u8.model.Segment) and seg.key and seg.key.method and seg.key.method != "NONE":
            assert seg.key.uri
            if seg.key.iv:
                iv = bytes.fromhex(seg.key.iv.removeprefix("0x"))
            else:
                media_sequence = seg.media_sequence if seg.media_sequence is not None else idx
                iv = media_sequence.to_bytes(16, "big")

            return cls(
                method=Encryption(seg.key.method),
                iv=iv,
                uri=parse_http_url(seg.key.absolute_uri, trim=False),
            )


def _validate_keys(stream: M3U8) -> None:
    if not stream.keys:
        return
    for key in stream.keys:
        if key is None or key.method == "NONE":  # First one could be None # pyright: ignore[reportUnnecessaryComparison]
            continue
        if key.method != Encryption.AES_128:
            raise DownloadError(
                "Encrypted", f"M3U8 playlist {stream.source} has an unsupported encryption algorithm: \n{key!s}"
            )
        if not key.uri:
            raise DownloadError(
                "Encrypted",
                f"M3U8 playlist {stream.source} is encrypted but we have no URI to fetch to decrypted it: \n{key!s}",
            )


def is_live_stream(m3u8: _M3U8) -> bool:
    return not (m3u8.is_variant or m3u8.is_endlist)


@dataclass_repr("media_type", "base_uri", "is_variant", "source")
class M3U8(_M3U8):
    def __init__(
        self,
        content: str,
        base_uri: AbsoluteHttpURL | None = None,
        media_type: Literal["video", "audio", "subtitle"] | None = None,
        source: AbsoluteHttpURL | Path | None = None,
    ) -> None:
        # TODO: move all this logic to a custom constructor and keep __init__ as similiar as possible to base cls
        if base_uri:
            query = base_uri.query
            if base_uri.suffix.casefold() == ".m3u8":
                base_uri = base_uri.parent
            base_uri = ensure_trailing_slash(base_uri).with_query(query)

        self.media_type: Literal["video", "audio", "subtitle"] | None = media_type
        self.source: AbsoluteHttpURL | Path | None = source
        self._seg_sections: SegmentSections | None = None
        super().__init__(content, base_uri=str(base_uri) if base_uri else None)
        _validate_keys(self)
        if is_live_stream(self):
            raise ScrapeError.live_stream(source)

        if base_uri and base_uri.query:
            for seg in self.all_segments():
                url = parse_http_url(seg.absolute_uri)
                seg.uri = str(url.update_query(base_uri.query))

    def _sections(self) -> SegmentSections:
        if self._seg_sections is None:
            self._seg_sections = segments_by_sections(self)
        return self._seg_sections

    def all_segments(self) -> Iterable[InitializationSection | Segment]:
        for section in self._sections().values():
            yield from section

    @property
    def total_segments(self) -> int:
        return sum(1 for _ in self.all_segments())

    @property
    def total_duration(self) -> dt.timedelta:
        total_duration: float = sum(duration for segment in self.segments if (duration := segment.duration))
        return dt.timedelta(seconds=total_duration)


class _LazyRenditionLog:
    def __init__(self, groups: tuple[RenditionDetails, ...]) -> None:
        self.groups: tuple[RenditionDetails, ...] = groups

    def __json__(self) -> tuple[dict[str, Any], ...]:
        return tuple(rendition.__json__() for rendition in self.groups)

    def __str__(self) -> str:
        return str(self.__json__())


def segments_by_sections(playlist: M3U8) -> SegmentSections:
    sections: SegmentSections = {}
    for seg in playlist.segments:
        init = seg.init_section
        if init is None:
            section = sections.setdefault(None, [])
        else:
            key = (init.uri, init.byterange)
            section = sections.setdefault(key, [init])

        section.append(seg)

    return sections


@struct(kw_only=False)
class VariantM3U8Parser:
    """Parses groups inside a variant M3U8"""

    _m3u8: M3U8
    groups: tuple[RenditionDetails, ...] = ()

    def __post_init__(self) -> None:
        assert self._m3u8.is_variant
        object.__setattr__(
            self,
            "groups",
            tuple(
                sorted(
                    map(RenditionDetails.from_playlist, self._m3u8.playlists),
                    key=RenditionDetails.sort_key,
                    reverse=True,
                )
            ),
        )

    def get_rendition_groups(
        self, only: Iterable[str] = (), *, exclude: Iterable[str] = ()
    ) -> Generator[RenditionDetails]:
        """Yields M3U8 options, best to worst"""
        assert not (only and exclude), "only one of `only` or `exclude` can be supplied, not both"
        if isinstance(exclude, str):
            exclude = (exclude,)
        if isinstance(only, str):
            only = (only,)

        only = tuple(map(Codecs.pretty_name, only))
        exclude = tuple(map(Codecs.pretty_name, exclude))
        for group in self.groups:
            if codec := Codecs.pretty_name(group.codecs.video or ""):
                if only and codec not in only:
                    continue
                if codec in exclude:
                    continue
            yield group

    def get_best_group(self, only: Iterable[str] = (), *, exclude: Iterable[str] = ()) -> RenditionDetails:
        logger.debug("Available renditions from %s:\n%s", self._m3u8.base_uri, _LazyRenditionLog(self.groups))
        return next(self.get_rendition_groups(only=only, exclude=exclude))


def select_best_rendition(
    m3u8_playlist: M3U8, only: Iterable[str] = (), *, exclude: Iterable[str] = ()
) -> RenditionDetails:
    return VariantM3U8Parser(m3u8_playlist).get_best_group(only=only, exclude=exclude)


def get_resolution_from_url(url: AbsoluteHttpURL | str) -> Resolution:
    if isinstance(url, str):
        url = parse_http_url(url, trim=False)  # Raises Invalid URL error for relative URLs

    try:
        return Resolution.parse(url)
    except ValueError:
        raise RuntimeError(f"Unable to parse resolution from {url}") from None
