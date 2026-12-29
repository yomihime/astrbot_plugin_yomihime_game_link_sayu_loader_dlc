"""Generation-bound database registry. Public paths are logical keys, never raw owner files."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from importlib import import_module
from pathlib import Path
import sys

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import SQLModel

import plugin_orm as orm
from plugin_database_engine import ManagedEngine, override, publish
from plugin_sqlite import SQLiteMaintenance
from port_errors import Unsupported


class DatabaseScope:
    def __init__(self, package, base, primary):
        from gsuid_core.data_store import backup_path, gs_data_path

        self.resources: Path = gs_data_path.resolve()
        self.test_engines = set()
        self.overrides = set()
        self.primary = primary
        self.stores = {}
        key = package.__name__ + ".bind"
        for name in ("bind", "admin_api", "csv_import", "auth_models", "model_modules", "global_val_models"):
            sys.modules.pop(package.__name__ + "." + name, None)
            vars(package).pop(name, None)
        api = self.api = import_module(key)
        api._scope = self
        base.DB_PATH = self.resources / "GsData.db"
        primary.database = api.core_db = api.DatabaseBind(
            "core", db_type="sqlite", db_path=base.DB_PATH, metadata=SQLModel.metadata,
            dsn="sqlite+aiosqlite:///" + str(base.DB_PATH), exec_list=primary.migrations,
            write_gate=primary.writer, is_core=True,
        )
        api.core_db._engine = base.engine = ManagedEngine(self, api.core_db.dsn, primary)
        api.core_db._read_semaphore = primary.readers
        api.DatabaseBind._scope = self
        api.core_db._initialized = True
        base.BaseIDModel.__db_bind__ = api.core_db
        # Keep class-name resolution local to this generation. SQLModel's
        # global metadata still contains the built-in tables.
        base.BaseIDModel._sa_registry = api.core_db._orm_registry
        self.original_tables = set(SQLModel.metadata.tables.values())
        base.core_db = api.core_db
        base._core_db_uses_rpc = False
        base.DatabaseBind = api.DatabaseBind
        base.async_maker = api.core_db.async_maker
        base.init_database = self.init_database
        base.is_live_sqlite = api.is_registered_live_sqlite
        base.is_live_sqlite_sidecar = api.is_registered_live_sqlite_sidecar
        publish(self, base)
        self.sqlite = SQLiteMaintenance(self)
        base.backup_path = backup_path
        base.sqlite_consistent_snapshot = self.sqlite.sqlite_consistent_snapshot
        base.apply_pending_db_restore = self.sqlite.apply_pending_db_restore
        base._session_wrapper = orm.session_decorator
        base._resolve_bind = self.model_bind
        package.__all__ = import_module(package.__name__ + ".exports").__all__
        for name in package.__all__:
            setattr(package, name, getattr(api, name))

    def lifecycle(self):
        boot = orm._boot.get()
        if (not self.primary.live() or boot is None or orm.plugin_bindings._current.get()
                or orm._bound.get() is not None):
            raise Unsupported("database registration requires the active startup task")
        boot.require()

    def publish_api(self, startup):
        from gsuid_core.utils.database import auth_models, base_models, model_modules

        self.primary.partition_models["console"] = frozenset({auth_models.WebUser})
        startup.CORE_DATABASE_MODEL_MODULES = model_modules.CORE_DATABASE_MODEL_MODULES
        startup.AI_DATABASE_MODEL_MODULES = model_modules.AI_DATABASE_MODEL_MODULES
        startup.import_database_models = self.import_database_models
        startup.purge_uuid4_command_stats = self.purge_uuid4_command_stats
        startup.exec_list = self.primary.migrations
        startup.DB_PATH = base_models.DB_PATH
        startup.db_url = base_models.db_url
        startup.engine, startup.async_maker = base_models.engine, base_models.async_maker
        startup.global_val_path = self.sqlite.statistics
        startup.move_database = self.move_database
        if counts := sys.modules.get("gsuid_core.global_val"):
            counts.global_val_path = self.sqlite.statistics
        startup.ensure_core_database_tables = self.ensure_core_database_tables
        startup.create_core_tables = self.create_core_tables
        startup.trans_adapter = self.trans_adapter
        startup.run_migration_statements = self.api.run_migration_statements
        startup.has_pending_plugin_databases = self.pending
        startup.prepare_registered_plugin_databases = self.prepare
        startup.init_plugin_databases = self.initialize
        startup.dispose_plugin_databases = self.dispose

    async def move_database(self):
        self.sqlite.move_database()

    def import_database_models(self):
        """Load the configured core models. Host AI execution is not authorized."""
        from gsuid_core.utils.database.model_modules import CORE_DATABASE_MODEL_MODULES

        if not self.primary.live():
            raise Unsupported("database generation has stopped")
        for module in CORE_DATABASE_MODEL_MODULES:
            import_module(module)

    async def purge_uuid4_command_stats(self):
        if not self.primary.live():
            raise Unsupported("database generation has stopped")
        from gsuid_core.utils.database.global_val_models import CoreDataAnalysis

        # The model's SQL transaction can see only its current traffic partition.
        await CoreDataAnalysis.purge_uuid4_command_names()

    async def init_database(self):
        # The worker installs the managed engine before importing any plugin.
        core = self.resolve().database
        if not core.initialized or core.engine is None or core.async_maker is None:
            raise Unsupported("core database is unavailable")

    async def ensure_core_database_tables(self):
        self.lifecycle()
        self.import_database_models()
        await self.primary.migrate(statements=(), cascade=False)
        for bind in self.targets(None):
            if bind.initialized:
                await bind.create_tables()

    async def create_core_tables(self):
        self.lifecycle()
        from gsuid_core.utils._mihoyo_compat import register_legacy_mihoyo_compat_on_startup_async

        await register_legacy_mihoyo_compat_on_startup_async()
        await self.ensure_core_database_tables()

    async def run_migration_statements(self, maker, statements):
        self.lifecycle()
        if not isinstance(maker, SessionFactory) or maker.bind.async_maker is not maker:
            raise Unsupported("migrations require a registered session factory")
        store = self.resolve(bind=maker.bind)
        if maker.store is not store:
            raise Unsupported("expired migration session factory")
        pending = tuple(statements)
        if not pending:
            return
        access = store.access()
        for path in (access.path, *store.owner_files()):
            access.path = store.path(path.name)
            async with store.connection_engine(access) as engine:
                factory = async_sessionmaker(engine, expire_on_commit=False)
                await self.api._execute_migrations(factory, pending)
                access.check()

    async def trans_adapter(self):
        core = self.primary.database
        await self.run_migration_statements(core.async_maker, core.exec_list)
        for bind in self.targets(None):
            if bind.initialized:
                await bind.run_migrations()

    def targets(self, plugin_name):
        if not self.primary.live():
            raise Unsupported("expired database registry")
        return tuple(bind for bind in self.api.iter_database_binds(include_core=False)
                     if plugin_name is None or bind.belongs_to_plugin(plugin_name))

    def pending(self, plugin_name=None):
        return any(bind.needs_setup() for bind in self.targets(plugin_name))

    async def initialize(self):
        self.lifecycle()
        for bind in self.targets(None):
            await bind.init()

    async def dispose(self):
        self.lifecycle()
        if self.overrides:
            raise Unsupported("cannot dispose bindings during a test override")
        self.close_binds()

    def unregister(self, name):
        self.lifecycle()
        if self.api.get_database_bind(name) in self.overrides:
            raise Unsupported("cannot unregister an overridden database")

    def close_binds(self):
        for bind in self.targets(None):
            bind._close()

    async def prepare(self, plugin_name=None):
        self.lifecycle()
        for bind in self.targets(plugin_name):
            if not bind.initialized:
                await bind.init()
            if bind.has_pending_tables():
                await bind.create_tables()
            if bind.has_pending_migrations():
                await bind.run_migrations()

    def registration(self, path, dsn):
        self.lifecycle()
        if self.overrides:
            raise Unsupported("cannot register a database during a test override")
        url = make_url(dsn)
        if path is None or url.drivername not in {"sqlite", "sqlite+aiosqlite"} or url.query:
            raise Unsupported("only private persistent SQLite databases are available")
        from gsuid_core.utils.path_safety import is_safe_relpath

        if (not path.is_relative_to(self.resources) or path == self.resources
                or not is_safe_relpath(path.relative_to(self.resources).as_posix())
                or path.name.casefold().endswith(".restore-pending")
                or path.exists() or path.is_symlink()):
            # Never adopt, truncate or shadow an existing unsplit SQLite database.
            raise Unsupported("expected an unused logical path in private plugin resources")
        self._check_sidecars(path)

    def _check_sidecars(self, path):
        paths = [other.db_path for other in self.api.iter_database_binds() if other.db_path is not None]
        paths.extend(self.api._AUX_LIVE_SQLITE_PATHS.values())
        for other in paths:
            if self.api.is_sidecar_of(path, other) or self.api.is_sidecar_of(other, path):
                raise Unsupported("database sidecar conflicts with a registered path")

    def auxiliary(self, path):
        """Mark an auxiliary resource as live, without granting a DB session or restore."""
        self.sqlite.check()
        if self.overrides:
            raise Unsupported("cannot register a live path during a test override")
        path = Path(path).absolute()
        if (not path.is_relative_to(self.resources) or path == self.resources
                or path.is_relative_to(self.sqlite.backups) or path.name.casefold().endswith(".restore-pending")):
            raise Unsupported("expected a private auxiliary SQLite path")
        self.sqlite._exists(path)
        self._check_sidecars(path)

    def active(self, store):
        bind = store.database
        return (self.primary.live() and self.stores.get(bind) is store
                and self.api.get_database_bind(bind.name) is bind)

    @staticmethod
    def declared_bind(model):
        if isinstance(model, type):
            cls = model
        elif isinstance(model, SQLModel):
            cls = type(model)
        else:
            return None
        # Read declarations without invoking descriptors. DatabaseBind is
        # reimported per generation, so recognize retired declarations too:
        # resolve() must reject them instead of falling through to core_db.
        for base in cls.__mro__:
            raw = vars(base).get("__db_bind__")
            if isinstance(raw, ScopedDatabase):
                return raw
        return None

    def model_bind(self, self_or_cls):
        """Resolve declarations before init, but never adopt a retired binding."""
        target = self.declared_bind(self_or_cls) or self.primary.database
        if not self.primary.live() or self.api.get_database_bind(target.name) is not target:
            raise Unsupported("inactive database model")
        return target

    def resolve(self, model=None, bind=None):
        target = self.declared_bind(model)
        if bind is not None and target is not None and target is not bind:
            raise Unsupported("model belongs to a different database")
        selected = bind if bind is not None else target
        if selected is None or selected is self.primary.database:
            if not self.primary.live():
                raise Unsupported("expired core database")
            return self.primary
        store = self.stores.get(selected)
        if store is None or not store.live():
            raise Unsupported("inactive independent database")
        return store

    def anchor(self, store, session):
        return store.database.write_session_var.set(self.api.WriteBinding(session, asyncio.current_task()))

    async def setup(self):
        core = self.primary.database
        core._initialized = True
        core._created_tables.update(core.metadata.tables)
        core._applied_migrations.update(core.exec_list)
        await self.prepare()

    async def publish(self):
        for bind in self.api.iter_database_binds(include_core=False):
            if bind.needs_setup():
                raise Unsupported("plugin registered a database after startup migration")
            store = self.resolve(bind=bind)
            await store.reconcile_owner_schemas()
            store.publish_empty_schema()

    def _retire_models(self):
        # The SQLModel registry can contain both shared models and plugin
        # declarations using a private bind's metadata. Never dispose it whole.
        prefix = (self.primary.plugin, "plugins." + self.primary.plugin)
        binds = {bind.metadata: bind for bind in self.api.iter_database_binds()}
        registries = {SQLModel._sa_registry, *(bind._orm_registry for bind in binds.values())}
        stale = set()
        for registry in registries:
            for mapper in list(registry.mappers):
                cls, table = mapper.class_, mapper.local_table
                bind = binds.get(getattr(table, "metadata", None))
                if (bind is None or table in self.original_tables
                        or bind.metadata.tables.get(table.key) is not table
                        or not any(cls.__module__ == p or cls.__module__.startswith(p + ".") for p in prefix)
                        or (self.declared_bind(cls) or self.primary.database) is not bind):
                    continue
                # Pin the retired binding before the shared base is rebound.
                cls.__db_bind__ = bind
                manager = mapper.class_manager
                registry._managers.pop(manager, None)
                registry._dispose_manager_and_mapper(manager)
                stale.add(table)
        for table in stale:
            table.metadata.remove(table)

    def retire(self):
        for engine in self.test_engines:
            engine._close()
        self.test_engines.clear()
        self._retire_models()
        for bind, store in list(self.stores.items()):
            store.retired = True
            bind._reset()
        self.stores.clear()
        for bind in self.api.iter_database_binds(include_core=False):
            bind.unregister_backup_hint()
        self.api._PLUGIN_BINDS.clear()
        self.api._AUX_LIVE_SQLITE_PATHS.clear()
        self.primary.database._reset()


def _guard_rows(session, access):
    @event.listens_for(session.sync_session, "before_flush")
    def validate(sync, context, instances):
        access.check()
        if not access.startup:
            for row in sync.new.union(sync.dirty):
                orm._validate_values(access.origin, vars(row))


async def _finish_write(session, *, rollback, pending):
    """Serialize driver cleanup even when an interrupt outlives the write gate."""
    if pending is not None:
        await asyncio.wait({pending})
    try:
        if rollback:
            # Expire dirty objects before detaching them from the session.
            await session.rollback()
    finally:
        await session.close()


class SessionFactory:
    """Acquire the owner's real SQLAlchemy session only inside its managed lifetime."""

    class_ = AsyncSession

    _options = frozenset({
        "expire_on_commit", "autoflush", "info", "autobegin", "enable_baked_queries", "join_transaction_mode",
    })

    @classmethod
    def _settings(cls, values):
        params = dict(values)
        for name in ("close_resets_only", "twophase", "autocommit"):
            if params.pop(name, False) is not False:
                raise Unsupported("session option is incompatible with an owner transaction")
        if params.keys() - cls._options:
            raise Unsupported("session must keep its owner engine and transaction controls")
        return params

    def __init__(self, bind, *, expire_on_commit=False, autoflush=True, info=None, **options):
        self.bind = bind
        self.store = bind._scope.resolve(bind=bind)
        self.kw = dict(bind=bind.engine, expire_on_commit=expire_on_commit, autoflush=autoflush,
                       close_resets_only=False, **self._settings(options))
        if info is not None:
            self.kw["info"] = dict(info)

    @asynccontextmanager
    async def __call__(self, **local_kw):
        store = self.bind._scope.resolve(bind=self.bind)
        if store is not self.store:
            raise Unsupported("expired session factory")
        if orm._bound.get() is not None:
            raise Unsupported("raw sessions cannot join an open write transaction")
        access = store.access()
        params = {key: self.kw[key] for key in self._options if key in self.kw}
        params.update(self._settings(local_kw))
        params["info"] = {**self.kw.get("info", {}), **(local_kw.get("info") or {})}
        async with store.connection_engine(access) as engine, AsyncSession(
            engine, close_resets_only=False, **params
        ) as session:
            _guard_rows(session, access)
            yield session
            access.check()

    @asynccontextmanager
    async def begin(self):
        async with self() as session, session.begin():
            yield session


class ScopedDatabase:
    """Driver for the verified DatabaseBind declarations in plugin_db_ports."""

    def override_for_test(self, engine, *, db_type="sqlite", db_path=None):
        return override(self, engine, db_type, db_path)

    @property
    def async_maker(self):
        if not self.initialized:
            return None
        if self._async_maker is None:
            self._async_maker = SessionFactory(self)
        return self._async_maker

    async def init(self):
        scope = self._scope
        if self.is_core and self is scope.primary.database:
            return await scope.init_database()
        scope.lifecycle()
        if self.initialized:
            scope.resolve(bind=self)
            return
        if self.is_core or scope.api.get_database_bind(self.name) is not self:
            raise Unsupported("expected a registered private plugin database")
        logical = self.db_path.relative_to(scope.resources)
        key = sha256(str(logical).casefold().encode() if sys.platform == "win32" else str(logical).encode())
        store = orm.PluginORM(scope.primary.root, scope.primary.plugin, self.write_gate)
        store.root = scope.primary.root / ("db-" + key.hexdigest())
        store.path("schema.sqlite3")
        store.root.mkdir(exist_ok=True)
        store.database = self
        store.databases = scope
        store.account_models = scope.primary.account_models
        store.readers = self._read_semaphore = asyncio.Semaphore(self._read_concurrency)
        store.migrations = self.exec_list
        self._engine = ManagedEngine(scope, "sqlite+aiosqlite:///" + str(self.db_path), store)
        scope.stores[self] = store
        try:
            scope.sqlite.apply_pending_db_restore(self.db_path, archive_tag=self.name)
            await store.migrate(create=False, statements=())
        except BaseException:
            store.retired = True
            del scope.stores[self]
            self._reset()
            raise
        self._initialized = True

    def _reset(self):
        self._engine = self._read_semaphore = self._async_maker = None
        self._initialized = False
        self._created_tables.clear()
        self._applied_migrations.clear()

    async def dispose(self):
        self._scope.unregister(self.name)
        self._close()

    def _close(self):
        if self.is_core:
            raise Unsupported("only the runtime can dispose the core database")
        store = self._scope.stores.pop(self, None)
        if store is not None:
            store.retired = True
        self._reset()

    async def create_tables(self):
        self._scope.lifecycle()
        if not self.initialized:
            raise RuntimeError(f"DatabaseBind({self.name}) 尚未初始化，无法建表")
        store = self._scope.resolve(bind=self)
        await store.migrate(statements=(), cascade=False)
        self._created_tables.update(self.metadata.tables)

    async def run_migrations(self):
        self._scope.lifecycle()
        self.exec_list[:] = list(dict.fromkeys(self.exec_list))
        pending = [s for s in self.exec_list if s not in self._applied_migrations]
        if not pending:
            return
        if not self.initialized:
            raise RuntimeError(f"DatabaseBind({self.name}) 尚未初始化，无法执行迁移")
        await self._scope.run_migration_statements(self.async_maker, pending)
        self._applied_migrations.update(pending)

    @asynccontextmanager
    async def read_session(self):
        store = self._scope.resolve(bind=self)
        with orm.independent_transaction(store):
            async with self._read(store) as session:
                yield session

    @asynccontextmanager
    async def _read(self, store):
        active = self.owned_write_session()
        if active is not None:
            orm._bound.get()[1].check()
            yield active
            return
        access = store.access(True)
        async with store.readers, store.connection_engine(access) as db, AsyncSession(
            db, expire_on_commit=False, close_resets_only=False
        ) as session:
            await session.connection()
            yield session
            access.check()

    @asynccontextmanager
    async def write_session(self, *, label="write_session", budget_s=None, immediate=False):
        store = self._scope.resolve(bind=self)
        with orm.independent_transaction(store):
            async with self._write(store, label, budget_s, immediate) as session:
                yield session

    @asynccontextmanager
    async def _write(self, store, label, budget_s, immediate):
        import plugin_db_budget as budget

        active = self.owned_write_session()
        if active is not None:
            orm._bound.get()[1].check()
            async with active.begin_nested():
                yield active
            return
        access = store.access()
        if not access.writable:
            raise Unsupported("explicit writes require private write authority")
        access.immediate = immediate
        seconds = budget._WRITE_BUDGET_S if budget_s is None else budget_s
        async with store.connection_engine(access, read_only=False, label=label) as db:
            session = AsyncSession(db, expire_on_commit=False, close_resets_only=False)
            _guard_rows(session, access)
            anchor = self._scope.anchor(store, session)
            token = orm._bound.set((session, access))
            deadline = asyncio.timeout(None)
            lease = budget._SqliteDriverLease()
            timed_out = False
            finished = False
            rollback = True
            pending = None

            async def interrupt():
                nonlocal timed_out, pending
                await asyncio.sleep(seconds)
                timed_out = True
                if lease.connection is not None:
                    pending = await budget._run_driver_op("interrupt", budget._interrupt_driver(lease.connection))
                if not finished:
                    deadline.reschedule(asyncio.get_running_loop().time())

            watchdog = asyncio.create_task(interrupt(), name="sayu-database-deadline")
            try:
                async with deadline:
                    await budget._capture_sqlite_driver(session, lease)
                    yield session
                    access.check()
                    if deadline.expired():
                        raise TimeoutError
                    await session.commit()
                    rollback = False
            except BaseException as exc:
                # SQLite can return SQLITE_INTERRUPT before the watchdog gets
                # to reschedule the timeout. External cancellation stays intact.
                interrupted = isinstance(exc, OperationalError) and "interrupted" in str(exc).lower()
                if not timed_out or not (isinstance(exc, TimeoutError) or interrupted):
                    raise
                from gsuid_core.i18n import t

                message = t("log.database.write_timeout", budget=budget._budget_label(seconds), operation=label)
                raise budget.DatabaseWriteTimeout(message) from None
            finally:
                finished = True
                access.revoked = True
                orm._bound.reset(token)
                self.write_session_var.reset(anchor)
                # Once the interrupt has started, wait for its bounded result.
                # Cancelling that wait loses ownership of the driver's task.
                if not timed_out:
                    watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
                cleanup = _finish_write(session, rollback=rollback, pending=pending)
                if pending is not None and not pending.done():
                    budget._track_close(asyncio.create_task(cleanup, name="sayu-database-close"))
                else:
                    await budget._run_driver_op("close", cleanup)
