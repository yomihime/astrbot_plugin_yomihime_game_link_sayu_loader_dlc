"""Encode ordered chat frames. Mentions and quotes need the original command."""

import base64
from dataclasses import dataclass
import re

from plugin_messages import Message
from target_transport import UnsupportedMessage, decode_attachment, image_pixels, require_reply


def _origin(route, event):
    require_reply(route, event, event.user_type, event.group_id or event.user_id)
    if not route.ordered:
        raise UnsupportedMessage("structured command delivery is unavailable")


def _append_segment(route, event, kind, value, output):
    if route is not None:
        _origin(route, event)
    if kind == "file":
        # The SDK accepts both raw Base64 and base64:// for inline files.
        # Normalize only this framing prefix before the usual validation.
        if isinstance(value, str):
            name, sep, payload = value.partition("|")
            value = name + sep + payload.removeprefix("base64://")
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
        if (len(raw) > 4 * 1024 * 1024 or encoded != base64.b64encode(raw).decode("ascii")
                or re.search(rb"ygl[scl]1_[0-9a-f]{64}", raw)):
            raise UnsupportedMessage("invalid media")
        output.append({"audio" if kind == "record" else kind: encoded})
    elif kind == "at" and route and route.group and value == route.actor:
        output.append({"mention_sender": True})
    elif kind in ("reply", "reply_id") and route and route.group and value == route.message:
        # _origin already checked the event (including a confirmed answer).
        # Context.reply still addresses the initiating command after a prompt.
        output.append({"quote_command": True})
    else:
        raise UnsupportedMessage("unbound command segment")


@dataclass
class FrameEncoder:
    """Measure the whole batch before handing a frame to the transport."""

    ordered: bool
    route: object = None
    event: object = None
    count: int = 0
    characters: int = 0
    image_bytes: int = 0
    pixels: int = 0

    def encode(self, message):
        output = []
        self._append(message, output, 0)
        if not self.ordered and all("text" in part and not part["text"].strip() for part in output):
            return []
        return output

    def _append(self, item, output, depth):
        if isinstance(item, (list, tuple)):
            for part in item:
                self._append(part, output, depth)
            return
        self.count += 1
        if self.count > 32:
            raise UnsupportedMessage("too many message parts")
        if isinstance(item, Message):
            kind, value = item.type, item.data
        elif isinstance(item, str) and item.startswith("file://"):
            raise UnsupportedMessage("adapter-local image references cannot be delivered")
        elif isinstance(item, str) and not item.startswith("base64://"):
            kind, value = "text", item
        else:
            kind, value = "image", item
        if kind == "node":
            if depth >= 8 or not isinstance(value, list):
                raise UnsupportedMessage("unsupported forward node")
            children = []
            self._append(value, children, depth + 1)
            output.append({"node": children})
        elif kind == "text" and isinstance(value, str):
            if not value:
                return
            if re.search(r"ygl[scl]1_[0-9a-f]{64}", value):
                raise UnsupportedMessage("host credential references cannot be exported")
            self.characters += len(value)
            if self.characters > (16384 if self.ordered else 4096):
                raise UnsupportedMessage("text exceeds response limit")
            output.append({"text": value})
        elif kind == "image":
            from sayu_compat import MAX_INPUT_IMAGE_BYTES
            from .segments import _image_bytes

            raw = _image_bytes(value, animated=self.ordered)
            self.image_bytes += len(raw)
            if self.image_bytes > MAX_INPUT_IMAGE_BYTES:
                raise UnsupportedMessage("images exceed response limit")
            if self.ordered:
                self.pixels = image_pixels(raw, used=self.pixels, animated=True)
            output.append({"image": base64.b64encode(raw).decode("ascii")})
        elif depth == 0 and self.ordered:
            _append_segment(self.route, self.event, kind, value, output)
        else:
            raise UnsupportedMessage("unsupported message segment")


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
                if "text" in entry and not entry["text"].strip():
                    raise UnsupportedMessage("empty forward entry")
                yield entry


def check_frames(frames):
    count = file_bytes = media_bytes = characters = 0
    visible = []
    for frame in frames:
        if not any(
            part.get("text", "").strip() or part.keys() & {"image", "audio", "video", "file", "node"}
            for part in frame
        ):
            raise UnsupportedMessage("empty reply frame")
        for part in _parts(frame):
            count += 1
            if "text" in part:
                visible.append(part["text"])
                characters += len(part["text"])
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
    if characters > 16384:
        raise UnsupportedMessage("text exceeds response limit")
    if re.search(r"ygl[scl]1_[0-9a-f]{64}", "".join(visible)):
        raise UnsupportedMessage("command reply contains a private reference")
