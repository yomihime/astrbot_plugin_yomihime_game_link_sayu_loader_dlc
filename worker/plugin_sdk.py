"""Bind the public gscore-sdk to a single Loader generation.

The SDK's in-process backend runs inside our already isolated worker. The SDK
owns catalogs, decorators and Context conversion. Loader owns the lifetime of
their registrations and the capability to talk to the current bot.
"""

from contextlib import ExitStack, contextmanager
from functools import wraps
from importlib import import_module
import inspect
import sys

from plugin_data_store import storage_lifetime
from port_errors import Unsupported
from service_settings import check_service_mutation, service_read_active


def _sdk_modules():
    # The SDK keeps its plugin and meta-service registries in module globals.
    # Reloading in-place would let a retained decorator mutate the next registry.
    # Keep the wire types and Context stable, including across reactivation.
    import gscore_sdk as sdk

    if getattr(sdk.plugin, "_sayu_bound", False):
        for name in ("plugin", "config", "runtime.in_process"):
            sys.modules.pop(f"gscore_sdk.{name}", None)
        sdk.config = import_module("gscore_sdk.config")
        sdk.ConfigField = sdk.config.ConfigField
        sdk.TypedConfig = sdk.config.TypedConfig
        sdk.plugin = import_module("gscore_sdk.plugin")
        sdk.Plugin = sdk.plugin.Plugin
        sdk.meta_service = sdk.plugin.meta_service
    sdk.plugin._sayu_bound = True
    return sdk


def _remember(undo, *tables):
    # Decorators retain these containers. Restore membership in place without
    # copying plugin objects, user data or callback closures.
    for table in tables:
        if isinstance(table, list):
            undo.callback(table.__setitem__, slice(None), table.copy())
        else:
            undo.callback(table.update, table.copy())
            undo.callback(table.clear)


def _host_registration(undo):
    from gsuid_core import server
    from gsuid_core.aps import scheduler
    from gsuid_core.sv import SL
    from gsuid_core.utils.database import bind
    from service_settings import _active_profile as profile

    _remember(undo, server.core_start_before_def, server.core_start_def, server.core_shutdown_def,
              server.GsServer.bot_connect_def, SL.plugins, SL.lst, SL.detail_lst, *SL.detail_lst.values())
    for owner in SL.plugins.values():
        # A redeclaration can change an existing owner's routing defaults.
        _remember(undo, vars(owner))
    if profile is not None:
        _remember(undo, profile._targets, profile._all._items)
        node = profile._all.get(profile.name)
        if node is not None:
            _remember(undo, node._items)
            if "sv" in node:
                _remember(undo, node["sv"]._items)

    # Before APScheduler starts, same-id jobs can coexist in declaration order.
    # Removing by id would remove the successful sibling's job first.
    if not scheduler.running:
        _remember(undo, scheduler._pending_jobs)
    else:
        jobs = {job.id: job for job in scheduler.get_jobs()}

        def restore_jobs():
            for job in scheduler.get_jobs():
                if jobs.get(job.id) is not job:
                    scheduler.remove_job(job.id)
            for job in jobs.values():
                if scheduler.get_job(job.id) is None:
                    scheduler._real_add_job(job, "default", False)

        undo.callback(restore_jobs)

    existing = set(bind.iter_database_binds(include_core=False))

    def discard_binds():
        for db in bind.iter_database_binds(include_core=False):
            if db not in existing:
                bind.unregister_plugin_database(db.name)

    undo.callback(discard_binds)


def _tool_registration(undo):
    # Do not import the optional AI runtime just to take a checkpoint.
    for module, attribute in (("register", "_TOOL_REGISTRY"), ("trigger_bridge", "_MCP_TRIGGER_REGISTRY")):
        name = "gsuid_core.ai_core." + module
        table = getattr(sys.modules.get(name), attribute, None)
        if table is not None:
            _remember(undo, table)
            if module == "register":
                _remember(undo, *table.values())
        else:
            def clear_new(name=name, attribute=attribute):
                getattr(sys.modules.get(name), attribute, {}).clear()

            undo.callback(clear_new)


@contextmanager
def service_registration(*entry_caches):
    """Publish SDK declarations only if this synchronous package entry loads."""
    from gscore_sdk import plugin
    from gsuid_core.utils.plugins_config import gs_config
    from sayu_api.services import registration_scope

    check_service_mutation()
    with ExitStack() as undo, registration_scope(), gs_config._sdk_registration():
        plugins = plugin._REGISTERED_PLUGINS
        # A nested cached_import may succeed before the enclosing entry fails.
        # Its cache and memory accounting must follow its registrations.
        _remember(undo, *entry_caches, plugins, plugin._LOCAL_META_SERVICES)
        for app in plugins.values():
            _remember(undo, app._services, app._configs, app._triggers, app._tools, app._host_svs,
                      app._local_db_binds, app._cron_jobs, app._start_before_hooks, app._start_hooks,
                      app._shutdown_hooks)
            undo.callback(setattr, app, "_trigger_seq", app._trigger_seq)
            for cfg in app._configs.values():
                undo.callback(setattr, cfg, "_proxy", cfg._proxy)
                undo.callback(setattr, cfg, "_retired", cfg._retired)
        _host_registration(undo)
        _tool_registration(undo)
        yield undo
        undo.pop_all()


def _bound(method, check, *, decorator=False):
    """Guard both declaration and application of a captured SDK decorator."""
    if inspect.iscoroutinefunction(method):
        @wraps(method)
        async def invoke(*args, **kwargs):
            check()
            result = await method(*args, **kwargs)
            check()
            return result
    else:
        @wraps(method)
        def invoke(*args, **kwargs):
            check()
            result = method(*args, **kwargs)
            return _bound(result, check) if decorator else result

    return invoke


def _meta_service(declare, check):
    """A service may be looked up once and kept across a reload."""
    @wraps(declare)
    def checked(*args, **kwargs):
        check()
        check_service_mutation()
        register = declare(*args, **kwargs)

        @wraps(register)
        def apply(handler):
            check()
            check_service_mutation()
            return register(_bound(handler, check))

        return apply

    return checked


def _bind_backend(backend, check):
    from gsuid_core.utils.resource_manager import RM

    class Resources:
        # Bind to this instance. The original proxy imports RM on each request,
        # which would allow an old Context to borrow a new generation's store.
        def __init__(self, active):
            for name in (
                "get", "apeek", "ahas", "aregister", "aregister_audio",
                "aregister_video", "aregister_file",
            ):
                setattr(self, name, _bound(getattr(RM, name), active))

    class InProcessBackend(backend.InProcessBackend):
        def __init__(self, bot):
            check()
            super().__init__(bot)
            self._rm = Resources(self._active)

        def _active(self):
            check()
            if getattr(self._bot, "_retired", False):
                raise Unsupported("SDK command has ended")

        def ai_return(self, text):
            self._active()
            return super().ai_return(text)

    def checked(method):
        @wraps(method)
        async def invoke(self, *args, **kwargs):
            self._active()
            result = await method(self, *args, **kwargs)
            self._active()
            return result

        return invoke

    for name in ("send", "send_option", "receive_resp", "unsend", "ban", "call_service"):
        setattr(InProcessBackend, name, checked(getattr(backend.InProcessBackend, name)))
    InProcessBackend.__module__ = backend.__name__
    InProcessBackend.__qualname__ = "InProcessBackend"
    backend.InProcessBackend = InProcessBackend
    return InProcessBackend


class SdkScope:
    def __init__(self, package, runtime):
        from plugin_runtime_bridge import install_bridge
        from plugin_sdk_config import install, remove_configs

        self._lifetime = storage_lifetime()
        self._retired = False
        sdk = _sdk_modules()
        self._module = module = sdk.plugin
        self.supervisor = install_bridge(package, runtime, self.check)
        module.InProcessBackend = _bind_backend(import_module("gscore_sdk.runtime.in_process"), self.check)
        self._retire_configs = install(runtime.data, runtime.plugin)

        plugin = module.Plugin
        original_dispatch = plugin.dispatch_tool

        @wraps(original_dispatch)
        async def dispatch_tool(instance, tool_name, *args, **kwargs):
            from gsuid_core.ai_core import check_local_tools

            check_local_tools()
            tool = instance._tools.get(tool_name)
            if tool is not None and tool.spec.approval:
                raise Unsupported("SDK tool needs host approval")
            return await original_dispatch(instance, tool_name, *args, **kwargs)

        plugin.dispatch_tool = dispatch_tool
        for name in (
            "__init__", "attach_config", "on_start_before", "on_start", "on_shutdown",
            "replay_host_ai_tools",
        ):
            setattr(plugin, name, _bound(getattr(plugin, name), self.check_registration))
        for name in (
            "database", "build_catalog", "dispatch_trigger", "dispatch_tool", "dispatch_service",
        ):
            setattr(plugin, name, _bound(getattr(plugin, name), self.check))
        for name in ("_register_trigger", "ai_tool", "cron"):
            setattr(plugin, name, _bound(getattr(plugin, name), self.check_registration, decorator=True))

        plugin.meta_service = _meta_service(plugin.meta_service, self.check)
        module.meta_service = sdk.meta_service = _meta_service(module.meta_service, self.check)
        registered = module.get_registered_sdk_plugins

        @wraps(registered)
        def plugin_map():
            self.check()
            result = registered()
            return result.copy() if service_read_active() else result

        module.get_registered_sdk_plugins = plugin_map
        module.get_local_meta_service = _bound(module.get_local_meta_service, self.check)
        module.replay_in_process_sdk_ai_tools = _bound(
            module.replay_in_process_sdk_ai_tools, self.check_registration,
        )

        original = module.unregister_sdk_plugin

        @wraps(original)
        def unregister(plugin_name):
            from gsuid_core.utils.plugins_config import gs_config

            self.check()
            gs_config._check_actions()
            target = plugin_name.strip().lower()
            for key, registered in list(module.get_registered_sdk_plugins().items()):
                if key.lower() == target:
                    remove_configs(registered)
            original(plugin_name)

        module.unregister_sdk_plugin = unregister

        set_backend = module.set_active_worker_backend

        @wraps(set_backend)
        def bind_worker(backend):
            self.check()
            if backend is not None:
                raise Unsupported("the SDK process backend is managed by YGL")
            set_backend(None)

        module.set_active_worker_backend = bind_worker

    def check(self):
        self._lifetime()
        if self._retired or sys.modules.get("gscore_sdk.plugin") is not self._module:
            raise Unsupported("SDK generation has ended")

    def check_registration(self):
        self.check()
        check_service_mutation()

    async def retire(self):
        # Scheduler, settings and services have their own shutdown ordering.
        # Release the remaining SDK references without reopening those ports.
        self._retired = True
        try:
            try:
                await self.supervisor._ports.retire()
            finally:
                await self._retire_configs()
        finally:
            self._module._REGISTERED_PLUGINS.clear()
            self._module._LOCAL_META_SERVICES.clear()
