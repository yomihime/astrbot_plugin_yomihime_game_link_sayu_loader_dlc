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

from player_sources import MAX_BODY, matches, resolve_route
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
    io_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_current = ContextVar("player_http_lease", default=None)


def has_player_lease():
    lease = _current.get()
    if lease is None or lease.task is None:
        return False
    try:
        return lease.task is asyncio.current_task()
    except (
        RuntimeError
    ):  # A thread may inherit context variables but has no event loop.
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
    module = lease.module
    route = resolve_route(module, url)
    if route is None:
        raise MissingPlayerAuthority()
    source, (_, _, _, kind) = route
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
    return await _exchange(
        lease,
        source,
        {
            "player_get": source,
            "account_id": account_id,
            "role_id": role,
            "region": region,
            "credential_sha256": hashlib.sha256(cookie.encode("utf8")).hexdigest(),
        },
    )


async def read_form(module, source, choice, digest, deadline_ns):
    from plugin_account_intake import require_account_owner
    from player_sources import FORM_CHOICES, FORM_SOURCE, FORM_MODULE

    lease = _current.get()
    if (
        not has_player_lease()
        or lease.module != module
        or module != FORM_MODULE
        or source != FORM_SOURCE
        or choice not in FORM_CHOICES
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise MissingPlayerAuthority()
    require_account_owner(lease.adapter, lease.actor)
    return await _exchange(
        lease,
        source,
        {
            "deadline_ns": deadline_ns,
            "player_form": source,
            "choice": choice,
            "credential_sha256": digest,
        },
    )


def session_owner(lease):
    import plugin_bindings
    from plugin_record_tasks import record_owner

    owner = plugin_bindings._current.get()
    task = asyncio.current_task()
    if (
        lease is None
        or lease.task is None
        or owner is None
        or not owner.active
        or not owner.account_records
        or lease.task is not owner.task
        or (lease.actor, lease.adapter) != (owner.actor, owner.adapter)
        or task is None
        or task.cancelling()
    ):
        raise MissingPlayerAuthority()
    if task is not lease.task:
        import plugin_orm

        if record_owner(plugin_orm._runtime, owner, task) is None:
            raise MissingPlayerAuthority()


async def request_role_session(role, region, digest, deadline_ns):
    from player_sources import FORM_MODULE, FORM_SOURCE, role_session_target

    lease = _current.get()
    session_owner(lease)
    if (
        lease.module != FORM_MODULE
        or not role_session_target(role, region)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise MissingPlayerAuthority()
    result = await _exchange(
        lease,
        FORM_SOURCE,
        {
            "role_session": FORM_SOURCE,
            "role_id": role,
            "region": region,
            "credential_sha256": digest,
            "deadline_ns": deadline_ns,
        },
    )
    session_owner(lease)
    return result


async def _exchange(lease, source, frame):
    async with lease.io_lock:
        if "role_session" in frame:
            session_owner(lease)
        elif not has_player_lease():
            raise MissingPlayerAuthority()
        return await _locked_exchange(lease, source, frame)


async def _locked_exchange(lease, source, frame):
    form = "player_form" in frame or "role_session" in frame
    lease.sequence += 1
    lease.write({**frame, "invocation": lease.nonce, "seq": lease.sequence})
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
            if form and reply["error"] == "timeout":
                raise asyncio.TimeoutError
            if reply["error"] == "player_read_unavailable":
                raise MissingPlayerAuthority()
            raise PlayerReadFailed()
        keys = {"source", "invocation", "seq", "body"}
        if form:
            mime = reply.get("mime")
            if type(mime) is not str or not mime.isascii() or not 0 < len(mime) <= 128:
                raise PlayerReadFailed()
            keys.add("mime")
        if set(reply) != keys:
            raise PlayerReadFailed()
        body = base64.b64decode(reply["body"], validate=True)
    except MissingPlayerAuthority:
        raise
    except (ValueError, TypeError, KeyError, binascii.Error):
        raise PlayerReadFailed() from None
    if len(body) > MAX_BODY:
        raise PlayerReadFailed()
    return (body, mime) if form else body
