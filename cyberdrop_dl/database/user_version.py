"Flags to check migrations applied to the database"

from __future__ import annotations

import contextlib
import enum
from typing import TYPE_CHECKING

from cyberdrop_dl.database import make_conn_aware

if TYPE_CHECKING:
    import sqlite3


class Marker(enum.IntFlag):
    BRAND_NEW = 0
    DOMAINS_FIXED = 1
    FILES_TRANSFER_COMPLETED = 2
    REFERERS_FIXED_AT_10_15_4 = 4
    CUSTOM_FIXES_AT_10_15_4 = 8


UP_TO_DATE = (
    Marker.BRAND_NEW
    | Marker.DOMAINS_FIXED
    | Marker.FILES_TRANSFER_COMPLETED
    | Marker.REFERERS_FIXED_AT_10_15_4
    | Marker.CUSTOM_FIXES_AT_10_15_4
)


@make_conn_aware
def get(conn: sqlite3.Connection) -> Marker:
    with contextlib.closing(conn.execute("PRAGMA user_version;")) as cursor:
        return Marker(cursor.fetchone()[0])


@make_conn_aware
def update(conn: sqlite3.Connection, new_version: Marker) -> None:
    value = int(Marker(new_version))
    conn.execute(f"PRAGMA user_version = {value} ;").close()
