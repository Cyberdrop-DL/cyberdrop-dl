from __future__ import annotations

import base64  # noqa: TID251
import functools
from typing import TYPE_CHECKING, Concatenate

if TYPE_CHECKING:
    from collections.abc import Callable

__tracebackhide__ = True


def _pad_input[**P, T](fn: Callable[Concatenate[str, P], T]) -> Callable[Concatenate[str, P], T]:

    @functools.wraps(fn)
    def wrapper(data: str, *args: P.args, **kwargs: P.kwargs) -> T:
        return fn(pad(data), *args, **kwargs)

    return wrapper


def pad(b64_string: str) -> str:
    if pad := len(b64_string) % 4:
        return b64_string + "=" * (4 - pad)
    return b64_string


encode = base64.b64encode
decode = _pad_input(base64.b64decode)
decode_bytes = base64.decodebytes
urlsafe_encode = base64.urlsafe_b64encode
urlsafe_decode = _pad_input(base64.urlsafe_b64decode)
