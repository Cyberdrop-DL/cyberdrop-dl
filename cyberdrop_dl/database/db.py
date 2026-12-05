from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from typing import TYPE_CHECKING, Self

from cyberdrop_dl import aio
from cyberdrop_dl.database import user_version
from cyberdrop_dl.database.hash import HashTable
from cyberdrop_dl.database.history import HistoryTable
from cyberdrop_dl.database.pool import PoolManager
from cyberdrop_dl.database.schema import SchemaTable, get_schema
from cyberdrop_dl.signature import dataclass_repr

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from cyberdrop_dl.database.conn import DBConnection


SQLITE_VERSION_WITH_STRICT_TABLES = (3, 37, 0)
logger = logging.getLogger(__name__)


@dataclass_repr("path", "ignore_history", "has_backup")
class Database:
    def __init__(
        self,
        path: Path,
        ignore_history: bool = False,  # noqa: FBT001, FBT002
        *,
        _auto_transfer: bool = True,
    ) -> None:
        self.path: Path = path
        self._in_use: bool = False
        self._pool_mgr: PoolManager = PoolManager(path)
        self._auto_transfer: bool = _auto_transfer
        self.ignore_history: bool = ignore_history
        self.history: HistoryTable = HistoryTable(self._pool_mgr, ignore_history)
        self.hash: HashTable = HashTable(self._pool_mgr, ignore_history)
        self.schema: SchemaTable = SchemaTable(self._pool_mgr, ignore_history)
        self.schema.log_updates = self._auto_transfer
        self.has_backup: bool = False
        self.is_new: bool

    @property
    def conn(self) -> DBConnection:
        return self._pool_mgr.get_writer()

    async def _create_tables(self) -> None:
        await self.schema.create()
        if self.has_backup or self.is_new:
            await self.schema.update()
            await user_version.aupdate(self.conn, user_version.UP_TO_DATE)

        self.schema.info = await asyncio.to_thread(get_schema, self.path)
        if not self.is_new:
            self.schema.check_version()

        await self.history.create()
        await self.hash.create()

    async def create_tables(self) -> None:
        try:
            await self._create_tables()
        except Exception:
            await self.conn.aclose()
            if self.is_new:
                try:
                    await aio.unlink(self.path, missing_ok=True)
                except OSError:
                    pass
            raise

        if self.is_new or self.schema.info.up_to_date:
            return

        if not self.has_backup:
            from cyberdrop_dl.database.backup import live_backup

            await asyncio.to_thread(live_backup, self.path, self.schema.info.version)
            self.has_backup = True

        await self.history.apply_updates()
        await self.schema.update()

    async def _transfer(self) -> None:
        if not self._auto_transfer:
            return

        self.schema.info = await asyncio.to_thread(get_schema, self.path)
        self.schema.log_updates = True
        self.schema.info.log()

        if sqlite3.sqlite_version_info < SQLITE_VERSION_WITH_STRICT_TABLES:
            logger.warning(
                "SQLite version %s or higher will be required v11 (current: %s)",
                SQLITE_VERSION_WITH_STRICT_TABLES,
                sqlite3.sqlite_version_info,
            )

        if self.is_new:
            return

        from cyberdrop_dl.database.transfer import live_transfer

        self.has_backup = await asyncio.to_thread(live_transfer, self.path, self.schema.info.version)

    @classmethod
    @contextlib.asynccontextmanager
    async def connect_w_no_pool(cls, path: Path) -> AsyncGenerator[Self]:
        "Connect to db with a single connection for simple operations"
        self = cls(path)
        self.is_new = not await aio.get_size(self.path)
        async with self._pool_mgr.connect_writer():
            try:
                self._in_use = True
                yield self
            finally:
                self._in_use = False

    async def __aenter__(self) -> Self:
        if self._in_use:
            raise RuntimeError("Database context was already entered by another task")

        self._in_use = True
        self.is_new = not await aio.get_size(self.path)
        await self._transfer()
        self._pool_mgr.connect_writer()
        await self._pool_mgr.get_writer().__aenter__()
        await self.create_tables()
        await self._pool_mgr.init_pool()
        return self

    async def __aexit__(self, *_) -> None:
        assert self._in_use
        await self._pool_mgr.aclose()
        self._in_use = False
