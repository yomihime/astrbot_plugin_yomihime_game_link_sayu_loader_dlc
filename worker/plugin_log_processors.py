"""Explicit dictionary transforms from gsuid_core/logger.py (dc76579f, GPL-3.0).

These functions only return data to their caller. No console, history, error
reporter, traceback capture, or global logging machinery is installed.
"""

from copy import deepcopy
from dataclasses import dataclass
import re
from typing import NotRequired, TypedDict

import msgspec

from plugin_i18n import _framework
from plugin_logger import (
    _CORE, _MARK, LEVELS, _is_denial, format_plugin_name_badge, resolve_plugin_from_pathname,
)
from plugin_messages import Event, Message


@dataclass(slots=True)
class LogRecord:
    level: str
    gevent: str
    timestamp: str
    plugin: str = _CORE


class LogEntry(TypedDict):
    id: int
    时间: str
    日志等级: str
    内容: object
    来源: NotRequired[str]
    _date: NotRequired[str]


def format_callsite_processor(logger, method_name, event_dict):
    pathname = event_dict.pop("pathname", "?")
    line = event_dict.pop("lineno", "?")
    func = event_dict.pop("func_name", "?")
    event_dict["event"] = f"\x1b[33m[{pathname}:{line}:{func}]\x1b[0m {event_dict.get('event', '')}"
    return event_dict


def reduce_message(messages: list[Message]):
    result = deepcopy(messages)
    for message in result:
        data = message.get("data") if isinstance(message, dict) else getattr(message, "data", None)
        if not data or len(text := str(data)) < 500:
            continue
        try:
            if isinstance(message, dict):
                message["data"] = text[:100]
            else:
                message.data = text[:100]
        except Exception as error:
            # Native reductions are best-effort for read-only message objects.
            if _is_denial(error):
                raise
    return result


def _shorten(value):
    if isinstance(value, str) and len(value) > 256:
        return f"<{len(value)} chars omitted>"
    return value


def reduce_event_dict(logger, method_name, event_dict):
    for key, value in list(event_dict.items()):
        if isinstance(value, Event):
            try:
                event_dict[key] = msgspec.structs.replace(
                    value, task_event=None, content=reduce_message(value.content),
                    file=_shorten(value.file), image=_shorten(value.image),
                )
            except Exception as error:
                if _is_denial(error):
                    raise
                event_dict[key] = f"<Event uid={value.user_id} gid={value.group_id} cmd={value.command!r}>"
        elif isinstance(value, str) and len(value) > 4096:
            event_dict[key] = value[:256] + f"…<{len(value)} chars truncated>"
    return event_dict


def format_event_for_console(logger, method_name, event_dict):
    event = event_dict.get("event_payload")
    if isinstance(event, Event):
        event_dict["event"] = (
            "\x1b[1m\x1b[36m[Receive]\x1b[0m "
            f"bot_id={event.bot_id}, bot_self_id={event.bot_self_id}, msg_id={event.msg_id}, "
            f"user_type={event.user_type}, group_id={event.group_id}, user_id={event.user_id}, "
            f"user_pm={event.user_pm}, content={reduce_message(event.content)}, "
        )
        event_dict.pop("event_payload")
    messages = event_dict.get("messages")
    if isinstance(messages, list):
        event_dict["messages"] = reduce_message(messages)
    return event_dict


def colorize_brackets_processor(logger, method_name, event_dict):
    event = event_dict.get("event", "")
    if isinstance(event, str):
        event_dict["event"] = re.sub(r"\[.*?\]", lambda m: f"\x1b[1m\x1b[95m{m[0]}\x1b[0m", event)
    return event_dict


def highlight_plugin_processor(logger, method_name, event_dict):
    event = event_dict.get("event")
    if isinstance(event, str) and "⟦" in event:
        event_dict["event"] = _MARK.sub(lambda m: format_plugin_name_badge(m[1]), event)
    return event_dict


def install_processors(module):
    module.LEVEL_NUM_MAP = {name.lower(): level for name, level in LEVELS.items()}
    module.LEVEL_NUM_MAP.update(warn=LEVELS["WARNING"], fatal=LEVELS["CRITICAL"])
    module.IS_DEBUG_LOG = False

    def ensure_event_emoji_processor(_logger, _method_name, event_dict):
        event = event_dict.get("event")
        if not isinstance(event, str) or not event.strip():
            return event_dict
        if not re.match(_framework()["leading"], event):
            plugin = event_dict.get("plugin")
            emoji = (module.emoji_for_origin(plugin) if isinstance(plugin, str) and plugin.strip()
                     else module.LOG_MODULE_EMOJI.get("misc") or "ℹ️")
            event_dict["event"] = f"{emoji} {event}"
        return event_dict

    def add_plugin_origin_processor(_logger, _method_name, event_dict):
        path = event_dict.get("pathname")
        valid = isinstance(path, str) and bool(path)
        event_dict["plugin"] = resolve_plugin_from_pathname(path) if valid else _CORE
        if not valid or not module.IS_DEBUG_LOG:
            event_dict.pop("pathname", None)
        return event_dict

    for item in (
        LogRecord, LogEntry, format_callsite_processor, reduce_message, reduce_event_dict,
        format_event_for_console, colorize_brackets_processor, highlight_plugin_processor,
        add_plugin_origin_processor, ensure_event_emoji_processor,
    ):
        setattr(module, item.__name__, item)
