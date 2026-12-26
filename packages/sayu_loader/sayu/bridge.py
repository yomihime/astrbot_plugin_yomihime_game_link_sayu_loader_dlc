"""Bind worker callbacks to one live invocation and project host identities."""

import hmac
import os
import re
from typing import NamedTuple

from .. import _api_v2 as ygl
from .anonymous_http import AnonymousReads
from .anonymous_sources import route_for_read
from .events import project_input
from .player_http import PlayerReads
from .player_sources import FORM_CAPABILITY, PLAYER_BINDINGS
from .replies import UnsupportedProjection, command_reply, supports_ordered_replies


class OwnerDialogue:
    """Correlate prompts with one bound sender, bot and conversation."""

    def __init__(self, scope, salt=None):
        self.scope = scope
        self.salt = salt
        self.nonce = os.urandom(16).hex()
        self.sequence = 0

    async def reply(self, frame):
        if "send_reply" in frame:
            if (
                frame.keys() != {"send_reply", "invocation", "seq"}
                or frame["invocation"] != self.nonce
                or type(frame["seq"]) is not int
                or frame["seq"] != self.sequence + 1
            ):
                raise ValueError("invalid intermediate reply")
            reply = command_reply(frame["send_reply"], self.scope.invocation)
            self.sequence += 1
            send = getattr(self.scope.message, "send_reply", None)
            if not callable(send):
                raise ygl.ServiceUnavailable()
            status = await send(reply)
            if type(status) is not ygl.NotificationStatus:
                raise ygl.ServiceUnavailable()
            return {"invocation": self.nonce, "seq": self.sequence, "status": status.value}
        if (
            frame.keys() != {"ask", "invocation", "seq", "timeout"}
            or frame["invocation"] != self.nonce
            or type(frame["seq"]) is not int
            or frame["seq"] != self.sequence + 1
            or type(frame["timeout"]) not in (int, float)
            or not 0 <= frame["timeout"] <= 300
        ):
            raise ValueError("invalid command prompt")
        prompt = frame["ask"]
        if type(prompt) is list:
            prompt = command_reply(prompt, self.scope.invocation)
        elif (
            type(prompt) is not str or len(prompt) > 2048
            or re.search(r"ygl[scl]1_[0-9a-f]{64}", prompt)
        ):
            raise ValueError("invalid command prompt")
        self.sequence += 1
        ask = getattr(getattr(self.scope, "message", None), "ask", None)
        if not callable(ask):
            raise ygl.ServiceUnavailable()
        answer = await ask(prompt, timeout=frame["timeout"])
        receipt = {"invocation": self.nonce, "seq": self.sequence}
        if answer is None:
            return {**receipt, "timeout": True}
        if (
            type(answer.text) is not str
            or len(answer.text) > 16384
            or re.search(r"ygl[scl]1_[0-9a-f]{64}", answer.text)
            or type(answer.event_ref) is not str or not answer.event_ref
        ):
            raise ygl.AccessDenied()
        message_id = hmac.new(
            self.nonce.encode(), answer.event_ref.encode(), "sha256"
        ).hexdigest()[:24]
        snapshot = getattr(answer, "command_input", None)
        if snapshot is not None:
            facts, parts = project_input(self.salt, self.scope.invocation, snapshot)
            message_id = facts.pop("message_id", message_id)
            receipt["sender"] = facts
            if parts:
                receipt["attachments"] = parts
        if not answer.text.strip() and not receipt.get("attachments"):
            raise ygl.AccessDenied()
        return {**receipt, "text": answer.text, "message_id": message_id}


class InvocationBridge(NamedTuple):
    request: dict
    dialogue: OwnerDialogue | None
    player: PlayerReads | None
    reads: AnonymousReads | None

    def callback(self, frame):
        if "ask" in frame or "send_reply" in frame:
            if self.dialogue is None:
                raise ValueError("prompt outside owner invocation")
            return self.dialogue
        if frame.keys() & {
            "player_get", "player_form", "role_session", "owner_form", "player_reference"
        }:
            if self.player is None:
                raise ValueError("player read outside authorized account invocation")
            return self.player
        if "get" in frame:
            if self.reads is None:
                raise ValueError("worker read outside bound invocation")
            return self.reads
        return None

    def close(self):
        if self.reads is not None:
            self.reads.close()


async def bind_invocation(module, request, owner_context, context):
    # These fields are minted only after binding the live SDK invocation.
    request = {
        k: v for k, v in request.items()
        if k not in (
            "owner_action", "public_command", "ordered_reply", "attachments",
            "anonymous_invocation", "player_invocation", "dialogue_invocation",
        )
    }
    scope = None
    dialogue = None
    if owner_context is not None:
        # Recheck Core's live owner proof after waiting for the worker.
        scope = await module.services.scopes.bind(owner_context)
        if (
            owner_context is not context
            or scope.invocation is not owner_context
            or getattr(owner_context, "origin", None) != "command"
            or getattr(owner_context, "parent_id", None) is not None
            or request.get("private_image") is not True
            or request.get("capability_id")
            != getattr(owner_context, "capability_id", None)
            or request.get("event") != module.event(owner_context, True)
        ):
            raise ygl.AccessDenied()
        request = {**request, "owner_action": True}
    elif (
        supports_ordered_replies()
        and getattr(context, "origin", None) == "command"
        and getattr(context, "parent_id", None) is None
        and getattr(context, "grant_id", None) is None
        and request.get("private_image") is False
        and request.get("capability_id") == "query"
        and context.capability_id == "query"
        and context.actor_id and context.adapter_id and context.conversation_id
        and getattr(context, "conversation_kind", None) in ("direct", "group")
    ):
        scope = await module.services.scopes.bind(context)
        if scope.invocation is not context or request.get("event") != module.event(context):
            raise ygl.AccessDenied()
        request["public_command"] = True
    if scope is not None and request["capability_id"] != FORM_CAPABILITY:
        event = request["event"]
        if (
            event["message_id"] and scope.invocation.actor_id and scope.invocation.adapter_id
            and scope.invocation.conversation_id
            and getattr(scope.invocation, "grant_id", None) is None
            and (
                request.get("public_command")
                or event["conversation_kind"] == "direct" and not event["group_id"]
            )
        ):
            if supports_ordered_replies():
                request["ordered_reply"] = True
            if hasattr(ygl, "CommandInput"):
                try:
                    inputs = await scope.message.command_input()
                except ygl.ServiceUnavailable:
                    raise UnsupportedProjection("host cannot read command input") from None
                facts, parts = project_input(module.salt, scope.invocation, inputs)
                request["event"] = event = {**event, **facts}
                if parts:
                    request["attachments"] = parts
            if event.get("bot_self_id"):
                dialogue = OwnerDialogue(scope, module.salt)
                request["dialogue_invocation"] = dialogue.nonce
    player = None
    capability = request.get("capability_id")
    policies = module.player_policies if capability == "account" else ()
    route = module.key if policies else PLAYER_BINDINGS.get((module.key, capability))
    if owner_context is not None and route is not None:
        event = request["event"]
        if (
            context.module_id != f"sayu_loader/{route}"
            or not context.actor_id
            or not context.adapter_id
            or not context.conversation_id
            or event["conversation_kind"] != "direct"
            or event["group_id"]
        ):
            raise ygl.AccessDenied()
        nonce = os.urandom(16).hex()
        player = PlayerReads(route, nonce, getattr(scope, "http", None), policies=policies)
        request["player_invocation"] = nonce
    reads = None
    route = route_for_read(module.key, context)
    if route is not None:
        if (
            context.module_id != f"sayu_loader/{route}"
            or context.capability_id != request.get("capability_id")
        ):
            raise ygl.AccessDenied()
        if scope is None:
            scope = await module.services.scopes.bind(context)
        if scope.invocation is not context:
            raise ygl.AccessDenied()
        nonce = os.urandom(16).hex()
        reads = AnonymousReads(route, nonce, scope.http, context)
        request["anonymous_invocation"] = nonce
    return InvocationBridge(request, dialogue, player, reads)
