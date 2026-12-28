from __future__ import annotations

import asyncio
import codecs
import itertools
import logging
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, ClassVar, final

from aiohttp import hdrs

from cyberdrop_dl import aio, constants, context, ffprobe, storage
from cyberdrop_dl.constants import FileExt
from cyberdrop_dl.exceptions import DownloadError, InvalidContentTypeError, SlowDownloadError
from cyberdrop_dl.network import etag
from cyberdrop_dl.network.headers import content_length, get_content_type, get_last_modified
from cyberdrop_dl.network.http import check_http_status
from cyberdrop_dl.signature import dataclass_repr
from cyberdrop_dl.url_objects import ByteRange, ExtraInfo

if TYPE_CHECKING:
    import contextlib
    from collections.abc import Callable, Mapping
    from pathlib import Path
    from typing import Any

    from cyberdrop_dl.config import Config
    from cyberdrop_dl.manager import Manager
    from cyberdrop_dl.network.http import HTTPClient
    from cyberdrop_dl.network.response import AbstractResponse
    from cyberdrop_dl.progress import ProgressHook
    from cyberdrop_dl.url_objects import MediaItem


logger = logging.getLogger(__name__)


_SLOW_DOWNLOAD_PERIOD: int = 10  # seconds


@final
@dataclass_repr("config", "speed_limiter", "chunk_size")
class DownloadClient:
    """Low level class that performs the actual HTTP download operations."""

    SUPPORTS_RANGES: ClassVar[bool] = True

    def __init__(self, manager: Manager) -> None:
        self.manager = manager
        self.config = self.manager.config
        self.download_speed_threshold = self.config.downloads.slow_speed
        speed_limit = self.config.downloads.speed_limit

        self.speed_limiter = aio.RateLimiter(speed_limit, time_period=1)
        self.chunk_size: int = 1024 * 1024 * 10  # 10MB
        if speed_limit:
            upper_limit = int(speed_limit / 1.5 / self.config.downloads.concurrency)
            self.chunk_size = min(
                self.chunk_size,
                upper_limit,
            )

    @property
    def http_client(self) -> HTTPClient:
        return self.manager.http_client

    async def _download(self, domain: str, media_item: MediaItem) -> bool:
        """Downloads a file."""
        if media_item.is_segment:
            media_item.partial_file = media_item.path = media_item.download_folder / media_item.filename
        else:
            name = (
                await self.manager.database.history.get_downloaded_filename(domain, media_item) or media_item.filename
            )
            media_item.download_folder = resolve_download_dir(media_item.download_folder, self.config)
            media_item.partial_file = media_item.download_folder / f"{name}{constants.TempExt.PART}"

        bytes_downloaded = 0
        media_item.headers.pop(hdrs.RANGE, None)  # Delete ranges from previous attempts
        byte_range: ByteRange | None = media_item.extra_info.get(ExtraInfo.BYTE_RANGE)

        if self.SUPPORTS_RANGES:
            if media_item.partial_file and (size := await aio.path.get_size(media_item.partial_file)):
                bytes_downloaded = size
                try:
                    byte_range = (byte_range or ByteRange(0)) + size
                except ValueError:
                    logger.warning("Deleting partial file '%s'. BYTE-RANGE is unsatisfiable", media_item.partial_file)
                    await aio.path.unlink(media_item.partial_file)
                    bytes_downloaded = 0

        elif byte_range:
            raise DownloadError(422, f"{hdrs.RANGE} header required but downloader does not supports it: {byte_range}")

        if byte_range:
            media_item.headers[hdrs.RANGE] = str(byte_range)

        delay = self.config.downloads.total_delay
        if not media_item.is_segment:
            delay += media_item.extra_info.get(ExtraInfo.DELAY, 0)

        await asyncio.sleep(delay)

        media_item.headers.setdefault(hdrs.ACCEPT_ENCODING, "identity")
        download_url = await media_item.resolve()
        with self.http_client.json_ctx(media_item.json_check):
            async with self.http_client.raw_request(
                download_url,
                headers=media_item.headers,
                impersonate=media_item.extra_info.get(ExtraInfo.IMPERSONATE),
            ) as resp:
                return await self._process_response(media_item, domain, bytes_downloaded, resp)

    async def _predownload_skip(self, media_item: MediaItem, domain: str) -> bool | None:
        should_download, should_skip = await self.get_final_file_info(media_item, domain)
        if should_skip:
            self.manager.scrape_mapper.tui.files.stats.skipped += 1
            return False
        if not should_download:
            if media_item.is_segment:
                return True
            logger.info(f"Skipping {media_item.url} as it has already been downloaded")
            self.manager.scrape_mapper.tui.files.stats.prev_completed += 1
            await self.mark_completed(media_item, domain)
            return False
        return None

    @final
    async def _process_response(
        self,
        media_item: MediaItem,
        domain: str,
        resume_point: int,
        resp: AbstractResponse[Any],
    ) -> bool:
        if await _check_response(media_item, resp, resume_point):
            media_item.size = resume_point
            await self._post_download_check(media_item)
            return True

        if resp.status != HTTPStatus.PARTIAL_CONTENT:
            resume_point = 0

        is_compressed = resp.headers.get(hdrs.CONTENT_ENCODING, "identity").casefold() != "identity"
        if is_compressed:
            logger.warning(
                "Server sent a compressed response for %s. Speed and progress calculations will be inaccurate",
                media_item.real_url,
            )
            media_item.size = 0
        else:
            # Content-Length of a ranged response only counts the bytes after resume_point.
            # Every check below (partial size, final size, filesize limits) needs the size of the whole file
            media_item.size = content_length(resp.headers) + resume_point

        _set_upload_date(media_item, resp.headers)
        if not media_item.path:
            downloaded = await self._predownload_skip(media_item, domain)
            if downloaded is not None:
                return downloaded

        hook = self._make_hook(media_item)
        if resume_point:
            hook.advance(resume_point)

        with hook:
            await self._append_content(media_item, hook, resp)
            return True

    def _make_hook(self, media_item: MediaItem) -> ProgressHook:
        if media_item.is_segment and not media_item.extra_info.get(ExtraInfo.MUX_STREAM):
            return self.manager.scrape_mapper.tui.downloads.download_hls_seg()

        size = media_item.size
        return self.manager.scrape_mapper.tui.downloads.download_file(
            media_item.filename,
            media_item.domain,
            size,
            url=media_item.url,
        )

    def _track_speed(self, hook: ProgressHook) -> contextlib.AbstractAsyncContextManager[None]:
        "force update task speed at least every 0.1 seconds"

        async def update_speed() -> None:
            hook.advance(0)

        return aio.backgroud_task(update_speed, period=0.1)

    async def _append_content(self, media_item: MediaItem, hook: ProgressHook, resp: AbstractResponse[Any]) -> None:
        check_free_space = storage.create_free_space_checker(media_item)
        check_download_speed = make_speed_checker(media_item, hook, self.download_speed_threshold)
        await check_free_space(content_length(resp.headers))
        await self._pre_download_check(media_item)

        async with self._track_speed(hook), aio.path.open(media_item.partial_file, mode="ab") as f:
            async for chunk in resp.iter_chunked(self.chunk_size):
                n_bytes = len(chunk)
                await asyncio.gather(check_free_space(), self.speed_limiter.acquire(n_bytes))  # noqa: TID251
                await f.write(chunk)
                hook.advance(n_bytes)
                check_download_speed()

        await self._post_download_check(media_item)

    @aio.to_thread
    def _pre_download_check(self, media_item: MediaItem) -> None:
        media_item.partial_file.parent.mkdir(parents=True, exist_ok=True)
        if not media_item.partial_file.is_file():
            media_item.partial_file.touch()

    async def _post_download_check(self, media_item: MediaItem, *_: Any) -> None:
        size = await aio.path.get_size(media_item.partial_file)
        if not size:
            await aio.path.unlink(media_item.partial_file, missing_ok=True)
            raise DownloadError(HTTPStatus.INTERNAL_SERVER_ERROR, "File is empty")

        assert media_item.size is not None
        if size < media_item.size:
            await aio.path.unlink(media_item.partial_file, missing_ok=True)
            msg = f"Expected at least {media_item.size:,} bytes but only got {size:,} bytes"
            raise DownloadError("Corrupted File", msg)

        if media_item.is_segment or media_item.path.suffix != ".ts":
            return

        logger.debug("Checking if '%s' is an actual MPEG-TS file", media_item.path)
        if not await _is_mpeg_video(media_item.partial_file):
            raise InvalidContentTypeError("text (possible typescript)", expecting="MPEG-TS")

    async def download_file(self, domain: str, media_item: MediaItem) -> bool:
        """Starts a file."""
        if self.config.downloads.skip_and_mark_completed and not media_item.is_segment:
            logger.info(f"Download skipped {media_item.url} due to `--skip-and-mark-completed` option")
            self.manager.scrape_mapper.tui.files.stats.skipped += 1
            # set completed path
            await self.mark_completed(media_item, domain)
            return False

        downloaded = await self._download(domain, media_item)
        if downloaded:
            await aio.path.move(media_item.partial_file, media_item.path)
        return downloaded

    async def mark_incomplete(self, media_item: MediaItem, domain: str) -> None:
        if media_item.is_segment:
            return
        await self.manager.database.history.insert_incompleted(domain, media_item)

    async def mark_completed(self, media_item: MediaItem, domain: str) -> None:
        await self.manager.database.history.mark_complete(domain, media_item)
        if not media_item.path:
            media_item.path = media_item.download_folder / media_item.filename

        if size := await aio.path.get_size(media_item.path):
            media_item.size = size
            await self.manager.database.history.add_filesize(media_item)

    async def get_final_file_info(self, media_item: MediaItem, domain: str) -> tuple[bool, bool]:  # noqa: C901, PLR0912, PLR0915
        """Complicated checker for if a file already exists, and was already downloaded."""
        # TODO: This black magic needs a refactor + tests
        if not media_item.path:
            media_item.path = media_item.download_folder / media_item.filename

        media_item.partial_file = constants.TempExt.PART.append_to(media_item.path)

        expected_size = media_item.size
        proceed = True
        skip = False

        while True:
            if expected_size and not media_item.is_segment:
                file_size_check = _check_filesize_limits(media_item, self.config)
                if not file_size_check:
                    logger.info("Download skipped %s due to filesize restrictions", media_item.url)
                    proceed = False
                    skip = True
                    return proceed, skip

            path_exists, partial_exists = await aio.gather(
                *map(aio.path.exists, (media_item.path, media_item.partial_file))
            )
            if not path_exists and not partial_exists:
                break

            if path_exists and await aio.path.get_size(media_item.path) == media_item.size:
                logger.info(f"Found {media_item.path.name} locally, skipping download")
                proceed = False
                break

            downloaded_filename = await self.manager.database.history.get_downloaded_filename(
                domain,
                media_item,
            )
            if not downloaded_filename:
                media_item.path, media_item.partial_file = await self.iterate_filename(
                    media_item.path,
                    media_item,
                )
                break

            if media_item.filename == downloaded_filename:
                if partial_exists:
                    logger.info(f"Found {downloaded_filename} locally, trying to resume")
                    assert media_item.size
                    size = await aio.path.get_size(media_item.partial_file)
                    if size is not None and size > media_item.size:
                        logger.info(f"Deleting partial file {media_item.partial_file}. Size is out of bound")
                        await aio.path.unlink(media_item.partial_file)

                    elif size == media_item.size:
                        if path_exists:
                            logger.warning(
                                f"Found conflicting complete file '{media_item.path}' locally, iterating filename"
                            )
                            new_complete_filename, new_partial_file = await self.iterate_filename(
                                media_item.path,
                                media_item,
                            )
                            await aio.path.move(media_item.partial_file, new_complete_filename)
                            proceed = False

                            media_item.path = new_complete_filename
                            media_item.partial_file = new_partial_file
                        else:
                            proceed = False
                            await aio.path.move(media_item.partial_file, media_item.path)
                        logger.info(
                            f"Renaming found partial file '{media_item.partial_file}' to complete file {media_item.path}"
                        )
                elif path_exists:
                    if await aio.path.get_size(media_item.path) == media_item.size:
                        logger.info(f"Found complete file '{media_item.path}' locally, skipping download")
                        proceed = False
                    else:
                        logger.warning(
                            f"Found conflicting complete file '{media_item.path}' locally, iterating filename"
                        )
                        media_item.path, media_item.partial_file = await self.iterate_filename(
                            media_item.path,
                            media_item,
                        )
                break

            media_item.filename = downloaded_filename
            media_item.path = media_item.download_folder / media_item.filename
            media_item.partial_file = constants.TempExt.PART.append_to(media_item.path)

        media_item.download_filename = media_item.path.name
        await self.manager.database.history.add_download_filename(domain, media_item)
        return proceed, skip

    async def iterate_filename(self, file: Path, media_item: MediaItem) -> tuple[Path, Path]:
        """Iterates the filename until it is unique."""

        partial_file = constants.TempExt.PART.append_to(file)

        for iteration in itertools.count(1):
            filename = f"{file.stem} ({iteration}){file.suffix}"
            temp_file = media_item.download_folder / filename
            if not any(
                await aio.gather(
                    aio.path.exists(temp_file), self.manager.database.history.check_filename_exists(filename)
                )
            ):
                media_item.filename = filename
                file = media_item.download_folder / media_item.filename
                partial_file = constants.TempExt.PART.append_to(file)
                break

        return file, partial_file


def _check_filesize_limits(media: MediaItem, config: Config) -> bool:
    limits = config.filters.sizes.ranges

    assert media.size is not None
    if media.ext in FileExt.IMAGE:
        return not limits.image or media.size in limits.image
    if media.ext in FileExt.VIDEO:
        return not limits.video or media.size in limits.video
    if media.ext in FileExt.AUDIO:
        return not limits.audio or media.size in limits.audio

    return not limits.non_media or media.size in limits.non_media


def _check_content_type(content_type: str, ext: str) -> str | None:
    if context.IGNORE_CONTENT_TYPE.get():
        return
    if _is_html_or_text(content_type) and ext.lower() not in FileExt.TEXT:
        raise InvalidContentTypeError(content_type, expecting="binary payload")


def _is_html_or_text(content_type: str) -> bool:
    return "html" in content_type or "text" in content_type


def _check_for_placeholder_files(headers: Mapping[str, str]) -> None:
    match headers.get(hdrs.CONTENT_TYPE):
        case "video/mp4":
            match headers.get(hdrs.CONTENT_LENGTH):
                case "322509":
                    raise DownloadError("Bunkr Maintenance", "Bunkr under maintenance")
                case "73003":
                    raise DownloadError(410)  # Placeholder video with text "Video removed" (efukt)
                case _:
                    return
        case _:
            return


async def filter_by_duration(media_item: MediaItem, config: Config) -> bool:
    if media_item.is_segment:
        return False

    duration_limits = config.filters.duration.ranges
    if media_item.ext.lower() in FileExt.VIDEO:
        limits = duration_limits.video
    elif media_item.ext.lower() in FileExt.AUDIO:
        limits = duration_limits.audio
    else:
        return False

    if limits is None:
        return False

    if media_item.duration is None:
        media_item.duration = _get_duration(await _probe_item(media_item, config))
    if media_item.duration is None:
        return False

    return media_item.duration not in limits


async def _probe_item(media_item: MediaItem, config: Config) -> ffprobe.FFprobeResult:
    if media_item.downloaded:
        return await ffprobe.probe(media_item.path)

    return await ffprobe.probe_url(
        media_item.url,
        headers=media_item.headers,
        proxy=config.network.proxy,
        verify=config.network.tls.verify,
    )


def _get_duration(properties: ffprobe.FFprobeResult) -> float | None:
    if properties.format.duration:
        return properties.format.duration
    if properties.video:
        return properties.video.duration
    if properties.audio:
        return properties.audio.duration


def make_speed_checker(media_item: MediaItem, hook: ProgressHook, speed_threshold: int) -> Callable[[], None]:
    last_slow_speed_read = None

    def check_download_speed() -> None:
        nonlocal last_slow_speed_read
        if not speed_threshold:
            return

        speed = hook.get_speed()
        if speed > speed_threshold:
            last_slow_speed_read = None
        elif not last_slow_speed_read:
            last_slow_speed_read = time.perf_counter()
        elif time.perf_counter() - last_slow_speed_read > _SLOW_DOWNLOAD_PERIOD:
            raise SlowDownloadError(origin=media_item)

    return check_download_speed


def _set_upload_date(media_item: MediaItem, headers: Mapping[str, str]) -> None:
    if not media_item.is_segment and not media_item.uploaded_at and (last_modified := get_last_modified(headers)):
        logger.warning(
            "Unable to parse upload date for %s, using `%s` header as file datetime",
            media_item.url,
            hdrs.LAST_MODIFIED,
        )
        media_item.uploaded_at = last_modified


async def _check_response(media_item: MediaItem, resp: AbstractResponse[Any], resume_point: int) -> bool:
    """Returns `True` if the partial file is already complete"""
    if resp.status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
        if resume_point and resp.headers.get(hdrs.CONTENT_RANGE) == f"bytes */{resume_point}":
            return True

        logger.warning(
            "Deleting partial file '%s'. Download is corrupted. Partial file is bigger that expected size",
            media_item.partial_file,
        )
        await aio.path.unlink(media_item.partial_file, missing_ok=True)

    etag.check(resp.headers)
    await check_http_status(resp)

    if not media_item.is_segment and (content_type := get_content_type(resp.headers)):
        try:
            _check_content_type(content_type, media_item.ext)
        except InvalidContentTypeError:
            if media_item.ext != ".ts":
                raise
            logger.warning(
                "Possible MPEG-TS file (.ts) but reported content type is '%s' (%s). Trying to download anyway",
                content_type,
                media_item.real_url,
            )

    _check_for_placeholder_files(resp.headers)

    if resp.status != HTTPStatus.PARTIAL_CONTENT and resume_point:
        logger.warning(
            "Deleting partial file '%s'. Server did not acknowledge byte-range request",
            media_item.partial_file,
        )
        await aio.path.unlink(media_item.partial_file, missing_ok=True)

    return False


def resolve_download_dir(download_folder: Path, config: Config) -> Path:
    if config.subfolders.create or context.USE_RETRY_PATH.get():
        return download_folder

    # Only keep the fist subfolder (if any)
    subfolders = download_folder.relative_to(config.download_folder).parts
    return config.download_folder.joinpath(*subfolders[:1])


async def _is_mpeg_video(file: Path) -> bool:
    "Check the file to make sure is an actual video and not a typescript file"
    if ffprobe.is_installed():
        result = await ffprobe.probe(file)
        return len(result.streams) > 0 or result.format.name == "mpegts"

    return not await asyncio.to_thread(_is_utf8_file, file)


def _is_utf8_file(file: Path) -> bool:
    decoder = codecs.getincrementaldecoder("utf-8")()

    try:
        with file.open("rb") as fp:
            while chunk := fp.read(8192):
                decoder.decode(chunk)

        decoder.decode(b"", final=True)

    except UnicodeDecodeError:
        return False
    else:
        return True
