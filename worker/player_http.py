"""Private, task-scoped channel for the fixed player credential GET operations."""

import asyncio
import base64
import binascii
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import re
import sys

from player_sources import MAX_BODY, ROUTES, matches
from port_errors import Unsupported


class MissingPlayerAuthority(Unsupported):
    def __init__(self):
        super().__init__("player read requires current verified host authority")


class PlayerReadFailed(RuntimeError):
    """The bound source failed to deliver a complete authorized response."""


@dataclass(repr=False)
class Lease:
    module: str
    nonce: str
    write: object
    actor: str
    adapter: str
    task: object = field(default_factory=asyncio.current_task)
    sequence: int = 0


_current = ContextVar("player_http_lease", default=None)


def has_player_lease():
    lease = _current.get()
    if lease is None or lease.task is None:
        return False
    try:
        return lease.task is asyncio.current_task()
    except RuntimeError:  # A thread may inherit context variables but has no event loop.
        return False


@contextmanager
def player_scope(module, nonce, write, actor, adapter):
    if type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce):
        raise MissingPlayerAuthority()
    lease = Lease(module, nonce, write, actor, adapter)
    token = _current.set(lease)
    try:
        yield
    finally:
        lease.task = None
        _current.reset(token)


async def read_account(url, query, account_id, cookie):
    from plugin_account_intake import require_account_owner

    lease = _current.get()
    if (
        not has_player_lease()
        or type(cookie) is not str
        or not cookie
        or type(query) is not dict
        or type(url) is not str
    ):
        raise MissingPlayerAuthority()
    try:
        require_account_owner(lease.adapter, lease.actor)
    except Unsupported:
        raise MissingPlayerAuthority() from None
    for (module, source), (host, path, _, kind) in ROUTES.items():
        if module == lease.module and url == f"https://{host}{path}":
            break
    else:
        raise MissingPlayerAuthority()
    if kind == "account":
        if query != {"uid": account_id}:
            raise MissingPlayerAuthority()
        role = region = None
    else:
        if set(query) != {"role_id", "server"}:
            raise MissingPlayerAuthority()
        role, region = query["role_id"], query["server"]
    if not matches(module, source, account_id, role, region):
        raise MissingPlayerAuthority()
    lease.sequence += 1
    lease.write(
        {
            "player_get": source,
            "invocation": lease.nonce,
            "seq": lease.sequence,
            "account_id": account_id,
            "role_id": role,
            "region": region,
            "credential_sha256": hashlib.sha256(cookie.encode("utf8")).hexdigest(),
        }
    )
    # On host cancellation the exchange closes this process. If only the local
    # callback is cancelled, consume its pending frame before stdin is reused.
    limit = ((MAX_BODY + 2) // 3) * 4 + 512
    receiving = asyncio.create_task(asyncio.to_thread(sys.stdin.buffer.readline, limit))
    try:
        raw = await asyncio.shield(receiving)
    except asyncio.CancelledError:
        lease.task = None
        await asyncio.shield(receiving)
        raise
    try:
        reply = json.loads(raw)
        if (
            not raw.endswith(b"\n")
            or type(reply) is not dict
            or reply["invocation"] != lease.nonce
            or reply["source"] != source
            or type(reply["seq"]) is not int
            or reply["seq"] != lease.sequence
        ):
            raise PlayerReadFailed()
        if set(reply) == {"source", "invocation", "seq", "error"}:
            if reply["error"] == "player_read_unavailable":
                raise MissingPlayerAuthority()
            raise PlayerReadFailed()
        if set(reply) != {"source", "invocation", "seq", "body"}:
            raise PlayerReadFailed()
        body = base64.b64decode(reply["body"], validate=True)
    except MissingPlayerAuthority:
        raise
    except (ValueError, TypeError, KeyError, binascii.Error):
        raise PlayerReadFailed() from None
    if len(body) > MAX_BODY:
        raise PlayerReadFailed()
    return body
