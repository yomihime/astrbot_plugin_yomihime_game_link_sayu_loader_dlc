"""Expose an already received SDK payload through the installed aiohttp API."""

import asyncio
from http import HTTPStatus
from inspect import signature

from aiohttp import ClientRequest, ClientResponse, StreamReader
from aiohttp.base_protocol import BaseProtocol
from aiohttp.http_writer import StreamWriter
from multidict import CIMultiDict, CIMultiDictProxy


_STREAM_WRITER = "stream_writer" in signature(ClientResponse).parameters


def received_response(session, method, url, status, body, mime):
    loop = asyncio.get_running_loop()
    protocol = BaseProtocol(loop)
    request = ClientRequest(method, url, loop=loop, session=session)
    # aiohttp 3.14 reads output_size even for a completed request. No
    # request bytes were sent through this protocol or its socket.
    options = {"stream_writer": StreamWriter(protocol, loop)} if _STREAM_WRITER else {}
    response = ClientResponse(
        method, url, writer=None, continue100=None, timer=None,
        request_info=request.request_info, traces=[], loop=loop, session=session, **options,
    )
    response.status = status
    response.reason = HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else ""
    response._headers = CIMultiDictProxy(CIMultiDict({"Content-Type": mime} if mime else {}))
    response._raw_headers = ((b"Content-Type", mime.encode("ascii")),) if mime else ()
    response.content = StreamReader(protocol, limit=max(65536, len(body) + 1))
    response.content.feed_data(body)
    response.content.feed_eof()
    return response
