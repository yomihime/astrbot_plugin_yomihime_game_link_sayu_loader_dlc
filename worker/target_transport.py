"""Delivery to a pre-bound adapter or the sender's exact command thread."""

import asyncio
import base64
import ntpath
import re
from contextlib import contextmanager
from contextvars import ContextVar
from sayu_api.callbacks import command_task
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from io import BytesIO
from typing import Awaitable, Callable


class UnsupportedMessage(ValueError):
    """The host cannot deliver this reply without losing content."""


_reply = ContextVar("command_reply", default=None)
_followup = ContextVar("confirmed_command_followup", default=None)


@dataclass(eq=False, slots=True)
class ReplyRoute:
    task: asyncio.Task
    actor: str
    adapter: str
    receiver: str
    message: str
    group: str
    ordered: bool
    frames: list = field(default_factory=list)
    pending_parts: list | None = field(default=None, repr=False)
    destinations: frozenset = field(default_factory=frozenset, repr=False)
    unconfirmed_reply: bool = False
    connection: object | None = None
    group_role: str | None = None
    notification_accepted: bool = False

    @property
    def kind(self):
        return "group" if self.group else "direct"

    def matches(self, ev):
        return (
            self.task is command_task() and not self.task.cancelling()
            and _reply.get() is self
            and (ev.user_id, ev.bot_id, ev.bot_self_id or "", ev.group_id or "", ev.user_type)
            == (self.actor, self.adapter, self.receiver, self.group, self.kind)
        )


@contextmanager
def command_reply(event, *, ordered):
    """Only the worker request boundary establishes this unforgeable route."""
    route = ReplyRoute(
        asyncio.current_task(), event.get("actor_id"), event.get("adapter_id"),
        event.get("bot_self_id") or "", event.get("message_id"),
        event.get("group_id") or "", ordered, group_role=event.get("group_role"),
    )
    if (
        event.get("conversation_kind") != route.kind
        or not route.actor or not route.adapter or not route.message
        or _reply.get() is not None
    ):
        raise UnsupportedMessage("incomplete or overlapping command route")
    token = _reply.set(route)
    followup = _followup.set(None)
    try:
        yield route
    finally:
        _followup.reset(followup)
        _reply.reset(token)


@contextmanager
def private_command_reply(event):
    if event.get("conversation_kind") != "direct" or event.get("group_id"):
        raise UnsupportedMessage("incomplete private command route")
    with command_reply(event, ordered=False) as route:
        yield route


def current_reply():
    return _reply.get()


def confirm_followup(event):
    """Keep the exact confirmed event, never a caller-selected message ID."""
    route = _reply.get()
    if route is None or not route.matches(event) or not event.msg_id:
        raise UnsupportedMessage("follow-up outside the active command")
    _followup.set((event, event.msg_id))


def require_private_reply(route, event, kind, recipient):
    if kind != "direct":
        raise UnsupportedMessage("private target required")
    require_reply(route, event, kind, recipient)


def require_reply(route, event, kind, recipient):
    confirmed = _followup.get()
    if (route is None or not route.matches(event) or route.kind != kind
            or recipient != (route.group or route.actor)
            or (event.msg_id != route.message and (
                not confirmed or event is not confirmed[0] or event.msg_id != confirmed[1]
            ))):
        raise UnsupportedMessage("target outside the active command")


MAX_FILE_BYTES = 1024 * 1024


def file_payload(content, name):
    if (
        not isinstance(name, str)
        or not name
        or not name.isprintable() or name != name.strip()
        or len(name.encode("utf-8")) > 255
        or name.endswith(".")
        or (ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else PureWindowsPath(name).is_reserved())
        or any(char in '<>:"/\\|?*' for char in name)
    ):
        raise UnsupportedMessage("invalid attachment name")
    if not isinstance(content, (bytes, bytearray)) or len(content) > MAX_FILE_BYTES:
        raise UnsupportedMessage("only bounded in-memory attachments are supported")
    return name + "|" + base64.b64encode(content).decode("ascii")


def decode_attachment(value, remaining=MAX_FILE_BYTES):
    if not isinstance(value, str):
        raise UnsupportedMessage("invalid attachment")
    name, sep, encoded = value.partition("|")
    if not sep or len(encoded) > 4 * ((remaining + 2) // 3):
        raise UnsupportedMessage("invalid attachment")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise UnsupportedMessage("invalid attachment") from exc
    if (
        len(raw) > remaining or value != file_payload(raw, name)
        or re.search(rb"ygl[scl]1_[0-9a-f]{64}", raw)
        or re.search(r"ygl[scl]1_[0-9a-f]{64}", name)
    ):
        raise UnsupportedMessage("invalid attachment")
    return raw


def image_pixels(raw, *, used=0, animated=False):
    """Decode the first frame within the worker's pixel budget before dispatch."""
    from PIL import Image
    from sayu_compat import MAX_INPUT_PIXELS

    if re.search(rb"ygl[scl]1_[0-9a-f]{64}", raw):
        raise UnsupportedMessage("invalid image content")
    try:
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
            pixels = used + image.width * image.height
            if pixels > MAX_INPUT_PIXELS or not animated and getattr(image, "is_animated", False):
                raise UnsupportedMessage("target image exceeds image limits")
            image.load()
            return pixels
    except (Image.DecompressionBombError, OSError, EOFError, SyntaxError) as exc:
        raise UnsupportedMessage("invalid target image") from exc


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
        from sayu_compat import Message, MAX_INPUT_IMAGE_BYTES, _image_bytes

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
                if not isinstance(item.data, (bytes, str)):
                    raise UnsupportedMessage("expected an inline image")
                raw = _image_bytes(item.data)
                image_bytes += len(raw)
                if image_bytes > MAX_INPUT_IMAGE_BYTES:
                    raise UnsupportedMessage("target images exceed response limit")
                pixels = image_pixels(raw, used=pixels)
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
                file_bytes += len(decode_attachment(item.data, MAX_FILE_BYTES - file_bytes))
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
