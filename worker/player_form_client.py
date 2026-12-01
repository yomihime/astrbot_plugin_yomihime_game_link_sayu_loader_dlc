"""Translate the approved owner form at the original aiohttp request boundary."""

import asyncio
import hashlib
import json
import re
import time
from contextlib import contextmanager
from player_sources import (
    FORM_AGENT,
    FORM_CHOICES,
    FORM_HOST,
    FORM_MODULE,
    FORM_PARAMETER,
    FORM_PATH,
    FORM_SOURCE,
    FORM_TYPE,
)
from port_errors import Unsupported


@contextmanager
def form_client():
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    from player_http import read_form

    previous = aiohttp.ClientSession._request

    async def request(session, method, str_or_url, **options):
        from player_http import MissingPlayerAuthority, has_player_lease

        url = URL(str_or_url)
        if url.host != FORM_HOST:
            return await previous(session, method, str_or_url, **options)
        headers = CIMultiDict(options.get("headers") or {})
        if str(url) != "https://" + FORM_HOST + FORM_PATH:
            if any(headers.get(k) for k in ("token", "b-at", "did", "devCode")):
                raise Unsupported(
                    "publisher private request outside fixed role discovery"
                )
            return await previous(session, method, str_or_url, **options)
        if not has_player_lease():
            raise MissingPlayerAuthority()

        params = options.get("params")
        form = options.get("data")
        timeout = options.get("timeout")
        if (
            method != "POST"
            or set(options) - {"data", "headers", "json", "params", "proxy", "timeout"}
            or params is not None
            or options.get("json") is not None
            or options.get("proxy") is not None
            or type(timeout) is not aiohttp.ClientTimeout
            or timeout != aiohttp.ClientTimeout(total=10)
            or session.headers
            or session.auth
            or session.cookie_jar.filter_cookies(url)
            or session.trust_env
            or type(form) is not dict
            or set(form) != {FORM_PARAMETER}
            or type(form[FORM_PARAMETER]) not in (int, str)
            or str(form[FORM_PARAMETER]) not in FORM_CHOICES
            or sorted(k.lower() for k in headers)
            != ["content-type", "devcode", "source", "token", "user-agent"]
            or headers["Content-Type"] != FORM_TYPE
            or headers["User-Agent"] != FORM_AGENT
            or headers["source"] != "ios"
        ):
            raise MissingPlayerAuthority()
        token, device = headers["token"], headers["devCode"]
        if (
            type(token) is not str
            or not re.fullmatch(r"[a-zA-Z0-9._~+=/-]{16,1024}", token)
            or type(device) is not str
            or len(device) not in (32, 36, 40)
            or not re.fullmatch(r"[a-zA-Z0-9:_.-]+", device)
        ):
            raise MissingPlayerAuthority()
        material = json.dumps(
            ["player-form-v1", token, device], ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
        deadline_ns = time.monotonic_ns() + 10_000_000_000
        async with asyncio.timeout(timeout.total):
            body, mime = await read_form(
                FORM_MODULE,
                FORM_SOURCE,
                str(form[FORM_PARAMETER]),
                hashlib.sha256(material).hexdigest(),
                deadline_ns,
            )
        # Real aiohttp response decoding, release, and request-context semantics.
        req = aiohttp.ClientRequest(
            method, url, loop=asyncio.get_running_loop(), session=session
        )
        response = aiohttp.ClientResponse(
            method,
            url,
            writer=None,
            continue100=None,
            timer=None,
            request_info=req.request_info,
            traces=[],
            loop=asyncio.get_running_loop(),
            session=session,
        )
        response.status = 200
        response.reason = "OK"
        response._headers = CIMultiDictProxy(CIMultiDict({"Content-Type": mime}))
        response._raw_headers = ((b"Content-Type", mime.encode("ascii")),)
        # The SDK contract exposes complete JSON, so callers can use ordinary
        # ClientResponse.json/text/read or iterate its in-memory content stream.
        from aiohttp.base_protocol import BaseProtocol

        protocol = BaseProtocol(asyncio.get_running_loop())
        stream = aiohttp.StreamReader(protocol, limit=max(65536, len(body) + 1))
        stream.feed_data(body)
        stream.feed_eof()
        response.content = stream
        return response

    aiohttp.ClientSession._request = request
    try:
        yield
    finally:
        aiohttp.ClientSession._request = previous
