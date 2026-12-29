"""The GsCore runtime view inside a YGL-owned plugin process."""

import asyncio
from contextvars import ContextVar
import inspect
from pathlib import Path
import sys

from plugin_ipc import WorkerPorts
from plugin_service_reads import read_service
from port_errors import Unsupported


def _caller(layout, check):
    """Resolve the immediate plugin caller against its installed source tree."""
    def resolve_caller_plugin_name(*, fallback_file_stem=False):
        check()
        frame = inspect.currentframe()
        try:
            frame = frame.f_back
            while frame is not None:
                module = frame.f_globals.get("__name__", "")
                name = frame.f_code.co_filename
                if not name or name.startswith("<") or module in {
                    "gscore_sdk.plugin", "plugin_sdk", "gsuid_core.sv", "gsuid_core.utils.plugins_config.gs_config",
                    "gsuid_core.webconsole.mount_app", "gsuid_core.webconsole.plugin_page",
                } or module.startswith("gsuid_core.runtime_bridge."):
                    frame = frame.f_back
                    continue
                path = Path(name).resolve()
                if path.is_relative_to(layout.root) or path == layout.root.with_suffix(".py"):
                    return layout.owner
                if module.startswith("gsuid_core.") or path.is_relative_to(Path(__file__).parent):
                    return None
                return path.stem if fallback_file_stem else None
        finally:
            del frame

    return resolve_caller_plugin_name


class _PluginSupervisor:
    """Only SDK services registered in this package share its authority.

    A Loader process hosts one package in-process. It is not the owner of any
    of the other YGL workers. In particular no host-wide process table or
    remote control channel is available through the SDK.
    """

    @property
    def force_in_process(self):
        from gsuid_core.runtime_bridge import state

        self._check()
        return state.is_force_in_process()

    def set_force_in_process(self, enabled):
        from gsuid_core.runtime_bridge import state

        self._check()
        state.set_force_in_process(enabled)

    def resolve_isolated_plugin_name(self, plugin_name):
        if self.force_in_process:
            return None
        raise Unsupported("GsCore child processes are unavailable")

    def is_plugin_isolated(self, plugin_name):
        return self.resolve_isolated_plugin_name(plugin_name) is not None

    def should_boot_isolated(self, plugin_name):
        from gsuid_core.runtime_bridge import state

        if self.force_in_process:
            return False
        mode, *_ = state.read_plugin_runtime_config(plugin_name)
        return mode == "isolated" and self.get_isolation_report(plugin_name)["can_isolate"]

    def get_isolation_report(self, plugin_name, *, fresh=False):
        from gsuid_core.runtime_bridge import state

        self._check()
        if fresh or plugin_name not in self._reports:
            self._reports[plugin_name] = state._isolation_report(plugin_name)
        return self._reports[plugin_name]

    async def aget_isolation_report(self, plugin_name, *, fresh=False):
        self._check()
        return await asyncio.to_thread(self.get_isolation_report, plugin_name, fresh=fresh)

    def invalidate_isolation_cache(self):
        from gsuid_core.runtime_bridge import state

        self._check()
        self._reports.clear()
        state.invalidate_readonly_isolation_cache()

    def get_plugin_runtime_info(self, plugin_name):
        from gsuid_core.runtime_bridge import state

        return state._runtime_info(plugin_name, self.get_isolation_report(plugin_name))

    async def aget_plugin_runtime_info(self, plugin_name):
        from gsuid_core.runtime_bridge import state

        report = await self.aget_isolation_report(plugin_name)
        self._check()
        return state._runtime_info(plugin_name, report)

    async def call_plugin_service(self, target_plugin, service_name, payload):
        from gscore_sdk.plugin import get_local_meta_service, get_registered_sdk_plugins

        self._check()
        depth = self._depth.get()
        if depth >= 4:
            raise RecursionError(f"Cross-plugin service call depth exceeded 4: {target_plugin}.{service_name}")
        token = self._depth.set(depth + 1)
        try:
            target = get_registered_sdk_plugins().get(target_plugin)
            if target is not None and service_name in target._services:
                return await target.dispatch_service(service_name, payload)
            handler = get_local_meta_service(target_plugin, service_name)
            if handler is None:
                result = await read_service(target_plugin, service_name, payload)
                self._check()
                return result
            result = await handler(**payload)
            self._check()
            return result
        finally:
            self._depth.reset(token)

    def replay_pending_ai_if_enabled(self):
        self._check()
        raise Unsupported("remote AI catalogs require GsCore child processes")

    async def run_all_workers_phase(self, phase):
        self._check()
        raise Unsupported("child process lifecycle is managed by YGL")

    async def switch_plugin_runtime_mode(
        self, plugin_name, target_mode, *, max_memory_mb=0, auto_restart=True, concurrency=16, prechecked=False
    ):
        self._check()
        if target_mode == "isolated":
            raise PermissionError("the plugin process is managed by YGL")
        raise Unsupported("changing the active process requires the host lifecycle")


def install_bridge(package, runtime, check):
    prefix = "gsuid_core.runtime_bridge"
    for name in tuple(sys.modules):
        if name.startswith(prefix + "."):
            sys.modules.pop(name)
    root = package(prefix, Path(__file__).parent / "runtime_views")
    caller = package(prefix + ".caller_resolve")
    caller.WORKER_PLUGIN_ENV_KEY = root.WORKER_PLUGIN_ENV_KEY = "GSCORE_WORKER_PLUGIN_NAME"
    caller.resolve_caller_plugin_name = root.resolve_caller_plugin_name = _caller(runtime.layout, check)
    root.__all__ = ["WORKER_PLUGIN_ENV_KEY", "resolve_caller_plugin_name"]

    class PluginSupervisor(_PluginSupervisor):
        # The native recursion limit is shared by all supervisors. A plugin
        # creating another view must not reset the active call chain.
        _depth = ContextVar("service_call_depth", default=0)

        def __init__(self):
            check()
            self._check = check
            self._reports = {}

    PluginSupervisor.__module__ = prefix + ".supervisor"
    PluginSupervisor.__qualname__ = "PluginSupervisor"
    instance = PluginSupervisor()
    root._ports = instance._ports = WorkerPorts(runtime, check)

    def get_plugin_supervisor():
        check()
        return instance

    supervisor = package(prefix + ".supervisor")
    supervisor.PluginSupervisor = PluginSupervisor
    supervisor.get_plugin_supervisor = get_plugin_supervisor
    return instance
