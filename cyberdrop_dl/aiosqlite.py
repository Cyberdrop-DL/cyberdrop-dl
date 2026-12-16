from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiosqlite import Connection, Row, __version__, connect  # pyright: ignore[reportImplicitRelativeImport, reportAttributeAccessIssue, reportUnknownVariableType]
    from aiosqlite._typedefs import Parameters  # pyright: ignore[reportMissingImports]

else:
    try:
        # Local install by UV
        from aiosqlite import Connection, Row, __version__, connect  # pyright: ignore[reportImplicitRelativeImport, reportAttributeAccessIssue, reportUnknownVariableType]
        from aiosqlite._typedefs import Parameters  # pyright: ignore[reportMissingImports]
    except ImportError:
        # Wheel
        from cyberdrop_dl._aiosqlite import Connection, Row, __version__, connect  # pyright: ignore[reportMissingImports]
        from cyberdrop_dl._aiosqlite._typedefs import Parameters


__all__ = ["Connection", "Parameters", "Row", "__version__", "connect"]
