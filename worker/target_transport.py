"""Delivery to a pre-bound adapter or the owner of a private command result."""

import asyncio
import base64
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from io import BytesIO
from typing import Awaitable, Callable


class UnsupportedMessage(ValueError):
    """The host cannot deliver this reply without losing content."""


_reply = ContextVar("private_command_reply", default=None)
_followup = ContextVar("confirmed_owner_followup", default=None)


@contextmanager
def private_command_reply(event):
    """Only the worker request boundary can establish an owner reply route."""
    key = (event.get("actor_id"), event.get("adapter_id"), event.get("bot_self_id") or "", event.get("message_id"))
    if (event.get("conversation_kind") != "direct" or event.get("group_id")
            or not key[0] or not key[1] or not key[3]):
        raise UnsupportedMessage("incomplete private command route")
    token = _reply.set((asyncio.current_task(), key))
    followup = _followup.set(None)
    try:
        yield
    finally:
        _followup.reset(followup)
        _reply.reset(token)


def current_reply():
    return _reply.get()


def confirm_followup(event):
    """Keep the exact confirmed event, never a caller-selected message ID."""
    route = _reply.get()
    if (
        route is None or route[0] is not asyncio.current_task()
        or event.user_type != "direct" or event.group_id or not event.msg_id
        or (event.user_id, event.bot_id, event.bot_self_id) != route[1][:3]
    ):
        raise UnsupportedMessage("follow-up outside the active private command")
    _followup.set((event, event.msg_id))


def require_private_reply(route, event, kind, recipient):
    task = asyncio.current_task()
    confirmed = _followup.get()
    if (route is None or route is not _reply.get() or task is None or task is not route[0]
            or task.cancelling() or kind != "direct" or event.user_type != kind or event.group_id
            or recipient != route[1][0]
            or (event.user_id, event.bot_id, event.bot_self_id or "") != route[1][:3]
            or (event.msg_id != route[1][3] and (
                not confirmed or event is not confirmed[0] or event.msg_id != confirmed[1]
            ))):
        raise UnsupportedMessage("target outside the active private command")


MAX_FILE_BYTES = 1024 * 1024


def file_payload(content, name):
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 255
        or name in {".", ".."}
        or any(char in "/\\:|" or ord(char) < 32 for char in name)
    ):
        raise UnsupportedMessage("invalid attachment name")
    if not isinstance(content, (bytes, bytearray)) or len(content) > MAX_FILE_BYTES:
        raise UnsupportedMessage("only bounded in-memory attachments are supported")
    return name + "|" + base64.b64encode(content).decode("ascii")


@dataclass(frozen=True)
class BoundTarget:
    kind: str
    recipient: str
    # The transport selects the actual recipient when constructing this
    # callback. No caller-provided destination is forwarded to it.
    emit: Callable[[list], Awaitable[None]]
    images: bool = False

    @staticmethod
    def prepare(message, *, images=False):
        """Validate and detach a frame before any delivery in a batch."""
        from sayu_compat import Message, MAX_INPUT_IMAGE_BYTES, MAX_INPUT_PIXELS, _image_bytes

        items = message if isinstance(message, list) else [message]
        if not 1 <= len(items) <= 32:
            raise UnsupportedMessage("invalid targeted message size")
        parts = []
        text_length = file_bytes = image_bytes = pixels = 0
        for item in items:
            if images and (isinstance(item, bytes) or
                           isinstance(item, str) and item.startswith("base64://")):
                item = Message("image", item)
            elif isinstance(item, str):
                item = Message("text", item)
            if images and isinstance(item, Message) and item.type == "image":
                from PIL import Image

                if not isinstance(item.data, (bytes, str)):
                    raise UnsupportedMessage("expected an inline image")
                raw = _image_bytes(item.data)
                image_bytes += len(raw)
                if image_bytes > MAX_INPUT_IMAGE_BYTES:
                    raise UnsupportedMessage("target images exceed response limit")
                try:
                    with Image.open(BytesIO(raw)) as image:
                        pixels += image.width * image.height
                        if pixels > MAX_INPUT_PIXELS or getattr(image, "is_animated", False):
                            raise UnsupportedMessage("target image exceeds static image limits")
                        image.load()
                except (Image.DecompressionBombError, OSError) as exc:
                    raise UnsupportedMessage("invalid target image") from exc
                item = Message("image", "base64://" + base64.b64encode(raw).decode("ascii"))
                parts.append({"type": item.type, "data": item.data})
                continue
            if not isinstance(item, Message) or not isinstance(item.data, str):
                raise UnsupportedMessage("unsupported targeted message part")
            if item.type == "text":
                text_length += len(item.data)
                if (
                    not item.data.strip()
                    or text_length > 4096
                    or item.data.startswith(("base64://", "file://"))
                ):
                    raise UnsupportedMessage("unsupported targeted text")
            elif item.type == "file":
                name, sep, encoded = item.data.partition("|")
                if not sep or len(encoded) > 4 * (
                    (MAX_FILE_BYTES - file_bytes + 2) // 3
                ):
                    raise UnsupportedMessage("invalid targeted attachment")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except ValueError as exc:
                    raise UnsupportedMessage("invalid targeted attachment") from exc
                file_bytes += len(raw)
                if file_bytes > MAX_FILE_BYTES or item.data != file_payload(raw, name):
                    raise UnsupportedMessage("invalid targeted attachment")
            else:
                raise UnsupportedMessage("unsupported targeted segment")
            parts.append({"type": item.type, "data": item.data})
        combined = "".join(p["data"] for p in parts if p["type"] == "text")
        if re.search(r"ygl[scl]1_[0-9a-f]{64}", combined):
            raise UnsupportedMessage("targeted text contains a private reference")
        return parts

    async def send(self, kind, recipient, message):
        from sayu_compat import Message

        if (kind, recipient) != (self.kind, self.recipient) or not recipient:
            raise UnsupportedMessage("recipient is outside the bound target")
        parts = self.prepare(message, images=self.images)
        delivered = [Message(part["type"], part["data"]) for part in parts]
        await self.emit(parts)
        return delivered
