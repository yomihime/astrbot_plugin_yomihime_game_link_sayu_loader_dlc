"""Read publisher-indexed images inside the active anonymous callback, including sync HTTPX."""

import asyncio
from functools import wraps
from contextlib import contextmanager
from urllib.parse import urlsplit
from hashlib import sha256
from http import HTTPStatus
import json
import sys

from anonymous_http import (
    _active,
    _media_parents,
    _media_cache,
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


def bind_document(spec, body):
    from media_sources import attachment_key

    lease = current()
    if lease is None:
        raise Unsupported("public document outside invocation")
    digest = sha256(body).hexdigest()
    _media_parents.get()[spec] = {
        url: attachment_key(lease[1], digest, url)
        for url, _ in spec.children(json.loads(body))
    }


def unbind_dataset(selector):
    from media_sources import PUBLISHED_MEDIA

    if current() is not None:
        for spec in PUBLISHED_MEDIA:
            if spec.dataset == selector:
                _media_cache.get().clear()
                _media_parents.get().pop(spec, None)


def bind_dataset(selector, status, body):
    from media_sources import PUBLISHED_MEDIA

    if current() is None:
        return
    unbind_dataset(selector)
    if status == 200:
        for spec in PUBLISHED_MEDIA:
            if spec.dataset == selector:
                try:
                    bind_document(spec, body)
                except (ValueError, RecursionError):
                    # Ordinary dataset consumers still receive the original response.
                    pass


def attachment(url):
    from media_sources import PUBLISHED_MEDIA

    if not isinstance(url, str) or urlsplit(url).hostname not in {
        s.media_host for s in PUBLISHED_MEDIA
    }:
        return None
    if current() is not None:
        for spec, entries in _media_parents.get().items():
            if url in entries:
                return spec, {"selector": entries[url]}
    raise Unsupported("attachment requires a live publisher document")


def decoded(spec, url, body):
    mime = spec.media_type(url.removeprefix("https://" + spec.media_host))
    if mime == "image/jpeg":
        validate_jpeg(body)
    elif mime == "image/png":
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(body), formats=("PNG",)) as image:
            if image.width * image.height > 12_000_000:
                raise ValueError("public PNG exceeds worker decode budget")
            image.load()
    return 200, body, mime


async def read_image(url, bound, *, use_cache=False):
    spec, fields = bound
    cache = _media_cache.get()
    ticket = fields["selector"]
    if use_cache and ticket in cache:
        return cache[ticket]
    try:
        status, body = await _exchange(
            spec.media_source, {"total": 4}, fields, 2 * 1024 * 1024, PublicSourceError
        )
    except PublicSourceError as error:
        if (
            error.code != "upstream_error"
            or type(error.status_code) is not int
            or not 400 <= error.status_code <= 599
        ):
            raise
        # SDK exposes only the error status, never its body or upstream headers.
        return error.status_code, b"", None
    if status != 200:
        raise Unsupported("unexpected attachment response")
    result = decoded(spec, url, body)
    # Grant-bound cache. Never reuse bytes because another invocation used this URL.
    if use_cache:
        cache[ticket] = result
    return result


@contextmanager
def aiohttp_reader():
    import aiohttp
    from aiohttp.base_protocol import BaseProtocol
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL

    previous = aiohttp.ClientSession._request

    async def request(session, method, str_or_url, **options):
        url = str(str_or_url)
        bound = attachment(url)
        if bound is None:
            return await previous(session, method, str_or_url, **options)
        check_status = options.get("raise_for_status")
        if check_status is None:
            check_status = session.raise_for_status
        if (
            type(check_status) is not bool
            or method != "GET"
            or set(options) - {"allow_redirects", "raise_for_status"}
            or type(options.get("allow_redirects", True)) is not bool
            or session.closed
            or session.headers
            or session.auth
            or session.trust_env
            or getattr(session, "_default_proxy", None) is not None
            or getattr(session, "_default_proxy_auth", None) is not None
            or session.cookie_jar.filter_cookies(URL(url))
        ):
            raise Unsupported("nondefault public attachment request")
        status, body, mime = await read_image(url, bound)
        loop = asyncio.get_running_loop()
        req = aiohttp.ClientRequest(method, URL(url), loop=loop, session=session)
        response = aiohttp.ClientResponse(
            method,
            URL(url),
            writer=None,
            continue100=None,
            timer=None,
            request_info=req.request_info,
            traces=[],
            loop=loop,
            session=session,
        )
        response.status = status
        response.reason = (
            HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else ""
        )
        response._headers = CIMultiDictProxy(
            CIMultiDict({"Content-Type": mime} if mime else {})
        )
        response._raw_headers = (
            ((b"Content-Type", mime.encode("ascii")),) if mime else ()
        )
        response.content = aiohttp.StreamReader(BaseProtocol(loop), limit=65536)
        response.content.feed_data(body)
        response.content.feed_eof()
        if check_status:
            response.raise_for_status()
        return response

    aiohttp.ClientSession._request = request
    try:
        yield
    finally:
        aiohttp.ClientSession._request = previous


async def read_parent(url, params):
    if params or current() is None:
        return
    import game_profile
    from media_sources import PUBLISHED_MEDIA

    spec = next(
        (
            s
            for s in PUBLISHED_MEDIA
            if s.dataset is None
            and s.route == getattr(game_profile, "MODULE_ROUTE", None)
            and s.url() == url
        ),
        None,
    )
    if spec is None:
        return
    _media_cache.get().clear()
    _media_parents.get().pop(spec, None)
    _, body = await _exchange(
        spec.parent_source,
        {"total": 4},
        {"selector": "index"},
        512 * 1024,
        PublicSourceError,
    )
    bind_document(spec, body)
    return body


def sync_reader(original):
    import httpx

    @wraps(original)
    def get(url, **kwargs):
        bound = attachment(url)
        if bound is None:
            return original(url, **kwargs)
        if kwargs:
            raise Unsupported("nondefault public attachment request")
        spec, fields = bound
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
