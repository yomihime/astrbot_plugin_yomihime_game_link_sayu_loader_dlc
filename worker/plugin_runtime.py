"""Import a pinned plugin package and own its hooks and scheduled jobs for one generation."""

import asyncio
from contextlib import AsyncExitStack
import inspect
import sys
import time
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from sayu_compat import package
from plugin_ai import retire_ai
import plugin_bindings
import plugin_errors
from plugin_mys import install_mys
from plugin_enumeration import install_enumeration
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
        import plugin_bot_hooks
        from gsuid_core.pool import shutdown_pools
        from plugin_orm import install_orm
        from plugin_record_tasks import install as install_record_tasks
        from plugin_render import install_render
        from plugin_admin import install_admin
        from plugin_dependencies import install_dependency_checks
        from plugin_media import install_media
        from plugin_handler import install_inbound
        from plugin_subscribe import install_subscribe

        bot = sys.modules["gsuid_core.bot"]
        bot.BotConnectionState = plugin_bot_hooks.BotConnectionState
        bot.RecallCapabilityState = plugin_bot_hooks.RecallCapabilityState
        for name, method in vars(plugin_bot_hooks.Bot).items():
            if not name.startswith("_"):
                setattr(bot.Bot, name, method)
        server = package("gsuid_core.server")
        self.web = sys.modules["gsuid_core.app_life"]
        self.buttons = sys.modules["gsuid_core.utils.plugins_config.button_action"]
        self.ai = sys.modules["gsuid_core.ai_core"]
        install_render(package, source, self.data, self.web)
        self.meta = install_meta(package("gsuid_core.meta_plugins"), server, plugin)
        plugin_bindings.install(package, self.data)
        install_mys(package)
        # Lazy sign imports capture the current mapped user model and provider.
        sys.modules.pop("gsuid_core.utils.sign.sign", None)
        sys.modules.pop("gsuid_core.utils.sign", None)
        install_cache(package)
        self.orm = install_orm(package, self.data, plugin)
        install_backup(package, self.data, plugin, self.orm)
        databases = self.orm.databases
        self.before_hooks.update((
            Hook(-100, databases.move_database),
            Hook(-95, databases.initialize),
            Hook(-90, databases.create_core_tables),
            Hook(-80, databases.trans_adapter),
            Hook(-60, databases.purge_uuid4_command_stats),
        ))
        self.shutdown_hooks.add(Hook(105, self.dispose_plugin_databases))
        # Publish the mapped account classes after this generation installs its ORM.
        from gsuid_core.utils.api.mys import base_request, sign_request
        from gsuid_core.utils.database.models import GsUID, GsUser

        base_request.GsUID, base_request.GsUser = GsUID, GsUser
        sign_request.GsUser = GsUser
        install_record_tasks(self.orm)
        self.status = sys.modules["gsuid_core.status.plugin_status"]
        self.enumeration = install_enumeration(
            sys.modules["gsuid_core.utils.database.models"],
            admins=self.inventory_admins, read_rows=self.inventory_reader,
        )
        install_subscribe(package, self.orm)
        install_admin(package, source, plugin, self.web)
        self.plugin = plugin
        package("gsuid_core.shutdown").shutdown_event = self.shutdown_event
        self.shutdown_pools = shutdown_pools
        self.error_assets = plugin_errors.install_errors(self.data)
        from plugin_account_intake import install_account_services
        from sayu_compat import private_service_registration

        from plugin_orm import install_account_facade
        from plugin_public_api import install_provider_facades

        install_account_facade(package, self.orm)
        install_account_services(package, private_service_registration)
        install_provider_facades()
        from plugin_restart import install_restart

        install_restart(package, self)
        self.layout = PackageLayout(source, plugin)
        registry, self.registry_scope = install_registry(package, source, plugin)
        self.registry = registry.plugin_registry
        for name in (
            "PluginScope", "PluginDepSpec", "PluginKindMeta", "max_min_version", "plugin_registry",
            "plugin_alias_keys", "scan_disk_plugins", "read_plugin_manifest", "is_valid_plugin_entry",
            "read_meta_plugin_info", "compare_plugin_version", "is_loadable_plugin_dir",
        ):
            setattr(server, name, getattr(registry, name))
        server.PLUGIN_PATH = self.registry.plugins_path
        server.BUILDIN_PLUGIN_PATH = self.registry.buildin_path
        self.adapters = install_gss(
            package, server, layout=self.layout, import_profile=self.import_profile
        )
        install_dependency_checks(server, self.layout, self.registry_scope)
        for name, hooks in (
            ("start_before", self.before_hooks),
            ("start", self.start_hooks),
            ("shutdown", self.shutdown_hooks),
        ):
            setattr(server, "core_" + name + "_def", hooks)
            setattr(server, "on_core_" + name, self.hook(hooks))
            setattr(server, "core_" + name + "_execute", self.manage_hooks(name, hooks))
        self.aps = install_scheduler(package("gsuid_core.aps"), self.scheduler)
        self.media = install_media(package, source, self.data, self.web, self.orm.history)
        install_inbound(sys.modules["gsuid_core.handler"], self.adapters)
        from sayu_api.exports import bind_runtime

        bind_runtime()

    def job_error(self, event):
        self.failed_jobs.add(event.job_id)

    def hook(self, hooks):
        def decorate(func=None, /, priority=0):
            def register(callback):
                if self.web.retired or self.shutdown_event.is_set() or not self.orm.live():
                    raise Unsupported("lifecycle generation has stopped")
                hooks.add(Hook(priority, callback))
                return callback

            return register if func is None else register(func)

        return decorate

    def manage_hooks(self, name, hooks):
        async def execute():
            from service_settings import _grant

            if self.web.retired or self.shutdown_event.is_set():
                raise Unsupported("lifecycle generation has stopped")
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

        priority = None
        try:
            for priority, group in groupby(sorted(hooks), key=lambda hook: hook.priority):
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
            if name == "start_before" and (priority is None or priority <= -80):
                # Do not publish a generation that skipped database setup.
                raise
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
        from gsuid_core.server import refresh_installed_dependencies
        from sayu_compat import flush_loaded_service_settings
        from service_settings import management_scope

        refresh_installed_dependencies()
        layout = self.layout
        plugin = layout.owner
        root = layout.root
        server = self.adapters.server
        record = self.registry.refresh_entry_sync(plugin)
        with management_scope(writable=True):
            self.registry.seed_sync([record] if record is not None else [])
        path = layout.resolve_plugin_path(plugin)
        if path is not None and not layout.should_load_plugin(path, dev_mode):
            flush_loaded_service_settings()
            return
        entries = server.load_plugin(plugin, dev_mode and path is not None and path.name.endswith("-dev"))
        if not isinstance(entries, list) or not entries:
            raise ImportError(f"missing package initializer for {plugin}")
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
        with management_scope(writable=True):
            self.registry.mark_load_result(plugin, "failed" if errors else "loaded", errors[0] if errors else None)
        info = sys.modules["gsuid_core.server"].read_meta_plugin_info(root)
        if info:
            server.bind_loaded_meta_plugin(info, entries)
        flush_loaded_service_settings()

    async def start(self, source, plugin):
        started = time.perf_counter()
        self.install(source, plugin)
        try:
            self.orm.history.cache.bind_loop(asyncio.get_running_loop())
            async with self.orm.startup():
                from gsuid_core.gss import load_gss
                from gsuid_core.startup_info import core_startup_info

                await load_gss()
                core_startup_info.duration = round(time.perf_counter() - started, 2)
                # Sibling entry points are independent. If none loaded, do not
                # run a broken plugin's hooks or publish a ready generation.
                if not any(error is None for error in self.modules.values()):
                    raise ImportError("no plugin entry point loaded")
                await self.run_hooks("start_before", self.before_hooks)
                await self.aps.start_scheduler()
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
                await self._retire()
                self.shutdown_event.set()
            raise

    async def collect_status(self, models=()):
        from plugin_status import collect_status

        return await collect_status(self, models)

    async def dispose_plugin_databases(self):
        if self.shutdown_started:
            self.orm.databases.close_binds()
        else:
            await self.orm.databases.dispose()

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
        self.orm.history.cache.stop()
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
            await self._retire()

    async def _retire(self):
        try:
            try:
                await self.orm.history.cache.close()
            finally:
                await self._retire_services()
        finally:
            self.adapters.imports.retire()

    async def _retire_services(self):
        self.enumeration.retire()
        try:
            try:
                await self.buttons._close()
            finally:
                try:
                    await self.adapters.retire()
                finally:
                    try:
                        await self.media.close()
                    finally:
                        close = vars(self.web).get("_close_day_store")
                        if close is not None:
                            await asyncio.to_thread(close)
        finally:
            self.web.retired = True
            retire_ai(self.ai)
            self.error_assets.cleanup()
            self.shutdown_pools()
            self.adapters.server.is_load = False
            self.orm.retired = True
            self.orm.databases.retire()
            self.orm.history.retire()
            self.registry_scope.retired = True
            self.meta.retire()
            from gsuid_core.i18n import unregister_plugin_locales

            unregister_plugin_locales(self.plugin)
