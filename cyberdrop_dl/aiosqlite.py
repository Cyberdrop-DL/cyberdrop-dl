from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiosqlite import Connection, Row, __version__, connect

else:
    try:
        # Wheel
        from cyberdrop_dl._aiosqlite import Connection, Row, __version__, connect
    except ImportError:
        # Local install by UV
        from aiosqlite import Connection, Row, __version__, connect

        if not __version__.endswith(".cdl"):
            raise


__all__ = ["Connection", "Row", "__version__", "connect"]
