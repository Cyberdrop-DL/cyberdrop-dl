from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Final
from unittest.mock import patch

import aiosqlite
import pytest

from cyberdrop_dl import aio, context, scrape_mapper
from cyberdrop_dl.config import Config
from cyberdrop_dl.crawlers.crawler import _prepare_download_path
from cyberdrop_dl.database import common, make_conn_aware, schema
from cyberdrop_dl.database.backup import _delete_journal_if_empty, create_db_path_w_timestamp, merge_journal_files
from cyberdrop_dl.database.conn import connect
from cyberdrop_dl.database.db import Database
from cyberdrop_dl.database.schema import Version
from cyberdrop_dl.exceptions import DatabaseError
from cyberdrop_dl.scrape_source import _create_item_from_row
from cyberdrop_dl.url_objects import AbsoluteHttpURL, RetryInfo, ScrapeItem
from cyberdrop_dl.utils.urls import parse_http_url

if TYPE_CHECKING:
    from collections.abc import Generator

_MOCK_ROW = {
    "referer": "https://drive.google.com/file/d/1F0YBsnQRvrMbK0p9UlnyLu88kqQ0j_F6/edit",
    "download_path": "/cdl/downloads",
    "completed_at": None,
    "created_at": None,
}


@pytest.fixture
def item() -> ScrapeItem:
    return ScrapeItem(url=AbsoluteHttpURL("https://drive.google.com"))


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://megacloud.blog/embed-2/v3/e-1/TZb4gRkOQ642?k=1&autoPlay=1&oa=0&asi=1",
            "/embed-2/v3/e-1/TZb4gRkOQ642",
        ),
        (
            "https://www.mediafire.com/file/ctppmpm7giofsgv/ADOFAI.vpk",
            "ctppmpm7giofsgv",
        ),
        (
            "https://mega.nz/#!Ue5VRSIQ!kC2E4a4JwfWWCWYNJovGFHlbz8F",
            "/#!Ue5VRSIQ!kC2E4a4JwfWWCWYNJovGFHlbz8F",
        ),
        (
            "https://mega.nz/folder/oZZxyBrY#oU4jASLPpJVvqGHJIMRcgQ/file/IYZABDGY",
            "/folder/oZZxyBrY#oU4jASLPpJVvqGHJIMRcgQ/file/IYZABDGY",
        ),
        (
            "https://c.bunkr-cache.se/HwdRnHMUiWOQevCg/1df93418-5063-4e1b-851e-9470cb8fc5c6.mp4",
            "/1df93418-5063-4e1b-851e-9470cb8fc5c6.mp4",
        ),
        (
            "https://e-hentai.network/h/1bb8b499a5a1a21f9e25e2c42513f310c20e83a9-115314-1280-720-wbp/keystamp=1763995200-3f6832af21;fileindex=169742365;xres=1280/1_2.webp",
            "/h/1bb8b499a5a1a21f9e25e2c42513f310c20e83a9-115314-1280-720-wbp",
        ),
        (
            "https://app.koofr.net/content/links/0a00467b-2901-4213-8d71-44fad80de82d/files/get/Cyberdrop-DL.v8.4.0.zip?path=/Cyberdrop-DL.v8.4.0.zip",
            "/content/links/0a00467b-2901-4213-8d71-44fad80de82d/files/get/Cyberdrop-DL.v8.4.0.zip?path=/Cyberdrop-DL.v8.4.0.zip",
        ),
        (
            "https://transfer.it/cs/g?x=yhWbjogXxRLL&n=qgxVBD5D&fn=start_linux.sh",
            "/cs/g?x=yhWbjogXxRLL&n=qgxVBD5D&fn=start_linux.sh",
        ),
    ],
)
def test_create_db_path(url: str, expected: str) -> None:
    crawlers = scrape_mapper.get_crawlers_mapping()
    url_ = parse_http_url(url)
    crawler = scrape_mapper._best_match(crawlers, url_.host)
    assert crawler
    path = crawler.__db_path__(url_)
    assert path == expected


class TestGetDownloadPath:
    @staticmethod
    def dl_path(item: ScrapeItem) -> Path:
        return _prepare_download_path(item, "cyberdrop", Config())

    def test_loose_file(self, item: ScrapeItem) -> None:
        assert not item.folders
        assert not item.part_of_album
        assert item.path == Path()
        assert self.dl_path(item) == Path("downloads/Loose Files (cyberdrop)")

    def test_loose_file_with_parent(self, item: ScrapeItem) -> None:
        item.append_folders("a/sub/folder")
        assert self.dl_path(item) == Path("downloads/a-sub-folder/Loose Files (cyberdrop)")

    def test_album_file(self, item: ScrapeItem) -> None:
        item.append_folders("a/sub/folder")
        item.part_of_album = True
        assert self.dl_path(item) == Path("downloads/a-sub-folder")

    def test_retry_path(self, item: ScrapeItem) -> None:
        item.append_folders("a/sub/folder")
        item.part_of_album = True
        item.retry_info = retry = RetryInfo(
            domain="example",
            url_path="",
            download_path=Path("/other_path/Loose Files (example)"),
            download_filename="test_file",
            referer=AbsoluteHttpURL("https://example.com"),
        )
        assert self.dl_path(item) == Path("downloads/a-sub-folder")

        with context.enter(context.USE_RETRY_PATH, True):
            assert self.dl_path(item) == retry.download_path

    def test_loose_files_no_include_domain(self, item: ScrapeItem) -> None:
        item.append_folders("a/sub/folder")
        config = Config()
        config.subfolders.include.domain = False
        path = _prepare_download_path(item, "cyberdrop", config)
        assert path == Path("downloads/a-sub-folder/Loose Files")


async def test_database_creation(tmp_cwd: Path) -> None:
    db_file = tmp_cwd / "test_db.db"
    db = Database(db_file)
    async with db:
        pass

    assert db.is_new
    size = await aio.get_size(db_file)
    assert size
    assert db.schema.info.up_to_date


async def test_automatic_database_transfer_creates_backup(tmp_cwd: Path) -> None:
    db_file = tmp_cwd / "test_db.db"
    with contextlib.closing(sqlite3.connect(db_file)) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE media (
                domain TEXT,
                url_path TEXT,
                referer TEXT,
                album_id TEXT,
                download_path TEXT,
                download_filename TEXT,
                original_filename TEXT,
                completed INTEGER NOT NULL,
                created_at TIMESTAMP,
                completed_at TIMESTAMP,
                PRIMARY KEY (domain, url_path, original_filename)
            );
            CREATE TABLE temp (value TEXT);
            INSERT INTO media (
                domain, url_path, referer, download_path, download_filename,
                original_filename, completed, created_at
            ) VALUES (
                'example', '/file', 'https://example.com',
                '/downloads', 'file.bin', 'original.bin', 1,
                '2026-01-02 03:04:05'
            );
            INSERT INTO temp VALUES ('legacy');
            """
        )

    async with Database(db_file):
        pass

    async with aio.closing(await connect(db_file)) as conn:
        files = await conn.execute_fetchall("SELECT * FROM files")
        cursor = await conn.execute("SELECT name FROM sqlite_master WHERE name = 'temp'")
        temp = await cursor.fetchone()

    assert len(files) == 1
    assert files[0]["folder"] == "/downloads"
    assert files[0]["download_filename"] == "file.bin"
    assert files[0]["original_filename"] == "original.bin"
    assert temp is None

    backups = await aio.list_glob(tmp_cwd, "test_db_5.3.31_*.backup.db")
    assert len(backups) == 1


async def test_pre_allocation(tmp_cwd: Path) -> None:
    db_file = tmp_cwd / "test_db.db"
    async with aio.closing(await connect(db_file)) as db:
        size = await aio.get_size(db_file)
        assert size == 0

    async with aio.closing(await connect(db_file)) as db:
        await common.pre_allocate_250mb(db)

    size = await aio.get_size(db_file)
    assert size
    assert size >= 250e6


async def test_database_version_check(tmp_cwd: Path) -> None:
    db_file = tmp_cwd / "test_db.db"
    db_file.touch()
    async with Database.connect_w_no_pool(db_file) as db:
        await db.create_tables()
        assert db.is_new
        await db.conn.execute("DROP TABLE 'schema_version'")
        await db.conn.commit()

    async with Database.connect_w_no_pool(db_file) as db:
        assert not db.is_new
        assert not db.schema.info.up_to_date
        await db.schema.create()
        assert db.schema.info.version is None
        assert (await asyncio.to_thread(schema.get_schema, db.path)).version is None
        version = schema.Version(8, 8, 8)
        await db.schema.update(version)
        assert not db.schema.info.up_to_date
        assert (await asyncio.to_thread(schema.get_schema, db.path)).version == version
        assert db.schema.info.version == version
        with pytest.raises(DatabaseError):
            db.schema.check_version()


async def test_db_schema_dump(tmp_cwd: Path) -> None:
    db_file = tmp_cwd / "test_db.db"

    async with Database(db_file) as db:
        current_schema = await schema.dump(db.conn)

    assert current_schema == schema.V9_15_0


def test_create_item_from_row() -> None:
    referer, domain, url_path, download_path, download_filename = (
        "https://example.com/a/b/c/",
        "example.com",
        "/a/b/c",
        "/home/user/downloads",
        "movie.mp4",
    )

    item = _create_item_from_row(locals())
    assert item.url.human_repr() == referer
    assert item.part_of_album is True
    info = item.retry_info
    assert info
    assert info.domain == domain
    assert info.url_path == url_path
    assert info.download_path == Path(download_path)
    assert info.download_filename == download_filename


@contextlib.contextmanager
def create_test_stdlib_db(db_path: Path, *, WAL: bool = True) -> Generator[sqlite3.Connection]:  # noqa: N803
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        if WAL:
            conn.execute("PRAGMA journal_mode=WAL").close()
        conn.execute("CREATE TABLE test (value TEXT)").close()
        conn.commit()
        yield conn


def test_merge_journal_files_merges_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"

    with create_test_stdlib_db(db_path) as conn:
        conn.execute("INSERT INTO test VALUES ('test')").close()
        conn.commit()

        assert Path(f"{db_path}-wal").exists()

    merge_journal_files(db_path)
    assert not Path(f"{db_path}-wal").exists()

    with contextlib.closing(sqlite3.connect(db_path)) as check:
        assert check.execute("SELECT value FROM test").fetchone() == ("test",)


def test_merge_journal_files_without_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"

    with create_test_stdlib_db(db_path, WAL=False) as conn:
        conn.execute("INSERT INTO test VALUES ('test')").close()
        conn.commit()

        assert not Path(f"{db_path}-wal").exists()

    merge_journal_files(db_path)
    assert db_path.exists()


def test_merge_journal_files_with_active_reader(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"

    with create_test_stdlib_db(db_path) as writer, contextlib.closing(sqlite3.connect(db_path)) as reader:
        writer.execute("INSERT INTO test VALUES ('test')")
        writer.commit()

        assert reader.execute("SELECT * FROM test").fetchall() == [("test",)]

        with pytest.raises(RuntimeError, match="Unable to merge WAL files"):
            merge_journal_files(db_path)


def test_merge_journal_files_removes_empty_journal_files(tmp_path: Path):
    db_path = tmp_path / "test.db"

    with create_test_stdlib_db(db_path):
        ...

    journal_path = Path(f"{db_path}-wal")
    journal_path.touch()

    merge_journal_files(db_path)

    assert not journal_path.exists()


def test_delete_journal_if_empty_does_not_delete_nonempty_journal(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"

    journal = Path(f"{db_path}-wal")
    journal.write_bytes(b"not empty")

    with pytest.raises(RuntimeError, match="Unable to merge WAL files"):
        _delete_journal_if_empty(db_path, journal)

    assert journal.exists()


class TestMakeAware:
    def test_sync_connection(self) -> None:
        def fn(conn: sqlite3.Connection, value: int) -> int:
            return conn.execute("SELECT ?", (value,)).fetchone()[0]

        aware = make_conn_aware(fn)

        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            result = aware(conn, 42)
            assert result == 42
            assert not hasattr(result, "__await__")

    async def test_async_connection(self) -> None:
        def fn(conn: sqlite3.Connection, value: int) -> int:
            return conn.execute("SELECT ?", (value,)).fetchone()[0]

        aware = make_conn_aware(fn)

        async with aiosqlite.connect(":memory:") as conn:
            result = aware(conn, 42)

            assert hasattr(result, "__await__")
            assert await result == 42

    def test_sync_connection_forwards_args_and_kwargs(self) -> None:
        def fn(
            _: sqlite3.Connection,
            a: int,
            b: int,
            *,
            multiplier: int = 1,
        ) -> int:
            return (a + b) * multiplier

        aware = make_conn_aware(fn)

        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            assert aware(conn, 2, 3, multiplier=4) == 20

    async def test_async_connection_forwards_args_and_kwargs(self) -> None:
        def fn(
            _: sqlite3.Connection,
            a: int,
            b: int,
            *,
            multiplier: int = 1,
        ) -> int:
            return (a + b) * multiplier

        aware = make_conn_aware(fn)

        async with aiosqlite.connect(":memory:") as conn:
            assert await aware(conn, 2, 3, multiplier=4) == 20

    def test_sync_connection_passes_original_connection(self):
        received: list[sqlite3.Connection] = []

        def fn(conn: sqlite3.Connection) -> sqlite3.Connection:
            received.append(conn)
            return conn

        aware = make_conn_aware(fn)

        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            assert aware(conn) is conn
            assert received == [conn]

    async def test_async_connection_passes_underlying_connection(self) -> None:
        received: list[sqlite3.Connection] = []

        def fn(conn: sqlite3.Connection) -> sqlite3.Connection:
            received.append(conn)
            return conn

        aware = make_conn_aware(fn)

        async with aiosqlite.connect(":memory:") as conn:
            result = await aware(conn)

            assert result is conn._conn
            assert received == [conn._conn]

    def test_sync_connection_propagates_exception(self) -> None:
        error = ValueError("test error")

        def fn(_: sqlite3.Connection) -> None:
            raise error

        aware = make_conn_aware(fn)

        with (
            contextlib.closing(sqlite3.connect(":memory:")) as conn,
            pytest.raises(ValueError, match="test error") as exc,
        ):
            aware(conn)

        assert exc.value is error

    async def test_async_connection_propagates_exception(self) -> None:
        error = ValueError("test error")

        def fn(_: sqlite3.Connection) -> None:
            raise error

        aware = make_conn_aware(fn)

        async with aiosqlite.connect(":memory:") as conn:
            with pytest.raises(ValueError, match="test error") as exc:
                await aware(conn)

            assert exc.value is error

    def test_sync_connection_calls_function_once(self) -> None:
        calls: list[sqlite3.Connection] = []

        def fn(conn: sqlite3.Connection) -> int:
            calls.append(conn)
            return 123

        aware = make_conn_aware(fn)

        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            assert aware(conn) == 123
            assert calls == [conn]

    async def test_async_connection_calls_function_once(self) -> None:
        calls: list[sqlite3.Connection] = []

        def fn(conn: sqlite3.Connection) -> int:
            calls.append(conn)
            return 123

        aware = make_conn_aware(fn)

        async with aiosqlite.connect(":memory:") as conn:
            assert await aware(conn) == 123
            assert calls == [conn._conn]


# ruff: noqa: S108
class TestCreateDbPathWithTimestamp:
    NOW: Final = dt.datetime(2025, 5, 10, 12, 30, 0)  # noqa: DTZ001
    source: Final = Path("/tmp/cyberdrop.db")

    def test_create_path_with_version(self) -> None:
        result = create_db_path_w_timestamp(self.source, Version(1, 2, 3), self.NOW)
        assert result == Path("/tmp/cyberdrop_1.2.3_2025-05-10 123000.db")

    def test_create_path_without_version(self) -> None:
        result = create_db_path_w_timestamp(self.source, now=self.NOW)
        assert result.name == "cyberdrop_UNKNOWN_VERSION_2025-05-10 123000.db"

    def test_create_path_without_timestamp(self) -> None:
        with patch("cyberdrop_dl.utils.dates.now", return_value=self.NOW):
            result = create_db_path_w_timestamp(self.source, Version(1, 2, 3))

        assert result == Path("/tmp/cyberdrop_1.2.3_2025-05-10 123000.db")

    def test_create_path_without_extension(self) -> None:
        source = Path("/tmp/cyberdrop")
        result = create_db_path_w_timestamp(source, Version(1, 2, 3), self.NOW)
        assert result.suffix == ".db"
        assert result == Path("/tmp/cyberdrop_1.2.3_2025-05-10 123000.db")

    def test_preserves_original_extension(self) -> None:
        source = Path("/tmp/cyberdrop.sqlite")
        result = create_db_path_w_timestamp(source, Version(1, 2, 3), self.NOW)
        assert result.suffix == source.suffix
        assert result == Path("/tmp/cyberdrop_1.2.3_2025-05-10 123000.sqlite")

    def test_preserves_parent_directory(self) -> None:
        source = Path("/some/directory/cyberdrop.db")
        result = create_db_path_w_timestamp(source, Version(1, 2, 3), self.NOW)
        assert result.parent == source.parent
