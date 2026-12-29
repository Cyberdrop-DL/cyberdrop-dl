# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "hatchling>=1.33.0",
# ]
# ///
import os
import posixpath
import subprocess
from typing import Any, TypedDict, cast, override

from hatchling.metadata.plugin.interface import MetadataHookInterface


def git_head(repo: os.PathLike[str] | str) -> str | None:
    try:
        return subprocess.run(
            ("git", "rev-parse", "HEAD"),
            capture_output=True,
            cwd=repo,
            timeout=0.5,
            text=True,
            check=True,
        ).stdout.strip()

    except Exception:  # noqa: BLE001
        pass
    return None


class Config(TypedDict, total=False):
    commit: str | None
    path: str
    urls: dict[str, str]


class GitCommitMetadataHook(MetadataHookInterface):
    PLUGIN_NAME: str = "custom"

    @override
    def update(self, metadata: dict[str, Any]) -> None:
        config = cast("Config", cast("object", self.config))
        urls = config.get("urls", {}).copy()
        repo = urls.get("Repository")
        if repo:
            commit = config.get("commit") or git_head(self.root)
            if commit:
                urls["Commit"] = posixpath.join(repo, "commit", commit)

        metadata["urls"] = urls
