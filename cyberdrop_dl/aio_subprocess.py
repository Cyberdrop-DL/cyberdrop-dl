from __future__ import annotations

import json
import logging
import shutil
import uuid
from typing import TYPE_CHECKING, Any

from cyberdrop_dl.utils import fast_cache
from cyberdrop_dl.utils.dataclass import DictDataclass, struct

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


logger = logging.getLogger(__name__)

type CMDArg = str | Path
type CMD = Sequence[CMDArg]


@fast_cache
def which(program: CMDArg) -> str | None:
    return shutil.which(program)


@struct
class Result:
    return_code: int | None
    stdout: str
    stderr: str

    @property
    def success(self) -> bool:
        return self.return_code == 0

    __iter__ = DictDataclass.__iter__

    def __json__(self) -> dict[str, Any]:
        me = dict(self)
        try:
            stdout = json.loads(self.stdout)
        except json.JSONDecodeError:
            pass
        else:
            me["stdout"] = stdout
        return me

    def __str__(self) -> str:
        return str(self.__json__())


def _split_cmd(command: CMD) -> tuple[CMDArg, str, list[CMDArg]]:
    assert not isinstance(command, str), "A single string is not a valid CMD"
    program, *args = command

    path = which(program)
    if not path:
        raise ValueError(f"Unexpected program in command {command}")

    assert path
    return program, path, args


async def call(command: CMD) -> Result:
    import asyncio.subprocess

    program, path, args = _split_cmd(command)
    process_id = str(uuid.uuid4())
    logger.debug("Running %s subprocess [id=%s]:\n%s", program, process_id, (path, *map(str, args)))

    process = await asyncio.subprocess.create_subprocess_exec(
        path,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    result = Result(
        stdout=stdout.decode("utf-8", errors="ignore"),
        stderr=stderr.decode("utf-8", errors="ignore"),
        return_code=process.returncode,
    )
    logger.debug("%s subprocess [id=%s] output:\n%s", program, process_id, result)
    return result
