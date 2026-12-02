"""Worker-side request channel, owned by one running handler task."""

import asyncio
import base64
import binascii
from contextlib import contextmanager
from contextvars import ContextVar
import json
import re
import sys

from port_errors import Unsupported


class PublicSourceError(RuntimeError):
    """The SDK withheld the response body. Keep its sanitized status and cause."""

    def __init__(self, code, status):
        self.code = code
        self.status_code = status
        super().__init__(f"public source failed ({code}, HTTP {status})")


class CatalogSourceError(PublicSourceError):
    """Status-only MiniGG failure raised to catalog readers."""


_media_cache = ContextVar("published_image_cache", default=None)
_media_parents = ContextVar("public_media_documents", default=None)
_active = ContextVar("anonymous_read_invocation", default=None)


@contextmanager
def read_scope(nonce, write):
    if not isinstance(nonce, str) or re.fullmatch("[0-9a-f]{32}", nonce) is None:
        raise ValueError("invalid anonymous read invocation")
    lease = [asyncio.current_task(), nonce, write, 0]
    parents = _media_parents.set({})
    cache = _media_cache.set({})
    token = _active.set(lease)
    try:
        yield
    finally:
        lease[0] = None
        _active.reset(token)
        _media_parents.get().clear()
        _media_parents.reset(parents)
        _media_cache.get().clear()
        _media_cache.reset(cache)


async def get(source, timeout):
    from anonymous_sources import MAX_BODY

    return await _exchange(source, timeout, {}, MAX_BODY)


async def get_catalog(selector):
    from catalog_sources import MAX_BODY, SOURCE

    return await _exchange(SOURCE, {"total": 1.3}, {"selector": selector}, MAX_BODY)


async def get_dataset(selector, spec, timeout):
    from anonymous_sources import DATASET_BODY_LIMIT
    from httpx import RequestError, TimeoutException

    try:
        return await _exchange(
            spec.source, timeout, {"selector": selector}, DATASET_BODY_LIMIT, PublicSourceError
        )
    except PublicSourceError as exc:
        # Core keeps the upstream's error body private. HTTP-aware readers
        # still see its actual status. No JSON success/error is manufactured.
        if exc.code == "upstream_error" and exc.status_code is not None and 400 <= exc.status_code <= 599:
            return exc.status_code, b""
        if exc.code == "timeout":
            raise TimeoutException("public dataset timeout") from None
        raise RequestError("public dataset unavailable") from None


async def _exchange(source, timeout, fields, max_body, error_type=CatalogSourceError):
    lease, nonce, sequence = begin_frame(source, timeout, fields)
    reading = asyncio.create_task(
        asyncio.to_thread(sys.stdin.buffer.readline, max_body * 2)
    )
    try:
        line = await asyncio.shield(reading)
    except asyncio.CancelledError:
        # Retire this grant and consume its pending frame before a subsequent
        # callback can read stdin. Host cancellation aborts the whole generation.
        lease[0] = None
        await asyncio.shield(reading)
        raise
    return parse_frame(line, source, fields, max_body, error_type, nonce, sequence)


def begin_frame(source, timeout, fields):
    lease = _active.get()
    if lease is None or lease[0] is not asyncio.current_task():
        raise Unsupported("anonymous HTTP requires the live invocation")
    _, nonce, write, sequence = lease
    values = [4.0, *(v for v in timeout.values() if v is not None)]
    if any(type(v) not in (float, int) or not 0 < v for v in values):
        raise Unsupported("invalid source timeout")
    budget = int(min(values) * 1000)
    if budget < 1:
        raise Unsupported("public source timeout elapsed")
    sequence += 1
    lease[3] = sequence
    write(
        {
            **fields,
            "get": source,
            "invocation": nonce,
            "seq": sequence,
            "timeout_ms": budget,
        }
    )
    return lease, nonce, sequence


def parse_frame(line, source, fields, max_body, error_type, nonce, sequence):
    if not line.endswith(b"\n"):
        raise Unsupported("invalid anonymous response")
    try:
        frame = json.loads(line)
        if (
            isinstance(frame, dict)
            and frame.get("source") == source
            and frame.get("invocation") == nonce
            and frame.get("seq") == sequence
            and "error" in frame
        ):
            from httpx import RequestError, TimeoutException

            code = frame["error"]
            if fields:
                status = frame.get("status")
                if type(code) is not str or (status is not None and (
                    type(status) is not int or not 100 <= status <= 599
                )):
                    raise Unsupported("invalid catalog error")
                raise error_type(code, status)
            if code == "timeout":
                raise TimeoutException("anonymous source timeout")
            # Source errors are finite, sanitized SDK codes. Do not relay server messages.
            status = frame.get("status")
            raise RequestError(
                "anonymous source unavailable"
                + (
                    f" (HTTP {status})"
                    if type(status) is int and 100 <= status <= 599
                    else ""
                )
            )
        expected = {"source", "invocation", "seq", "body"}
        if fields:
            expected.add("status")
        if set(frame) != expected or (
            frame["source"] != source
            or frame["invocation"] != nonce
            or frame["seq"] != sequence
        ):
            raise Unsupported("anonymous response unavailable")
        body = base64.b64decode(frame["body"], validate=True)
    except (TypeError, ValueError, binascii.Error):
        raise Unsupported("anonymous response unavailable") from None
    if fields:
        status = frame.get("status")
        if type(status) is not int or not 100 <= status <= 599 or len(body) > max_body:
            raise Unsupported("invalid catalog response")
        return status, body
    if not 0 < len(body) <= max_body:
        raise Unsupported("invalid anonymous response size")
    return body
