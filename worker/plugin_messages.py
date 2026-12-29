"""Shared SDK wire types and host-side trace and task records."""

import time
from dataclasses import dataclass
from typing import Any, Awaitable, List, Literal, NotRequired, Optional, TypedDict

from gscore_sdk.wire.messages import (
    NODE_MARK as NODE_MARK,
    NODE_MAX_DEPTH as NODE_MAX_DEPTH,
    NODE_MAX_MEDIA as NODE_MAX_MEDIA,
    Button as Button,
    ButtonList as ButtonList,
    ButtonT as ButtonT,
    ButtonType as ButtonType,
    Event as Event,
    Message as Message,
    MessageReceive as MessageReceive,
    MessageSend as MessageSend,
    format_node_preview as format_node_preview,
    normalize_node_items as normalize_node_items,
)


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
