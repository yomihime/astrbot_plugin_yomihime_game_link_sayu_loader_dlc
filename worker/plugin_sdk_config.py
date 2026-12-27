"""Bind the pinned TypedConfig and the private configuration registry."""

from copy import deepcopy
from pathlib import Path

from plugin_sdk_proxy import ConfigCatalog
from plugin_settings import _check_write, _private_config_file, _writable
from port_errors import Unsupported
from service_settings import _grant


def remove_configs(plugin_object):
    """Remove only the exact registrations held by the departing SDK plugin."""
    for cfg in plugin_object._configs.values():
        cfg._detach(plugin_object)


def install(data_root, plugin):
    import gscore_sdk as sdk
    from gsuid_core.utils.plugins_config import gs_config as settings

    root = Path(data_root).resolve()
    base = getattr(sdk.config.TypedConfig, "_sdk_base", sdk.config.TypedConfig)
    catalog = ConfigCatalog(settings, plugin)
    settings._sdk_projection = catalog.exports
    settings._sdk_registration = catalog.registration

    class TypedConfig(base):
        _sdk_base = base
        _retired = False
        _owner = None
        _proxy = None

        def _check(self):
            catalog.check()
            if self._retired:
                raise Unsupported("SDK configuration has been detached")

        def _release_values(self):
            # Native mutable views can be edited in place during startup. Stop
            # retained list/dict aliases from editing a later command's config.
            self._fields = deepcopy(self._fields)
            if hasattr(self, "_values"):
                self._values = deepcopy(self._values)

        def _view(self, value):
            if not _writable():
                return deepcopy(value)
            _grant.get().on_release.add(self._release_values)
            return value

        @property
        def fields(self):
            self._check()
            return self._view(self._fields)

        @fields.setter
        def fields(self, value):
            self._check()
            if hasattr(self, "_fields"):
                _check_write()
            self._fields = deepcopy(value)

        @property
        def path(self):
            self._check()
            if self._path is not None and _private_config_file(root, self._path) != self._path:
                raise ValueError("configuration destination changed")
            return self._path

        @path.setter
        def path(self, value):
            self._check()
            if hasattr(self, "_path"):
                _check_write()
            self._path = None if value is None else _private_config_file(root, value)

        def get(self, key):
            self._check()
            return self._view(super().get(key))

        def set(self, key, value, *, persist=True):
            self._check()
            _check_write()
            super().set(key, deepcopy(value), persist=persist)

        def apply_patch(self, key, value_json, *, persist=False):
            self._check()
            _check_write()
            super().apply_patch(key, value_json, persist=persist)

        def save(self):
            self._check()
            _check_write()
            super().save()

        def reload(self):
            self._check()
            # The constructor reads a caller-local object. Reloading an
            # attached group changes all following commands in this worker.
            if self._owner is not None:
                _check_write()
            super().reload()

        def _detach(self, owner):
            if self._owner is owner and not self._retired:
                self._check()
                settings._check_actions()
                if self._proxy is not None:
                    catalog.replace(self._proxy.config_name, self._proxy, None)
                    self._proxy = None
                self._retired = True

    def attach_config(self, cfg):
        settings._check_actions()
        if not isinstance(cfg, TypedConfig) or (cfg._owner is not None and cfg._owner is not self):
            raise Unsupported("configuration belongs to another SDK plugin or generation")
        cfg._check()
        name = cfg.config_name
        previous = self._configs.get(name)
        if not name.lower().startswith("gscore"):
            from gsuid_core.runtime_bridge.web_proxy import RemoteStringConfigProxy

            async def apply_local(patch):
                cfg.apply_patch(patch.key, patch.value_json, persist=False)

            proxy = RemoteStringConfigProxy(cfg.to_catalog_spec(), apply_local)
            catalog.replace(name, getattr(previous, "_proxy", None), proxy)
            cfg._proxy = proxy
        if previous is not None and previous is not cfg:
            previous._retired = True
        cfg._owner = self
        self._configs[name] = cfg
        return cfg

    sdk.config.TypedConfig = sdk.plugin.TypedConfig = sdk.TypedConfig = TypedConfig
    sdk.Plugin.attach_config = attach_config

    return catalog.close
