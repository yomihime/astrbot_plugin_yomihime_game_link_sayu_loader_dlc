"""Constrain a native JSONL writer and its readers to one worker profile."""

import atexit
from datetime import date
from functools import wraps
from pathlib import Path
import sys
from threading import RLock

from port_errors import Unsupported
from service_settings import _grant


class DayPaths:
    """Validate the selected directory and files for a single storage domain."""

    def _path(self, path):
        self.check_active()
        from gsuid_core.utils.path_safety import is_safe_relpath

        path = Path(path).absolute()
        if (not path.is_relative_to(self.resources)
                or not is_safe_relpath(path.relative_to(self.resources).as_posix())
                or path.resolve() != path or path.is_symlink()):
            raise Unsupported("JSONL storage requires a private resource path")
        return path

    def directory(self, path):
        path = self._path(path)
        if path.exists() and not path.is_dir():
            raise Unsupported("JSONL storage requires a directory")
        return path

    def file(self, path):
        path = self._path(path)
        if (path.suffix != ".jsonl" and path.name not in {"count", "count.tmp"}
                or path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise Unsupported("JSONL storage requires a private regular file")
        return path

    def record(self, value):
        # A suspended reverse scan can still hold buffered rows after stop.
        self.check_active()
        return value


class DayStoreScope(DayPaths):
    def __init__(self, drain):
        from gsuid_core import app_life, data_store

        self.generation = app_life
        self.resources = Path(data_store.RES)
        self._drain = drain
        self._lock = RLock()
        self._closed = False
        app_life._close_day_store = self.close

    def check_active(self):
        if (self._closed or self.generation.retired
                or sys.modules.get("gsuid_core.app_life") is not self.generation):
            raise Unsupported("JSONL storage belongs to a stopped generation")

    def producer(self, enqueue):
        @wraps(enqueue)
        def submit(*args, **kwargs):
            with self._lock:
                self.check_active()
                return enqueue(*args, **kwargs)

        return submit

    def register_shutdown(self):
        atexit.register(self.close)
        server = sys.modules.get("gsuid_core.server")
        shutdown = sys.modules.get("gsuid_core.shutdown")
        if server is not None and shutdown is not None and not shutdown.shutdown_event.is_set():
            server.on_core_shutdown(priority=110)(self._drain)

    def close(self):
        with self._lock:
            if not self._closed:
                self._drain()
                self._closed = True
                atexit.unregister(self.close)

    def cleanup_root(self, path):
        grant = _grant.get()
        if not grant or not grant.writable:
            raise Unsupported("JSONL cleanup requires plugin management permissions")
        return self.directory(path)

    def delete_day(self, child):
        # Never recursively remove an unrelated tree just because its name is
        # a date. Validate all members before unlinking any of this day's files.
        child = self._path(child)
        self.cleanup_root(child.parent)
        day = child.name.removesuffix(".jsonl")
        if date.fromisoformat(day).isoformat() != day:
            raise Unsupported("expected a calendar day")
        if child.is_file():
            self.file(child).unlink()
            return
        files = [self.file(entry) for entry in child.iterdir()]
        for path in files:
            self.file(path).unlink()
        child.rmdir()
