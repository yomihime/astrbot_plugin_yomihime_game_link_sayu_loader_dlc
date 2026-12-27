"""SDK service reads on the current command's private worker channel."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import re
import sys

from gscore_sdk.runtime import RpcChannelClosedError, RpcRemoteError

from plugin_bindings import binding_scope
from port_errors import Unsupported
from reply_stream import read_reply, reply_channel, reply_lock
from sayu_api.callbacks import command_task
from service_settings import management_scope


@dataclass
class _Channel:
    task: asyncio.Task
    nonce: str
    write: object
    sequence: int = 0
    closed: bool = False


_channel = ContextVar("service_read_channel", default=None)


@contextmanager
def service_channel(request, write):
    nonce = request.get("service_invocation")
    if (not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce)
            or not callable(write) or _channel.get() is not None):
        raise Unsupported("invalid service read context")
    channel = _Channel(asyncio.current_task(), nonce, write)
    token = _channel.set(channel)
    try:
        with reply_channel():
            yield
    finally:
        channel.closed = True
        _channel.reset(token)


def _check_data(value, limit):
    """Allow only bounded JSON. Owner references must stay in their issuing worker."""
    try:
        data = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (RecursionError, TypeError, ValueError):
        raise Unsupported("service requires JSON data") from None
    if len(data) > limit or re.search(r"ygl[scl]1_[0-9a-f]{64}", data):
        raise Unsupported("service data outside the authorized projection")


async def read_service(plugin, service, payload):
    channel = _channel.get()
    if channel is None:
        raise RpcChannelClosedError(f"Worker {plugin} is not connected")
    if channel.closed or command_task() is not channel.task:
        raise Unsupported("service read outlived the caller")
    if type(payload) is not dict or not all(isinstance(x, str) and len(x) <= 128 for x in (plugin, service)):
        raise Unsupported("invalid SDK service arguments")
    _check_data(payload, 8192)
    async with reply_lock():
        if channel.closed or command_task() is not channel.task:
            raise Unsupported("service read outlived the caller")
        channel.sequence += 1
        envelope = {"invocation": channel.nonce, "seq": channel.sequence}

        def cancel():
            channel.write({**envelope, "meta_cancelled": True})

        channel.write({**envelope, "meta_read": [plugin, service], "payload": payload})
        line = await read_reply(sys.stdin.buffer, 131073, revoke=cancel)
        channel.write({**envelope, "meta_cancelled": False})
    if not line.endswith(b"\n") or len(line) > 131072:
        raise Unsupported("invalid dependency response")
    response = json.loads(line)
    if (type(response) is not dict or response.get("invocation") != channel.nonce
            or type(response.get("seq")) is not int or response.get("seq") != envelope["seq"]):
        raise Unsupported("service response belongs to another request")
    if response.keys() == envelope.keys() | {"result"}:
        return response["result"]
    if response.keys() == envelope.keys() | {"error"}:
        if response["error"] == "disconnected":
            raise RpcChannelClosedError(f"Worker {plugin} is not connected")
        if response["error"] == "unsupported":
            raise RpcRemoteError("Unsupported", "SDK service read unavailable")
        if response["error"] == "failed":
            raise RpcRemoteError("ServiceError", "SDK service read failed")
    raise Unsupported("SDK service read unavailable")


async def serve_read(supervisor, request):
    from game_profile import SERVICE_EXPORTS

    if (request.keys() != {"op", "capability_id", "actor_id", "adapter_id", "payload"}
            or type(request["payload"]) is not dict
            or not all(type(request[k]) is str and request[k] for k in ("actor_id", "adapter_id", "capability_id"))
            or request["capability_id"] not in SERVICE_EXPORTS):
        raise Unsupported("undeclared SDK service read")
    _check_data(request["payload"], 8192)
    plugin, service = SERVICE_EXPORTS[request["capability_id"]]
    # Dependency calls inherit the target's pseudonymous user partition but
    # never its account, settings write, conversation or outgoing service grants.
    with management_scope(service_read=True), binding_scope(
        request["actor_id"], request["adapter_id"], True, uid_read=False,
    ):
        try:
            result = await supervisor.call_plugin_service(plugin, service, request["payload"])
        except RpcChannelClosedError:
            return {"error": "unknown_service"}
        _check_data(result, 65536)
        return {"service_result": result}
