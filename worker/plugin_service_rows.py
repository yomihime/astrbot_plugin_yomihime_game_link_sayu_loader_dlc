"""Persist plugin settings without mixing service names and source filenames."""

from contextlib import closing
import json
import sqlite3

from port_errors import Unsupported


class RestrictedConfiguration(Unsupported, NotImplementedError):
    """The requested operation is outside the profile's configuration authority."""


def _earlier_settings(db, owner):
    values = {}
    for kind, name, enabled, priority in db.execute(
        "SELECT kind,name,enabled,priority FROM settings"
    ):
        if kind == "plugin":
            if name != owner:
                raise RestrictedConfiguration("legacy settings belong to another plugin")
            row = values
        elif kind == "service":
            row = values.setdefault("sv", {}).setdefault(name, {})
        else:
            raise RestrictedConfiguration("unknown legacy service record")
        if enabled is not None:
            if enabled not in (0, 1):
                raise ValueError("invalid stored activation")
            row["enabled"] = bool(enabled)
        if priority is not None:
            row["priority"] = priority
    return values


class ServiceRows:
    """Existing rows belong to the physical source, including the .py suffix.

    A standalone plugin registers services under the import name. An explicit
    config lookup by filename is a separate key in GsCore. Keep that optional
    record separate so saving one key cannot publish dirty values of the other.
    """

    def __init__(self, name, source):
        self.name = name
        self.source = source
        self._tables = {name: "profile_service_config"}
        if source != name:
            self._tables[source] = "profile_file_config"
        self.persisted = {}

    def _snapshot(self, db):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "profile_file_config" in tables and self.source == self.name:
            raise RestrictedConfiguration("service database belongs to a standalone plugin")
        stored = {}
        for key, table in self._tables.items():
            if table not in tables:
                continue
            rows = db.execute(f"SELECT name,payload FROM {table}").fetchmany(2)
            if rows:
                if len(rows) != 1 or rows[0][0] != self.source:
                    raise RestrictedConfiguration("service database belongs to another plugin")
                stored[key] = rows[0][1]
        return tables, stored

    def read(self, path):
        if not path.exists():
            return {}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables, self.persisted = self._snapshot(db)
            values = {key: json.loads(raw) for key, raw in self.persisted.items()}
            if self.name not in values and "settings" in tables:
                previous = _earlier_settings(db, self.source)
                if previous:
                    values[self.name] = previous
        return values

    def write(self, path, settings):
        if not settings:
            return
        payloads = {key: json.dumps(value, ensure_ascii=False) for key, value in settings.items()}
        path.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _, current = self._snapshot(db)
            for key, payload in payloads.items():
                if current.get(key) not in (self.persisted.get(key), payload):
                    raise RuntimeError("profile configuration changed in another generation")
                table = self._tables[key]
                db.execute(
                    f"CREATE TABLE IF NOT EXISTS {table}(name TEXT PRIMARY KEY,payload TEXT NOT NULL)"
                )
                db.execute(
                    f"INSERT OR REPLACE INTO {table} VALUES(?,?)",
                    (self.source, payload),
                )
        self.persisted.update(payloads)
