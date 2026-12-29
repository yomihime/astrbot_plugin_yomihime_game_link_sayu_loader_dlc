"""Management-only, explicit operation metrics. Never subscribe to a log stream."""

import asyncio
from dataclasses import replace
from datetime import date
from functools import wraps
from hashlib import sha256
import inspect
import json
import math
import re
import sys
import threading
from types import SimpleNamespace
from weakref import WeakKeyDictionary

from plugin_day_store import DayPaths
from plugin_messages import HttpTraceContext, TraceContext
from port_errors import Unsupported


_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32}")
_COMMON = {"trace_id", "start_time", "status", "duration_ms", "log_count", "user_id"}
_COMMAND = _COMMON | {"command", "plugin", "group_id", "bot_id", "session_id"}
_HTTP = _COMMON | {
    "method", "path", "query_redacted", "client_ip", "user_name", "client_request_id",
    "content_length", "error_count", "status_code",
}
_LEVELS = {"trace", "debug", "info", "success", "warning", "error", "critical", "exception"}


def _require(condition):
    if not condition:
        raise Unsupported("only anonymous metrics for a declared plugin operation are supported")


def _identifier(value):
    _require(type(value) is str and _ID.fullmatch(value))


def _clock(value):
    _require(type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value))


def _counter(value):
    _require(value is None or (type(value) is int and 0 <= value < 2**63))


def _blank(*values):
    return all(type(value) is str and not value for value in values)


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class TraceScope(DayPaths):
    def __init__(self, module):
        from service_settings import _active_profile

        self.module = module
        self.generation = sys.modules["gsuid_core.app_life"]
        self.profile = _active_profile
        if self.profile:
            # HTTP archive rows have no owner field. Keep their entire tree
            # distinct even when a data root gets reused with another plugin.
            owner = sha256(self.profile.storage_name.encode()).hexdigest()
            self.resources = self.profile._root / "managed_traces" / owner
        self.thread = threading.get_ident()

    def check_generation(self):
        shutdown = sys.modules.get("gsuid_core.shutdown")
        if (threading.get_ident() != self.thread or self.generation.retired
                or sys.modules.get("gsuid_core.app_life") is not self.generation
                or sys.modules.get("gsuid_core.logger") is not self.module
                or (shutdown is not None and shutdown.shutdown_event.is_set())):
            raise Unsupported("trace operation belongs to a stopped generation")

    def check_active(self, owner=None):
        from plugin_bindings import _current
        from service_settings import _active_profile, _grant

        self.check_generation()
        grant = _grant.get()
        if (self.profile is None or self.profile is not _active_profile
                or not grant or not grant.writable or grant.profile is not self.profile
                or _current.get() is not None):
            raise Unsupported("trace metadata requires private profile management")
        self.profile._authorize()
        task = _task()
        if task and task.cancelling():
            raise asyncio.CancelledError
        # A child task inherits the grant, never its caller's in-flight collector.
        if not hasattr(grant, "_trace_states"):
            grant._trace_states = WeakKeyDictionary()
        key = task or threading.current_thread()
        state = grant._trace_states.get(key)
        if state is None:
            state = SimpleNamespace(collectors={}, trace_id=None, http_trace_id=None)
            grant._trace_states[key] = state
        if owner is not None and owner is not state:
            raise Unsupported("trace operation belongs to another management scope")
        return state

    def managed(self, operation):
        @wraps(operation)
        def invoke(*args, **kwargs):
            state = self.check_active()
            result = operation(*args, **kwargs)
            if inspect.isgenerator(result):
                return self._iterate(state, result)
            return result

        return invoke

    def _iterate(self, state, rows):
        try:
            while True:
                self.check_active(state)
                try:
                    row = next(rows)
                except StopIteration:
                    return
                yield row
        finally:
            rows.close()

    def _command(self, command, plugin):
        from sayu_api.services import _routes

        _require(type(plugin) is str and plugin == self.profile.name and type(command) is str and any(
            route.type == "command" and route.keyword == command and route.sv.self_plugin_name == plugin
            for route in _routes
        ))

    def _route(self, method, path):
        from plugin_log_http import declared_routes

        app = vars(self.generation).get("app")
        _require(type(method) is str and type(path) is str and "?" not in path
                 and "#" not in path and app is not None and any(
                     path == getattr(route, "path", None) and method in (getattr(route, "methods", None) or ())
                     for route in declared_routes(app)
                 ))

    def metadata(self, ctx, expected):
        _require(type(ctx) is expected)
        ctx = replace(ctx)
        _identifier(ctx.trace_id)
        _require(type(ctx.short_id) is str and ctx.short_id == ctx.trace_id[:8])
        _clock(ctx.start_time)
        _clock(ctx.start_ts)
        if expected is TraceContext:
            self._command(ctx.command, ctx.plugin)
            _require(_blank(ctx.user_id, ctx.bot_id, ctx.session_id) and ctx.group_id is None)
        else:
            self._route(ctx.method, ctx.path)
            _counter(ctx.content_length)
            _require(_blank(ctx.client_ip, ctx.query_redacted) and ctx.client_request_id is None
                     and ctx.user_id is None and ctx.user_name is None
                     and ctx.response_preview is None and ctx.response_content_type is None)
        return ctx

    @staticmethod
    def metrics(status, log_count, *optional):
        _require(type(status) is str and status in ("running", "completed") and log_count is not None)
        _counter(log_count)
        for value in optional:
            _counter(value)

    def validate_row(self, row):
        """Check both index and full rows, including files from earlier runs."""
        self.check_active()
        _identifier(row.get("trace_id"))
        _clock(row.get("start_time"))
        self.metrics(row.get("status"), row.get("log_count"), row.get("duration_ms"),
                     row.get("content_length"), row.get("status_code"), row.get("error_count"))
        if "command" in row:
            _require(row.keys() <= _COMMAND and row.get("user_id") == ""
                     and row.get("group_id") is None and row.get("bot_id", "") == ""
                     and row.get("session_id", "") == "")
            self._command(row["command"], row.get("plugin"))
        else:
            _require(row.keys() <= _HTTP and row.get("client_ip") == row.get("query_redacted") == ""
                     and row.get("user_id") is None and row.get("user_name") is None
                     and row.get("client_request_id") is None)
            self._route(row.get("method"), row.get("path"))
        return row

    def prepare(self, item):
        """Validate the entire pair before the native writer opens either file."""
        from gsuid_core._trace_jsonl import INDEX_NAME, shard_key

        self.check_active()
        lines = []
        trace_id = None
        for line in (item.full_line, item.index_line):
            row = self.validate_row(json.loads(line))
            kind = "traces" if "command" in row else "http_traces"
            _require(item.root == self.resources / kind and item.shard == shard_key(row["trace_id"]))
            _require(trace_id is None or trace_id == row["trace_id"])
            trace_id = row["trace_id"]
            lines.append(json.dumps(row, ensure_ascii=False) + "\n")
        self.file(item.root / item.date_str / INDEX_NAME)
        self.file(item.root / item.date_str / (item.shard + ".jsonl"))
        return replace(item, full_line=lines[0], index_line=lines[1])

    def append(self, root, trace_id, full_line, index_line):
        from gsuid_core import _trace_jsonl as store

        self.check_active()
        day = date.today().isoformat()
        shard = store.shard_key(trace_id)
        # Synchronous, so failures propagate and no writes survive a grant.
        store._flush_batch([store._QueuedTrace(root, day, shard, full_line, index_line)])

    @staticmethod
    def event(event_dict):
        event = dict(event_dict)
        _require(event.keys() <= {"trace_id", "http_trace_id", "level", "event", "timestamp"}
                 and _blank(event.get("event", ""), event.get("timestamp", "")))
        level = event.get("level")
        _require(type(level) is str and level.lower() in _LEVELS)
        for key in ("trace_id", "http_trace_id"):
            if key in event:
                _identifier(event[key])
        return event

    def for_collection(self, event_dict):
        # A structlog processor returns the original event to its caller, but
        # sends only the trace identifiers and severity to the private buckets.
        if "plugin" in event_dict:
            _require(type(event_dict["plugin"]) is str and event_dict["plugin"] == self.profile.name)
        return {key: event_dict[key] for key in ("trace_id", "http_trace_id", "level") if key in event_dict}

    def bind(self, ctx, http):
        state = self.check_active()
        if http:
            state.http_trace_id = self.metadata(ctx, HttpTraceContext).trace_id if ctx else None
        else:
            state.trace_id = self.metadata(ctx, TraceContext).trace_id if ctx else None

    def severity(self, level):
        # Called with the level only. Arguments, exceptions and message text
        # never reach a collector, even when both contexts are explicitly bound.
        from service_settings import _grant

        if not getattr(_grant.get(), "_trace_states", None):
            return
        try:
            state = self.check_active()
        except (Unsupported, asyncio.CancelledError):
            return
        if state.trace_id:
            self.module.trace_collector.collect({"trace_id": state.trace_id, "level": level.lower()})
        if state.http_trace_id:
            self.module.http_trace_collector.collect({"http_trace_id": state.http_trace_id, "level": level.lower()})


class _CollectorView:
    def __init__(self, scope, cls):
        self.scope = scope
        self.cls = cls

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        collectors = self.scope.check_active().collectors
        if self.cls not in collectors:
            collectors[self.cls] = self.cls()
        return getattr(collectors[self.cls], name)


def install_trace(module):
    for child in ("trace_archive", "http_trace_archive", "_trace_jsonl", "_trace_collectors", "http_trace_middleware"):
        sys.modules.pop("gsuid_core." + child, None)
        vars(sys.modules["gsuid_core"]).pop(child, None)
    scope = module._trace = TraceScope(module)
    module.TraceContext = TraceContext
    module.HttpTraceContext = HttpTraceContext

    def resolve(name):
        if name not in {"TraceLogEntry", "HttpTraceLogEntry", "TraceCollector", "HttpTraceCollector",
                        "trace_collect_processor", "format_trace_id_processor", "clean_log",
                        "trace_collector", "http_trace_collector"}:
            raise AttributeError(name)
        if sys.modules.get("gsuid_core.logger") is not module or scope.generation.retired:
            raise Unsupported("trace collector belongs to a stopped generation")
        from gsuid_core import _trace_collectors as port

        if name in {"trace_collector", "http_trace_collector"}:
            obj = _CollectorView(scope, port.TraceCollector if name == "trace_collector" else port.HttpTraceCollector)
        else:
            obj = getattr(port, name)
        setattr(module, name, obj)
        return obj

    module.__getattr__ = resolve
    module.bind_trace_context = lambda ctx: scope.bind(ctx, False)
    module.bind_http_trace_context = lambda ctx: scope.bind(ctx, True)
    module.clear_trace_context = lambda: scope.bind(None, False)
    module.clear_http_trace_context = lambda: scope.bind(None, True)
    return scope
