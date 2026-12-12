"""GsCore's per-process server registry for host-owned adapter connections."""

import asyncio
import importlib.util
import inspect
from pathlib import Path
import sys
from types import MappingProxyType

from port_errors import Unsupported


class _ServerRegistry:
    def __init__(self):
        if self.is_initialized:
            return
        self._bots = {}
        self._sockets = {}
        self.active_bot = MappingProxyType(self._bots)
        self.active_ws = MappingProxyType(self._sockets)
        self.is_initialized = True

    @classmethod
    def on_bot_connect(cls, func):
        cls.bot_connect_def.difference_update(
            [
                old
                for old in cls.bot_connect_def
                if (old.__module__, old.__name__) == (func.__module__, func.__name__)
            ]
        )
        cls.bot_connect_def.add(func)
        return func

    async def send(self, message, bot_id):
        adapter = self._sockets.get(bot_id)
        if adapter is not None:
            await adapter.send_text(message)

    async def broadcast(self, message):
        await asyncio.gather(
            *(self.send(message, name) for name in tuple(self._sockets))
        )


class AdapterRegistry:
    """Only a host-owned connection can register a live transport; package code gets a view."""

    def __init__(self, server):
        self.server = server
        self.retired = False

    async def attach(self, bot_id, bot, transport):
        self.server._bots[bot_id] = bot
        self.server._sockets[bot_id] = transport
        tasks = []
        for callback in tuple(self.server.bot_connect_def):
            if inspect.iscoroutinefunction(callback):
                tasks.append(callback())
            else:
                callback()
        if tasks:
            await asyncio.gather(*tasks)

    def detach(self, bot_id, transport):
        if self.server._sockets.get(bot_id) is transport:
            self.server._sockets.pop(bot_id)
            self.server._bots.pop(bot_id)


def load_entry(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no importer for {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def install_gss(package, server_module, *, layout=None, import_profile=None):
    from service_settings import _active_profile as profile, _grant

    declarations = {}
    modules = {}
    importing = set()

    def require_load():
        grant = _grant.get()
        if (
            registry.retired or import_profile is None or profile is None or not profile._active
            or grant is None or not grant.writable or grant.profile is not profile
        ):
            raise Unsupported("loading this profile requires active lifecycle permissions")

    class GsServer(_ServerRegistry):
        _instance = None
        is_initialized = False
        is_load = False
        bot_connect_def = set()

        def __new__(cls):
            if cls._instance is None:
                cls._instance = super().__new__(cls)
            return cls._instance

        async def load_plugins(self, dev_mode=False):
            require_load()
            from gsuid_core.config import core_config

            import_profile(dev_mode)
            core_config.lazy_write_config()

        def load_plugin(self, plugin, dev_mode=False):
            if registry.retired or layout is None:
                raise Unsupported("package discovery requires an active profile")
            entries = layout.load_plugin(plugin, dev_mode)
            if isinstance(entries, list):
                if layout.root.is_dir():
                    from gsuid_core.i18n import discover_and_register_plugin_locales

                    discover_and_register_plugin_locales(layout.root, layout.owner)
                source = layout.root.parent
                if str(source) not in sys.path:
                    sys.path.append(str(source))
                for name, path, kind in entries:
                    declarations[name] = (path, kind)
                    parent = path.parent.parent
                    if parent.is_relative_to(source) and str(parent) not in sys.path:
                        sys.path.append(str(parent))
            return entries

        def cached_import(self, module_name, filepath, _type):
            if registry.retired or layout is None:
                raise Unsupported("package import requires an active profile")
            path = Path(filepath).absolute()
            if not declarations:
                self.load_plugin(layout.owner)
            if declarations.get(module_name) != (path, _type) or path.resolve() != path:
                raise Unsupported("module does not match this generation's package declaration")
            if module_name in modules:
                return modules[module_name]
            if module_name in importing:
                return sys.modules[module_name]
            if module_name in sys.modules:
                spec = getattr(sys.modules[module_name], "__spec__", None)
                origin = getattr(spec, "origin", None)
                if not origin or Path(origin).absolute() != path:
                    raise Unsupported("already imported module belongs to another source")
                if getattr(spec, "_initializing", False):
                    return sys.modules[module_name]
            importing.add(module_name)
            try:
                module = load_entry(module_name, path)
                modules[module_name] = module
                return module
            finally:
                importing.discard(module_name)

        def bind_loaded_meta_plugin(self, info, modules):
            if registry.retired or layout is None or info.plugin_name != layout.owner:
                raise Unsupported("infrastructure provider belongs to another generation")
            from gsuid_core.logger import logger
            from gsuid_core.meta_plugins import bind_meta_plugin_facade

            names = []
            for name, path, kind in modules:
                if declarations.get(name) != (path, kind):
                    raise Unsupported("infrastructure module is outside this profile")
                names.append(name)
            if not bind_meta_plugin_facade(info.provides, info.plugin_name, names):
                logger.warning("Infrastructure plugin has no loaded API facade")

    if layout is not None:
        def load_dir_plugins(self, plugin, plugin_parent, nest=False, dev_mode=False):
            return layout.load_dir_plugins(plugin, plugin_parent, nest, dev_mode)

        GsServer.resolve_plugin_path = staticmethod(layout.resolve_plugin_path)
        GsServer.load_dir_plugins = load_dir_plugins
        server_module.should_load_plugin = layout.should_load_plugin

    GsServer.__module__ = "gsuid_core.server"
    GsServer.__qualname__ = "GsServer"
    instance = GsServer()
    registry = AdapterRegistry(instance)

    async def load_gss(dev_mode=False):
        if not instance.is_load:
            require_load()
            from gsuid_core.aps import remove_repeat_job

            instance.is_load = True
            await instance.load_plugins(dev_mode)
            remove_repeat_job()

    server_module.GsServer = GsServer
    module = package("gsuid_core.gss")
    module.gss, module.load_gss = instance, load_gss
    return registry
