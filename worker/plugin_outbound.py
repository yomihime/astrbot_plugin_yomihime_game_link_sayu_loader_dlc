"""Message helpers from the GsCore bot protocol (GPL-3.0)."""

from plugin_messages import Message
from target_transport import UnsupportedMessage


def forward_frames(message, mode, *, direct):
    """Select original node positions before filtering or encoding any part."""
    parts = message if isinstance(message, (list, tuple)) else [message]
    frames, tail = [], []
    for part in parts:
        if not isinstance(part, Message) or part.type != "node" or mode == "允许":
            tail.append(part)
            continue
        items = part.data
        if not isinstance(items, list):
            raise UnsupportedMessage("unsupported forward node")
        if mode == "合并为一条消息":
            for index, child in enumerate(items):
                if index:
                    tail.append(Message("text", "\n"))
                tail.append(child)
        elif mode == "全部拆成单独消息" or mode.isdigit():
            selected = items if mode == "全部拆成单独消息" else items[:int(mode)]
            frames.extend(
                [child] for child in selected
                if not isinstance(child, Message) or child.type != "image_size"
            )
        elif mode != "禁止(不发送任何消息)":
            raise UnsupportedMessage("unknown forward mode")
    if tail:
        frames.append(tail)
    if not direct:
        return frames
    cleaned = []
    for frame in frames:
        filtered = []
        for part in frame:
            if isinstance(part, Message):
                kept, _ = without_direct_at([part])
                filtered.extend(kept)
            else:
                filtered.append(part)
        if any(not isinstance(part, Message) or part.type != "group" for part in filtered):
            cleaned.append(filtered)
    return cleaned


def without_direct_at(messages, depth=0):
    """The private adapter removes mentions through eight typed node levels."""
    kept = []
    dropped = 0
    for message in messages:
        if message.type == "at":
            dropped += 1
            continue
        children = message.data
        if (
            message.type == "node"
            and isinstance(children, list)
            and depth < 8
            and all(isinstance(child, Message) for child in children)
        ):
            remaining, removed = without_direct_at(children, depth + 1)
            dropped += removed
            if not remaining:
                continue
            if removed:
                message = Message("node", remaining)
        kept.append(message)
    return kept, dropped


def message_list_to_str(messages):
    labels = {"record": "[语音]", "video": "[视频]", "node": "[合并转发]"}
    lines = []
    for message in messages:
        if message.type == "text":
            lines.append(str(message.data))
        elif message.type == "file":
            name = message.data.partition("|")[0] if isinstance(message.data, str) else ""
            lines.append(f"[文件 {name}]" if name else "[文件]")
        elif message.type in labels:
            lines.append(labels[message.type])
    return "\n".join(lines)
