from pathlib import Path

import pytest
from multidict import CIMultiDict

from cyberdrop_dl import context
from cyberdrop_dl.config import Config
from cyberdrop_dl.exceptions import InvalidContentTypeError
from cyberdrop_dl.manager import Manager
from cyberdrop_dl.network.downloads import DownloadClient, _check_content_type, _is_utf8_file, resolve_download_dir
from cyberdrop_dl.network.headers import get_content_type


@pytest.mark.parametrize(
    "limit",
    [
        (5_000_000,),
        (500_000_000,),
    ],
)
def test_chunk_size_is_never_greater_that_speed_limit(manager: Manager, limit: int) -> None:
    max_expected = 1024 * 1024 * 10
    limit = manager.config.downloads.speed_limit
    assert limit == 0
    client = DownloadClient(manager)
    assert client.chunk_size != limit
    assert client.chunk_size == max_expected

    manager.config.downloads.speed_limit = limit
    client = DownloadClient(manager)
    assert client.chunk_size == min(limit or max_expected, max_expected)


def test_get_content_type() -> None:
    def get(value: str) -> str:
        content_type = get_content_type(CIMultiDict({"content-type": value}))
        assert content_type
        return content_type

    assert get("text/vnd.trolltech.linguist") == "video/MP2T"
    assert get("text/HTML") == "text/HTML"
    assert get("application/json") == "application/json"


def test_check_content_type() -> None:
    _check_content_type("text/html", ".txt")

    with pytest.raises(InvalidContentTypeError, match="Received 'text/html', was expecting binary payload"):
        _check_content_type("text/html", ".mp4")


def test_get_content_type_missing_headers() -> None:
    assert get_content_type({}) is None


class TestResolveDownloadDir:
    @pytest.fixture
    @staticmethod
    def config(tmp_path: Path) -> Config:
        download_folder = tmp_path / "downloads"
        return Config(download_folder=download_folder)

    def test_returns_download_folder_when_subfolders_enabled(self, config: Config) -> None:
        download_folder = config.download_folder / "folder1" / "folder2"
        config.subfolders.create = True
        result = resolve_download_dir(download_folder, config)
        assert result == download_folder

    def test_keeps_only_first_subfolder(self, config: Config) -> None:
        download_folder = config.download_folder / "folder1" / "folder2" / "folder3"
        config.subfolders.create = False
        result = resolve_download_dir(download_folder, config)
        assert result == config.download_folder / "folder1"

    def test_returns_download_root_when_no_subfolders(self, config: Config) -> None:
        download_folder = config.download_folder
        result = resolve_download_dir(download_folder, config)
        assert result == config.download_folder

    def test_returns_download_folder_when_retry_path_enabled(self, config: Config) -> None:
        download_folder = Path("/not_relative/to/download/dir")

        with context.enter(context.USE_RETRY_PATH, True):
            result = resolve_download_dir(download_folder, config)

        assert result == download_folder

    def test_returns_download_folder_when_subfolders_create_is_enabled(self, config: Config) -> None:
        download_folder = Path("/not_relative/to/download/dir")
        result = resolve_download_dir(download_folder, config)
        assert result == download_folder

    def test_raises_error_on_non_relative_path_if_subfolder_create_is_false(self, config: Config) -> None:
        download_folder = Path("/not_relative/to/download/dir")
        config.subfolders.create = False
        with pytest.raises(ValueError, match="is not in the subpath of"):
            resolve_download_dir(download_folder, config)


# ruff: noqa: UP012
class TestIsUtf8File:
    @pytest.mark.parametrize(
        "content",
        [
            b"",
            b"Hello, world!",
            "Hello, 世界!".encode("utf-8"),
            "Café".encode("utf-8"),
            "😀".encode("utf-8"),
            "Line 1\nLine 2\r\n".encode("utf-8"),
            b"\x00\x01\x02",
        ],
    )
    def test_valid_utf8_files(self, tmp_path: Path, content: bytes) -> None:
        file = tmp_path / "valid.txt"
        file.write_bytes(content)
        assert _is_utf8_file(file) is True

    @pytest.mark.parametrize(
        "content",
        [
            b"\xff",
            b"\xfe",
            b"\x80",
            b"\xc0\xaf",
            b"\xed\xa0\x80",
            b"\xf4\x90\x80\x80",
            b"\xe2\x82",
            b"\xf0\x9f\x98",
            b"Hello \xff world",
        ],
    )
    def test_invalid_utf8_files(self, tmp_path: Path, content: bytes) -> None:
        file = tmp_path / "invalid.txt"
        file.write_bytes(content)
        assert _is_utf8_file(file) is False

    def test_multibyte_character_across_chunk_boundary(self, tmp_path: Path) -> None:
        file = tmp_path / "boundary.txt"
        file.write_bytes(b"a" * 8191 + "€".encode("utf-8"))
        assert _is_utf8_file(file) is True

    def test_invalid_sequence_across_chunk_boundary(self, tmp_path: Path) -> None:
        file = tmp_path / "boundary_invalid.txt"
        file.write_bytes(b"a" * 8191 + b"\xe2\x28\xa1")

        assert _is_utf8_file(file) is False

    def test_incomplete_sequence_after_chunk_boundary(self, tmp_path: Path) -> None:
        file = tmp_path / "incomplete.txt"
        file.write_bytes(b"a" * 8192 + b"\xe2\x82")
        assert _is_utf8_file(file) is False

    def test_missing_file_raises_error(self, tmp_path: Path) -> None:
        file = tmp_path / "missing.txt"

        with pytest.raises(FileNotFoundError):
            _is_utf8_file(file)
