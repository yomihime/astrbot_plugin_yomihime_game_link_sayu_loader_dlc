"""One declared SDK service read, mediated by the Core dependency invoker."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import hmac
import json
import os

from .. import _api_v2 as ygl


def _values(value, *, display, depth=0):
    """FieldsBlock represents exact decimal numbers and immutable collections."""
    if depth > 24:
        raise ValueError("service result nesting limit")
    if value is None or type(value) in (str, int, bool):
        return value
    if display and type(value) is float:
        number = Decimal(str(value))
        if number.is_finite():
            return number
    if not display and type(value) is Decimal and value.is_finite():
        return float(value)
    if isinstance(value, Mapping) and all(type(key) is str for key in value):
        return {key: _values(v, display=display, depth=depth + 1) for key, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_values(v, display=display, depth=depth + 1) for v in value]
    raise ValueError("unsupported service result")


@dataclass
class _Pending:
    """Restrict a Core-authorized read to the live local caller that requested it."""

    caller: object
    revision: int
    target: str
    operation: str
    digest: bytes
    claimed: bool = False


# A third module declaring a dependency on the same target does not acquire
# this package's private service edge. Store no payloads, identities or results.
_pending = {}


class ServiceReads:
    def __init__(self, module, scope):
        self.module = module
        self.revision = module.revision
        self.scope = scope
        self.nonce = os.urandom(16).hex()
        self.sequence = 0

    async def exchange(self, frame, receive, send):
        """Cancel a pending dependency when the plugin leaves its local timeout.

        The worker holds the shared reply lock until it has consumed exactly
        one answer. It signals cancellation before draining, or acknowledges
        the answer afterwards. Waiting for that marker on both paths keeps
        a late cancellation out of the next exchange.
        """
        envelope = {"invocation": self.nonce, "seq": self.sequence + 1}

        async def cancelled():
            marker = await receive()
            if (marker.keys() != {"invocation", "seq", "meta_cancelled"}
                    or marker["invocation"] != self.nonce
                    or type(marker["seq"]) is not int or marker["seq"] != envelope["seq"]
                    or type(marker["meta_cancelled"]) is not bool):
                raise ValueError("invalid service completion")
            return marker["meta_cancelled"]

        async with asyncio.TaskGroup() as group:
            result = group.create_task(self.reply(frame))
            signal = group.create_task(cancelled())
            done, _ = await asyncio.wait((result, signal), return_when=asyncio.FIRST_COMPLETED)
            if signal in done:
                if not signal.result():
                    raise ValueError("early service acknowledgement")
                result.cancel()
                await send(dict(envelope, error="cancelled"))
            else:
                await send(result.result())
                await signal

    async def reply(self, frame):
        self.sequence += 1
        if (frame.keys() != {"meta_read", "invocation", "seq", "payload"}
                or type(frame["invocation"]) is not str
                or not hmac.compare_digest(frame["invocation"], self.nonce)
                or type(frame["seq"]) is not int or frame["seq"] != self.sequence
                or type(frame["meta_read"]) is not list or len(frame["meta_read"]) != 2
                or not all(type(x) is str for x in frame["meta_read"])
                or type(frame["payload"]) is not dict):
            raise ValueError("invalid service request")
        envelope = {"invocation": self.nonce, "seq": self.sequence}
        edge = self.module.service_reads.get(tuple(frame["meta_read"]))
        if edge is None:
            return dict(envelope, error="disconnected")
        target, operation = edge
        payload = json.dumps(frame["payload"], ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        raw = payload.encode()
        if len(raw) > 8192:
            return dict(envelope, error="unsupported")
        caller = self.scope.invocation
        key = caller.invocation_id
        if (self.module.revision != self.revision or self.module.generation is None or key in _pending
                or caller.capability_id != "direct" or caller.module_id != f"sayu_loader/{self.module.key}"):
            raise ygl.AccessDenied()
        ref = ygl.CapabilityReference(f"sayu_loader/{target}", operation)
        ticket = _Pending(self.module, self.revision, target, operation, sha256(raw).digest())
        _pending[key] = ticket
        try:
            result = await self.scope.dependencies.invoke(caller, ref, {"payload": payload})
        except asyncio.CancelledError:
            # Core owns the dependency task. Stopping just the provider can
            # cancel that task while the calling command is still live.
            if (asyncio.current_task().cancelling() or self.module.revision != self.revision
                    or self.module.generation is None):
                raise
            return dict(envelope, error="disconnected")
        finally:
            del _pending[key]
        if result.status is not ygl.ResultStatus.SUCCESS:
            code = result.error.code if result.error else None
            return dict(envelope, error={
                ygl.ErrorCode.MODULE_UNAVAILABLE: "disconnected",
                ygl.ErrorCode.NOT_FOUND: "disconnected",
                ygl.ErrorCode.UNSUPPORTED: "unsupported",
            }.get(code, "failed"))
        if (not ticket.claimed or self.module.revision != self.revision
                or result.privacy is not ygl.Privacy.PRIVATE
                or result.document is None or result.document.privacy is not ygl.Privacy.PRIVATE
                or len(result.document.ordered_blocks) != 1):
            raise ygl.AccessDenied()
        block, = result.document.ordered_blocks
        if not isinstance(block, ygl.FieldsBlock) or block.fields.keys() != {"result"}:
            raise ValueError("malformed service response")
        return dict(envelope, result=_values(block.fields["result"], display=False))


async def admit_read(module, request, context):
    # Bind the child *after* waiting for the provider's worker. A queued child
    # may outlive cancellation, disable or replacement of the parent.
    if context is None or context.origin != "command" or not context.parent_id:
        raise ygl.AccessDenied()
    scope = await module.services.scopes.bind(context)
    ticket = _pending.get(context.parent_id)
    if (scope.invocation is not context or ticket is None or ticket.claimed
            or module.key != ticket.target or context.module_id != f"sayu_loader/{module.key}"
            or context.capability_id != ticket.operation or request["capability_id"] != ticket.operation
            or ticket.caller.revision != ticket.revision or ticket.caller.generation is None
            or not context.actor_id or not context.adapter_id or not context.conversation_id
            or sha256(request["payload"].encode()).digest() != ticket.digest):
        raise ygl.AccessDenied()
    ticket.claimed = True
    event = module.event(context, True)
    return {
        "op": "service_read", "capability_id": ticket.operation,
        "payload": json.loads(request["payload"]),
        "actor_id": event["actor_id"], "adapter_id": event["adapter_id"],
    }


class ServiceProvider:
    """A dependency-only handler. The child receives no chat or credential port."""

    def __init__(self, module, operation):
        self.module = module
        self.operation = operation

    async def invoke(self, context, parameters):
        module = self.module
        revision = module.revision
        if module.generation is None:
            raise ygl.ServiceUnavailable()
        if not context.parent_id or context.capability_id != self.operation:
            raise ygl.AccessDenied()
        task = asyncio.current_task()
        module.tasks.add(task)
        try:
            reply = await module.exchange(
                {"op": "service_read", "capability_id": self.operation, "payload": parameters["payload"]},
                revision=revision, invocation_context=context,
            )
        finally:
            module.tasks.discard(task)
        if revision != module.revision or module.generation is None:
            raise ygl.ServiceUnavailable()
        if reply.keys() != {"service_result"}:
            error = {
                "unknown_service": ygl.ErrorCode.NOT_FOUND,
                "missing_port": ygl.ErrorCode.UNSUPPORTED,
            }.get(reply.get("error"), ygl.ErrorCode.UPSTREAM_ERROR)
            return ygl.CapabilityResult(
                context.invocation_id, ygl.ResultStatus.ERROR, privacy=ygl.Privacy.PRIVATE,
                error=ygl.ErrorDetail(error, "服务读取失败。"),
            )
        result = _values(reply["service_result"], display=True)
        document = ygl.DisplayDocument(
            "服务查询", module.key, (ygl.FieldsBlock({"result": result}),), privacy=ygl.Privacy.PRIVATE,
        )
        return ygl.CapabilityResult(
            context.invocation_id, ygl.ResultStatus.SUCCESS, document=document, privacy=ygl.Privacy.PRIVATE,
        )
