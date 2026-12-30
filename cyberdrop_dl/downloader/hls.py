from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import itertools
import logging
from contextvars import ContextVar
from http import HTTPStatus
from typing import TYPE_CHECKING, Protocol

from cyberdrop_dl import aio, constants, context, ffmpeg
from cyberdrop_dl.exceptions import DownloadError
from cyberdrop_dl.url_objects import ByteRange, ExtraInfo
from cyberdrop_dl.utils.cleanup import rm_partial_files
from cyberdrop_dl.utils.crypto import aes_cbc_decrypt, aes_unpad
from cyberdrop_dl.utils.dataclass import struct
from cyberdrop_dl.utils.m3u8 import HLSKey, SegmentSections
from cyberdrop_dl.utils.urls import parse_http_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Iterable, Sequence
    from pathlib import Path

    from m3u8.model import InitializationSection, Segment

    from cyberdrop_dl.network.http import HTTPClient
    from cyberdrop_dl.url_objects import AbsoluteHttpURL, MediaItem
    from cyberdrop_dl.utils.m3u8 import M3U8, Rendition

    DownloadFn = Callable[[MediaItem], Awaitable[bool]]


logger = logging.getLogger(__name__)


_PLAYLIST_FILE = f"playlist{constants.TempExt.HLS}"
_DECRYPTER: ContextVar[AESHLSDecrypter] = ContextVar("_DECRYPTER")
_MIN_AUTO_IDX_NAME_PADDING = 5


@struct(kw_only=False)
class Streams:
    video: Path
    audio: Path | None
    subs: Path | None

    def as_tuple(self) -> tuple[Path, Path | None, Path | None]:
        return self.video, self.audio, self.subs


@struct(kw_only=False, order=True)
class HLSSegment:
    idx: int
    name: str
    url: AbsoluteHttpURL
    decrypt_info: HLSKey | None = None
    byte_range: ByteRange | None = None


class HLSDecrypter(Protocol):
    async def __call__(self, content: bytes, key: HLSKey) -> bytes: ...


@dataclasses.dataclass(slots=True, frozen=True)
class AESHLSDecrypter(HLSDecrypter):
    client: HTTPClient
    _locks: aio.WeakAsyncLocks[AbsoluteHttpURL] = dataclasses.field(default_factory=aio.WeakAsyncLocks)
    _cache: dict[AbsoluteHttpURL, bytes] = dataclasses.field(default_factory=dict)

    async def get_key(self, uri: AbsoluteHttpURL, headers: dict[str, str] | None = None) -> bytes:
        try:
            return self._cache[uri]
        except LookupError:
            pass

        async with self._locks[uri]:
            try:
                return self._cache[uri]
            except LookupError:
                pass

            async with self.client.raw_request(uri, headers=headers or {}) as resp:
                aes_key = self._cache[uri] = await resp.read()

            return aes_key

    async def __call__(self, content: bytes, key: HLSKey, headers: dict[str, str] | None = None) -> bytes:
        aes_key = await self.get_key(key.uri, headers=headers)
        return aes_unpad(aes_cbc_decrypt(content, aes_key, key.iv))


def _create_segments(segments: Iterable[Segment | InitializationSection], count: int) -> Generator[HLSSegment]:
    padding = max(_MIN_AUTO_IDX_NAME_PADDING, len(str(count)))
    byte_range_offset = 0
    for index, segment in enumerate(segments, 1):
        assert segment.uri
        byte_range = None
        if segment.byterange:
            length, _, offset = segment.byterange.partition("@")
            start = int(offset or byte_range_offset)
            byte_range_offset = start + int(length)
            byte_range = ByteRange(start, byte_range_offset)

        yield HLSSegment(
            idx=index - 1,
            name=f"{index:0{padding}d}{constants.TempExt.HLS}",
            url=parse_http_url(segment.absolute_uri, trim=False),
            decrypt_info=HLSKey.parse(segment, idx=index - 1),
            byte_range=byte_range,
        )


def _create_media_segment(media_item: MediaItem, segment: HLSSegment, download_folder: Path) -> MediaItem:
    # TODO: segments download should bypass the downloads slots limits.
    # They count as a single download

    new_item = media_item.as_segment(segment.name, segment.url)
    new_item.download_folder = download_folder
    if segment.decrypt_info:
        key = new_item.extra_info.setdefault(ExtraInfo.HLS_DECRYPT_INFO, segment.decrypt_info)
        if key is not segment.decrypt_info:
            raise RuntimeError("Another key is already set")

    if segment.byte_range:
        new_item.extra_info[ExtraInfo.BYTE_RANGE] = segment.byte_range

    return new_item


def _create_media_segments(m3u8: M3U8, temp_dir: Path, item: MediaItem) -> Generator[MediaItem]:
    assert m3u8.media_type
    out_folder = temp_dir / m3u8.media_type
    for segment in _create_segments(m3u8.all_segments(), count=m3u8.total_segments):
        yield _create_media_segment(item, segment, out_folder)


def _playlist_id(m3u8: M3U8) -> str:
    """Identifies the files a playlist points to. The query is ignored: it usually holds a short-lived token"""
    hasher = hashlib.sha256()
    for segment in m3u8.all_segments():
        hasher.update(segment.absolute_uri.partition("?")[0].encode() + b"\n")
    return hasher.hexdigest()


async def _discard_stale_segments(folder: Path, playlist_id: str) -> None:
    """Delete segments downloaded from a different playlist.

    Segments are named by their position, so the ones left over by an interrupted download of another playlist
    (another CDN, another format, or a CDL version without this check) would be resumed and merged as if they
    were part of this one"""
    marker = folder / _PLAYLIST_FILE
    try:
        previous_id = await aio.path.read_text(marker, encoding="utf8")
    except FileNotFoundError:
        previous_id = None

    if previous_id == playlist_id:
        return

    if await aio.path.is_dir(folder):
        logger.info("Deleting segments in '%s' downloaded from a different playlist", folder)
        await asyncio.to_thread(rm_partial_files, folder)

    await aio.path.mkdir(folder, parents=True, exist_ok=True)
    await aio.path.write_text(marker, playlist_id, encoding="utf8")


def _check_segments(m3u8: M3U8) -> None:
    if m3u8.total_segments == 0:
        msg = f"{m3u8.media_type} m3u8 manifest ({m3u8.source}) has no valid segments"
        raise DownloadError(HTTPStatus.NO_CONTENT, msg)


async def _download_m3u8(
    m3u8: M3U8,
    temp_dir: Path,
    item: MediaItem,
    download_fn: DownloadFn,
    sem: asyncio.BoundedSemaphore,
) -> Path:
    assert m3u8.media_type
    _check_segments(m3u8)
    output = _prepare_output_path(m3u8, item.path)
    if await aio.path.is_file(output):
        return output

    logger.debug(
        "Starting HLS download (%s, %s segments) for %s (%s)",
        m3u8.media_type,
        f"{m3u8.total_segments:,}",
        item.real_url,
        m3u8.source,
    )

    folder = temp_dir / m3u8.media_type
    await _discard_stale_segments(folder, _playlist_id(m3u8))
    m_segments = await _download_segments(
        _create_media_segments(m3u8, temp_dir, item),
        m3u8.total_segments,
        download_fn,
        sem,
    )
    await _decrypt_segments(m_segments, sem)
    files = [i.path for i in m_segments]
    await _merge_segments(files, output, m3u8._sections())
    await aio.path.unlink(folder / _PLAYLIST_FILE, missing_ok=True)
    try:
        await aio.path.unlink(folder)
    except OSError:
        pass
    return output


async def _decrypt_segments(items: Iterable[MediaItem], sem: asyncio.BoundedSemaphore) -> None:
    decrypter = _DECRYPTER.get()

    async def decrypt(item: MediaItem) -> None:
        if key := HLSKey.get(item.extra_info):
            logger.debug("Decrypting '%s' with %s", item.path, key)
            encrypted_seg = item.path
            item.path = encrypted_seg.with_suffix(f"{encrypted_seg.stem}_decrypted{encrypted_seg.suffix}")
            item.download_filename = item.path.name
            content = await decrypter(await aio.path.read_bytes(item.path), key, item.headers)
            await aio.path.write_bytes(item.path, content)
            await aio.path.unlink(encrypted_seg)

    await aio.map(decrypt, items, task_limit=sem)


async def _download_segments(
    segments: Iterable[MediaItem],
    count: int,
    download_fn: Callable[[MediaItem], Awaitable[bool]],
    sem: asyncio.BoundedSemaphore,
) -> list[MediaItem]:

    async def download(seg_media_item: MediaItem) -> MediaItem | None:
        if await download_fn(seg_media_item):
            return seg_media_item

    results = await aio.map(
        download,
        segments,
        task_limit=sem,
    )

    results = [item for item in results if item is not None]
    if len(results) != count:
        msg = f"Download of some segments failed. Successful: {len(results):,}/{count:,} "
        raise DownloadError("HLS Seg Error", msg)

    return results


def _prepate_sections_fragments[T](
    items: Iterable[Path], sections: SegmentSections
) -> Iterable[tuple[str, list[Path]]]:
    it = iter(items)
    sizes = [len(s) for s in sections.values()]
    padding = max(_MIN_AUTO_IDX_NAME_PADDING, len(str(sizes)))
    for index, size in enumerate(sizes, 1):
        chunk = list(itertools.islice(it, size))
        if not chunk:
            break
        name = f"section_{index:0{padding}d}{constants.TempExt.HLS}"
        yield name, chunk


async def _merge_segments(files: Sequence[Path], output: Path, sections: SegmentSections) -> None:
    if len(files) == 1:
        await aio.path.move(files[0], output)

    elif len(sections) <= 1:
        await ffmpeg.raw_concat(files, output)

    else:
        temp_output_dir = files[0].parent

        async def concat(name: str, parts: Sequence[Path]) -> Path:
            fmp4 = temp_output_dir / name
            await ffmpeg.raw_concat(parts, temp_output_dir / fmp4)
            return fmp4

        fragments = await aio.map_tuples(
            concat,
            _prepate_sections_fragments(files, sections),
            task_limit=None,
        )
        result = await ffmpeg.concat(fragments, output)
        if not result.success:
            raise DownloadError("FFmpeg Concat Error", result.stderr)


def _prepare_output_path(m3u8: M3U8, output: Path) -> Path:
    real_ext = parse_http_url(m3u8.segments[0].absolute_uri).suffix
    if m3u8.total_segments > 1:
        suffix = f".{m3u8.media_type}{real_ext}" if m3u8.media_type == "subtitle" else f".{m3u8.media_type}.ts"
    else:
        suffix = output.suffix + real_ext

    return output.with_suffix(suffix)


async def download(media_item: MediaItem, rendition: Rendition, download_fn: DownloadFn, client: HTTPClient) -> Streams:
    """Download a rendition group"""
    temp_dir = media_item.path.with_suffix(constants.TempExt.HLS)

    sem = asyncio.BoundedSemaphore(context.CONCURRENT_SEGMENTS.get())

    async def download(m3u8: M3U8) -> Path:
        _DECRYPTER.set(AESHLSDecrypter(client))
        return await _download_m3u8(m3u8, temp_dir, media_item, download_fn, sem)

    async def download_subs() -> Path | None:
        if not rendition.subtitle:
            return None
        try:
            subs = await download(rendition.subtitle)
        except Exception:
            logger.exception("Unable to download subtitles for %s, Skipping", media_item.url)
        else:
            logger.warning(
                "Found subtitles for %s, but CDL is currently unable to merge them. Subtitles were saved at '%s'",
                media_item.url,
                subs,
            )
            return subs

    async def download_audio() -> Path | None:
        if rendition.audio:
            return await download(rendition.audio)

    async with asyncio.TaskGroup() as tg:
        # Keep this priority for the semaphore: subs > audio > video
        subs = tg.create_task(download_subs())
        audio = tg.create_task(download_audio())
        video = tg.create_task(download(rendition.video))

    try:
        await aio.path.rmdir(temp_dir)
    except OSError:
        pass

    return Streams(video=video.result(), audio=audio.result(), subs=subs.result())
