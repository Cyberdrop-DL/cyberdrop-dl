from __future__ import annotations

import contextlib
import logging
import time
from sqlite3 import IntegrityError
from typing import TYPE_CHECKING, Any, override

from cyberdrop_dl.database import user_version
from cyberdrop_dl.typedefs import FunctionLikeCallable2

from .common import Table
from .definitions import CREATE_HISTORY, CREATE_MEDIA_INDEX

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from cyberdrop_dl import aiosqlite
    from cyberdrop_dl.crawlers.crawler import Crawler
    from cyberdrop_dl.url_objects import AbsoluteHttpURL, MediaItem


_FETCH_MANY_SIZE: int = 1000
logger = logging.getLogger(__name__)


class HistoryTable(Table, name="media"):
    @override
    async def create(self) -> None:
        async with self.db.writer() as db_conn:
            await db_conn.execute_and_close(CREATE_HISTORY)
            await (await db_conn.executescript(CREATE_MEDIA_INDEX)).aclose()
            await db_conn.commit()

    async def apply_updates(self) -> None:
        logger.info("Applying database updates. This could take a while...")
        async with self.db.writer() as db_conn:
            await apply_fixes(db_conn)

    async def check_complete(self, domain: str, db_path: str) -> tuple[str, bool]:
        """Checks whether an individual file has completed given its domain and url path."""
        if self.ignore_history:
            return "", False

        query = "SELECT referer, completed FROM media WHERE domain = ? and url_path = ? LIMIT 1;"
        async with self.db.reader() as db_conn:
            row = await db_conn.execute_fetchone(query, (domain, db_path))

        if row:
            return row["referer"], bool(row["completed"])
        return "", False

    async def update_referer(self, domain: str, db_path: str, referer: AbsoluteHttpURL) -> None:
        query = "UPDATE media SET referer = ? WHERE domain = ? and url_path = ?"
        async with self.db.writer() as db_conn:
            await db_conn.execute_and_close(query, (str(referer), domain, db_path))
            await db_conn.commit()

    async def query_album(self, domain: str, album_id: str) -> dict[str, bool]:
        if self.ignore_history:
            return {}

        query = "SELECT url_path, completed FROM media WHERE domain = ? and album_id = ?"
        async with self.db.reader() as db_conn:
            rows = await db_conn.execute_fetchall(query, (domain, album_id))

        return {row["url_path"]: bool(row["completed"]) for row in rows}

    async def query_completed_by_album(self, domain: str, album_id: str) -> set[str]:
        if self.ignore_history:
            return set()

        query = "SELECT url_path FROM media WHERE domain = ? and album_id = ? and completed = 1"
        async with self.db.reader() as db_conn:
            rows = await db_conn.execute_fetchall(query, (domain, album_id))

        return {row["url_path"] for row in rows}

    async def query_completed_referer_by_album(self, domain: str, album_id: str) -> set[str]:
        if self.ignore_history:
            return set()

        query = "SELECT referer FROM media WHERE domain = ? and album_id = ? and completed = 1"
        async with self.db.reader() as db_conn:
            rows = await db_conn.execute_fetchall(query, (domain, album_id))

        return {row["referer"] for row in rows}

    async def set_album_id(self, domain: str, media_item: MediaItem) -> None:
        query = "UPDATE media SET album_id = ? WHERE domain = ? and url_path = ?"
        async with self.db.writer() as db_conn:
            await db_conn.execute_and_close(query, (media_item.album_id, domain, media_item.db_path))
            await db_conn.commit()

    async def check_complete_by_referer(self, domain: str | None, referers: Sequence[AbsoluteHttpURL]) -> bool:
        if self.ignore_history:
            return False

        if not referers:
            raise ValueError("At least one referer must be provided")

        placeholders = ",".join("?" for _ in referers)
        referer_list = [str(r) for r in referers]

        if domain is None:
            query = f"SELECT 1 FROM media WHERE referer IN ({placeholders}) AND completed = 1 LIMIT 1"  # noqa: S608
            params = referer_list
        else:
            query = f"SELECT 1 FROM media WHERE domain = ? AND referer IN ({placeholders}) AND completed = 1 LIMIT 1"  # noqa: S608
            params = domain, *referer_list

        async with self.db.reader() as db_conn:
            row = await db_conn.execute_fetchone(query, params)
            return row is not None

    async def _update_no_crawler(self, media_item: MediaItem) -> None:
        url_path = media_item.db_path
        sql = "UPDATE media SET domain = ?, album_id = ? WHERE domain = 'no_crawler' and url_path = ? and referer = ?"

        async with self.db.writer() as db_conn, contextlib.aclosing(await db_conn.cursor()) as cursor:
            try:
                await cursor.execute(sql, (media_item.domain, media_item.album_id, url_path, str(media_item.referer)))
            except IntegrityError:
                delete_query = "DELETE FROM media WHERE domain = 'no_crawler' and url_path = ?"
                await cursor.execute(delete_query, (url_path,))

    async def insert_incompleted(self, domain: str, media_item: MediaItem) -> None:
        sql = """
        INSERT INTO media (
            domain, url_path, referer, album_id,
            download_path, download_filename,
            original_filename, completed, created_at
        )
        VALUES (
            :domain, :url_path, :referer, :album_id,
            :download_path, :download_filename,
            :original_filename, :completed, CURRENT_TIMESTAMP
        )
        ON CONFLICT(domain, url_path, original_filename)
        DO UPDATE SET
            download_filename = COALESCE(
                NULLIF(:download_filename, ''),
                media.download_filename
            );
        """
        async with self.db.writer() as db_conn, contextlib.aclosing(await db_conn.cursor()) as cursor:
            await self._update_no_crawler(media_item)
            await cursor.execute(
                sql,
                {
                    "domain": domain,
                    "url_path": media_item.db_path,
                    "referer": str(media_item.referer),
                    "album_id": media_item.album_id,
                    "download_path": str(media_item.download_folder),
                    "download_filename": media_item.download_filename,
                    "original_filename": media_item.original_filename,
                    "completed": 0,
                },
            )
            await db_conn.commit()

    async def mark_complete(self, domain: str, media_item: MediaItem) -> None:
        query = "UPDATE media SET completed = 1, completed_at = CURRENT_TIMESTAMP WHERE domain = ? and url_path = ?"
        async with self.db.writer() as db_conn:
            await db_conn.execute_and_close(query, (domain, media_item.db_path))
            await db_conn.commit()

    async def add_filesize(self, item: MediaItem) -> None:
        assert item.size is not None
        query = """UPDATE media SET file_size=? WHERE domain = ? and url_path = ?"""
        async with self.db.writer() as db_conn:
            await db_conn.execute_and_close(query, (item.size, item.domain, item.db_path))
            await db_conn.commit()

    async def add_duration(self, domain: str, media_item: MediaItem) -> None:
        query = "UPDATE media SET duration=? WHERE domain = ? and url_path = ?"
        async with self.db.writer() as db_conn:
            await db_conn.execute_and_close(query, (media_item.duration, domain, media_item.db_path))
            await db_conn.commit()

    async def get_duration(self, domain: str, media_item: MediaItem) -> float | None:
        if media_item.is_segment:
            return None

        url_path = media_item.db_path
        query = "SELECT duration FROM media WHERE domain = ? and url_path = ? LIMIT 1"
        async with self.db.reader() as db_conn:
            if row := await db_conn.execute_fetchone(query, (domain, url_path)):
                return row["duration"]

    async def add_download_filename(self, domain: str, media_item: MediaItem) -> None:
        url_path = media_item.db_path
        query = "UPDATE media SET download_filename=? WHERE domain = ? and url_path = ? and download_filename = ''"
        async with self.db.writer() as db_conn:
            await db_conn.execute_and_close(query, (media_item.download_filename, domain, url_path))
            await db_conn.commit()

    async def check_filename_exists(self, filename: str) -> bool:
        query = "SELECT 1 FROM media WHERE download_filename = ? LIMIT 1"
        async with self.db.reader() as db_conn:
            row = await db_conn.execute_fetchone(query, (filename,))
            return row is not None

    async def get_downloaded_filename(self, domain: str, media_item: MediaItem) -> str | None:
        """Returns the downloaded filename from the database."""

        if media_item.is_segment:
            return media_item.filename

        url_path = media_item.db_path
        query = "SELECT download_filename FROM media WHERE domain = ? and url_path = ? LIMIT 1"
        async with self.db.reader() as db_conn:
            if row := await db_conn.execute_fetchone(query, (domain, url_path)):
                return row["download_filename"]


async def apply_fixes(db_conn: aiosqlite.Connection) -> None:
    cursor = await db_conn.execute("PRAGMA busy_timeout = 100;")
    await (await cursor.execute("PRAGMA locking_mode = EXCLUSIVE;")).aclose()
    await _fix_domains(db_conn)
    await _fix_referers(db_conn)
    await _custom_fixes(db_conn)


async def _fix_domains(db_conn: aiosqlite.Connection) -> None:
    version = await user_version.get(db_conn)
    if user_version.Marker.DOMAINS_FIXED in version:
        return

    with _timed_update("old database domains"):
        updates = "\n".join(
            f"UPDATE OR REPLACE media SET domain = '{current}' WHERE domain = '{old}';"  # noqa: S608
            for current, old in [
                ("bunkr", "bunkrr"),
                ("goonbox", "sharex"),
                ("turbovid", "saint"),
                ("nudostar.tv", "nudostartv"),
                ("goonbox", "jpg5.su"),
            ]
        )
        await (await db_conn.executescript(updates)).aclose()
        await db_conn.commit()
        new_user_version = version | user_version.Marker.DOMAINS_FIXED
        await user_version.update(db_conn, new_user_version)


def try_wrap[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    def call(*args: Any, **kwargs: Any) -> T:
        try:
            return fn(*args, **kwargs)
        except Exception:
            name = getattr(fn, "__name__", "database function")
            logger.exception(f"{name} failed")
            raise

    return call


async def _fix_referers(db_conn: aiosqlite.Connection) -> None:
    from cyberdrop_dl.crawlers import Registry

    version = await user_version.get(db_conn)
    if user_version.Marker.REFERERS_FIXED_AT_10_15_4 in version:
        return

    updates = ""
    with _timed_update("old database referers"):
        for crawler, fix in Registry.db_referer_fixes():
            fix = fix or _generic_fix_referer(crawler)
            fn_name = f"FIX_{crawler.DOMAIN.upper()}_REFERER"
            await db_conn.create_function(fn_name, 1, try_wrap(fix), deterministic=True)
            updates += f"UPDATE OR REPLACE media SET referer = {fn_name}(referer) WHERE domain = '{crawler.DOMAIN}';"  # noqa: S608

        await (await db_conn.executescript(updates)).aclose()
        await db_conn.commit()
        new_user_version = version | user_version.Marker.REFERERS_FIXED_AT_10_15_4
        await user_version.update(db_conn, new_user_version)


async def _custom_fixes(db_conn: aiosqlite.Connection) -> None:
    from cyberdrop_dl.crawlers import Registry

    custom_fixes = Registry.db_custom_fixes()
    if not custom_fixes:
        return

    version = await user_version.get(db_conn)
    if user_version.Marker.CUSTOM_FIXES_AT_10_15_4 in version:
        return

    with _timed_update("custom database fixes"):
        for crawler, fix in custom_fixes:
            assert isinstance(fix, FunctionLikeCallable2)
            logger.info("Applying '%s' fix (%s)", crawler.DOMAIN, fix.__name__)
            await fix(db_conn)

        new_user_version = version | user_version.Marker.CUSTOM_FIXES_AT_10_15_4
        await user_version.update(db_conn, new_user_version)


@contextlib.contextmanager
def _timed_update(name: str) -> Generator[None]:
    start = time.monotonic()
    logger.info(f"Updating {name}")
    try:
        yield
    finally:
        took = time.monotonic() - start
        logger.info(f"Finished update of {name}. Took: {took:0.2f} seconds")


def _generic_fix_referer(crawler: type[Crawler]) -> Callable[[str], str]:
    def fix_db_referer(referer: str) -> str:
        url = crawler.parse_url(referer, trim=False)
        return str(crawler.transform_url(url))

    fix_db_referer.__name__ = f"fix_{crawler.DOMAIN}_referer"
    return fix_db_referer
