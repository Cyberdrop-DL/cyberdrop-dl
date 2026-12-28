from __future__ import annotations

from typing import NamedTuple, Self, final


@final
class SemVer(NamedTuple):
    major: int
    minor: int = 0
    patch: int = 0

    @classmethod
    def parse(cls, string: str) -> Self:
        parts = string.split(".")
        if not parts or len(parts) > 3:
            raise ValueError(f"Invalid semver version string {string}")
        return cls(*map(int, parts))

    def __str__(self) -> str:
        return ".".join(map(str, self))


def look_like_semver(version: str) -> bool:
    return version.count(".") in {2, 3}


def is_stable_release(version: str) -> bool:
    return look_like_semver(version) and version.replace("post", "").replace(".", "").isdecimal()


def is_dev_release(version: str) -> bool:
    return not is_stable_release(version)
