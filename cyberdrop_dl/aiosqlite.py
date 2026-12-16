from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiosqlite import Connection, Row, __version__, connect  # pyright: ignore[reportImplicitRelativeImport, reportAttributeAccessIssue, reportUnknownVariableType]
    from aiosqlite._typedefs import Parameters  # pyright: ignore[reportMissingImports]

else:
    try:
        # Wheel
        from cyberdrop_dl._aiosqlite import Connection, Row, __version__, connect  # pyright: ignore[reportMissingImports]
        from cyberdrop_dl._aiosqlite._typedefs import Parameters
    except ImportError:
        # Local install by UV
        from aiosqlite import Connection, Row, __version__, connect  # pyright: ignore[reportImplicitRelativeImport, reportAttributeAccessIssue, reportUnknownVariableType]

        if not __version__.endswith(".cdl"):
            raise
        from aiosqlite._typedefs import Parameters  # pyright: ignore[reportMissingImports]


__all__ = ["Connection", "Parameters", "Row", "__version__", "connect"]
