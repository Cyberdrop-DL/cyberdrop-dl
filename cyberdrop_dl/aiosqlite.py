try:
    from cyberdrop_dl._aiosqlite import Connection, __version__, connect
except ImportError:
    from aiosqlite import Connection, __version__, connect

    if not __version__.endswith(".cdl"):
        raise


__all__ = ["Connection", "__version__", "connect"]
