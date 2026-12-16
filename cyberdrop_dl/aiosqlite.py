from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiosqlite import Connection, Row, __version__, connect
    from aiosqlite._typedefs import Parameters

else:
    try:
        from cyberdrop_dl._aiosqlite import Connection, Row, __version__, connect  # pyright: ignore[reportMissingImports]
        from cyberdrop_dl._aiosqlite._typedefs import Parameters
    except ImportError:
        from aiosqlite import Connection, Row, __version__, connect

        if not __version__.endswith(".cdl"):
            raise

        from aiosqlite._typedefs import Parameters


__all__ = ["Connection", "Parameters", "Row", "__version__", "connect"]
