from __future__ import annotations

from aiosqlite import Connection, Row, __version__, connect

if not __version__.endswith(".cdl"):
    raise ImportError(f"did not find a vendored 'aiosqlite' version: {__version__}")

from aiosqlite._typedefs import Parameters

__all__ = ["Connection", "Parameters", "Row", "__version__", "connect"]
