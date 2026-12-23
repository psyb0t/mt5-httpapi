"""Messages between the API process and its MetaTrader5 SDK process.

A message is a pickled object behind its length. Only these two processes, which
run the same code on the same machine, ever read each other's messages.
"""

from __future__ import annotations

import pickle
import struct
from collections import namedtuple
from functools import lru_cache
from typing import Any, BinaryIO, NamedTuple

_LENGTH = struct.Struct("!Q")


class SdkStruct(NamedTuple):
    """An SDK result such as AccountInfo.

    Its class exists only inside the MetaTrader5 extension and cannot be
    pickled, so it travels as its name, field names and values.
    """

    name: str
    fields: tuple
    values: tuple


@lru_cache(maxsize=None)
def _struct_class(name: str, fields: tuple) -> type:
    return namedtuple(name, fields)


def encode(value: Any) -> Any:
    if hasattr(value, "_asdict"):
        items = value._asdict()
        values = tuple(encode(item) for item in items.values())
        return SdkStruct(type(value).__name__, tuple(items), values)
    if type(value) in (tuple, list):
        return type(value)(encode(item) for item in value)
    return value


def decode(value: Any) -> Any:
    if isinstance(value, SdkStruct):
        return _struct_class(value.name, value.fields)(*(decode(item) for item in value.values))
    if type(value) in (tuple, list):
        return type(value)(decode(item) for item in value)
    return value


def write_message(stream: BinaryIO, message: Any) -> None:
    payload = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    stream.write(_LENGTH.pack(len(payload)))
    stream.write(payload)
    stream.flush()


def read_message(stream: BinaryIO) -> Any:
    """Return the next message. Raises EOFError once the other side is gone."""
    header = stream.read(_LENGTH.size)
    if len(header) < _LENGTH.size:
        raise EOFError("message stream closed")
    size = _LENGTH.unpack(header)[0]
    payload = stream.read(size)
    if len(payload) < size:
        raise EOFError("message stream closed inside a message")
    return pickle.loads(payload)
