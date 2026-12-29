"""Read a host-supplied profile inventory during one authorized status collection."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
import sqlite3

from port_errors import Unsupported
import plugin_bindings

_snapshot = ContextVar("status_inventory", default=None)


def active_snapshot():
    view = _snapshot.get()
    if view is not None:
        view.check()
    return view


class StatusInventory:
    """A single read-only database for mapped plugin models, never an owner file."""

    def __init__(self, runtime, lease):
        self.runtime = runtime
        self.lease = lease
        self.rows = {}
        self.models = set()
        self.live = True
        self.refused = False
        self.engine = None

    def check(self):
        if (
            not self.live or self.runtime.shutdown_event.is_set()
            or asyncio.current_task() is not self.lease.owner.task or self.lease.owner.task.cancelling()
            or self.runtime.status.retired or plugin_bindings._current.get() is not None
            or not self.runtime.enumeration.valid(self.lease)
        ):
            raise Unsupported("expired status inventory")

    def records(self, authority, table):
        self.check()
        if authority is not self.runtime.enumeration or table not in self.rows:
            self.refused = True
            raise Unsupported("table outside status inventory")
        return self.rows[table]

    def authorize(self, action, first, second, database, trigger):
        if action == sqlite3.SQLITE_TRANSACTION and first == "ROLLBACK":
            return sqlite3.SQLITE_OK
        if self.live and action in (
            sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_TRANSACTION,
            sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_RECURSIVE,
        ):
            return sqlite3.SQLITE_OK
        if self.live and action == sqlite3.SQLITE_FUNCTION and (second or "").lower() not in {
            "load_extension", "readfile", "writefile", "fts3_tokenizer",
        }:
            return sqlite3.SQLITE_OK
        self.refused = True
        return sqlite3.SQLITE_DENY

    async def prepare(self, tables):
        from sqlalchemy import event
        from sqlalchemy.schema import CreateTable
        from sqlalchemy.ext.asyncio import create_async_engine

        if not tables:
            return
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:", hide_parameters=True, connect_args={"cached_statements": 0},
        )
        async with self.engine.begin() as connection:
            for model, rows in tables.items():
                table = model.__table__
                await connection.execute(CreateTable(table))
                for row in rows:
                    await connection.execute(table.insert().values(**row))
                self.models.add(model)
            await connection.exec_driver_sql("PRAGMA query_only=ON")
            raw = await connection.get_raw_connection()
            await raw.driver_connection.set_authorizer(self.authorize)

        @event.listens_for(self.engine.sync_engine, "before_cursor_execute")
        def require_owner(*args):
            self.check()

    async def query(self, orm, model, function, args, kwargs):
        from sqlalchemy.ext.asyncio import AsyncSession

        self.check()
        if orm is not self.runtime.orm or model not in self.models:
            self.refused = True
            raise Unsupported("model outside status inventory")
        async with AsyncSession(self.engine, expire_on_commit=False, close_resets_only=False) as session:
            try:
                result = await function(model, session, *args, **kwargs)
                if session.new or session.dirty or session.deleted:
                    self.refused = True
                    raise Unsupported("status callbacks cannot mutate inventory")
                self.check()
                return result
            finally:
                if self.refused:
                    raise Unsupported("invalid status query")


@asynccontextmanager
async def status_inventory(runtime, models):
    """Snapshot exactly the granted models before withdrawing the administrator context."""
    from gsuid_core.utils.database.models import GsBind, GsUser
    from gsuid_core.utils.database.base_models import Bind, User

    if active_snapshot() is not None or runtime.shutdown_event.is_set():
        raise Unsupported("inactive or nested status collection")
    authority = runtime.enumeration
    view = StatusInventory(runtime, authority.require_delivery())
    tables = {}
    aliases = {GsBind: "bindings", GsUser: "users"}
    for model in models:
        if model in aliases:
            name = aliases[model]
            view.rows[name] = deepcopy(list(authority._authorized_records(name)))
            # Built-in User inherits SQL queries in addition to its enumeration
            # methods. Both must see the same granted snapshot, never an owner DB.
            if (model is GsUser and model is authority._user_model
                    and model in runtime.orm.accounts and issubclass(model, User)):
                tables[model] = view.rows[name]
        elif (
            model in runtime.orm.bindings or model in runtime.orm.accounts
        ) and issubclass(model, (Bind, User)):
            tables[model] = deepcopy(list(authority._authorized_records(model.__table__.name)))
        else:
            raise Unsupported("unregistered status model")
    try:
        await view.prepare(tables)
        token = _snapshot.set(view)
        owner = plugin_bindings._current.set(None)
        try:
            view.check()
            yield view
            view.check()
        finally:
            plugin_bindings._current.reset(owner)
            _snapshot.reset(token)
    finally:
        view.live = False
        view.rows.clear()
        if view.engine is not None:
            await view.engine.dispose()
