import codecs
import os
import os.path
import shutil
import stat
import sys
import uuid
from configparser import ConfigParser
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp

import pytest

if sys.platform == "win32":
    pytest.skip("Skipping non-windows tests", allow_module_level=True)
else:
    from cyberdrop_dl.storage.trash import free_desktop

HOMETRASH = free_desktop.HOME_TRASH
INFO_SUFFIX = free_desktop.TRASH_INFO_SUFFIX
s2t = free_desktop.send_to_trash


@pytest.fixture(name="test_file")
def fixture_test_file():
    file = NamedTemporaryFile(dir=os.path.expanduser("~"), prefix="send2trash_test", delete=False)
    file.close()
    # Verify file was actually created
    assert os.path.exists(file.name) is True
    yield file.name
    # Cleanup trash files on supported platforms
    if sys.platform != "win32":
        name = os.path.basename(file.name)
        # Remove trash files if they exist
        if os.path.exists(os.path.join(HOMETRASH, "files", name)):
            os.remove(os.path.join(HOMETRASH, "files", name))
            os.remove(os.path.join(HOMETRASH, "info", name + ".trashinfo"))
    if os.path.exists(file.name):
        os.remove(file.name)


@pytest.fixture(name="test_files")
def fixture_test_files():
    files = [
        NamedTemporaryFile(
            dir=Path.home(),
            prefix=f"send2trash_test{index}",
            delete=False,
        )
        for index in range(10)
    ]
    for file in files:
        file.close()

    assert all(os.path.exists(file.name) for file in files) is True
    yield files
    filenames = [os.path.basename(file.name) for file in files]
    for filename in filenames:
        os.remove(os.path.join(HOMETRASH, "files", filename))
        os.remove(os.path.join(HOMETRASH, "info", filename + INFO_SUFFIX))


def test_trash(test_file):
    s2t(test_file)
    assert os.path.exists(test_file) is False


@pytest.mark.xfail(reason="Needs fix")
@pytest.mark.parametrize("symlink_source", [False, True])
def test_trash_with_symlink_home(tmp_path, monkeypatch, symlink_source):
    home = tmp_path / "real_home"
    home.mkdir()
    home_link = tmp_path / "home"
    home_link.symlink_to(home, target_is_directory=True)
    data_home = home_link / ".local" / "share"
    trash = data_home / "Trash"
    source = home_link / "file.txt"
    target = home / "target.txt"
    if symlink_source:
        target.write_text("keep the target")
        source.symlink_to(target)
    else:
        source.write_text("trash this file")

    backend = free_desktop
    original_expanduser = os.path.expanduser
    original_get_dev = backend.get_dev

    def expanduser(path):
        return os.fsencode(home_link) if path == b"~" else original_expanduser(path)

    def get_dev(path):
        # Model a home symlink located on a different device from its target.
        if os.fsencode(path) == os.fsencode(home_link):
            return "symlink device"
        return original_get_dev(path)

    def unexpected_external_trash(path):
        pytest.fail("a file on the home device should use the home trash")

    monkeypatch.setattr(os.path, "expanduser", expanduser)
    monkeypatch.setattr(backend, "get_dev", get_dev)
    monkeypatch.setattr(backend, "HOME_TRASH", trash)
    monkeypatch.setattr(backend, "_global_trash_dir", unexpected_external_trash)

    s2t(source)

    assert not source.exists()
    assert (trash / "info" / "file.txt.trashinfo").is_file()
    trashed = trash / "files" / "file.txt"
    if symlink_source:
        assert trashed.is_symlink()
        assert target.read_text() == "keep the target"
    else:
        assert trashed.read_text() == "trash this file"


def test_multitrash(test_files):
    file_names = [file.name for file in test_files]
    for file in file_names:
        s2t(file)
    assert any(os.path.exists(filename) for filename in file_names) is False


def touch(path):
    with open(path, "a", encoding="utf-8"):
        os.utime(path, None)


def _filesys_enc():
    enc = sys.getfilesystemencoding()
    # Get canonical name of codec
    return codecs.lookup(enc).name


@pytest.fixture(name="gen_unicode_file")
def fixture_gen_unicode_file():
    name = "send2trash_tést1"
    file = os.path.join(os.path.expanduser("~"), name)
    touch(file)
    assert os.path.exists(file) is True
    yield file
    # Cleanup trash files on supported platforms
    if sys.platform != "win32" and os.path.exists(os.path.join(HOMETRASH, "files", name)):
        os.remove(os.path.join(HOMETRASH, "files", name))
        os.remove(os.path.join(HOMETRASH, "info", name + INFO_SUFFIX))
    if os.path.exists(file):
        os.remove(file)


@pytest.mark.skipif(_filesys_enc() == "ascii", reason="Requires Unicode filesystem")
def test_trash_bytes(gen_unicode_file):
    s2t(gen_unicode_file)
    assert not os.path.exists(gen_unicode_file)


@pytest.mark.skipif(_filesys_enc() == "ascii", reason="Requires Unicode filesystem")
def test_trash_unicode(gen_unicode_file):
    s2t(gen_unicode_file)
    assert not os.path.exists(gen_unicode_file)


class ExtVol:
    def __init__(self, path: Path | str):
        path = Path(path)
        self.trash_topdir = path
        self.trash_topdir_b = os.fsencode(self.trash_topdir)

        def s_getdev(path: Path):
            st = os.lstat(path)
            path_real = os.path.realpath(path)
            if isinstance(path_real, bytes):
                topdir_real = os.fsencode(os.path.realpath(self.trash_topdir))
            else:
                topdir_real = os.path.realpath(self.trash_topdir)
            if path_real == topdir_real or path.is_relative_to(self.trash_topdir):
                return "dev"
            return st.st_dev

        def s_ismount(path: Path) -> bool:
            if os.path.realpath(path) in (
                os.path.realpath(self.trash_topdir),
                os.path.realpath(self.trash_topdir_b),
            ):
                return True
            return old_ismount(path)

        self.old_ismount = old_ismount = os.path.ismount
        self.old_getdev = free_desktop.get_dev
        free_desktop.is_mount = s_ismount
        free_desktop.get_dev = s_getdev

    def cleanup(self):
        free_desktop.get_dev = self.old_getdev
        free_desktop.is_mount = self.old_ismount
        shutil.rmtree(self.trash_topdir)


@pytest.fixture(name="gen_ext_vol")
def fixture_gen_ext_vol():
    trash_topdir = mkdtemp(prefix="s2t")
    volume = ExtVol(trash_topdir)
    file_name = "test.txt"
    file_path = os.path.join(volume.trash_topdir, file_name)
    touch(file_path)
    assert os.path.exists(file_path) is True
    yield volume, file_name, file_path
    volume.cleanup()


def test_trash_topdir(gen_ext_vol):
    trash_dir = os.path.join(gen_ext_vol[0].trash_topdir, ".Trash")
    os.mkdir(trash_dir, 0o777 | stat.S_ISVTX)

    s2t(gen_ext_vol[2])
    assert os.path.exists(gen_ext_vol[2]) is False

    if sys.platform == "darwin":
        # On macOS, we can only verify the file was removed from original location
        pass
    else:
        # Others platforms we can test
        assert os.path.exists(os.path.join(trash_dir, str(os.getuid()), "files", gen_ext_vol[1])) is True
        assert (
            os.path.exists(
                os.path.join(
                    trash_dir,
                    str(os.getuid()),
                    "info",
                    gen_ext_vol[1] + INFO_SUFFIX,
                )
            )
            is True
        )

        cfg = ConfigParser()
        cfg.read(os.path.join(trash_dir, str(os.getuid()), "info", gen_ext_vol[1] + INFO_SUFFIX))
        assert (gen_ext_vol[1] == cfg.get("Trash Info", "Path", raw=True)) is True


def test_trash_topdir_fallback(gen_ext_vol):
    s2t(gen_ext_vol[2])
    assert os.path.exists(gen_ext_vol[2]) is False
    assert (
        os.path.exists(
            os.path.join(
                gen_ext_vol[0].trash_topdir,
                ".Trash-" + str(os.getuid()),
                "files",
                gen_ext_vol[1],
            )
        )
        is True
    )


def test_trash_topdir_failure(gen_ext_vol):
    os.chmod(gen_ext_vol[0].trash_topdir, 0o500)  # not writable to induce the exception
    pytest.raises(PermissionError, s2t, gen_ext_vol[2])
    os.chmod(gen_ext_vol[0].trash_topdir, 0o700)  # writable to allow deletion


def test_trash_symlink(gen_ext_vol):
    # Generating a random uuid named path for symlink
    sl_dir = os.path.join(os.path.expanduser("~"), "s2t_" + str(uuid.uuid4()))
    os.mkdir(os.path.join(gen_ext_vol[0].trash_topdir, "subdir"), 0o700)
    file_path = os.path.join(gen_ext_vol[0].trash_topdir, "subdir", gen_ext_vol[1])
    touch(file_path)
    os.symlink(os.path.join(gen_ext_vol[0].trash_topdir, "subdir"), sl_dir)
    s2t(os.path.join(sl_dir, gen_ext_vol[1]))
    assert os.path.exists(file_path) is False
    assert (
        os.path.exists(
            os.path.join(
                gen_ext_vol[0].trash_topdir,
                ".Trash-" + str(os.getuid()),
                "files",
                gen_ext_vol[1],
            )
        )
        is True
    )
    os.remove(sl_dir)


def test_is_parent_substring_path_bug_e2e():
    """
    End-to-end test that is_parent() substring bug doesn't affect trashing.

    This test prevents a bug where paths like ~/.local/share (HOMETRASH) would be
    incorrectly considered as the parent of ~/.local/shared due to simple substring
    matching without checking for path separators. This would cause incorrect relative
    path computation in the trash info file (should be absolute path since the file
    is not actually under ~/.local/share).
    """
    # Create a sibling directory to HOMETRASH with a similar name
    shared_dir = os.path.expanduser("~/.local/shared")
    os.makedirs(shared_dir, exist_ok=True)

    try:
        # Create a test file in the shared directory
        test_file = os.path.join(shared_dir, "test_substring_bug.txt")
        touch(test_file)
        assert os.path.exists(test_file) is True

        # Trash the file
        s2t(test_file)

        # File should be removed from original location
        assert os.path.exists(test_file) is False

        # Find the trash info file for this test file
        trash_info_dir = os.path.join(HOMETRASH, "info")
        trash_info_files = [f for f in os.listdir(trash_info_dir) if "substring_bug" in f]
        assert len(trash_info_files) > 0, "No trash info file found for test file"

        # Read the trash info file and verify the path is absolute
        info_file_path = os.path.join(trash_info_dir, trash_info_files[0])
        cfg = ConfigParser()
        cfg.read(info_file_path)
        trashed_path = cfg.get("Trash Info", "Path", raw=True)

        # The path should be absolute, not relative
        # If the bug exists, it might be a relative path like "shared/test_substring_bug.txt"
        # instead of the full absolute path
        assert os.path.isabs(trashed_path) or trashed_path.startswith("/"), (
            f"Path in trash info should be absolute, got: {trashed_path}. "
            "This suggests is_parent() is incorrectly treating ~/.local/share as parent."
        )

    finally:
        # Cleanup
        if os.path.exists(shared_dir):
            shutil.rmtree(shared_dir)
        # Clean up any trash files created by this test
        trash_files_dir = os.path.join(HOMETRASH, "files")
        trash_info_dir = os.path.join(HOMETRASH, "info")
        if os.path.exists(trash_files_dir):
            for f in os.listdir(trash_files_dir):
                if "substring_bug" in f:
                    os.remove(os.path.join(trash_files_dir, f))
        if os.path.exists(trash_info_dir):
            for f in os.listdir(trash_info_dir):
                if "substring_bug" in f:
                    os.remove(os.path.join(trash_info_dir, f))
