from __future__ import annotations

from pathlib import Path

from cyberdrop_dl import aiosqlite

REPO_ROOT = Path(__file__).resolve().parents[1]
AIOSQLITE_PACKAGE = REPO_ROOT / "cyberdrop_dl" / "aiosqlite"


def test_aiosqlite_is_packaged_from_a_real_directory() -> None:
    assert not AIOSQLITE_PACKAGE.is_symlink()
    assert AIOSQLITE_PACKAGE.is_dir()
    assert (AIOSQLITE_PACKAGE / "__init__.py").is_file()
    assert Path(aiosqlite.__file__).resolve().parent == AIOSQLITE_PACKAGE


async def test_vendored_aiosqlite_connects() -> None:
    async with aiosqlite.connect(":memory:") as db:
        cursor = await db.execute("SELECT 1")
        assert await cursor.fetchone() == (1,)
