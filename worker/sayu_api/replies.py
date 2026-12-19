"""Translate bounded command parts without trusting adapter IDs from a plugin."""

import base64
import re

from target_transport import UnsupportedMessage, decode_attachment, require_reply


def _origin(route, event):
    require_reply(route, event, event.user_type, event.group_id or event.user_id)
    if not route.ordered:
        raise UnsupportedMessage("structured command delivery is unavailable")


def append_segment(route, event, kind, value, output):
    _origin(route, event)
    if kind == "file":
        decode_attachment(value)
        output.append({"file": value})
    elif kind in ("record", "video") and isinstance(value, str) and value.startswith("base64://"):
        encoded = value[9:]
        if not 0 < len(encoded) <= 4 * ((4 * 1024 * 1024 + 2) // 3):
            raise UnsupportedMessage("media exceeds response limit")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise UnsupportedMessage("invalid media encoding") from None
        if len(raw) > 4 * 1024 * 1024 or encoded != base64.b64encode(raw).decode("ascii"):
            raise UnsupportedMessage("invalid media")
        output.append({"audio" if kind == "record" else kind: encoded})
    elif kind == "at" and route.group and value == route.actor:
        output.append({"mention_sender": True})
    elif (
        kind in ("reply", "reply_id") and route.group
        and value == event.msg_id == route.message
    ):
        output.append({"quote_command": True})
    else:
        raise UnsupportedMessage("unbound command segment")


def decorate(frames, route, ev, *, explicit, automatic):
    """Apply native decoration once, without changing the caller's messages."""
    if ev.user_type != "group" or not (explicit or automatic):
        return
    from gsuid_core.utils.plugins_config.gs_config import sp_config

    def option(name):
        return sp_config.get_config(name).data

    mention = automatic and not explicit and option("ReplyWithMention") and bool(ev.user_id)
    quote = automatic and option("ReplyWithQuote") and bool(ev.msg_id) and not any(
        "quote_command" in p for frame in frames for p in frame
    )
    if not (explicit or mention or quote):
        return
    _origin(route, ev)
    if quote and ev.msg_id != route.message:
        raise UnsupportedMessage("follow-up quote is not the original command")
    last = option("AtSenderPos") == "消息最后"
    for frame in frames:
        if explicit:
            frame.insert(len(frame) if last else 0, {"mention_sender": True})
        if (mention or quote) and all(
            p.keys() <= {"text", "image", "mention_sender", "quote_command"} for p in frame
        ):
            if mention and not any("mention_sender" in p for p in frame):
                index = len(frame) if last else 0
                while index < len(frame) and "quote_command" in frame[index]:
                    index += 1
                frame.insert(index, {"mention_sender": True})
                if not last and index + 1 < len(frame):
                    text = frame[index + 1].get("text")
                    if text and not text[0].isspace():
                        frame[index + 1] = {"text": "\n" + text}
            if quote:
                frame.insert(0, {"quote_command": True})
            mention = quote = False


def ordered_frames(route, parts):
    """Keep every native send boundary, including a single unadorned message."""
    if route is None or not route.ordered or not route.frames:
        return None
    frames = route.frames
    if [part for frame in frames for part in frame] != parts:
        raise UnsupportedMessage("command frames no longer match their content")
    check_frames(frames)
    return frames


def _parts(frame):
    for part in frame:
        yield part
        if "node" in part:
            if not part["node"]:
                raise UnsupportedMessage("empty forward")
            for entry in part["node"]:
                if entry.keys() not in ({"text"}, {"image"}):
                    raise UnsupportedMessage("unsupported forward content")
                yield entry


def check_frames(frames):
    count = file_bytes = media_bytes = 0
    visible = []
    for frame in frames:
        if not frame:
            raise UnsupportedMessage("empty reply frame")
        for part in _parts(frame):
            count += 1
            if "text" in part:
                visible.append(part["text"])
            elif "file" in part:
                raw = decode_attachment(part["file"])
                file_bytes += len(raw)
                media_bytes += len(raw)
                visible.append(part["file"].partition("|")[0])
            elif part.keys() & {"image", "audio", "video"}:
                encoded = next(iter(part.values()))
                media_bytes += len(encoded) // 4 * 3 - (len(encoded) - len(encoded.rstrip("=")))
        if count > 32 or media_bytes > 4 * 1024 * 1024 or file_bytes > 1024 * 1024:
            raise UnsupportedMessage("reply exceeds command budget")
    if re.search(r"ygl[scl]1_[0-9a-f]{64}", "".join(visible)):
        raise UnsupportedMessage("command reply contains a private reference")
