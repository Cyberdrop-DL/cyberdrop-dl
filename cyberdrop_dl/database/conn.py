from __future__ import annotations

import contextlib
import logging
import sqlite3
from typing import TYPE_CHECKING

from cyberdrop_dl import aiosqlite, env
from cyberdrop_dl.signature import dataclass_repr

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cyberdrop_dl.aiosqlite._typedefs import Parameters


logger = logging.getLogger(__name__)


@dataclass_repr("name", "_thread")
class DBConnection(aiosqlite.Connection):
    """A connection that autocloses throwaway cursors on the worker thread call

    It also fixes some typing issues"""

    def __init__(
        self, connector: Callable[[], sqlite3.Connection], iter_chunk_size: int = 64, *, name: str | None = None
    ) -> None:
        super().__init__(connector, iter_chunk_size)
        self._name: str | None = name
        if name:
            self._thread._name = name  # pyright: ignore[reportAttributeAccessIssue]

    @property
    def name(self) -> str | None:
        return self._name

    async def execute_and_close(self, sql: str, parameters: Parameters | None = None) -> sqlite3.Cursor:
        if parameters is None:
            parameters = ()
        return await self._execute(self._execute_and_close, sql, parameters)

    def _execute_and_close(self, sql: str, parameters: Parameters) -> sqlite3.Cursor:
        with contextlib.closing(self._conn.execute(sql, parameters)) as cursor:
            return cursor


def _log_query(query: str, name: str | None = None) -> None:
    query = query.strip()
    if query.count("\n") > 1:
        query = "\n" + query

    name = f"[{name}]" if name else ""
    logger.debug("[SQL]%s executing: %s", name, query)


def stdlib_connect(path: Path, name: str | None = None) -> sqlite3.Connection:
    db_conn = sqlite3.connect(path, timeout=20)
    db_conn.row_factory = sqlite3.Row
    if env.DEBUG_MODE:
        db_conn.set_trace_callback(lambda query: _log_query(query, name))
    return db_conn


def connect(path: Path, name: str | None = None) -> DBConnection:
    return DBConnection(lambda: stdlib_connect(path, name), name=name)
