"""The process that owns the MetaTrader5 SDK connection of one API process.

The SDK holds Python's global lock while a call waits for the terminal, so a
stuck call freezes every thread of the process it runs in. Here it freezes only
this process, and mt5api/sdk_process.py keeps the API answering. Started as
`python -m mt5api.sdk_worker`; it must not import mt5api.config, which parses
the API's own command line.
"""

from __future__ import annotations

import os
import pickle
import sys
from typing import Any, BinaryIO

from mt5api.sdk_wire import encode, read_message, write_message

READY = "ready"

_STDIN = 0
_STDOUT = 1
_STDERR = 2


def _open_streams() -> tuple[BinaryIO, BinaryIO]:
    """Return the request and reply streams, and point stdout at stderr.

    Anything the SDK prints would otherwise corrupt the replies. The SDK can
    also start terminal64.exe, which must not inherit either pipe: it would keep
    them open after this process is gone.
    """
    request_fd = os.dup(_STDIN)
    reply_fd = os.dup(_STDOUT)
    os.dup2(_STDERR, _STDOUT)
    os.set_inheritable(_STDIN, False)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(request_fd, os.O_BINARY)
        msvcrt.setmode(reply_fd, os.O_BINARY)
    return os.fdopen(request_fd, "rb"), os.fdopen(reply_fd, "wb")


def _portable(error: Exception) -> Exception:
    try:
        pickle.loads(pickle.dumps(error))
    except Exception:  # noqa: BLE001 - any failure here means the original cannot travel
        return RuntimeError(f"{type(error).__name__}: {error}")
    return error


def _answer(sdk: Any, request: tuple) -> tuple[bool, Any]:
    name, args, kwargs = request
    try:
        return True, encode(getattr(sdk, name)(*args, **kwargs))
    except Exception as error:  # noqa: BLE001 - raised again in the API process
        return False, _portable(error)


def main() -> None:
    requests, replies = _open_streams()
    import MetaTrader5

    write_message(replies, READY)
    while True:
        try:
            request = read_message(requests)
        except EOFError:
            return
        write_message(replies, _answer(MetaTrader5, request))


if __name__ == "__main__":
    main()
