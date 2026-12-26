"""Extract the native in-process MessageSend task branch without a network sender."""

import ast


def capture_source(source):
    tree = ast.parse(source)
    adapters = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_Bot")
    functions = {n.name: n for n in adapters.body if isinstance(n, ast.AsyncFunctionDef)}
    capture = functions["target_send"]
    capture.name = "capture_task"
    # Local task events return a MessageSend via wait_task. Never enter a
    # platform send, wait for a platform acknowledgement, or duplicate a send.
    send_loop, = [n for n in capture.body[-1].body
                  if isinstance(n, ast.For) and ast.unparse(n.iter) == "message_result"]
    local, = [n for n in send_loop.body if isinstance(n, ast.If) and ast.unparse(n.test) == "task_event"]
    boundary = next(i for i, n in enumerate(send_loop.body)
                    if isinstance(n, ast.Expr) and ast.unparse(n).startswith("logger.info("))
    send_loop.body = send_loop.body[1:boundary] + local.body
    # The first native try block checks platform-wide bans. Here no message
    # is being delivered externally. All state is bound to the caller.
    imports = ast.parse("""
from gsuid_core.bot import (
    Message, MessageSend, MessageSegment, Event, convert_message, to_markdown,
    enable_markdown_platform, enable_forward, is_split_button, at_sender_pos,
    format_node_preview, normalize_node_items, normalize_image_for_history,
    get_global_val, _without_direct_at, GsBoolConfig, GsStrConfig, sp_config,
    node_items_to_history, register_node_media, current_command_key,
    get_outbound_image_label, get_history_manager, logger, t,
)
from port_errors import Unsupported
if task_event is None or not isinstance(task_event, asyncio.Event) or self.stopping:
    raise Unsupported("a local result requires an active task event")
""").body
    helper_names = {
        "_REPLY_SEGMENT_TYPES", "_DECORATE_META_TYPES", "_DECORATABLE_SEGMENT_TYPES",
        "_sp_bool", "_sp_str", "_can_decorate_frame", "_decorate_reply_frame",
    }
    for node in tree.body:
        if isinstance(node, ast.AnnAssign):
            name = ast.unparse(node.target)
        elif isinstance(node, ast.Assign):
            name = ast.unparse(node.targets[0])
        else:
            name = getattr(node, "name", None)
        if name in helper_names:
            imports.append(node)
            helper_names.remove(name)
    if helper_names:
        raise ValueError("native reply decoration helpers changed")
    capture.body = imports + capture.body[1:-1] + [send_loop]
    for node in ast.walk(capture):
        if isinstance(node, ast.Try) and any(ast.unparse(h.type) == "Exception" for h in node.handlers if h.type):
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="Unsupported"), body=[ast.Raise()]))
    code = "from __future__ import annotations\nimport asyncio\nfrom typing import Dict, List, Optional\n"
    code += ast.unparse(capture)
    if "_enqueue_send" in code or "send_bytes" in code:
        raise ValueError("unexpected network branch in local task projection")
    compile(code, "plugin_task_projection.py", "exec")
    return code.encode()
