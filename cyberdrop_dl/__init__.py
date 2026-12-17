from __future__ import annotations

import importlib.metadata

TYPE_CHECKING = False

if TYPE_CHECKING:
    from collections.abc import Generator


def _version_or_none(pkg: str) -> str | None:
    try:
        return importlib.metadata.version(pkg)
    except importlib.metadata.PackageNotFoundError:
        return None


__dist_name__ = "cyberdrop-dl"
_dist = None
__repo_url__ = "https://github.com/Cyberdrop-DL/cyberdrop-dl"
__version__ = importlib.metadata.version(__dist_name__)
__version_patched__ = _version_or_none("cyberdrop-dl-patched")


def distribution() -> importlib.metadata.Distribution:
    global _dist  # noqa: PLW0603
    if _dist is None:
        _dist = importlib.metadata.distribution(__dist_name__)
    return _dist


def dependencies() -> Generator[tuple[str, str | None]]:
    import re

    for req in distribution().requires or []:
        m = re.match(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?", req)
        assert m is not None
        pkg = m.group(0)
        version = _version_or_none(pkg)
        yield pkg, version
