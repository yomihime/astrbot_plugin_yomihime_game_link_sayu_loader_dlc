"""Read publisher-indexed images inside the active anonymous callback, including sync HTTPX."""

import asyncio
from functools import wraps
from hashlib import sha256
import json
import sys

from anonymous_http import (
    _active,
    _media_parents,
    _exchange,
    begin_frame,
    parse_frame,
    PublicSourceError,
)
from port_errors import Unsupported


def current():
    lease = _active.get()
    if lease is None:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    return lease if task is not None and lease[0] is task else None


async def read_parent(url, params):
    if params or (lease := current()) is None:
        return
    import game_profile
    from media_sources import PUBLISHED_MEDIA, attachment_key

    spec = next(
        (
            s
            for s in PUBLISHED_MEDIA
            if s.route == getattr(game_profile, "MODULE_ROUTE", None) and s.url() == url
        ),
        None,
    )
    if spec is None:
        return
    parents = _media_parents.get()
    _, body = await _exchange(
        spec.parent_source,
        {"total": 4},
        {"selector": "index"},
        512 * 1024,
        PublicSourceError,
    )
    digest = sha256(body).hexdigest()
    entries = {
        url: attachment_key(lease[1], digest, url)
        for url, _ in spec.children(json.loads(body))
    }
    parents[spec] = entries
    return body


def sync_reader(original):
    import httpx

    @wraps(original)
    def get(url, **kwargs):
        if current() is None or not isinstance(url, str):
            return original(url, **kwargs)
        for spec, entries in _media_parents.get().items():
            if url in entries:
                break
        else:
            return original(url, **kwargs)
        if kwargs:
            raise Unsupported("nondefault public attachment request")
        fields = {"selector": entries[url]}
        source = spec.media_source
        limit = 2 * 1024 * 1024
        _, nonce, seq = begin_frame(source, {"total": 4}, fields)
        line = sys.stdin.buffer.readline(limit * 2)
        try:
            status, body = parse_frame(
                line, source, fields, limit, PublicSourceError, nonce, seq
            )
        except PublicSourceError as exc:
            if not (
                exc.code == "upstream_error"
                and type(exc.status_code) is int
                and 400 <= exc.status_code <= 599
            ):
                raise
            status, body = exc.status_code, b""
        headers = {}
        if status == 200:
            mime = spec.media_type(url.removeprefix("https://" + spec.media_host))
            if mime == "image/jpeg":
                validate_jpeg(body)
            headers["Content-Type"] = mime
        return httpx.Response(
            status, content=body, headers=headers, request=httpx.Request("GET", url)
        )

    return get


def validate_jpeg(raw):
    from io import BytesIO
    from PIL import Image

    with Image.open(BytesIO(raw), formats=("JPEG",)) as image:
        if image.width * image.height > 4_000_000:
            raise ValueError("public JPEG exceeds worker decode budget")
        image.load()
