"""Project verified SDK inputs into stable, profile-local adapter identities."""

import base64
import hmac
import json
import os
import tempfile
from pathlib import Path

from .. import _api_v2 as ygl
from .replies import UnsupportedProjection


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


def _opaque(salt, context, field, value):
    if value is None:
        return ""
    return hmac.new(
        salt, json.dumps([getattr(context, "adapter_id", None), field, str(value)]).encode(),
        "sha256",
    ).hexdigest()[:24]


def project_event(salt, context):
    def opaque(field):
        return _opaque(salt, context, field, getattr(context, field, None))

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


def project_input(salt, view, snapshot):
    """Map references consistently without giving the plugin raw participant IDs."""
    if (
        type(snapshot) is not ygl.CommandInput
        or type(snapshot.parts) is not tuple or len(snapshot.parts) > 24
        or snapshot.group_role not in (None, "member", "admin", "owner")
        or snapshot.group_role and view.conversation_kind != "group"
    ):
        raise UnsupportedProjection("invalid command input")
    facts = {}
    if snapshot.text_offset:
        facts["text_offset"] = snapshot.text_offset
    if snapshot.group_role:
        facts["group_role"] = snapshot.group_role
    if snapshot.sender_name:
        facts["sender_name"] = snapshot.sender_name

    def message_id(value):
        return _opaque(salt, view, "message_id", json.dumps([view.conversation_id, value]))

    if snapshot.message_ref:
        facts["message_id"] = message_id(snapshot.message_ref)

    parts = []
    total = files = count = 0
    for item in snapshot.parts:
        if type(item) is ygl.MessageReference:
            if item.kind == "reply":
                parts.append({"kind": "quote_id", "data": message_id(item.value)})
            elif item.kind == "mention":
                if item.value == view.bot_self_id:
                    parts.append({"kind": "mention_receiver"})
                else:
                    value = "all" if item.value == "all" else _opaque(
                        salt, view, "actor_id", f"{view.adapter_id}:{item.value}"
                    )
                    parts.append({"kind": "mention", "data": value})
            else:
                raise UnsupportedProjection("invalid command reference")
            continue
        if (
            type(item) is not ygl.MessageAttachment
            or item.kind not in ("image", "audio", "video", "file")
            or type(item.data) is not bytes or not item.data
        ):
            raise UnsupportedProjection("invalid attachment")
        count += 1
        total += len(item.data)
        if item.kind == "file":
            files += len(item.data)
        if count > 8 or total > 4 * 1024 * 1024 or files > 1024 * 1024:
            raise UnsupportedProjection("oversized attachments")
        part = {"kind": item.kind, "data": base64.b64encode(item.data).decode("ascii")}
        if item.kind == "file":
            part["name"] = item.name
        parts.append(part)
    return facts, parts
