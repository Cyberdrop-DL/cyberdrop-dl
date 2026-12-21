from __future__ import annotations

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import os

    def send_to_trash(path: os.PathLike[str] | str, /) -> None: ...

elif sys.platform in ("darwin", "win32"):
    from send2trash import send2trash as send_to_trash

else:
    from cyberdrop_dl.storage.trash import kio

    if kio.is_available():
        send_to_trash = kio.send_2_trash

    else:
        from cyberdrop_dl.storage.trash import free_desktop

        send_to_trash = free_desktop.send_to_trash

__all__ = ["send_to_trash"]
