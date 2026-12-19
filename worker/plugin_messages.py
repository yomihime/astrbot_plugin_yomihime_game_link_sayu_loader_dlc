"""Plugin message and tracking models from GsCore 0.12.5.

Field order, defaults and names follow the pinned protocol (GPL-3.0).
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Awaitable, List, Literal, NotRequired, Optional, TypedDict, TypeVar, Union

from msgspec import Struct


@dataclass
class TraceContext:
    trace_id: str
    short_id: str
    command: str
    user_id: str
    group_id: Optional[str]
    bot_id: str
    session_id: str
    plugin: str
    start_time: float
    start_ts: float


HttpTraceLife = Literal["running", "completed"]


@dataclass
class HttpTraceContext:
    trace_id: str
    short_id: str
    method: str
    path: str
    client_ip: str
    user_id: Optional[str]
    user_name: Optional[str]
    start_time: float
    start_ts: float
    content_length: Optional[int]
    query_redacted: str
    client_request_id: Optional[str]
    response_content_type: Optional[str] = None
    response_preview: Optional[str] = None


class HttpTraceListItem(TypedDict):
    trace_id: str
    method: str
    path: str
    query_redacted: str
    client_ip: str
    user_id: Optional[str]
    user_name: Optional[str]
    start_time: float
    duration_ms: Optional[int]
    log_count: int
    error_count: int
    status_code: Optional[int]
    status: HttpTraceLife


class HttpTraceLogLine(TypedDict):
    timestamp: str
    level: str
    event: str
    plugin: str


class HttpTraceDetail(HttpTraceListItem):
    client_request_id: Optional[str]
    content_length: Optional[int]
    response_content_type: Optional[str]
    response_preview: Optional[str]
    logs: List[HttpTraceLogLine]


class HttpTraceJsonlRecord(TypedDict):
    trace_id: str
    method: str
    path: str
    query_redacted: str
    client_ip: str
    user_id: Optional[str]
    user_name: Optional[str]
    client_request_id: Optional[str]
    content_length: Optional[int]
    start_time: float
    status: HttpTraceLife
    log_count: int
    duration_ms: NotRequired[int]
    status_code: NotRequired[int]
    error_count: NotRequired[int]
    response_content_type: NotRequired[str]
    response_preview: NotRequired[str]


@dataclass
class TaskContext:
    coro: Awaitable[Any]
    name: str
    create_time: float = 0.0
    priority: int = 2
    trace_context: Optional[TraceContext] = None

    def __post_init__(self):
        self.create_time = time.perf_counter()

    def __lt__(self, other: "TaskContext") -> bool:
        return self.priority < other.priority


class Message(Struct):
    type: str | None = None
    data: Any = None


NODE_MARK = "[合并转发]"
NODE_MAX_DEPTH = 3
NODE_MAX_MEDIA = 32
_MEDIA_LABELS = {"image": "图片", "record": "语音", "video": "视频"}


def normalize_node_items(data, depth=0):
    items = []
    if not isinstance(data, list):
        return items
    for entry in data:
        if isinstance(entry, dict):
            kind = entry.get("type")
            entry = Message(str(kind) if kind is not None else None, entry.get("data"))
        if not isinstance(entry, Message):
            continue
        if entry.type == "node":
            items.append(Message("text", NODE_MARK))
            if depth + 1 < NODE_MAX_DEPTH:
                items.extend(normalize_node_items(entry.data, depth + 1))
        else:
            items.append(entry)
    return items


def format_node_preview(items, depth=0, *, media_ids=None):
    lines = [NODE_MARK]
    for index, item in enumerate(items):
        if item.type == "text" and item.data is not None:
            value = str(item.data).strip()
            if value:
                lines.append(value)
        elif item.type is not None and item.type in _MEDIA_LABELS:
            label = _MEDIA_LABELS[item.type]
            rid = media_ids.get(index) if depth == 0 and media_ids is not None else None
            lines.append(f"[{label} {rid}]" if rid else f"[{label}]")
        elif item.type == "file":
            lines.append("[文件]")
        elif item.type == "node":
            if depth + 1 < NODE_MAX_DEPTH:
                lines.append(format_node_preview(normalize_node_items(item.data), depth + 1))
            else:
                lines.append(NODE_MARK)
    return "\n".join(lines)


class MessageReceive(Struct):
    bot_id: str = "Bot"
    bot_self_id: str = ""
    msg_id: str = ""
    user_type: Literal["group", "direct", "channel", "sub_channel"] = "group"
    group_id: str | None = None
    user_id: str = ""
    sender: dict[str, Any] = {}
    user_pm: int = 6
    content: list[Message] = []


class Event(MessageReceive):
    WS_BOT_ID: str | None = None
    task_id: str = ""
    task_event: asyncio.Event | None = None
    real_bot_id: str = ""
    raw_text: str = ""
    command: str = ""
    text: str = ""
    image: str | None = None
    image_list: list[Any] = []
    image_id: str | None = None
    image_id_list: list[str] = []
    reply_image_id_list: list[str] = []
    audio_id: str | None = None
    audio_id_list: list[str] = []
    video_id: str | None = None
    video_id_list: list[str] = []
    at: str | None = None
    at_list: list[Any] = []
    is_tome: bool = False
    at_bot: bool = False
    quote_auto_at: bool = False
    reply: str | None = None
    reply_id: str | None = None
    node: list[Message] | None = None
    file_name: str | None = None
    file: str | None = None
    file_type: Literal["url", "base64"] | None = None
    regex_group: tuple[str, ...] = ()
    regex_dict: dict[str, str] = {}
    meta_event_type: str | None = None
    meta_event_data: dict[str, Any] = {}
    node_media_ids: dict[int, str] = {}

    def _identity(self):
        return (
            self.WS_BOT_ID,
            self.bot_id,
            self.bot_self_id,
            self.user_id,
            self.group_id,
            self.user_type,
        )

    def __eq__(self, other):
        if not isinstance(other, Event):
            return NotImplemented
        return self._identity() == other._identity()

    def __hash__(self):
        return hash(self._identity())

    @property
    def session_id(self):
        connection = self.WS_BOT_ID or self.real_bot_id or self.bot_id or "0"
        direct = self.user_type == "direct"
        identity = self.user_id if direct else self.group_id
        return f"{connection}:{self.bot_id or '0'}:{self.bot_self_id or '0'}:{'private' if direct else 'group'}:{identity or '0'}"

    def get_meta(self, key, default=None):
        return self.meta_event_data.get(key, default)


class MessageSend(Struct):
    bot_id: str = "Bot"
    bot_self_id: str = ""
    msg_id: str = ""
    target_type: str | None = None
    target_id: str | None = None
    content: list[Message] | None = None
    echo: str | None = None


class Button(Struct):
    text: str
    data: str
    pressed_text: str | None = None
    style: Literal[0, 1] = 1
    action: Literal[-1, 0, 1, 2] = -1
    permisson: Literal[0, 1, 2, 3] = 2
    specify_role_ids: list[str] = []
    specify_user_ids: list[str] = []
    unsupport_tips: str = "您的客户端暂不支持该功能, 请升级后适配..."
    prefix: str = ""
    _edited: bool = False


T = TypeVar("T", bound=Button)
ButtonList = Union[list[T], list[list[T]]]
ButtonType = Union[list[str], list[T], list[list[str]], list[list[T]]]
