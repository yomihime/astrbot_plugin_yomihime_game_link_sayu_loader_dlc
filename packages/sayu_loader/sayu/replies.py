"""Create immutable SDK command chains from the worker's closed wire format."""

import base64
import ntpath
import re
from pathlib import PureWindowsPath

from .. import _api_v2 as ygl


class UnsupportedProjection(ValueError):
    pass


def supports_ordered_replies():
    return hasattr(ygl, "CommandReply") and hasattr(ygl, "ReplyPart")


def _decode(value):
    if type(value) is not str or len(value) > 4 * ((4 * 1024 * 1024 + 2) // 3):
        raise UnsupportedProjection("invalid command bytes")
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError:
        raise UnsupportedProjection("invalid command encoding") from None
    if (
        base64.b64encode(raw).decode("ascii") != value
        or re.search(rb"ygl[scl]1_[0-9a-f]{64}", raw)
    ):
        raise UnsupportedProjection("invalid command content")
    return raw


def _part(item, group, *, entry=False):
    if type(item) is not dict or len(item) != 1:
        raise UnsupportedProjection("invalid command part")
    (kind, value), = item.items()
    if kind == "text" and type(value) is str and value and "\0" not in value:
        if entry and not value.strip():
            raise UnsupportedProjection("empty forward entry")
        return ygl.ReplyPart(kind, value)
    if kind == "image" or not entry and kind in ("audio", "video"):
        raw = _decode(value)
        if not raw or (
            kind == "image"
            and not raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a"))
            and not (raw.startswith(b"RIFF") and raw[8:12] == b"WEBP")
        ):
            raise UnsupportedProjection("invalid command media")
        return ygl.ReplyPart(kind, raw)
    if entry:
        raise UnsupportedProjection("invalid forward entry")
    if kind == "node" and type(value) is list and 1 <= len(value) < 32:
        return ygl.ReplyPart("forward", tuple(_part(child, group, entry=True) for child in value))
    if kind == "file" and type(value) is str:
        name, sep, payload = value.partition("|")
        if (
            not sep or not name or not name.isprintable() or name.strip() != name
            or name.endswith(".") or len(name.encode("utf-8")) > 255
            or any(c in '<>:"/\\|?*' for c in name)
            or (ntpath.isreserved(name) if hasattr(ntpath, "isreserved") else PureWindowsPath(name).is_reserved())
        ):
            raise UnsupportedProjection("invalid command file")
        return ygl.ReplyPart(kind, _decode(payload), name)
    if group and kind in ("mention_sender", "quote_command") and value is True:
        return ygl.ReplyPart(kind)
    raise UnsupportedProjection("unsupported command segment")


def command_reply(frames, view):
    if (
        not supports_ordered_replies()
        or getattr(view, "origin", None) != "command"
        or getattr(view, "parent_id", None) is not None
        or getattr(view, "grant_id", None) is not None
        or view.conversation_kind not in ("direct", "group")
        or not view.actor_id or not view.adapter_id or not view.conversation_id
    ):
        raise UnsupportedProjection("exact command reply unavailable")
    return ordered_reply(frames, command_in_group=view.conversation_kind == "group")


def ordered_reply(frames, *, command_in_group=False):
    """Decode notifications without permitting references to a past command."""
    if not supports_ordered_replies() or type(frames) is not list or not 1 <= len(frames) <= 32:
        raise UnsupportedProjection("invalid message frames")
    messages = []
    visible = []
    total = files = count = characters = 0
    for frame in frames:
        if type(frame) is not list or not frame or count + len(frame) > 32:
            raise UnsupportedProjection("invalid command frame")
        parts = tuple(_part(item, command_in_group) for item in frame)
        content = False
        for outer in parts:
            entries = outer.data if outer.kind == "forward" else (outer,)
            count += len(entries) + (outer.kind == "forward")
            if count > 32:
                raise UnsupportedProjection("reply exceeds command part budget")
            for part in entries:
                if part.kind == "text":
                    content |= bool(part.data.strip())
                    characters += len(part.data)
                    visible.append(part.data)
                elif part.kind in ("file", "audio", "video", "image"):
                    content = True
                    total += len(part.data)
                    if part.kind == "file":
                        visible.append(part.name)
                        files += len(part.data)
        if not content:
            raise UnsupportedProjection("empty command frame")
        if characters > 16384:
            raise UnsupportedProjection("command text exceeds delivery budget")
        if files > 1024 * 1024 or total > 4 * 1024 * 1024:
            raise UnsupportedProjection("command media exceeds delivery budget")
        messages.append(parts)
    text = "".join(visible)
    if re.search(r"ygl[scl]1_[0-9a-f]{64}", text):
        raise UnsupportedProjection("invalid command text")
    return ygl.CommandReply(tuple(messages))
