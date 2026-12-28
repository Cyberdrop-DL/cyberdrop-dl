from __future__ import annotations

import importlib.metadata

TYPE_CHECKING = False

if TYPE_CHECKING:
    from collections.abc import Iterable


def _version_or_none(pkg: str) -> str | None:
    try:
        return importlib.metadata.version(pkg)
    except importlib.metadata.PackageNotFoundError:
        return None


def distribution() -> importlib.metadata.Distribution:
    # TODO: drop this function on v11
    return _distribution


def dependencies() -> Iterable[tuple[str, str | None]]:
    import re

    for req in _distribution.requires or ():
        m = re.match(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?", req)
        assert m is not None
        pkg = m.group(0)
        version = _version_or_none(pkg)
        yield pkg, version


__dist_name__ = __app_name__ = "cyberdrop-dl"
_distribution = importlib.metadata.distribution(__dist_name__)
__version__ = _distribution.version
__version_patched__ = _version_or_none("cyberdrop-dl-patched")
__repo_url__ = "https://github.com/Cyberdrop-DL/cyberdrop-dl"
__changelog_url__ = "https://raw.githubusercontent.com/Cyberdrop-DL/cyberdrop-dl/refs/heads/main/CHANGELOG.md"
