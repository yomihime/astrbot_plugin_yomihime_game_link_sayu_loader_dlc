"""Decode frames from an isolated GsCore adapter into the existing plugin wire types.

Protocol semantics follow gsuid_core.handler and gsuid_core.models at c6d31c1b
(GPL-3.0, see licenses/gsuid_core-COPYING.txt).
"""

import base64
from collections import Counter
from dataclasses import dataclass
import re
from uuid import uuid4

from msgspec import DecodeError, ValidationError, json
from plugin_messages import (
    Event,
    Message,
    MessageReceive,
    NODE_MARK,
    NODE_MAX_MEDIA,
    format_node_preview,
    normalize_node_items,
)
from target_transport import MAX_FILE_BYTES, UnsupportedMessage, decode_attachment


_PREFIXES = {"image": "img", "record": "aud", "video": "vid"}
_COMMAND_MEDIA_BYTES = 4 * 1024 * 1024


def command_attachments(attachments, receiver=""):
    """Translate bounded SDK payloads into ordered, inline adapter segments."""
    if type(attachments) not in (tuple, list) or len(attachments) > 24:
        raise UnsupportedMessage("invalid command attachment list")
    remaining, files = _COMMAND_MEDIA_BYTES, MAX_FILE_BYTES
    media = 0
    segments = []
    for item in attachments:
        if type(item) is not dict:
            raise UnsupportedMessage("invalid command segment")
        if item == {"kind": "mention_receiver"} and receiver:
            segments.append(Message("at", receiver))
            continue
        if item.get("kind") in ("mention", "quote_id"):
            value = item.get("data")
            mention = item["kind"] == "mention"
            if (
                item.keys() != {"kind", "data"} or type(value) is not str
                or not (mention and value == "all" or re.fullmatch("[0-9a-f]{24}", value))
                or mention and value == receiver
            ):
                raise UnsupportedMessage("invalid command reference")
            segments.append(Message("at" if mention else "reply_id", value))
            continue
        media += 1
        if media > 8 or item.get("kind") not in ("image", "audio", "video", "file"):
            raise UnsupportedMessage("unsupported command attachment")
        kind = item["kind"]
        keys = {"kind", "data", "name"} if kind == "file" else {"kind", "data"}
        if item.keys() != keys:
            raise UnsupportedMessage("invalid command attachment fields")
        data = item["data"]
        limit = min(remaining, files) if kind == "file" else remaining
        if type(data) is not str or not data or len(data) > 4 * ((limit + 2) // 3):
            raise UnsupportedMessage("invalid command attachment size")
        if kind == "file":
            name = item["name"]
            if type(name) is not str or len(name) > 255:
                raise UnsupportedMessage("invalid command attachment name")
            value = name + "|" + data
            raw = decode_attachment(value, limit)
            files -= len(raw)
            segments.append(Message("file", value))
        else:
            try:
                raw = base64.b64decode(data, validate=True)
            except ValueError:
                raise UnsupportedMessage("invalid inline media") from None
            if len(raw) > limit or base64.b64encode(raw).decode("ascii") != data:
                raise UnsupportedMessage("invalid inline media")
            segments.append(
                Message("record" if kind == "audio" else kind, "base64://" + data)
            )
        remaining -= len(raw)
    return segments


@dataclass(frozen=True)
class TrustedAdapterRoles:
    """Role configuration supplied by the owner of an authenticated test adapter."""

    masters: frozenset[str] = frozenset()
    superusers: frozenset[str] = frozenset()

    def effective(self, user_id, claimed):
        if user_id in self.masters:
            return 0
        if user_id in self.superusers:
            return 1
        return claimed if claimed >= 1 else 2


class EventResources:
    """Keep references in memory for one delivery, without following URLs or file paths."""

    def __init__(self):
        self._payloads = {}

    def register(self, prefix, payload):
        resource_id = f"{prefix}_{uuid4().hex[:16]}"
        self._payloads[resource_id] = payload
        return resource_id

    def peek(self, resource_id):
        return self._payloads[resource_id]

    def unregister(self, resource_id):
        self._payloads.pop(resource_id, None)

    def node_ids(self, items, group_id):
        # Before a delivery is bound we can only resolve this frame's own
        # handles. The delivery boundary resolves persisted references.
        ids = {}
        for index, part in enumerate(items):
            if len(ids) == NODE_MAX_MEDIA:
                break
            prefix = _PREFIXES.get(part.type)
            value = part.data.strip() if isinstance(part.data, str) else part.data
            if not prefix or not isinstance(value, (str, bytes)) or not value:
                continue
            if isinstance(value, str) and re.fullmatch(prefix + "_[0-9a-f]{8,32}", value):
                if value in self._payloads:
                    ids[index] = value
            else:
                ids[index] = self.register(prefix, value)
        return ids


def _dedup_images(event, candidates, positions, resources):
    def key(value):
        if isinstance(value, str):
            return value.strip().removeprefix("link://")
        return value if isinstance(value, bytes) else None

    counts = Counter(key(item.data) for item in event.node if item.type == "image")
    if not counts or not event.image_id_list:
        return
    # Consume repeated images one-for-one, preferring the adapter's quoted
    # copies. An unrelated reply may contain the sender's own matching image.
    ids = event.image_id_list
    dropped = set()
    for index in sorted(range(len(ids)), key=lambda i: ids[i] not in candidates):
        if ids[index] not in candidates and event.reply and NODE_MARK not in str(event.reply):
            continue
        image = key(event.image_list[index])
        if image and counts[image]:
            dropped.add(index)
            counts[image] -= 1
            resources.unregister(ids[index])
    if not dropped:
        return
    removed = {positions[i] for i in dropped}
    event.image_list = [value for i, value in enumerate(event.image_list) if i not in dropped]
    event.image_id_list = [rid for i, rid in enumerate(ids) if i not in dropped]
    retained = set(event.image_id_list)
    event.reply_image_id_list = [rid for rid in event.reply_image_id_list if rid in retained]
    event.image = event.image_list[-1] if event.image_list else None
    event.image_id = event.image_id_list[-1] if event.image_id_list else None
    event.content = [part for i, part in enumerate(event.content) if i not in removed]


def decode_inbound_frame(data: bytes, bot_id: str) -> MessageReceive | None:
    try:
        return json.decode(data, type=MessageReceive)
    except (DecodeError, ValidationError) as exc:
        from gsuid_core.handler import logger, t

        logger.warning(t("log.core.ws_inbound_frame_skipped", bot_id=bot_id, reason=str(exc), size=len(data)))
        return None


def msg_process(message, resources):
    event = Event(
        message.bot_id.partition(":")[0],
        message.bot_self_id,
        message.msg_id,
        message.user_type,
        message.group_id,
        message.user_id,
        message.sender,
        message.user_pm,
        real_bot_id=message.bot_id,
        is_tome=message.user_type == "direct",
    )
    saw_body = saw_text = saw_reply = late_mention = False
    bot_mentions = 0
    before, after = [], []
    positions = []
    for part in message.content:
        kind, value = part.type, part.data
        if kind == "text":
            if not value:
                continue
            text = str(value).strip()
            if text:
                saw_text = saw_body = True
            event.text += text
            event.raw_text += text
        elif kind == "at":
            saw_body = True
            if str(value) == str(event.bot_self_id):
                event.at_bot = event.is_tome = True
                bot_mentions += 1
                late_mention |= saw_text
                continue
            event.at = str(value)
            event.at_list.append(event.at)
        elif kind == "image":
            event.image = value
            if value:
                positions.append(len(event.content))
                event.image_list.append(value)
                event.image_id = resources.register("img", value)
                event.image_id_list.append(event.image_id)
                if saw_reply:
                    (after if saw_body else before).append(event.image_id)
                else:
                    saw_body = True
        elif kind in ("record", "video"):
            saw_body = True
            if value and kind == "record":
                event.audio_id = resources.register("aud", value)
                event.audio_id_list.append(event.audio_id)
            elif value:
                event.video_id = resources.register("vid", value)
                event.video_id_list.append(event.video_id)
        elif kind == "reply":
            saw_reply = True
            event.reply = value
        elif kind == "reply_id" and value is not None:
            saw_reply = True
            event.reply_id = str(value)
        elif kind == "node":
            for index, rid in event.node_media_ids.items():
                original = event.node[index].data
                if not isinstance(original, str) or original.strip() != rid:
                    resources.unregister(rid)
            event.node = normalize_node_items(value)
            event.node_media_ids = resources.node_ids(event.node, event.group_id or "")
        elif kind == "file" and value:
            fields = value.split("|")
            event.file_name, event.file = fields[0], fields[1]
            event.file_type = "url" if str(event.file).startswith("http") else "base64"
        elif kind and kind.startswith("meta-"):
            event.meta_event_type = kind[5:]
            if isinstance(value, dict):
                event.meta_event_data = value
                for key in ("user_id", "group_id"):
                    if not getattr(event, key) and value.get(key) is not None:
                        setattr(event, key, str(value[key]))
        event.content.append(part)
    event.quote_auto_at = bool(
        bot_mentions == 1
        and (event.reply_id or event.reply)
        and not late_mention
        and not event.at_list
    )
    event.reply_image_id_list = after or (before if saw_body else [])
    if event.node is not None and (event.reply is not None or event.reply_id):
        _dedup_images(event, set(before + after), positions, resources)
        if not event.reply:
            event.reply = format_node_preview(event.node, media_ids=event.node_media_ids)
        elif NODE_MARK not in str(event.reply):
            event.reply = f"{NODE_MARK}\n{event.reply}"
    return event


def decode_adapter_event(frame, *, connection_id, resources, roles=None):
    """Use only on a dedicated adapter connection; missing role authority defaults to 6."""
    message = decode_inbound_frame(frame, connection_id)
    if message is None:
        return None
    event = msg_process(message, resources)
    event.WS_BOT_ID = connection_id
    event.user_pm = (
        roles.effective(event.user_id, message.user_pm) if roles is not None else 6
    )
    return event
