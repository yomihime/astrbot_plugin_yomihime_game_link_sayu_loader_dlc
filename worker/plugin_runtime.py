"""Import a pinned plugin package and own its hooks and scheduled jobs for one generation."""

import asyncio
from contextlib import AsyncExitStack
import inspect
import sys
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from sayu_compat import package
import plugin_bindings
import plugin_errors
from plugin_mys import install_mys
from plugin_enumeration import install_enumeration
from plugin_sign import install_sign
from plugin_gss import install_gss
from plugin_meta import PackageLayout, install_meta
from plugin_registry_port import install_registry
from plugin_scheduler import GenerationScheduler, install_scheduler
from plugin_backup import install_backup
from plugin_mys_cache import install_cache
from port_errors import Unsupported


@dataclass(eq=False)
class Hook:
    priority: int
    func: object

    def __hash__(self):
        return hash(self.func)

    def __eq__(self, other):
        if isinstance(other, Hook):
            return self.func is other.func
        return NotImplemented

    def __lt__(self, other):
        return self.priority < other.priority


def module_entries(source, plugin):
    """Resolve the entrypoints in native registration order inside one profile."""
    return [(name, path) for name, path, _ in PackageLayout(source, plugin).entrypoints()]


class PluginRuntime:
    def __init__(self, data, *, on_import_error=None, inventory_admins=(), inventory_reader=None):
        self.inventory_admins = frozenset(inventory_admins)
        self.inventory_reader = inventory_reader
        self.data = data
        self.request_restart = None
        self.delivery_gate = asyncio.Lock()
        self.restart_pending = False
        self.shutdown_started = False
        self.shutdown_event = asyncio.Event()
        self.web_lifespan = AsyncExitStack()
        self.modules = {}
        self.on_import_error = on_import_error
        self.before_hooks = set()
        self.start_hooks = set()
        self.shutdown_hooks = set()
        self.hook_errors = {}
        from apscheduler.events import EVENT_JOB_ERROR

        self.scheduler = GenerationScheduler()
        self.scheduler.add_listener(self.job_error, EVENT_JOB_ERROR)
        self.failed_jobs = set()

    def install(self, source, plugin):
        from gsuid_core.pool import shutdown_pools
        from plugin_orm import install_orm
        from plugin_record_tasks import install as install_record_tasks
        from plugin_admin import install_admin
        from plugin_subscribe import install_subscribe

        server = package("gsuid_core.server")
        self.web = sys.modules["gsuid_core.app_life"]
        self.meta = install_meta(package("gsuid_core.meta_plugins"), server, plugin)
        plugin_bindings.install(package, self.data)
        install_mys(package)
        install_sign(package)
        install_cache(package)
        install_backup(package, self.data, plugin)
        self.orm = install_orm(package, self.data, plugin)
        # Publish the mapped account classes after this generation installs its ORM.
        from gsuid_core.utils.api.mys import base_request
        from gsuid_core.utils.database.models import GsUID, GsUser

        base_request.GsUID, base_request.GsUser = GsUID, GsUser
        install_record_tasks(self.orm)
        self.status = sys.modules["gsuid_core.status.plugin_status"]
        self.enumeration = install_enumeration(
            sys.modules["gsuid_core.utils.database.models"],
            admins=self.inventory_admins, read_rows=self.inventory_reader,
        )
        install_subscribe(package, self.orm)
        install_admin(package, source, plugin)
        self.plugin = plugin
        package("gsuid_core.shutdown").shutdown_event = self.shutdown_event
        self.shutdown_pools = shutdown_pools
        self.error_assets = plugin_errors.install_errors(self.data)
        from plugin_account_intake import install_account_services
        from sayu_compat import private_service_registration

        from plugin_orm import install_account_facade

        install_account_facade(package, self.orm)
        install_account_services(package, private_service_registration)
        from plugin_restart import install_restart

        install_restart(package, self)
        package("plugins", source)
        self.layout = PackageLayout(source, plugin)
        registry, self.registry_scope = install_registry(package, source, plugin)
        self.registry = server.plugin_registry = registry.plugin_registry
        server.PluginKindMeta = registry.PluginKindMeta
        server.read_meta_plugin_info = registry.read_meta_plugin_info
        self.adapters = install_gss(
            package, server, layout=self.layout, import_profile=self.import_profile
        )
        for name, hooks in (
            ("start_before", self.before_hooks),
            ("start", self.start_hooks),
            ("shutdown", self.shutdown_hooks),
        ):
            setattr(server, "core_" + name + "_def", hooks)
            setattr(server, "on_core_" + name, self.hook(hooks))
            setattr(server, "core_" + name + "_execute", self.manage_hooks(name, hooks))
        self.aps = install_scheduler(package("gsuid_core.aps"), self.scheduler)

    def job_error(self, event):
        self.failed_jobs.add(event.job_id)

    @staticmethod
    def hook(hooks):
        def decorate(func=None, /, *, priority=0):
            def register(callback):
                hooks.add(Hook(priority, callback))
                return callback

            return register if func is None else register(func)

        return decorate

    def manage_hooks(self, name, hooks):
        async def execute():
            from service_settings import _grant

            grant = _grant.get()
            if grant is None or not grant.writable:
                raise Unsupported("lifecycle callbacks require host management")
            await self.run_hooks(name, hooks)

        return execute

    async def run_hooks(self, name, hooks):
        from gsuid_core.logger import logger

        async def invoke(callback):
            if inspect.iscoroutinefunction(callback):
                return await callback()
            return await asyncio.to_thread(callback)

        try:
            for _, group in groupby(sorted(hooks), key=lambda hook: hook.priority):
                tasks = [self.orm.spawn_hook(invoke, hook.func) for hook in group]
                try:
                    await asyncio.gather(*tasks)
                except asyncio.CancelledError:
                    # A cancelled child does not cancel its siblings in gather.
                    # Finish their coroutine cleanup before retiring the scheduler.
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
        except Exception as exc:
            self.hook_errors[name] = type(exc).__name__
            logger.exception(exc)

    def import_package(self, source, plugin):
        self.install(source, plugin)
        self.load(source, plugin)

    def load(self, source, plugin):
        if Path(source).resolve() / plugin != self.layout.root or self.adapters.retired:
            raise Unsupported("package load belongs to another generation")
        self.adapters.server.is_load = True
        self.import_profile(False)

    def import_profile(self, dev_mode):
        from sayu_compat import flush_loaded_service_settings

        layout = self.layout
        plugin = layout.owner
        root = layout.root
        server = self.adapters.server
        record = self.registry.refresh_entry_sync(plugin)
        self.registry.seed_sync([record] if record is not None else [])
        path = layout.resolve_plugin_path(plugin)
        if path is not None and not layout.should_load_plugin(path, dev_mode):
            flush_loaded_service_settings()
            return
        entries = server.load_plugin(plugin, dev_mode and path is not None and path.name.endswith("-dev"))
        if not isinstance(entries, list) or not entries:
            raise ImportError(f"missing package initializer for {plugin}")
        namespace = f"plugins.{plugin}"
        if namespace not in sys.modules and any(
            name.startswith(namespace + ".") for name, _, _ in entries
        ):
            package(namespace, root)
        for name, path, kind in entries:
            try:
                server.cached_import(name, path, kind)
            except Exception as exc:
                # Native GsServer isolates errors at the discovered module boundary.
                # Keep every failure visible without exporting plugin error text.
                self.modules[name] = type(exc).__name__
                if self.on_import_error is not None:
                    self.on_import_error(name, exc)
            else:
                self.modules[name] = None
        errors = [self.modules[name] for name, _, _ in entries if self.modules[name]]
        self.registry.mark_load_result(plugin, "failed" if errors else "loaded", errors[0] if errors else None)
        info = sys.modules["gsuid_core.server"].read_meta_plugin_info(root)
        if info:
            server.bind_loaded_meta_plugin(info, entries)
        flush_loaded_service_settings()

    async def start(self, source, plugin):
        self.install(source, plugin)
        try:
            async with self.orm.startup():
                from gsuid_core.gss import load_gss

                await load_gss()
                await self.orm.migrate()
                await self.run_hooks("start_before", self.before_hooks)
                self.scheduler.start()
                await self.run_hooks("start", self.start_hooks)
                # Only enter apps materialized by this generation's plugin.
                # FastAPI merges router lifespan handlers on include_router.
                app = vars(self.web).get("app")
                if app is not None:
                    await self.web_lifespan.enter_async_context(app.router.lifespan_context(app))
        except BaseException:
            if self.scheduler.running:
                await self.stop()
            else:
                self.web.retired = True
                self.orm.retired = True
                self.orm.databases.retire()
                self.orm.history.retire()
            raise

    async def collect_status(self, models=()):
        from plugin_status import collect_status

        return await collect_status(self, models)

    async def shutdown_once(self):
        # A supervised restart runs the hooks before returning to the plugin.
        # Closing stdin afterwards must not run the same callbacks a second time.
        if not self.shutdown_started:
            self.shutdown_started = True
            await self.run_hooks("shutdown", self.shutdown_hooks)

    async def stop(self):
        from plugin_record_tasks import retire

        if self.shutdown_event.is_set() and self.orm.retired:
            return
        retire(self.orm)
        self.shutdown_event.set()
        self.status.retired = True
        self.status.plugins_status.clear()
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            # AsyncIOScheduler schedules shutdown on the event loop.
            await asyncio.sleep(0)
        try:
            try:
                await self.web_lifespan.aclose()
            finally:
                await self.shutdown_once()
        finally:
            self.web.retired = True
            self.error_assets.cleanup()
            self.adapters.retired = True
            self.shutdown_pools()
            self.adapters.server.is_load = False
            self.orm.retired = True
            self.orm.databases.retire()
            self.orm.history.retire()
            self.registry_scope.retired = True
            self.meta.retire()
            from gsuid_core.i18n import unregister_plugin_locales

            unregister_plugin_locales(self.plugin)
