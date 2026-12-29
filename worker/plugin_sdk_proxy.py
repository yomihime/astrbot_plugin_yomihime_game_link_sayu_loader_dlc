"""Private projections of configuration catalogs and their in-process patch callbacks."""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path, PureWindowsPath

from plugin_config_models import GsStrConfig
from plugin_data_store import storage_lifetime
from plugin_settings import _diagnostic, _private_config_file, _writable
from port_errors import Unsupported


def private_upload_dir(raw_upload_to, plugin_name):
    from gsuid_core.data_store import gs_data_path

    if not raw_upload_to or not raw_upload_to.strip():
        return ""
    value = raw_upload_to.strip()
    item = Path(value)
    if not item.is_absolute() and PureWindowsPath(value).anchor:
        return ""
    base = gs_data_path / plugin_name
    path = gs_data_path / item
    if (not path.is_relative_to(base) or ".." in path.parts
            or any(":" in p for p in path.parts[1:]) or path.resolve() != path):
        return ""
    return path.relative_to(gs_data_path).as_posix()


class ConfigCatalog:
    """Lease registrations to one SDK generation, including queued callbacks."""

    def __init__(self, settings, plugin):
        self.settings = settings
        self.plugin = plugin
        self.lifetime = storage_lifetime()
        self.retired = False
        self.groups = {}
        self.pending = set()
        self._changes = None

    def check(self):
        self.lifetime()
        if self.retired:
            raise Unsupported("configuration catalog has retired")

    def owner(self, name):
        from gscore_sdk.plugin import get_registered_sdk_plugins

        self.check()
        allowed = (self.plugin, *get_registered_sdk_plugins())
        if (not isinstance(name, str) or not name or name != name.strip()
                or name in {".", ".."} or any(ch in name for ch in "\\/:\0")
                or not any(name.lower() == key.lower() for key in allowed)):
            raise Unsupported("configuration belongs to another package")

    @contextmanager
    def registration(self):
        # A synchronous entry can replace the same group more than once.
        # Only cancel an earlier sibling's patch tasks after a successful import.
        parent = self._changes
        self._changes = changes = []
        try:
            yield
        except BaseException:
            for name, previous, current in reversed(changes):
                self._replace(name, current, previous)
                if current is not None:
                    current._retire()
                if previous is not None:
                    previous._retired = False
            raise
        else:
            if parent is not None:
                parent.extend(changes)
            else:
                for _, previous, _ in changes:
                    if previous is not None:
                        previous._retire()
        finally:
            self._changes = parent

    def replace(self, name, previous, current):
        self.check()
        self._replace(name, previous, current)
        if self._changes is not None:
            self._changes.append((name, previous, current))
            if previous is not None:
                previous._retired = True
        elif previous is not None:
            previous._retire()

    def _replace(self, name, previous, current):
        release = self.settings._replace_sdk_config(name, previous, current)
        if current is None:
            self.groups.pop(name)
        else:
            self.groups[name] = current, release

    async def close(self):
        self.retired = True
        for view, release in self.groups.values():
            view._retire()
            release()
        self.groups.clear()
        for task in self.pending:
            task.cancel()
        if self.pending:
            await asyncio.gather(*self.pending, return_exceptions=True)

    def exports(self, validate, decode, assign):
        from gscore_sdk.wire.catalog import ConfigGroupSpec
        from gscore_sdk.wire.rpc_frames import ConfigPatchPush

        settings = self.settings
        catalog = self

        def destination(raw, owner):
            if not raw.strip():
                return None
            path = Path(raw.strip())
            if (not path.is_absolute() or not path.is_relative_to(settings.RES) or ".." in path.parts
                    or any(":" in p for p in path.parts[1:])):
                return None
            if _private_config_file(settings.RES, path) != path:
                raise ValueError("configuration destination changed")
            return validate(str(path), plugin_name=owner)

        class RemoteStringConfigProxy(settings.StringConfig):
            _sdk_owner = catalog
            _retired = False
            _mounted = False

            def __new__(cls, spec, push_fn):
                return object.__new__(cls)

            def __init__(self, spec, push_fn):
                catalog.owner(spec.plugin_name)
                if not callable(push_fn):
                    raise TypeError("configuration patches require an async callable")
                self.config_name, self.plugin_name = spec.config_name, spec.plugin_name
                self._path = destination(spec.config_path, self.plugin_name)
                self._has_valid_path = self._path is not None
                self._push_fn = push_fn
                self._tasks = set()
                self._defaults = {
                    f.key: decode(f, plugin_name=self.plugin_name, is_default=True) for f in spec.fields
                }
                self._values = {f.key: decode(f, plugin_name=self.plugin_name) for f in spec.fields}

            def _check_active(self):
                catalog.check()
                if self._retired:
                    raise Unsupported("configuration proxy has been detached")

            def _retire(self):
                self._retired = True
                for task in self._tasks:
                    task.cancel()

            @property
            def CONFIG_PATH(self):
                self._check_active()
                return self._path or Path("")

            def get_config(self, key):
                self._check_active()
                if key in self._values:
                    return self[key]
                return self.config_default.get(key, GsStrConfig(key, "", ""))

            def write_config(self):
                self._check_active()
                settings._check_actions()
                if self._path is not None:
                    if destination(str(self._path), self.plugin_name) != self._path:
                        raise ValueError("configuration destination changed")
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    super().write_config()

            async def _notify(self, patch):
                if not self._retired and not catalog.retired and _writable():
                    self._check_active()
                    try:
                        await self._push_fn(patch)
                    except Exception:
                        _diagnostic("warning", "configuration patch delivery failed")

            def set_config(self, key, value):
                self._check_active()
                settings._check_actions()
                if key not in self._values:
                    return False
                updated = deepcopy(self._values[key])
                if not assign(updated, deepcopy(value)):
                    return False
                self._write_value(key, updated.data)
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    _diagnostic("debug", "configuration patch needs a running loop")
                    return True
                patch = ConfigPatchPush(
                    config_name=self.config_name, key=key, value_json=json.dumps(value, ensure_ascii=False, default=str),
                )
                task = loop.create_task(self._notify(patch))
                catalog.pending.add(task)
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                task.add_done_callback(catalog.pending.discard)
                return True

        def unmount_remote_configs(plugin_name):
            catalog.owner(plugin_name)
            settings._check_actions()
            for name, (view, _) in list(catalog.groups.items()):
                if view._mounted and view.plugin_name == plugin_name:
                    catalog.replace(name, view, None)

        def mount_remote_configs(plugin_name, groups, push_fn):
            catalog.owner(plugin_name)
            settings._check_actions()
            mounts = {}
            for group in groups:
                name = group.config_name
                if name.lower().startswith("gscore"):
                    continue
                existing = settings.all_config_list.get(name)
                if existing is not None and not (
                    isinstance(existing, RemoteStringConfigProxy) and existing._mounted
                    and existing.plugin_name == plugin_name
                ):
                    continue
                spec = ConfigGroupSpec(name, plugin_name, group.config_path, group.fields)
                proxy = RemoteStringConfigProxy(spec, push_fn)
                if group.config_path.strip() and not proxy._has_valid_path:
                    continue
                proxy._mounted = True
                mounts[name] = proxy
            unmount_remote_configs(plugin_name)
            for name, view in mounts.items():
                catalog.replace(name, None, view)

        return RemoteStringConfigProxy, mount_remote_configs, unmount_remote_configs
