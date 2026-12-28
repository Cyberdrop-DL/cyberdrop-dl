from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Final, Literal, Self, final

import xxhash

from cyberdrop_dl import aio
from cyberdrop_dl.constants import TempExt
from cyberdrop_dl.progress.hashing import HashingStats, HashingUI
from cyberdrop_dl.progress.scraping import show_msg
from cyberdrop_dl.signature import dataclass_repr
from cyberdrop_dl.url_objects import FinishedDownload

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cyberdrop_dl.config import Config
    from cyberdrop_dl.database.db import Database
    from cyberdrop_dl.url_objects import AbsoluteHttpURL, MediaItem

logger = logging.getLogger(__name__)

FileHashes = dict[str, dict[int, set[Path]]]

type HashAlgoLiteral = Literal["md5", "xxh128", "sha256"]


class HashAlgo(StrEnum):
    MD5 = "md5"
    XXH128 = "xxh128"
    SHA256 = "sha256"

    if TYPE_CHECKING:
        value: HashAlgoLiteral  # pyright: ignore[reportIncompatibleMethodOverride]


_HASHERS: Final = {
    HashAlgo.MD5: hashlib.md5,
    HashAlgo.XXH128: xxhash.xxh128,
    HashAlgo.SHA256: hashlib.sha256,
}
_1MB: Final = 1024 * 1024
_CONCURRENCY: Final = 4


def _compute_hash(file: Path, algorithm: HashAlgo | HashAlgoLiteral, shutdown: threading.Event | None = None) -> str:
    hasher = _HASHERS[HashAlgo(algorithm)]()
    with file.open("rb") as fp:
        buffer = bytearray(_1MB)
        with memoryview(buffer) as mem_view:
            while size := fp.readinto(buffer):
                if shutdown and shutdown.is_set():
                    raise RuntimeError("Hasher shutting down")
                hasher.update(mem_view[:size])

    return hasher.hexdigest()


async def hash_directory(hasher: Hasher) -> HashingStats:
    if not await aio.path.is_dir(hasher.path):
        raise NotADirectoryError(None, hasher.path)

    async with hasher.database:
        with hasher.tui():
            async with asyncio.TaskGroup() as tg:
                async for file in aio.path.rglob(hasher.path, "*"):
                    _ = tg.create_task(hasher.compute_hashes(file))

    return hasher.stats


@final
@dataclass_repr("path", "hashes", "database")
class Hasher:
    def __init__(self, hashes: Iterable[HashAlgo | HashAlgoLiteral], database: Database, path: Path) -> None:
        self.path = path
        self.hashes: tuple[HashAlgo, ...] = tuple(sorted(set(map(HashAlgo, hashes)) | {HashAlgo.XXH128}))
        self.database = database
        self.tui = HashingUI(path)
        self._cwd = Path.cwd().resolve().absolute()
        self._hashes_map: FileHashes = defaultdict(lambda: defaultdict(set))
        self._sem = asyncio.BoundedSemaphore(_CONCURRENCY)
        self._hashed_items: set[tuple[str, ...]] = set()
        self._pool = ThreadPoolExecutor(max_workers=_CONCURRENCY * len(self.hashes), thread_name_prefix="hashing")
        self._shutdown = threading.Event()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._shutdown.set()
        self._pool.shutdown(wait=True)

    @classmethod
    def create(cls, config: Config, db: Database, path: Path | None = None) -> Self:
        return cls(
            config.hashing.extra_hashes,
            db,
            path=(path or config.download_folder).expanduser().resolve().absolute(),
        )

    @property
    def stats(self) -> HashingStats:
        return self.tui.stats

    async def hash_file(self, filename: Path | str, hash_type: HashAlgo) -> str:
        file_path = self._cwd / filename
        return await asyncio.get_running_loop().run_in_executor(
            self._pool,
            _compute_hash,
            file_path,
            hash_type,
            self._shutdown,
        )

    async def compute_hashes(
        self,
        file: Path | str,
        original_filename: str | None = None,
        referer: AbsoluteHttpURL | None = None,
    ) -> str | None:
        file = Path(file)

        if file.suffix in TempExt:
            return None

        try:
            stat = await aio.path.stat(file)
        except (OSError, ValueError):
            return None

        if not S_ISREG(stat.st_mode):
            return None

        modtime = int(stat.st_mtime)
        hashes: dict[HashAlgo, str] = {}

        async def compute(hash_algo: HashAlgo) -> str | None:
            try:
                result = await self._compute_hash(
                    file,
                    original_filename,
                    referer,
                    hash_algo,
                    modtime=modtime,
                    size=stat.st_size,
                )
            except Exception:
                logger.exception("Error computing %s hash of '%s'", hash_algo.value, file)

            else:
                hashes[hash_algo] = result

        async with self._sem:
            with self.tui.new_file(file):
                async with asyncio.TaskGroup() as tg:
                    logger.info("Computing hashes of '%s'", file)
                    for algo in self.hashes:
                        tg.create_task(compute(HashAlgo(algo.value)))

        logger.debug("Hashes of '%s'\n%s", file, dict(sorted(hashes.items())))
        return hashes.get(HashAlgo.XXH128)

    async def _compute_hash(  # noqa: PLR0913
        self,
        file: Path,
        original_filename: str | None,
        referer: AbsoluteHttpURL | None,
        hash_algo: HashAlgo,
        *,
        modtime: int,
        size: int,
    ) -> str:
        """Generates hash of a file."""
        hash_match = await self.database.hash.get(file, hash_algo)
        if hash_match:
            if hash_match.size == size and hash_match.modtime == modtime:
                self.tui.stats.prev_hashed += 1
                return hash_match.hash

            logger.warning(
                "Found existing hash for download '%s' but the file itself has changed. Recomputing...", file
            )

        hash_value = await self.hash_file(file, hash_algo)
        await self.database.hash.upsert_file(
            original_filename,
            referer,
            file,
            size=size,
            modtime=modtime,
        )
        await self.database.hash.upsert(hash_value, hash_algo, file)
        self.tui.add_completed(hash_algo.value)
        return hash_value

    async def _save_hash_result(self, media_item: MediaItem | FinishedDownload, hash_value: str) -> None:
        absolute_path = await aio.path.resolve(media_item.path)
        size = await aio.path.get_size(media_item.path)
        assert size
        if hash_value and type(media_item) is not FinishedDownload:
            media_item.xxhash = hash_value

        self._hashes_map[hash_value][size].add(absolute_path)
        self._hashed_items.add(media_item.id)

    async def run(self, downloads: Iterable[MediaItem | FinishedDownload]) -> FileHashes:
        async def compute_hash(item: MediaItem | FinishedDownload) -> None:
            if not await aio.path.is_file(item.path):
                return

            await self.hash_item(item)

        with self.tui():
            async with aio.non_cancelling_taskgroup() as tg:
                for item in downloads:
                    if item.id not in self._hashed_items:
                        tg.create_task(compute_hash(item))

            return self._hashes_map

    async def hash_item(self, item: MediaItem | FinishedDownload) -> None:
        try:
            if item.is_segment:
                return

            assert item.original_filename
            with show_msg(f"Hashing {item.path.name}"):
                hash_value = await self.compute_hashes(
                    item.path,
                    item.original_filename,
                    referer=item.referer,
                )
                if hash_value:
                    await self._save_hash_result(item, hash_value)
        except Exception:
            logger.exception("Unable to compute hashes for '%s' [%s]", item.path, item.id)
