from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING, final

from cyberdrop_dl import aiosqlite, env

if TYPE_CHECKING:
    from pathlib import Path


logger = logging.getLogger(__name__)


@final
class DBConnection(aiosqlite.Connection): ...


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
    return DBConnection(lambda: stdlib_connect(path, name), iter_chunk_size=64, thread_name=name)
