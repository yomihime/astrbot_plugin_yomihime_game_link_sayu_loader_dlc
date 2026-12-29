"""Logical SQLite engines. Physical connections remain owned by PluginORM."""

import sqlite3
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import MethodType
from typing import ParamSpec, TypeVar
from uuid import uuid4

import plugin_orm as orm
from plugin_orm_sqlite import memory_uri
from port_errors import Unsupported
from sqlalchemy import MetaData, Table, exc
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool


class ManagedConnection:
    """Only forward SQL operations that stay on the authorized connection."""

    def __init__(self, engine, connection):
        self.engine, self.dialect = engine, engine.dialect
        self._connection = connection

    def __getattr__(self, name):
        if name in {"closed", "in_transaction", "in_nested_transaction", "close", "commit", "rollback",
                    "get_isolation_level", "execute", "exec_driver_sql", "scalar", "scalars",
                    "stream", "stream_scalars"}:
            return getattr(self._connection, name)
        raise AttributeError(name)

    async def get_raw_connection(self):
        raise Unsupported("raw database connections are unavailable")

    async def run_sync(self, fn, *args, **kwargs):
        # Arbitrary callbacks would receive SQLAlchemy's synchronous driver.
        if type(fn) is not MethodType or not (
            (fn.__func__ is Table.create and type(fn.__self__) is Table)
            or (fn.__func__ is MetaData.create_all and type(fn.__self__) is MetaData)
        ):
            raise Unsupported("only table declaration operations may run synchronously")
        return await self._connection.run_sync(fn, *args, **kwargs)


class ManagedEngine:
    """Keep the registered logical URL independent of the current owner."""

    name = "sqlite"
    driver = "aiosqlite"
    echo = False

    def __init__(self, scope, url, store=None):
        self.url = make_url(url)
        self.dialect = orm.SQLiteDialect_aiosqlite()
        self._scope = scope
        self._store = store
        self._release = None

    def _active(self):
        store = self._store
        if store is None or not store.live() or store.database.engine is not self:
            raise Unsupported("engine requires its active private database")
        return store

    @asynccontextmanager
    async def begin(self):
        async with self._active().begin() as connection:
            yield ManagedConnection(self, connection)

    @asynccontextmanager
    async def connect(self):
        async with self._active().connect() as connection:
            yield ManagedConnection(self, connection)

    async def dispose(self, close=True):
        # Registered stores use NullPool and dispose each operation themselves.
        # A test engine alone owns an open connection outside a transaction.
        if self not in self._scope.test_engines or self._store is not None or not close:
            raise Unsupported("only an unbound test engine can be disposed directly")
        self._scope.lifecycle()
        self._close()

    def _close(self):
        if self._release is not None:
            self._release()
            self._release = None


def _engine(scope, url, options):
    if not scope.primary.live():
        raise Unsupported("expired database registry")
    parsed = make_url(url)
    if (parsed.drivername != "sqlite+aiosqlite" or parsed.host or parsed.port
            or parsed.username or parsed.password or parsed.query):
        raise Unsupported("expected a logical SQLite URL")
    allowed = {"echo": False, "poolclass": NullPool, "connect_args": {"check_same_thread": False, "timeout": 5.0},
               "pool_recycle": scope.pool_recycle}
    if any(k not in allowed or v != allowed[k] for k, v in options.items()):
        raise Unsupported("custom connection options are unavailable")
    if parsed.database in (None, "", ":memory:"):
        scope.lifecycle()
        engine = ManagedEngine(scope, parsed)
        scope.test_engines.add(engine)
        return engine
    # Never resolve an unknown URL on disk. Even a valid path may name a
    # physical owner file instead of the published, logical database path.
    for bind in scope.api.iter_database_binds():
        if bind.initialized and bind.db_path == Path(parsed.database) and bind not in scope.overrides:
            return bind.engine
    raise Unsupported("expected a registered logical SQLite database")


@contextmanager
def override(bind, engine, db_type, db_path):
    """Use a real in-memory SQLite database confined to this startup task."""
    scope = bind._scope
    scope.lifecycle()
    if (bind.is_core or db_type.lower() != "sqlite" or bind in scope.overrides
            or scope.api.get_database_bind(bind.name) is not bind
            or not isinstance(engine, ManagedEngine) or engine not in scope.test_engines
            or engine._store is not None):
        raise Unsupported("expected an unused private test engine and a registered plugin binding")
    if db_path is not None:
        db_path = Path(db_path).absolute()
        scope.auxiliary(db_path)
        if db_path != bind.db_path:
            scope.api._validate_sqlite_path_exclusive(bind.name, db_path)
    previous = scope.stores.get(bind)
    if previous and previous.writer_task is not None:
        raise Unsupported("cannot override a database during a write")
    if engine._release is None:
        engine._binding = bind
        engine._key = uuid4()
        # Keep the shared memory database alive between scoped operations.
        # All SQL goes through PluginORM's authorized connections.
        anchor = sqlite3.connect(memory_uri(engine._key), uri=True)
        anchor.set_authorizer(lambda *_: sqlite3.SQLITE_DENY)
        engine._release = anchor.close
    elif engine._binding is not bind:
        raise Unsupported("an open test database belongs to another plugin binding")
    fields = ("_engine", "_async_maker", "_db_path", "_read_semaphore",
              "_created_tables", "_applied_migrations", "_initialized")
    original = {name: getattr(bind, name) for name in fields}
    store = orm.PluginORM(scope.primary.root, scope.primary.plugin, bind.write_gate)
    store.database, store.databases = bind, scope
    store.account_models = scope.primary.account_models
    store.migrations = bind.exec_list
    store.test_key, store.test_grant = engine._key, orm._boot.get()
    bind._engine, bind._async_maker, bind._db_path = engine, None, db_path
    bind._read_semaphore, bind._initialized = None, True
    bind._created_tables, bind._applied_migrations = set(), set()
    scope.overrides.add(bind)
    scope.stores[bind] = engine._store = store
    try:
        yield
    finally:
        store.retired = True
        engine._store = None
        scope.overrides.discard(bind)
        scope.stores.pop(bind, None)
        if scope.primary.live():
            if previous is not None:
                scope.stores[bind] = previous
            for name, value in original.items():
                setattr(bind, name, value)


def publish(scope, base):
    from gsuid_core.utils.plugins_config.gs_config import database_config
    from plugin_database import SessionFactory

    base.P, base.R = ParamSpec("P"), TypeVar("R")
    # Only expose non-secret settings from the private profile. The actual
    # backend is always SQLite, even when a plugin writes a different driver.
    for key in ("db_host", "db_port", "db_name", "db_driver", "db_pool_size", "db_pool_recycle",
                "sqlite_synchronous", "sqlite_cache_size"):
        setattr(base, key, database_config.get_config(key).data)
    scope.pool_recycle = base.db_pool_recycle
    base.db_echo = False
    base.db_type, base._db_type = "SQLite", "sqlite"
    base.server_engine = base.sqlite_semaphore = None
    base.sync_url, base.base_url = "sqlite:///", "sqlite+aiosqlite:///"
    base.db_url, base.finally_url = str(base.DB_PATH), base.core_db.dsn
    base.db_config = dict(pool_recycle=scope.pool_recycle, echo=False, poolclass=NullPool,
                          connect_args={"check_same_thread": False, "timeout": 5.0})
    base.is_registered_live_sqlite = base.is_live_sqlite
    base.is_registered_live_sqlite_sidecar = base.is_live_sqlite_sidecar
    base.OperationalError, base.NullPool, base.Engine, base.exc = OperationalError, NullPool, Engine, exc

    def create_engine(url, **kw):
        raise Unsupported("unmanaged synchronous connections are unavailable")

    def create_async_engine(url, **kw):
        return _engine(scope, url, kw)

    def async_sessionmaker(bind=None, *, class_=AsyncSession, autoflush=True, expire_on_commit=True,
                           info=None, **kw):
        if not isinstance(bind, ManagedEngine) or bind._scope is not scope or class_ is not AsyncSession:
            raise Unsupported("expected a scoped engine and the default async session")
        store = bind._active()
        return SessionFactory(store.database, autoflush=autoflush, expire_on_commit=expire_on_commit, info=info, **kw)

    base.create_engine, base.create_async_engine = create_engine, create_async_engine
    base.async_sessionmaker = scope.api.async_sessionmaker = async_sessionmaker
    scope.api.create_async_engine = create_async_engine
