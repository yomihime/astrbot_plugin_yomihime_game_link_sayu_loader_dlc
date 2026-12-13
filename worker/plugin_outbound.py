"""Message helpers from the GsCore 0.12.2 bot protocol (GPL-3.0)."""

from plugin_messages import Message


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
