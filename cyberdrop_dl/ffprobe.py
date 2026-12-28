from __future__ import annotations

import dataclasses
import json
import logging
from typing import TYPE_CHECKING, Any, Literal, Self, TypedDict, override

from multidict import CIMultiDict, CIMultiDictProxy

from cyberdrop_dl.aio import subprocess as aio_subprocess  # noqa: ICN003
from cyberdrop_dl.utils import extr_text, fast_cache
from cyberdrop_dl.utils.dataclass import DictDataclass, deserialize, struct

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Mapping
    from pathlib import Path

    from cyberdrop_dl.url_objects import AbsoluteHttpURL


logger = logging.getLogger(__name__)


@fast_cache
def _get_bin_version(bin_path: str) -> str | None:
    import subprocess

    try:
        stdout = subprocess.run(
            (bin_path, "-version"),
            timeout=5,
            check=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ).stdout.decode("utf-8", errors="ignore")

    except Exception:  # noqa: BLE001
        return None
    else:
        return extr_text(stdout, "version", "Copyright")


def which() -> str | None:
    return aio_subprocess.which("ffprobe")


def version() -> str | None:
    if bin_path := which():
        return _get_bin_version(bin_path)


def is_installed() -> bool:
    return bool(version())


async def _run(args: aio_subprocess.CMD) -> aio_subprocess.Result:
    assert args, "Supply at least 1 argument"
    if not is_installed():
        raise RuntimeError("ffprobe is not installed")
    cmd = (
        "ffprobe",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-show_streams",
        "-show_format",
        "-print_format",
        "json",
        *args,
    )
    return await aio_subprocess.call(cmd)


async def _probe(args: aio_subprocess.CMD) -> FFprobeResult:
    result = await _run(args)
    if not result.success:
        return _EMPTY_FFPROBE_RESULT
    return FFprobeResult.from_output(json.loads(result.stdout))


async def probe(file: Path, /) -> FFprobeResult:
    assert file.is_absolute()
    return await _probe([file])


async def probe_url(
    url: AbsoluteHttpURL,
    /,
    *,
    headers: Mapping[str, str] | None = None,
    proxy: AbsoluteHttpURL | None = None,
    cookies: tuple[str, ...] = (),
    verify: bool = True,
) -> FFprobeResult:

    def extra_params() -> Generator[str]:
        if headers:
            yield "-headers"
            yield "".join(f"{name}: {value}\r\n" for name, value in headers.items())

        if proxy:
            # Only available since v5.0
            yield "-http_proxy"
            yield str(proxy)

        if cookies:
            # TODO: add cookies support
            pass

    args = "-tls_verify", str(int(verify)), *extra_params(), str(url)
    return await _probe(args)


def _parse_duration(duration: str | float | None) -> TruncatedFloat | None:
    if not duration:
        return None

    if isinstance(duration, (float, int)):
        seconds: float | int = duration

    else:
        try:
            *rest, seconds_str = duration.strip().split(":")

            seconds = float(seconds_str)
            for idx, value in enumerate(reversed(rest), 1):
                seconds += int(value) * 60**idx

        except Exception:  # noqa: BLE001
            return None

    if seconds > 0:
        return TruncatedFloat(seconds)


class FFprobeOutput(TypedDict):
    streams: list[dict[str, Any]]


class Tags(CIMultiDictProxy[Any]): ...


class TruncatedFloat(float):
    def __str__(self) -> str:
        return str(int(self)) if self.is_integer() else f"{self:.2f}"


@struct
class Stream:
    index: int
    codec: str
    codec_type: str
    bitrate: int | None
    duration: TruncatedFloat | None
    tags: Tags

    __iter__ = DictDataclass.__iter__

    @classmethod
    def validate(cls, stream_info: Mapping[str, Any]) -> dict[str, Any]:
        tags = Tags(CIMultiDict(stream_info.get("tags", {})))
        return {
            **stream_info,
            "codec": stream_info.get("codec_name"),
            "duration": _parse_duration(stream_info.get("duration") or tags.get("duration")),
            "bitrate": int(stream_info.get("bitrate") or stream_info.get("bit_rate") or 0) or None,
            "tags": tags,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], /) -> Self:
        return deserialize(cls, cls.validate(data))

    def __json__(self) -> dict[str, Any]:
        me = dict(self)
        me["tags"] = dict(self.tags)
        return me


@struct
class AudioStream(Stream):
    sample_rate: int | None
    codec_type: Literal["audio"] = "audio"

    @override
    @classmethod
    def validate(cls, stream_info: Mapping[str, Any]) -> dict[str, Any]:
        defaults = Stream.validate(stream_info)
        return {
            **defaults,
            "sample_rate": int(float(stream_info.get("sample_rate", 0))) or None,
        }


@struct
class VideoStream(Stream):
    width: int | None
    height: int | None
    fps: TruncatedFloat | None
    resolution: str | None
    codec_type: Literal["video"] = "video"

    @override
    @classmethod
    def validate(cls, stream_info: Mapping[str, Any]) -> dict[str, Any]:
        width = int(float(stream_info.get("width", 0))) or None
        height = int(float(stream_info.get("height", 0))) or None
        resolution = fps = None
        if width and height:
            resolution: str | None = f"{width}x{height}"

        if (avg_fps := stream_info.get("avg_frame_rate")) and str(avg_fps) not in {"0/0", "0", "0.0"}:
            from fractions import Fraction

            fps: TruncatedFloat | None = TruncatedFloat(Fraction(avg_fps))

        defaults = Stream.validate(stream_info)
        return defaults | {"width": width, "height": height, "fps": fps, "resolution": resolution}


@struct
class Format:
    size: int | None
    bitrate: int | None
    duration: TruncatedFloat | None
    tags: Tags
    name: str | None

    @classmethod
    def from_dict(cls, format_info: Mapping[str, Any]) -> Self:
        tags = Tags(CIMultiDict(format_info.get("tags", {})))

        return cls(
            size=int(float(format_info.get("size") or 0)) or None,
            duration=_parse_duration(format_info.get("duration") or tags.get("duration")),
            bitrate=int(format_info.get("bitrate") or format_info.get("bit_rate") or 0) or None,
            tags=tags,
            name=format_info.get("format_name"),
        )


@struct
class FFprobeResult:
    raw: FFprobeOutput
    streams: tuple[VideoStream | AudioStream, ...]
    format: Format

    audio: AudioStream | None = dataclasses.field(init=False)
    """First audio stream"""
    video: VideoStream | None = dataclasses.field(init=False)
    """First video stream"""

    def __post_init__(self) -> None:
        object.__setattr__(self, "audio", next(self.audio_streams(), None))
        object.__setattr__(self, "video", next(self.video_streams(), None))

    def __bool__(self) -> bool:
        return bool(self.streams)

    def __iter__(self) -> Iterator[Stream]:
        return iter(self.streams)

    @staticmethod
    def from_output(ffprobe_output: FFprobeOutput) -> FFprobeResult:
        def streams() -> Generator[VideoStream | AudioStream]:
            for stream in ffprobe_output.get("streams", ()):
                match stream["codec_type"]:
                    case "video":
                        yield VideoStream.from_dict(stream)
                    case "audio":
                        yield AudioStream.from_dict(stream)
                    case _:
                        pass

        return FFprobeResult(
            raw=ffprobe_output,
            streams=tuple(streams()),
            format=Format.from_dict(ffprobe_output.get("format", {})),
        )

    def video_streams(self) -> Generator[VideoStream]:
        for stream in self.streams:
            if stream.codec_type == "video":
                yield stream

    def audio_streams(self) -> Generator[AudioStream]:
        for stream in self.streams:
            if stream.codec_type == "audio":
                yield stream


_EMPTY_FFPROBE_RESULT: FFprobeResult = FFprobeResult.from_output({"streams": []})
