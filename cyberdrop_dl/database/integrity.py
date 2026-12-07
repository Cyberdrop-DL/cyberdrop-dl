import contextlib
import itertools
import logging
import sqlite3

from cyberdrop_dl.database import make_conn_aware

logger = logging.getLogger(__name__)


def ok() -> None:
    logger.info("ok", extra={"color": "green"})


@make_conn_aware
def get_foreign_keys_violations(conn: sqlite3.Connection) -> dict[str, set[int]]:
    grouped: dict[str, set[int]] = {}
    with contextlib.closing(conn.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        cursor.execute("PRAGMA foreign_key_check")
        while rows := cursor.fetchmany(1_000):
            for v in rows:
                grouped.setdefault(v["table"], set()).add(v["rowid"])

    return grouped


@make_conn_aware
def check_foreign_keys(conn: sqlite3.Connection) -> None:
    logger.info("Running foreign_key_check")
    violations = get_foreign_keys_violations(conn)
    if not violations:
        ok()
        return

    total = sum(map(len, violations.values()))
    logger.error("Found %s 'FOREIGN_KEY' violations: \n%s", f"{total:,}", violations)
    delete_foreign_keys_violations(conn, violations)


@make_conn_aware
def delete_foreign_keys_violations(conn: sqlite3.Connection, violations: dict[str, set[int]]) -> None:
    with contextlib.closing(conn.cursor()) as cursor:
        for table, row_ids in violations.items():
            for batch in itertools.batched(row_ids, 900):
                placeholders = ",".join("?" for _ in batch)
                sql = f'DELETE FROM "{table}" WHERE rowid IN ({placeholders})'  # noqa: S608
                cursor.execute(sql, batch)

        conn.commit()


@make_conn_aware
def quick_check(conn: sqlite3.Connection) -> None:
    logger.info("Running quick_check")
    with contextlib.closing(conn.cursor()) as cursor:
        cursor.execute("PRAGMA quick_check")
        while rows := cursor.fetchmany(1_000):
            for v in rows:
                if v[0] == "ok" and len(rows) == 1:
                    ok()
                    return
                logger.error(v[0])


if __name__ == "__main__":
    import sys
    from pathlib import Path

    from cyberdrop_dl import tracebacks
    from cyberdrop_dl.database.conn import stdlib_connect
    from cyberdrop_dl.logs import setup_console_logging

    tracebacks.install_exception_hook()

    path = Path(sys.argv[1])
    if not path.exists():
        raise FileNotFoundError(None, path)
    with setup_console_logging(), contextlib.closing(stdlib_connect(path)) as conn:
        check_foreign_keys(conn)
        quick_check(conn)
