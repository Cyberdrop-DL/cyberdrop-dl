from __future__ import annotations

import asyncio
import errno
import logging
from typing import TYPE_CHECKING

from cyberdrop_dl import aio, ffprobe, system
from cyberdrop_dl.exceptions import InsufficientFreeSpaceError

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Sequence
    from pathlib import Path


logger = logging.getLogger(__name__)


def which() -> str | None:
    return system.which("ffmpeg")


def version() -> str | None:
    if bin_path := which():
        return ffprobe._get_bin_version(bin_path)


def is_installed() -> bool:
    return bool(version()) and ffprobe.is_installed()


async def _run(cmd: system.CMD) -> system.SubprocessResult:
    assert cmd, "Supply at least 1 argument"
    if not is_installed():
        raise RuntimeError("ffmpeg is not installed")
    cmd = "ffmpeg", "-y", "-nostats", "-loglevel", "warning", "-hide_banner", *cmd
    result = await aio.subprocess_call(cmd)
    system.log_subprocess_result(result, expect_json=True)
    return result


async def _aac_dts_fix_args(audio_stream: Path) -> tuple[str, ...]:
    # Old issue of ffmpeg, fixed in v5.0
    # https://trac.ffmpeg.org/ticket/9433
    result = await ffprobe.probe(audio_stream)
    if result and (audio := result.audio) and audio.codec == "aac":
        return "-bsf:a", "aac_adtstoasc"
    return ()


async def merge(video: Path, audio: Path, output: Path) -> system.SubprocessResult:
    inputs = "-i", video, "-i", audio, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", *(await _aac_dts_fix_args(audio))
    args = *inputs, "-movflags", "+faststart", output
    result = await _run(args)
    if result.success:
        await aio.gather(_try_delete(video), _try_delete(audio))
    return result


def quote_concat_arg(arg: str) -> str:
    arg = arg.replace("'", r"'\''").replace("'''", "'")
    arg = arg[1:] if arg[0] == "'" else "'" + arg
    return arg[:-1] if arg[-1] == "'" else arg + "'"


def create_concat_doc(files: Iterable[Path]) -> str:
    "Input paths MUST be absolute!!."

    def lines() -> Generator[str]:
        yield "ffconcat version 1.0"
        for file in files:
            if not file.is_absolute():
                raise ValueError("file is not an absolute path", file)
            yield f"file {quote_concat_arg(str(file))}"

    return "\n".join(lines())


async def concat(files: Sequence[Path], output: Path) -> system.SubprocessResult:
    """Concatenate fragments of the same video.

    All files must have the same streams (same codecs, resolution, time base, etc..)"""
    # https://trac.ffmpeg.org/wiki/Concatenate#demuxer

    concat_in = output.with_suffix(output.suffix + ".ffconcat.txt")
    concat_out = output.with_suffix(".concat" + output.suffix)
    logger.debug("Writing ffmpeg concat file to '%s'", concat_in)
    await aio.path.write_text(concat_in, create_concat_doc(files), encoding="utf8")

    args = "-f", "concat", "-safe", "0", "-i", concat_in, "-c", "copy", concat_out
    try:
        result = await _run(args)
        if result.success:
            await aio.path.move(concat_out, output)
            await aio.gather(*(_try_delete(f) for f in files))
        else:
            await _try_delete(concat_out)
    finally:
        await _try_delete(concat_in)

    return result


async def optimize(file: Path) -> system.SubprocessResult:
    """
    - Make MP4s actual MP4s instead of MPEG-TS
    - Fix broken timestamps
    - Optimize for streaming (faststart)

    Should only be used for HLS downloads"""

    fixup_out = file.with_suffix(".fixup" + file.suffix)
    inputs = "-i", file, "-map", "0", "-ignore_unknown", "-c", "copy", "-f", "mp4", *(await _aac_dts_fix_args(file))
    args = *inputs, "-movflags", "+faststart", fixup_out
    result = await _run(args)

    if result.success:
        await aio.path.unlink(file)
        await aio.path.move(fixup_out, file)
    else:
        await _try_delete(fixup_out)

    return result


async def _try_delete(file: Path) -> None:
    try:
        await aio.path.unlink(file, missing_ok=True)
    except OSError as e:
        logger.warning("Unable to delete '%s': %r", file, e)


async def raw_concat(files: Sequence[Path], output: Path) -> None:
    async with aio.path.temp_file(dir=output.parent) as tmp_file:
        await asyncio.to_thread(_concat_bytes, files, tmp_file)
        await aio.path.replace(tmp_file, output)

    await aio.gather(*(_try_delete(f) for f in files))


def _concat_bytes(files: Iterable[Path], output: Path) -> None:
    try:
        with output.open("wb") as out:
            for file in files:
                with file.open("rb") as fp_in:
                    out.write(fp_in.read())
    except OSError as e:
        if e.errno == errno.ENOSPC:
            raise InsufficientFreeSpaceError(f"No space to create file '{output}") from None
        raise
