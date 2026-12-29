"""Bounded, data-only frames for the generation's computation helper."""

from base64 import b64decode, b64encode
import json
from math import isfinite

from port_errors import Unsupported


LIMIT = 512 * 1024
INVALID = "unsupported process argument or response"
ERRORS = {
    cls.__name__: cls for cls in (
        ValueError, TypeError, KeyError, IndexError, ZeroDivisionError, OverflowError, RuntimeError, AssertionError,
    )
}


def _plain(item, depth):
    if depth > 24:
        raise Unsupported(INVALID)
    if item is None or type(item) is bool:
        return True
    if type(item) is int:
        return item.bit_length() <= 4096
    if type(item) is float:
        return isfinite(item)
    return type(item) is str and len(item) <= LIMIT


def pack(item, depth=0, *, budget=None):
    # A compact shared or recursive graph must not expand without a bound
    # when encoded as independent JSON values.
    if budget is None:
        budget = [LIMIT]
    cost = len(item) if type(item) in (str, bytes) else 0
    if type(item) is int:
        cost = item.bit_length() // 3
    if type(item) is dict:
        cost = sum(len(k) for k in item if type(k) is str)
    budget[0] -= 8 + cost
    if budget[0] < 0:
        raise Unsupported(INVALID)
    if _plain(item, depth):
        return item
    kind = type(item)
    if kind is bytes and len(item) <= LIMIT:
        return ["bytes", b64encode(item).decode("ascii")]
    if kind in (tuple, list) and len(item) <= 16384:
        return [kind.__name__, [pack(v, depth + 1, budget=budget) for v in item]]
    if kind is dict and len(item) <= 16384 and all(type(k) is str for k in item):
        return ["dict", {k: pack(v, depth + 1, budget=budget) for k, v in item.items()}]
    raise Unsupported(INVALID)


def unpack(item, depth=0):
    if _plain(item, depth):
        return item
    if type(item) is not list or len(item) != 2:
        raise Unsupported(INVALID)
    tag, data = item
    if tag == "bytes" and type(data) is str:
        return b64decode(data, validate=True)
    if tag == "dict" and type(data) is dict and len(data) <= 16384:
        return {k: unpack(v, depth + 1) for k, v in data.items()}
    if tag in ("list", "tuple") and type(data) is list and len(data) <= 16384:
        values = [unpack(v, depth + 1) for v in data]
        return tuple(values) if tag == "tuple" else values
    raise Unsupported(INVALID)


def frame(*parts):
    data = json.dumps(parts, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"
    if len(data) > LIMIT:
        raise Unsupported(INVALID)
    return data


def receive(pipe):
    line = pipe.readline(LIMIT + 1)
    if not line:
        raise EOFError
    if len(line) > LIMIT or not line.endswith(b"\n"):
        raise Unsupported(INVALID)
    return json.loads(line)
