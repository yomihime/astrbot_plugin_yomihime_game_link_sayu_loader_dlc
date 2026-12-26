"""Confine SQLite FTS sidecars and snapshots to the active planning owner."""

from functools import wraps
from pathlib import Path
import sqlite3

from plugin_ai.planning import _root, checked_payload, partition_key
from plugin_ai.store import can_write, owner
from port_errors import Unsupported


def database_path():
    path = _root() / "outputs_fts.db"
    for suffix in ("", "-journal", "-wal", "-shm"):
        item = path.with_name(path.name + suffix)
        if item.resolve() != item or (item.exists() and (not item.is_file() or item.stat().st_nlink != 1)):
            raise Unsupported("expected a private FTS database and sidecars")
    return path


def checked_path(path):
    expected = database_path()
    if Path(path) != expected:
        raise Unsupported("FTS store outside this planning partition")
    return expected


def connect(path, read_only):
    owner(write=not read_only)
    path = checked_path(path)
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ro" if read_only else "rwc"
    return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=5.0)


def store_cache(factory, check):
    """Keep owner keys out of the public module's attributes."""
    stores = {}

    def lookup(*, remove=False):
        check()
        key = partition_key()
        if remove:
            return stores.pop(key, None)
        if key not in stores:
            stores[key] = factory(database_path())
        return stores[key]

    return lookup


def check_entry(user_id, payload_path=""):
    if user_id and user_id != owner().actor:
        raise Unsupported("tool output belongs to another owner")
    if payload_path:
        checked_payload(payload_path)


def scoped(check, *, write=False):
    """Check retained stores on every call. Never retain open SQLite handles."""
    def decorate(fn):
        @wraps(fn)
        def invoke(self, *args, **kwargs):
            check()
            current = owner(write=write)
            if self._partition != partition_key():
                raise Unsupported("FTS store belongs to another conversation")
            path = checked_path(self._db_path)
            if not can_write(current) and not path.exists():
                if fn.__name__ == "search":
                    return None
                if fn.__name__ == "list_meta_state":
                    return {}
                if fn.__name__ == "get_zombie_count":
                    return 0
            try:
                return fn(self, *args, **kwargs)
            finally:
                if self._write_conn is not None:
                    self._write_conn.close()
                    self._write_conn = None
        return invoke
    return decorate
