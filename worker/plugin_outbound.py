"""Message helpers from the GsCore 0.12.2 bot protocol (GPL-3.0)."""

from plugin_messages import Message


def forward_frames(parts, mode):
    """Split converted nodes before the remaining frame, as in _Bot.target_send."""
    frames, tail = [], []
    for part in parts:
        if "node" not in part or mode == "允许":
            tail.append(part)
            continue
        items = part["node"]
        if mode == "合并为一条消息":
            for index, child in enumerate(items):
                if index:
                    tail.append({"text": "\n"})
                tail.append(child)
        elif mode == "全部拆成单独消息":
            frames.extend([child] for child in items)
        elif mode.isdigit():
            frames.extend([child] for child in items[:int(mode)])
        elif mode != "禁止(不发送任何消息)":
            from target_transport import UnsupportedMessage

            raise UnsupportedMessage("unknown forward mode")
    if tail:
        frames.append(tail)
    return frames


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
