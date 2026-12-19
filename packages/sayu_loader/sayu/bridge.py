"""Bind worker callbacks to one live invocation and project host identities."""

import hmac
import json
import os
import re
import tempfile
from pathlib import Path
from typing import NamedTuple

from .. import _api_v2 as ygl
from .anonymous_http import AnonymousReads
from .anonymous_sources import route_for_read
from .player_http import PlayerReads
from .player_sources import FORM_CAPABILITY, PLAYER_BINDINGS


def profile_salt(data):
    """The running worker holds the profile lock before this call."""
    path = Path(data).with_name(Path(data).name + ".identity")
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
        try:
            pending.write_bytes(os.urandom(32))
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
    salt = path.read_bytes()
    if len(salt) != 32:
        raise ValueError("invalid profile identity salt")
    return salt


def project_event(salt, context):
    def opaque(field):
        value = getattr(context, field, None)
        if value is None:
            return ""
        return hmac.new(
            salt,
            json.dumps(
                [getattr(context, "adapter_id", None), field, str(value)]
            ).encode(),
            "sha256",
        ).hexdigest()[:24]

    kind = getattr(context, "conversation_kind", None)
    if kind not in ("group", "direct"):
        kind = ""
    event = {
        "actor_id": opaque("actor_id"),
        "conversation_kind": kind,
        "adapter_id": getattr(context, "adapter_id", None) or "astrbot",
        "group_id": opaque("conversation_id") if kind == "group" else "",
        "message_id": opaque("invocation_id"),
    }
    if (
        getattr(context, "origin", None) == "command"
        and getattr(context, "parent_id", None) is None
    ):
        bot_self_id = getattr(context, "bot_self_id", None)
        if bot_self_id is not None:
            if not isinstance(bot_self_id, str):
                raise ValueError("invalid command receiver identity")
            event["bot_self_id"] = bot_self_id
    return event


class OwnerDialogue:
    """Correlate worker prompts with one bound owner command, never a supplied target."""

    def __init__(self, scope):
        self.scope = scope
        self.nonce = os.urandom(16).hex()
        self.sequence = 0

    async def reply(self, frame):
        if (
            frame.keys() != {"ask", "invocation", "seq", "timeout"}
            or frame["invocation"] != self.nonce
            or type(frame["seq"]) is not int
            or frame["seq"] != self.sequence + 1
            or type(frame["timeout"]) not in (int, float)
            or not 0 <= frame["timeout"] <= 300
            or type(frame["ask"]) is not str
            or len(frame["ask"]) > 2048
            or re.search(r"ygl[scl]1_[0-9a-f]{64}", frame["ask"])
        ):
            raise ValueError("invalid owner prompt")
        self.sequence += 1
        ask = getattr(getattr(self.scope, "message", None), "ask", None)
        if not callable(ask):
            raise ygl.ServiceUnavailable()
        answer = await ask(frame["ask"], timeout=frame["timeout"])
        receipt = {"invocation": self.nonce, "seq": self.sequence}
        if answer is None:
            return {**receipt, "timeout": True}
        if (
            type(answer.text) is not str or not answer.text.strip()
            or len(answer.text) > 16384
            or re.search(r"ygl[scl]1_[0-9a-f]{64}", answer.text)
            or type(answer.event_ref) is not str or not answer.event_ref
        ):
            raise ygl.AccessDenied()
        message_id = hmac.new(
            self.nonce.encode(), answer.event_ref.encode(), "sha256"
        ).hexdigest()[:24]
        return {**receipt, "text": answer.text, "message_id": message_id}


class InvocationBridge(NamedTuple):
    request: dict
    dialogue: OwnerDialogue | None
    player: PlayerReads | None
    reads: AnonymousReads | None

    def callback(self, frame):
        if "ask" in frame:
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
    # This bit is minted only after binding the live SDK invocation.
    request = {
        k: v for k, v in request.items()
        if k not in ("owner_action", "anonymous_invocation", "player_invocation", "dialogue_invocation")
    }
    scope = None
    dialogue = None
    if owner_context is not None:
        # Recheck Core's live owner proof after waiting for the worker.
        scope = await module.services.scopes.bind(owner_context)
        if (
            scope.invocation is not owner_context
            or getattr(owner_context, "origin", None) != "command"
            or getattr(owner_context, "parent_id", None) is not None
            or request.get("private_image") is not True
            or request.get("capability_id")
            != getattr(owner_context, "capability_id", None)
            or request.get("event") != module.event(owner_context, True)
        ):
            raise ygl.AccessDenied()
        request = {**request, "owner_action": True}
        event = request["event"]
        if (
            event.get("bot_self_id") and event["message_id"]
            and event["conversation_kind"] == "direct"
            and owner_context.actor_id and owner_context.adapter_id
            and owner_context.conversation_id
            and getattr(owner_context, "grant_id", None) is None
            and request["capability_id"] != FORM_CAPABILITY
        ):
            dialogue = OwnerDialogue(scope)
            request["dialogue_invocation"] = dialogue.nonce
    player = None
    route = PLAYER_BINDINGS.get((module.key, request.get("capability_id")))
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
        player = PlayerReads(route, nonce, getattr(scope, "http", None))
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
