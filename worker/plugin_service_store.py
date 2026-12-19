"""Profile-owned GsCore plugin configuration and its mutable public views."""

from collections.abc import Mapping, MutableMapping, MutableSequence
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import RLock

from port_errors import Unsupported


class RestrictedConfiguration(Unsupported, NotImplementedError):
    """The requested operation is outside the profile's configuration authority."""


ROUTING_FIELDS = (
    "prefix",
    "force_prefix",
    "disable_force_prefix",
    "allow_empty_prefix",
    "alias",
)
_SERVICE_FIELDS = {"enabled", "priority"}
_PLUGIN_FIELDS = _SERVICE_FIELDS.union(ROUTING_FIELDS)


class _Borrowed:
    """Mirror plain input containers only for the lifetime of their writer."""

    _source = _writer = None

    def _borrow(self, source):
        grant = self._store._grant.get()
        if grant is not None and grant.writable:
            self._store._authorize()
            self._writer, self._source = grant, source
            grant.references.append(self)

    def _refresh(self):
        self._store._check_active()
        if self._writer is not None and self._store._grant.get() is self._writer:
            with self._store.lock:
                self._store._authorize()
                self._read_source()

    def _finish(self):
        with self._store.lock:
            try:
                self._store._check_active()
            except RestrictedConfiguration:
                # A retired generation no longer owns any writable state.
                return
            self._refresh()

    def _detach(self):
        self._writer = self._source = None

    def _before_write(self):
        self._store._authorize()
        if self._writer is not self._store._grant.get():
            self._writer = self._source = None
        self._refresh()


class _TextList(_Borrowed, MutableSequence, list):
    """Expose a JSON-compatible list without giving list descriptors write authority.

    The MutableSequence methods operate on the checked values. The built-in
    list storage is a projection for codecs which read list storage directly.
    Never persist or expand routes from that projection.
    """

    def __init__(self, store, items):
        self._store = store
        self._items = self._validated(items)
        self._publish()

    def _publish(self):
        list.__init__(self, self._items)
        if self._source is not None:
            self._source[:] = self._items

    def _read_source(self):
        self._items = self._validated(self._source)
        list.__init__(self, self._items)

    @staticmethod
    def _validated(items):
        if not isinstance(items, (list, tuple, _TextList)) or not all(
            isinstance(s, str) for s in items
        ):
            raise ValueError("routing options require a list of strings")
        return list(items)

    def __len__(self):
        self._refresh()
        return len(self._items)

    def __iter__(self):
        self._refresh()
        return iter(self._items)

    def __getitem__(self, index):
        self._refresh()
        return self._items[index]

    def __setitem__(self, index, value):
        with self._store.lock:
            self._before_write()
            if isinstance(index, slice):
                self._items[index] = self._validated(value)
            else:
                self._items[index] = self._validated([value])[0]
            self._publish()

    def __delitem__(self, index):
        with self._store.lock:
            self._before_write()
            del self._items[index]
            self._publish()

    def insert(self, index, value):
        with self._store.lock:
            self._before_write()
            self._items.insert(index, self._validated([value])[0])
            self._publish()

    def extend(self, values):
        with self._store.lock:
            self._before_write()
            self._items.extend(self._validated(values))
            self._publish()

    def sort(self, *, key=None, reverse=False):
        with self._store.lock:
            self._before_write()
            ordered = sorted(self._items, key=key, reverse=reverse)
            self._store._authorize()
            self._items[:] = ordered
            self._publish()

    def __imul__(self, factor):
        with self._store.lock:
            self._before_write()
            self._items *= factor
            self._publish()
            return self

    def copy(self):
        return list(self)

    _snapshot = copy

    def __repr__(self):
        return repr(self.copy())

    def __deepcopy__(self, memo):
        return self.copy()

    def __eq__(self, other):
        return self.copy() == (other.copy() if isinstance(other, _TextList) else other)

    def __ne__(self, other):
        return not self == other

    def __add__(self, other):
        return self.copy() + list(other)

    def __radd__(self, other):
        return list(other) + self.copy()


class _StoreInterface:
    """The methods available on both the live store and independently opened caches."""

    __slots__ = ("_store",)

    def get(self, plugin_name):
        return self._store.get(plugin_name)

    def get_all(self):
        return self._store.get_all()

    def set(self, plugin_name, data):
        self._store.set(plugin_name, data)

    def mark_dirty(self, plugin_name):
        self._store.mark_dirty(plugin_name)

    def save(self, plugin_name):
        self._store.save(plugin_name)

    def save_dirty(self):
        self._store.save_dirty()

    def save_all(self):
        self._store.save_all()


class _View(_Borrowed, MutableMapping):
    def __init__(self, store, path, values):
        if not isinstance(values, Mapping):
            raise TypeError("plugin and service configurations must be mappings")
        self._store = store
        self._path = path
        self._items = {key: self._field(key, value) for key, value in values.items()}

    def _borrow(self, source):
        super()._borrow(source)
        if self._source is not None:
            for key, item in self._items.items():
                self._link(item, source[key])

    @staticmethod
    def _link(item, raw):
        if (isinstance(item, _View) and type(raw) is dict) or (
            isinstance(item, _TextList) and type(raw) is list
        ):
            item._borrow(raw)

    def _read_source(self):
        # A retained child stays live until its container is replaced. Validate
        # all new fields before publishing any of them to the checked view.
        updated = {}
        for key, raw in self._source.items():
            previous = self._items.get(key)
            if (
                isinstance(previous, _Borrowed)
                and previous._source is raw
                and raw is not None
            ):
                updated[key] = previous
            else:
                updated[key] = self._field(key, raw)
        for key, item in updated.items():
            if item is not self._items.get(key):
                self._link(item, self._source[key])
        self._items = updated

    def _field(self, key, value):
        path = self._path
        if not path:
            self._store._check_plugin(key)
        elif path == (self._store.name, "sv"):
            if not isinstance(key, str) or not key:
                raise ValueError("service name must be a non-empty string")
        elif len(path) == 1 and key in ROUTING_FIELDS:
            if key in ("disable_force_prefix", "allow_empty_prefix"):
                if type(value) is not bool and not (
                    key == "allow_empty_prefix" and value is None
                ):
                    raise ValueError("invalid routing flag")
                return value
            if key == "prefix" and isinstance(value, str):
                return value
            return _TextList(self._store, value)
        elif key == "enabled":
            if type(value) is not bool:
                raise ValueError("enabled must be boolean")
            return value
        elif key == "priority":
            if type(value) is not int:
                raise ValueError("priority must be an integer")
            return value
        elif key != "sv" or len(path) != 1:
            raise RestrictedConfiguration(
                "field is outside the supported plugin or service configuration"
            )
        return _View(self._store, (*path, key), value)

    def __getitem__(self, key):
        self._refresh()
        if not self._path:
            self._store._check_plugin(key)
        elif len(self._path) in (1, 3):
            allowed = (
                _PLUGIN_FIELDS | {"sv"} if len(self._path) == 1 else _SERVICE_FIELDS
            )
            if key not in allowed:
                raise RestrictedConfiguration(
                    "requested field is outside the supported profile settings"
                )
        return self._items[key]

    def __iter__(self):
        self._refresh()
        return iter(tuple(self._items))

    def __len__(self):
        self._refresh()
        return len(self._items)

    def __setitem__(self, key, value):
        self.update({key: value})

    def setdefault(self, key, default=None):
        with self._store.lock:
            if key not in self:
                self[key] = default
            return self[key]

    def update(self, *args, **kwargs):
        with self._store.lock:
            self._before_write()
            self._put(dict(*args, **kwargs), borrow=True)

    def _put(self, values, *, borrow=False):
        batch = {key: self._field(key, value) for key, value in values.items()}
        if borrow or self._source is not None:
            for key, item in batch.items():
                self._link(item, values[key])
        self._items.update(batch)
        if self._source is not None:
            self._source.update(values)

    def __delitem__(self, key):
        with self._store.lock:
            self._before_write()
            self[key]
            del self._items[key]
            if self._source is not None:
                del self._source[key]

    def clear(self):
        with self._store.lock:
            self._before_write()
            self._items.clear()
            if self._source is not None:
                self._source.clear()

    def _snapshot(self):
        self._refresh()
        return {
            k: v._snapshot() if isinstance(v, (_View, _TextList)) else v
            for k, v in self._items.items()
        }

    def copy(self):
        self._store._check_active()
        return dict(self)


class ProfileServiceStore:
    def __init__(self, root, name, grant):
        if (
            not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or any(c in name for c in "/\\:\0")
        ):
            raise ValueError("invalid profile plugin name")
        self.name = name
        self._root = Path(root).resolve()
        self.path = self._root / "services.sqlite3"
        self._grant = grant
        self._active = True
        self.lock = RLock()
        self._targets = {}
        self._dirty = False
        self._baseline = None
        self._legacy_raw = None
        saved = self._read_database()
        self._all = _View(self, (), {} if saved is None else {name: saved})
        self._read_legacy()

    def _check_active(self):
        if not self._active:
            raise RestrictedConfiguration("retired profile configuration")

    def _check_plugin(self, name):
        self._check_active()
        if name != self.name:
            raise RestrictedConfiguration(
                "only the current plugin profile is accessible"
            )

    def _authorize(self):
        self._check_active()
        grant = self._grant.get()
        if grant is None or not grant.writable or grant.profile is not self:
            raise RestrictedConfiguration(
                "service mutation requires an active management scope"
            )

    def publish(self, module):
        owner = self

        class IndependentCache(ProfileServiceStore):
            def _check_active(self):
                owner._check_active()
                super()._check_active()

            def _authorize(self):
                owner._authorize()

        class PluginConfigStore(_StoreInterface):
            __slots__ = ()

            def __init__(self):
                # Native construction reads the persisted profile, never the
                # pending mutations or routing objects of the live singleton.
                owner._check_active()
                self._store = IndependentCache(owner._root, owner.name, owner._grant)

        PluginConfigStore.__module__, PluginConfigStore.__qualname__ = module.__name__, "PluginConfigStore"
        module.PluginConfigStore = PluginConfigStore
        live = PluginConfigStore.__new__(PluginConfigStore)
        live._store = self
        module.plugin_config_store = live

    def _database_path(self):
        for suffix in ("-journal", "-wal", "-shm"):
            self._private(self.path.with_name(self.path.name + suffix))
        return self._private(self.path)

    def _private(self, path):
        if (
            path.resolve() != path
            or not path.is_relative_to(self._root)
            or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))
        ):
            raise RestrictedConfiguration(
                "profile configuration requires a private regular file"
            )
        return path

    def _read_database(self):
        if not self._database_path().exists():
            return None
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "profile_service_config" in tables:
                rows = db.execute(
                    "SELECT name, payload FROM profile_service_config"
                ).fetchall()
                if rows:
                    if len(rows) != 1 or rows[0][0] != self.name:
                        raise RestrictedConfiguration(
                            "service database belongs to another plugin"
                        )
                    self._baseline = rows[0][1]
                    return json.loads(self._baseline)
            result = {}
            if "settings" in tables:
                for kind, name, enabled, priority in db.execute(
                    "SELECT kind,name,enabled,priority FROM settings"
                ):
                    if kind == "plugin":
                        self._check_plugin(name)
                        row = result
                    elif kind == "service":
                        row = result.setdefault("sv", {}).setdefault(name, {})
                    else:
                        raise RestrictedConfiguration("unknown legacy service record")
                    if enabled is not None:
                        if enabled not in (0, 1):
                            raise ValueError("invalid stored activation")
                        row["enabled"] = bool(enabled)
                    if priority is not None:
                        row["priority"] = priority
        return result or None

    def _read_legacy(self):
        core = self._private(self._root / "config.json")
        entry = self._private(self._root / "plugins_configs" / (self.name + ".json"))
        data = None
        if core.exists():
            raw = core.read_bytes()
            config = json.loads(raw)
            if "plugins" in config:
                scoped = _View(self, (), config["plugins"])
                if self.name in scoped:
                    data = scoped[self.name]
                self._legacy_raw = raw
        if entry.exists() and self._baseline is None:
            data = _View(self, (self.name,), json.loads(entry.read_bytes()))
        if self.name not in self._all and data is not None:
            self._all._items[self.name] = data
            self._dirty = True

    def _replace_file(self, path, content):
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                pending = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, self._private(path))
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def _complete_legacy(self):
        if self._legacy_raw is None:
            return
        # The settings commit must be durable before retiring the old key.
        # Serialize file cleanup with other Loader generations sharing the database.
        with closing(sqlite3.connect(self._database_path())) as db, db:
            db.execute("BEGIN IMMEDIATE")
            core = self._private(self._root / "config.json")
            raw = core.read_bytes()
            config = json.loads(raw)
            if "plugins" in config:
                if raw != self._legacy_raw:
                    raise RuntimeError(
                        "legacy profile configuration changed during import"
                    )
                if config["plugins"]:
                    if self._baseline is None:
                        raise RuntimeError(
                            "legacy plugin configuration has not been persisted"
                        )
                    backup = self._private(self._root / "config_backup.json")
                    if not backup.exists():
                        self._replace_file(backup, raw)
                del config["plugins"]
                self._replace_file(
                    core,
                    json.dumps(config, ensure_ascii=False, indent=4).encode("utf8"),
                )
            self._legacy_raw = None

    def get_all(self):
        self._check_active()
        return self._all

    def get(self, plugin_name):
        self._check_plugin(plugin_name)
        return self._all.get(plugin_name, {})

    def set(self, plugin_name, data):
        with self.lock:
            self._authorize()
            self._all[plugin_name] = data
            self._dirty = True

    def mark_dirty(self, plugin_name):
        with self.lock:
            self._authorize()
            self._check_plugin(plugin_name)
            self._dirty = True

    def save(self, plugin_name):
        with self.lock:
            self._authorize()
            self._check_plugin(plugin_name)
            if plugin_name in self._all:
                payload = json.dumps(
                    self._all[plugin_name]._snapshot(),
                    ensure_ascii=False,
                )
                self._database_path().parent.mkdir(exist_ok=True, parents=True)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS profile_service_config(name TEXT PRIMARY KEY,payload TEXT NOT NULL)"
                    )
                    rows = db.execute(
                        "SELECT name,payload FROM profile_service_config"
                    ).fetchall()
                    if rows and (len(rows) != 1 or rows[0][0] != self.name):
                        raise RestrictedConfiguration(
                            "service database belongs to another plugin"
                        )
                    current = rows[0][1] if rows else None
                    if current not in (self._baseline, payload):
                        raise RuntimeError(
                            "profile configuration changed in another generation"
                        )
                    db.execute(
                        "INSERT OR REPLACE INTO profile_service_config VALUES(?,?)",
                        (self.name, payload),
                    )
                self._baseline = payload
                self._dirty = False
            self._complete_legacy()

    def save_dirty(self):
        with self.lock:
            self._authorize()
            if self._dirty or self._legacy_raw is not None:
                self.save(self.name)

    def save_all(self):
        self.save(self.name)

    def _after_load(self):
        grant = self._grant.get()
        if grant is not None and grant.writable:
            self.save_all()

    @staticmethod
    def _restore_routing(target, node):
        raw_prefix = node.get("prefix", target._routing_defaults["prefix"])
        if isinstance(raw_prefix, str):
            node._put({"prefix": [raw_prefix] if raw_prefix else []})
        if "allow_empty_prefix" in node and node["allow_empty_prefix"] is None:
            empty = not any((*node.get("prefix", ()), *node.get("force_prefix", ())))
            node._put({"allow_empty_prefix": empty})
        target._routing = {
            key: node.get(key, default)
            for key, default in target._routing_defaults.items()
        }

    def restore(self, kind, target, *, declared=True):
        with self.lock:
            self._check_active()
            if kind == "plugin":
                self._check_plugin(target.name)
                if (kind, target.name) in self._targets and self._grant.get() is not None:
                    # A forced declaration must not replace the active owner
                    # from a read-only callback or an expired management task.
                    self._authorize()
            self._targets[kind, target.name] = target
            top = self._all._items.setdefault(self.name, _View(self, (self.name,), {}))
            node = top
            if kind == "service":
                plugin_target = self._targets.get(("plugin", self.name))
                if plugin_target is not None:
                    # SV registration reinitializes Plugins from the cache.
                    # It does not reinitialize previously constructed services.
                    for key in ("alias", "force_prefix"):
                        if top.get(key) is not plugin_target._routing[key]:
                            top._put({key: getattr(plugin_target, key)})
                    self._restore_routing(plugin_target, top)
                    plugin_target.enabled = top.get("enabled", True)
                    plugin_target.priority = top.get("priority", 5)
                if "sv" not in top:
                    top._put({"sv": {}})
                services = top["sv"]
                if target.name not in services:
                    services._put({target.name: {}})
                node = services[target.name]
            else:
                for key, default in target._routing_defaults.items():
                    if key not in node or (
                        declared and key in ("force_prefix", "alias")
                    ):
                        node._put({key: default})
                self._restore_routing(target, node)
            for key in ("enabled", "priority"):
                if key not in node:
                    node._put({key: getattr(target, key)})
            self._dirty = True
            target.enabled = node["enabled"]
            target.priority = node["priority"]

    def redeclare(self, target, routing, enabled, priority):
        """Apply an in-memory declaration until the next SV restores the cache."""
        with self.lock:
            self._authorize()
            if self._targets.get(("plugin", self.name)) is not target:
                raise RestrictedConfiguration("inactive plugin declaration")
            view = _View(
                self, (self.name,), dict(routing, enabled=enabled, priority=priority)
            )
            self._restore_routing(target, view)
            target.enabled, target.priority = view["enabled"], view["priority"]

    def update(self, kind, target, changes, is_lazy=True):
        with self.lock:
            self._authorize()
            if self._targets.get((kind, target.name)) is not target:
                raise RestrictedConfiguration(
                    "service does not belong to the active profile"
                )
            allowed = _PLUGIN_FIELDS if kind == "plugin" else _SERVICE_FIELDS
            if changes.keys() - allowed:
                raise RestrictedConfiguration(
                    "field is outside the supported plugin or service configuration"
                )
            top = self._all.setdefault(self.name, {})
            node = (
                top
                if kind == "plugin"
                else top.setdefault("sv", {}).setdefault(target.name, {})
            )
            node.update(changes)
            # Direct dictionary edits only affect the cache. Plugins.set and
            # SV.set project exactly the fields supplied to that one target.
            for key in changes:
                if key in ROUTING_FIELDS:
                    target._routing[key] = node[key]
                else:
                    setattr(target, key, node[key])
            self._dirty = True
            if not is_lazy:
                self.save(self.name)
