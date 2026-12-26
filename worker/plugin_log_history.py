"""Worker-local severity replay and explicit private JSONL log inspection.

No host logging handlers, persisted diagnostic text, or global file cache.
"""

import asyncio
from collections import deque
from collections.abc import Sequence
from dataclasses import replace
import json
from pathlib import Path
from stat import S_ISREG
import sys
import time

from plugin_data_store import storage_lifetime
from plugin_logger import LEVELS
from port_errors import Unsupported


_MAX_BYTES = 8_000_000
_MASK = "[redacted]"


def auto_exc_info_processor(logger, method_name, event_dict):
    # Only the explicit caller gets this object. No processor captures it.
    if method_name in ("error", "critical", "exception") and "exc_info" not in event_dict:
        info = sys.exc_info()
        if info[0] is not None:
            event_dict["exc_info"] = info
    return event_dict


def _parse(file):
    with file:
        raw = file.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise Unsupported("private log exceeds the read budget")
    entries = []
    for line in raw.splitlines(keepends=True):
        if not line.endswith((b"\n", b"\r")):
            break
        try:
            value = json.loads(line.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            if len(entries) >= 20_000:
                raise Unsupported("private log exceeds the row budget")
            entries.append({
                "id": len(entries) + 1,
                "时间": str(value.get("timestamp", "")),
                "日志等级": str(value.get("level", "info")).upper(),
                "内容": value.get("event", ""),
            })
    return entries


def _install_files(module, scope):
    root = Path(module.LOG_PATH)

    def checked(path):
        scope.check_active()
        path = Path(path).absolute()
        if path.parent != root or path.suffix != ".log" or ":" in path.name or path.resolve() != path:
            raise Unsupported("expected a private log file")
        if not path.exists():
            return None
        info = path.stat()
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Unsupported("expected a private regular log file")
        return path

    def get_all_log_path():
        scope.check_active()
        if root.resolve() != root:
            raise Unsupported("foreign log directory")
        if not root.is_dir():
            return []
        return [p for p in root.iterdir() if p.suffix == ".log" and checked(p)]

    def parse_history_logs_sync(log_file_path):
        path = checked(log_file_path)
        return _parse(path.open("rb")) if path else []

    async def get_parse_logs(log_file_path):
        owner = scope.check_active()
        path = checked(log_file_path)
        if not path:
            return []
        # Open under the active grant. A delayed thread must not reopen this
        # pathname once it belongs to another generation.
        with path.open("rb") as file:
            result = await asyncio.to_thread(_parse, file)
        scope.check_active(owner)
        return result

    class HistoryLogData:
        def __init__(self):
            self.log_list = {}

        async def get_parse_logs(self, log_file_path):
            return await get_parse_logs(log_file_path)

    module.parse_history_logs_sync = parse_history_logs_sync
    module.get_parse_logs = get_parse_logs
    module.get_all_log_path = get_all_log_path
    module.HistoryLogData = HistoryLogData


def install_history(module, diagnostics):
    scope = diagnostics.trace
    _install_files(module, scope)
    check = storage_lifetime()
    module.LOG_HISTORY_MAXLEN = 2000
    module.LOG_HISTORY_MAX_CHARS = 8_000_000
    module.SSE_KEEPALIVE_SEC = 15
    module.LEVEL_NUM_MAP = {k.lower(): v for k, v in LEVELS.items()} | {"warn": 30, "fatal": 50}
    levels = frozenset(module.LEVEL_NUM_MAP)
    module.log_seq = module.log_history_chars = 0
    history = deque(maxlen=module.LOG_HISTORY_MAXLEN)
    seq = 0
    record = module.LogRecord

    class HistoryView(Sequence):
        # Returned records are copies. Only the logger can publish to the stream.
        maxlen = history.maxlen

        def __len__(self):
            check()
            return len(history)

        def __getitem__(self, index):
            check()
            with diagnostics.lock:
                item = history[index]
            return replace(item)

    def append(level):
        nonlocal seq
        # Called while holding diagnostics.lock. The fixed marker keeps the
        # character budget bounded independently of the input event size.
        history.append(record(level.lower(), _MASK, time.strftime("%m-%d %H:%M:%S")))
        seq += 1
        module.log_seq = seq
        module.log_history_chars = len(history) * len(_MASK)

    def log_to_history(logger, method_name, event_dict):
        check()
        for key in ("event", "level", "timestamp"):
            if key not in event_dict:
                raise KeyError(key)
        level = event_dict["level"]
        if type(level) is not str or level.lower() not in levels:
            raise ValueError("invalid log level")
        with diagnostics.lock:
            append(level)
        return event_dict

    async def read_log(levels=None, last_event_id=None):
        check()
        allowed = {name.lower() for name in levels} if levels else None
        previous = int(last_event_id) if last_event_id and last_event_id.isdecimal() else -1
        cursor = previous + 1 if previous < seq else 0
        sent = time.monotonic()
        while True:
            check()
            with diagnostics.lock:
                oldest = seq - len(history)
                cursor = max(cursor, oldest)
                item = history[cursor - oldest] if cursor < seq else None
            if item is None:
                await asyncio.sleep(1)
                check()
                if time.monotonic() - sent >= module.SSE_KEEPALIVE_SEC:
                    yield ": keepalive\n\n"
                    sent = time.monotonic()
                continue
            cursor += 1
            if allowed and item.level not in allowed:
                continue
            payload = {"level": item.level.upper(), "message": item.gevent, "message_type": "html",
                       "timestamp": item.timestamp, "plugin": item.plugin}
            yield f"id: {cursor - 1}\ndata: {json.dumps(payload)}\n\n"
            sent = time.monotonic()

    async def clean_trace_collector():
        owner = scope.check_active()
        while True:
            await asyncio.sleep(300)
            scope.check_active(owner)
            for collector in tuple(owner.collectors.values()):
                if collector.reclaim_stale():
                    module.logger.debug("reclaimed stale traces")

    diagnostics.history = append
    module.log_history = HistoryView()
    module.auto_exc_info_processor = auto_exc_info_processor
    module.log_to_history = log_to_history
    module.read_log = read_log
    module.clean_trace_collector = clean_trace_collector
