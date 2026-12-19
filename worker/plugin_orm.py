"""Profile-local SQLModel sessions. Owner data has a separate SQLite file per actor and adapter."""

import asyncio
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import hashlib
import inspect
from importlib import import_module
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from types import SimpleNamespace

from sqlalchemy import event
from sqlalchemy.dialects.sqlite.aiosqlite import SQLiteDialect_aiosqlite
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

from port_errors import Unsupported
import plugin_bindings
from plugin_orm_bind import BIND_ERROR, guard_bind, permits_bind, uid_columns
from plugin_orm_cache import (
    RoleCacheCall, call_cache, check_cache_call, guard_maintenance, guard_sources, maintenance_permits,
    role_column, standalone_sources,
)
from plugin_orm_cleanup import Cleanup, DeleteSession, declarations
from plugin_orm_derived import DerivedWrite, FieldMapping, preserve_enrollment_keys, watch_enrollment
from plugin_orm_receipts import pending as pending_receipt, scoped as issuance_scoped
from plugin_orm_records import RecordWrite, declarations as record_declarations
from plugin_orm_touch import AccountTouch, declarations as touch_declarations
from plugin_record_tasks import RecordOwner, record_owner
from plugin_orm_accounts import (
    ACCOUNT_ERROR,
    account_columns,
    guard_account,
    is_role_record,
    permits_account,
)
from plugin_orm_preferences import (
    OWNER_ERROR,
    guard_preferences,
    permits,
    preference_columns,
)
from service_settings import _grant

logger = SimpleNamespace(trace=logging.getLogger("sayu.orm").debug)
_runtime = None
_bound = ContextVar("plugin_orm_session", default=None)
_suspended = ContextVar("plugin_suspended_databases", default=())
_boot = ContextVar("plugin_orm_startup", default=None)
_COLUMN_OP = re.compile(
    r'ALTER\s+TABLE\s+"?(\w+)"?\s+(ADD|DROP)\s+COLUMN\s+"?(\w+)"?\b', re.I
)


@dataclass
class _StartupLease:
    parent: object
    task: asyncio.Task
    active: bool = True
    budgeted_write: bool = False

    @property
    def writable(self):
        return (
            self.active and self.parent.writable
            and (self.budgeted_write or not self.task.cancelling())
        )

    def require(self):
        if not self.writable or asyncio.current_task() is not self.task:
            raise Unsupported("database startup requires the current lifecycle task")


@contextmanager
def _startup_scope(parent, *, budgeted_write=False):
    lease = _StartupLease(parent, asyncio.current_task(), budgeted_write=budgeted_write)
    token = _boot.set(lease)
    try:
        yield lease
    finally:
        lease.active = False
        _boot.reset(token)


@dataclass
class Access:
    root: object
    path: Path
    writable: bool
    startup: bool
    origin: object
    task: object
    preference: tuple[str, frozenset[str]] | None = None
    binding: tuple[str, frozenset[str]] | None = None
    account: tuple[str, dict[str, str]] | None = None
    cache: bool = False
    checking_cache_owner: str | None = None
    cache_user: type | None = None
    cache_sources: tuple = ()
    cache_operation: str | None = None
    maintaining_cache: bool = False
    reading_cache_user: type | None = None
    cache_callback: RoleCacheCall | None = None
    role: str | None = None
    profile_write: str | None = None
    subscription: bool = False
    push_settings: bool = False
    write_caller: asyncio.Task | None = None
    revoked: bool = False
    cleanup: Cleanup | None = None
    record: RecordWrite | None = None
    touch: AccountTouch | None = None
    derived: DerivedWrite | None = None
    issuance: object | None = None
    nested_read: object | None = None
    immediate: bool = False
    partition: str | None = None

    def live(self):
        if self.revoked or not self.root.live():
            return False
        if self.write_caller is not None and self.write_caller.cancelling():
            return False
        if self.startup:
            return self.origin.writable and self.origin.task is self.task
        return self.origin.active and self.origin.task is self.task

    def check(self):
        if not self.live() or asyncio.current_task() is not self.task:
            raise Unsupported(
                "database access is owned by a different task or generation"
            )
        if self.startup:
            if _boot.get() is not self.origin or not self.origin.writable:
                raise Unsupported("database startup grant expired")
        elif self.partition == "messages" and self.origin is self.root.history.cache.batch:
            # The background writer owns only its already-admitted batch.
            if plugin_bindings._current.get() is not None:
                raise Unsupported("cache writer cannot borrow a delivery")
        elif (
            plugin_bindings._current.get() is not (
                self.origin.delivery if isinstance(self.origin, RecordOwner) else self.origin
            )
            or not self.origin.active
            or self.origin.task is not self.task
        ):
            raise Unsupported("database owner grant expired")


def _validate_values(owner, values):
    for key, expected in (("user_id", owner.actor), ("bot_id", owner.adapter)):
        if values.get(key) is not None and values[key] != expected:
            raise Unsupported("database operation is scoped to the current owner")


async def run_budgeted_write(access, run, operation, seconds):
    import plugin_db_budget as budget
    from gsuid_core.i18n import t
    from gsuid_core.logger import logger as core_logger

    driver = budget._SqliteDriverLease()
    caller = access.task
    access.write_caller = caller
    parent = access.origin

    def revoke():
        access.revoked = True
        if not access.startup:
            parent.task = caller
        elif access.origin is not parent:
            access.origin.active = False

    async def execute():
        # Hand the existing invocation to exactly one managed task while its
        # caller waits. Tasks spawned by plugin code inherit no task identity.
        if not access.live():
            raise Unsupported("database write grant expired")
        access.task = asyncio.current_task()
        if access.startup:
            # The write budget cancels this child during native completion
            # grace. Its caller's lifecycle lease remains the authority.
            with _startup_scope(parent, budgeted_write=True) as child:
                access.origin = child
                return await run(driver)
        parent.task = access.task
        return await run(driver)

    task = asyncio.create_task(execute(), name=f"db-write:{operation}")
    stopping = None

    def stop():
        nonlocal stopping
        if stopping is None:
            stopping = asyncio.create_task(budget._stop_write_task(task, driver))
            stopping.add_done_callback(budget._consume_task_exception)
        return asyncio.shield(stopping)

    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if task in done:
            return task.result()
        lingered = await stop()
        if task.done() and not task.cancelled():
            return task.result()
        message = t("log.database.write_timeout", budget=budget._budget_label(seconds), operation=operation)
        core_logger.error(message)
        if lingered:
            core_logger.error(t("log.database.write_timeout_linger", operation=operation))
        raise budget.DatabaseWriteTimeout(message)
    except asyncio.CancelledError:
        revoke()
        await stop()
        raise
    finally:
        revoke()


@contextmanager
def independent_transaction(runtime):
    """Suspend, never lend, a different database's owner-checked transaction."""
    previous = _bound.get()
    if runtime in _suspended.get():
        raise Unsupported("recursive cross-database write would reacquire the outer gate")
    if previous is None or previous[1].root is runtime:
        yield
        return
    access = previous[1]
    access.check()
    if not access.startup and not access.origin.writable:
        raise Unsupported("a scoped operation cannot grant another database access")
    token = _bound.set(None)
    stack = _suspended.set((*_suspended.get(), access.root))
    try:
        yield
    finally:
        _suspended.reset(stack)
        _bound.reset(token)


def session_decorator(function, read_only, budget_s=None, *, bind_reads=False, bind=None):
    signature = inspect.signature(function)

    @wraps(function)
    async def wrapper(self, *args, **kwargs):
        runtime = _runtime.databases.resolve(self, bind)
        with independent_transaction(runtime):
            return await invoke(runtime, self, *args, **kwargs)

    async def invoke(runtime, self, *args, **kwargs):
        from plugin_status_inventory import active_snapshot

        snapshot = active_snapshot()
        if snapshot is not None:
            return await snapshot.query(runtime, self, function, args, kwargs)
        bound = _bound.get()
        if bound is not None and bound[1].nested_read is function:
            # A pinned native selector delegates to a second decorated method
            # inside the budget task. Reuse its read-only, owner-checked session
            # without admitting the task to any other model or operation.
            session, previous = bound
            previous.check()
            if previous.writable or self is not runtime.index_model:
                raise Unsupported("invalid nested account selector")
            result = await function(self, session, *args, **kwargs)
            previous.check()
            return result
        if function is runtime.native_cookie_selector and self in runtime.credential_users:
            from plugin_account_cookie import get_random_cookie, registered_cache

            cache = signature.bind(self, None, *args, **kwargs).arguments.get("cache_model")
            if self in runtime.default_cookie_users or cache is None or registered_cache(cache):
                return await get_random_cookie(self, *args, **kwargs)
        values = None
        if (
            plugin_bindings._current.get() is not None
            and isinstance(self, type)
            and (self in runtime.role_models or self in runtime.cleanups or self in runtime.records
                 or self is runtime.derived_model or self in runtime.credential_caches)
        ):
            bound_args = signature.bind(self, None, *args, **kwargs)
            if function in runtime.records.get(self, {}):
                bound_args.apply_defaults()
            values = bound_args.arguments
        access = runtime.access(read_only, self, function, values)
        if not access.startup and not access.partition:
            if values is None:
                values = signature.bind(self, None, *args, **kwargs).arguments
            _validate_values(access.origin, values)
            for key, parameter in signature.parameters.items():
                if parameter.kind == parameter.VAR_KEYWORD:
                    _validate_values(access.origin, values.get(key, {}))
        if bound is not None:
            session, previous = bound
            previous.check()
            if previous.subscription or access.subscription:
                raise Unsupported("private subscription changes require their own transaction")
            if previous.derived is not None or access.derived is not None:
                raise Unsupported("derived field updates require their own transaction")
            if previous.touch is not None:
                raise Unsupported("account usage timestamps require their own transaction")
            if access.cache or previous.cache or previous.reading_cache_user is not None:
                callback = previous.cache_callback
                if callback and self is callback.model and access.origin is previous.origin:
                    return await callback.leaf(previous, function, session, values)
                if (read_only and access.origin is previous.origin and self is previous.reading_cache_user
                        and function in runtime.native_user_reads):
                    return await function(self, session, *args, **kwargs)
                raise Unsupported("credential cache requires its own owner transaction")
            if access.role is not None or previous.role is not None:
                raise Unsupported("role records require their own owner transaction")
            if previous.record is not None:
                previous.record.disabled = True
            if previous.cleanup is not None:
                if previous.cleanup.executing or previous.cleanup.used:
                    previous.cleanup.failed = True
                    raise Unsupported("record cleanup requires its own owner transaction")
                previous.cleanup.ordinary = True
            if read_only:
                return await function(self, session, *args, **kwargs)
            async with session.begin_nested():
                return await function(self, session, *args, **kwargs)
        async def run(driver):
            import plugin_db_budget

            # A role-cache selector can release its first SQLite savepoint
            # before the plugin callback returns. Keep the budget's driver
            # attached across the resulting transaction boundaries.
            bind = db.connect() if access.cache_operation == "select_role_cookie" else nullcontext(db)
            async with bind as connection, AsyncSession(
                connection, expire_on_commit=False, close_resets_only=False
            ) as session:
                # A joined read is a leaf as well: its model callback cannot
                # grant a nested gather or open a separate write transaction.
                bind_session = bind_reads or not read_only or isinstance(access.origin, RecordOwner)
                token = _bound.set((session, access)) if bind_session else None
                anchor = runtime.databases.anchor(runtime, session) if not read_only else None
                try:
                    inserted = None
                    if access.issuance and function is access.root.enrollment_insert:
                        inserted = watch_enrollment(session, self, access.root.derived_mapping, access.issuance)
                    if access.record is not None:
                        access.record.observe(session)
                    if not access.startup and not access.partition:

                        @event.listens_for(session.sync_session, "before_flush")
                        def validate_rows(sync_session, flush_context, instances):
                            for row in sync_session.new.union(sync_session.dirty):
                                _validate_values(access.origin, vars(row))

                    if driver is not None:
                        await plugin_db_budget._capture_sqlite_driver(session, driver)
                    if access.cache:
                        result = await call_cache(
                            access, function, self, session, values, args, kwargs
                        )
                    elif access.touch is not None:
                        result = await function(self, access.touch.session(session), *args, **kwargs)
                        access.check()
                        await access.touch.flush(session)
                    elif access.cleanup is not None:
                        result = await function(
                            self, DeleteSession(session, access), *args, **kwargs
                        )
                        if access.cleanup.failed:
                            raise Unsupported("record cleanup rejected an operation")
                    else:
                        result = await function(self, session, *args, **kwargs)
                    access.check()
                    if access.record is not None:
                        await access.record.flush(session)
                    await session.commit()
                    if inserted and len(inserted) == 1:
                        access.issuance.inserted_id = inserted[0]
                    return result
                finally:
                    if anchor is not None:
                        runtime.database.write_session_var.reset(anchor)
                    if token is not None:
                        _bound.reset(token)

        async with runtime.connection_engine(access, function, read_only=read_only) as db:
            if read_only:
                return await run(None)
            from plugin_db_budget import _WRITE_BUDGET_S

            seconds = _WRITE_BUDGET_S if budget_s is None else budget_s
            return await run_budgeted_write(access, run, function.__qualname__, seconds)

    return wrapper


def with_session(function):
    return session_decorator(function, False)


def with_bound_read_session(function):
    return session_decorator(function, True, bind_reads=True)


def with_session_budget(budget_s):
    def decorate(function):
        return session_decorator(function, False, budget_s)

    return decorate


def with_read_session(function):
    return session_decorator(function, True)


_READ = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_TRANSACTION,
    sqlite3.SQLITE_SAVEPOINT,
    sqlite3.SQLITE_RECURSIVE,
}
_DML = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
_SCHEMA = {
    sqlite3.SQLITE_ALTER_TABLE,
    sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_INDEX,
    sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_INDEX,
    sqlite3.SQLITE_REINDEX,
}
_INSPECTION = {
    "table_info",
    "table_xinfo",
    "index_list",
    "index_info",
    "index_xinfo",
    "foreign_key_list",
    "database_list",
    "read_uncommitted",
}


class PluginORM:
    def __init__(self, data, plugin, writer):
        self.root = Path(data).resolve() / "orm"
        self.plugin = plugin
        self.retired = False
        self.opened = False
        self.database = None
        self.databases = None
        self.migrations = []
        self.report = {}
        self.writer = writer
        self.readers = asyncio.Semaphore(24)
        self.writer_task = None
        self.preferences = {}
        self.profile_model = None
        self.profile_writes = {}
        self.subscription_model = None
        self.subscription_write = None
        self.push_models = {}
        self.bindings = {}
        self.bind_tables = set()
        self.accounts = {}
        self.account_tables = set()
        self.role_models = set()
        self.cleanups = {}
        self.records = {}
        self.touches = {}
        self.derived_model = None
        self.derived_operation = None
        self.enrollment_insert = None
        self.derived_mapping = None
        self.cache_tables = set()
        self.credential_caches = set()
        self.credential_users = set()
        self.default_cookie_users = set()
        self.native_cookie_selector = None
        self.native_user_reads = ()
        self.index_model = None
        self.index_reads = {}
        self.partition_models = {}

    def live(self):
        if self.retired:
            return False
        if self is _runtime:
            return True
        return self.databases is not None and self.databases.active(self)

    def path(self, name):
        path = self.root / name
        for candidate in (
            path,
            *(path.with_name(name + suffix) for suffix in ("-wal", "-shm", "-journal")),
        ):
            if candidate.resolve() != candidate or (
                candidate.exists()
                and (not candidate.is_file() or candidate.stat().st_nlink != 1)
            ):
                raise Unsupported(
                    "database must be a regular file in the private profile"
                )
        return path

    @asynccontextmanager
    async def startup(self):
        grant = _grant.get()
        if (
            not grant
            or not grant.writable
            or _boot.get() is not None
            or plugin_bindings._current.get() is not None
        ):
            raise Unsupported("ORM startup requires plugin lifecycle permissions")
        self.path("schema.sqlite3")
        self.root.mkdir(parents=True, exist_ok=True)
        with _startup_scope(grant) as boot:
            if self.databases is not None:
                self.databases.sqlite.startup()
            for partition in self.partition_models:
                self.publish_partition_schema(partition)
            yield self
            boot.require()
            await self.reconcile_owner_schemas()
            self.publish_empty_schema()
            if self.databases is not None:
                await self.databases.publish()

    @staticmethod
    def spawn_hook(invoke, callback):
        parent = _boot.get()
        if parent is None:
            return asyncio.create_task(invoke(callback))
        parent.require()

        async def run():
            with _startup_scope(parent) as grant:
                grant.require()
                return await invoke(callback)

        return asyncio.create_task(run())

    def partition_access(self, partition, owner, read_only):
        # The native API can aggregate multiple bot IDs. Its entire database
        # here belongs to one delivery partition, including the permission set.
        if partition == "console" and owner is not None:
            raise Unsupported("plugin console records require lifecycle management")
        if partition == "messages":
            key, grant = self.history.cache.authorize(read_only)
        elif owner is None:
            grant = _boot.get()
            if self.history.partition(allow_unbound=True) is not None or grant is None:
                raise Unsupported("statistics require a private owner or plugin startup")
            grant.require()
            key = None
        else:
            key = self.history.partition()
            if not owner.active or owner.task is not asyncio.current_task():
                raise Unsupported("statistics require the active private owner")
            if not read_only and not (owner.writable or owner.preferences):
                raise Unsupported("statistics write requires a private storage grant")
            grant = owner
        name = "lifecycle" if key is None else hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()
        path = self.path(f"{partition}-{name}.sqlite3")
        if partition == "messages" and read_only and owner is not None and path.exists():
            self.history.cache.watch(key)
        if not path.exists():
            template = self.path(f"{partition}-empty.sqlite3")
            if read_only:
                path = template
            else:
                self.clone_schema(template, path)
        return Access(self, path, not read_only, key is None, grant, asyncio.current_task(), partition=partition)

    def access(self, read_only=False, model=None, function=None, values=None):
        if not self.live():
            raise Unsupported("database generation has stopped")
        partition = next((name for name, models in self.partition_models.items()
                          if isinstance(model, type) and model in models), None)
        if partition is None and isinstance(model, type) and model.__module__ in (
            "gsuid_core.message_history.cache", "gsuid_core.utils.database.global_val_models",
            "gsuid_core.utils.database.auth_models",
        ):
            raise Unsupported("inactive partition model")
        bound = _bound.get()
        if bound is not None and (partition or bound[1].partition):
            previous = bound[1]
            previous.check()
            if partition != previous.partition or (not read_only and not previous.writable):
                raise Unsupported("history stores require independent transactions")
            # A budgeted upsert runs its chunks on the managed write task.
            return previous
        task = asyncio.current_task()
        owner = plugin_bindings._current.get()
        if partition:
            return self.partition_access(partition, owner, read_only)
        from plugin_orm_models import Cache

        cache = isinstance(model, type) and issubclass(model, Cache)
        if cache and (owner is None or not owner.account_records):
            raise Unsupported(ACCOUNT_ERROR)
        if owner is None:
            grant = _boot.get()
            if grant is None or not grant.writable:
                raise Unsupported("database requires a private owner or plugin startup")
            grant.require()
            return Access(
                self, self.path("schema.sqlite3"), not read_only, True, grant, task
            )
        if model is not None and getattr(model, "__tablename__", "").casefold() in {"coregroup", "coretag"}:
            raise Unsupported("profile directory requires plugin lifecycle permissions")
        borrowed = owner.task is not task
        touch = None
        derived = None
        changes = (values or {}).get("update_data")
        condition = (values or {}).get("select_data")
        issuance = pending_receipt() if model is not None and model is self.derived_model else None
        if (model is self.derived_model and model is not None and function is self.derived_operation
                and isinstance(changes, dict) and self.derived_mapping.value in changes):
            m = self.derived_mapping
            partition, value = m.partition
            ordinary = (not issuance_scoped() and not borrowed and owner.account_records
                        and type(condition) is dict and set(condition) == {m.user, m.adapter, m.role, partition}
                        and condition[m.user] == owner.actor and condition[m.adapter] == owner.adapter
                        and type(condition[m.role]) is str and bool(condition[m.role])
                        and type(condition[partition]) is int and condition[partition] == value
                        and type(changes) is dict and set(changes) == {m.value, m.device, partition}
                        and type(changes[partition]) is int and changes[partition] == value
                        and all(type(changes[k]) is str for k in (m.value, m.device)))
            if not ordinary:
                if not owner.account_records or owner.writable or read_only or _bound.get() is not None:
                    raise Unsupported(ACCOUNT_ERROR)
                derived = DerivedWrite(model, self.accounts[model], m, condition, changes)
        if borrowed:
            owner = record_owner(self, owner, task)
            if owner is None or cache or not isinstance(model, type) or _bound.get() is not None:
                raise Unsupported("database requires the active private owner task")
            if function not in self.records.get(model, {}):
                if model not in self.accounts:
                    raise Unsupported("joined task requires a mapped private record operation")
                if function in self.touches.get(model, ()) and not read_only:
                    touch = AccountTouch(model, self.accounts[model], owner)
                elif derived is None:
                    read_only = True
        if not owner.active or owner.task is not task:
            raise Unsupported("database requires the active private owner task")
        role = None
        cleanup = None
        record = None
        if (owner.account_records and not owner.writable and not read_only
                and _bound.get() is None and isinstance(model, type)):
            declaration = self.cleanups.get(model, {}).get(function)
            if (
                declaration and values
                and values.get("user_id") == owner.actor
                and values.get("bot_id") == owner.adapter
            ):
                physical, keys, statements = declaration
                if all(type(values.get(key)) is str and values[key] for key in keys):
                    cleanup = Cleanup(
                        physical, keys, statements, {key: values[key] for key in keys}
                    )
            record = RecordWrite.bind(
                model, self.records.get(model, {}).get(function), values, owner
            )
            if borrowed and record is None and touch is None and derived is None:
                raise Unsupported("joined write requires a scoped owner record")
        if isinstance(model, type) and model in self.role_models:
            role = (values or {}).get("uid")
            if (
                not owner.account_records
                or not values
                or values.get("user_id") != owner.actor
                or values.get("bot_id") != owner.adapter
                or type(role) is not str
                or not role
            ):
                raise Unsupported("role records require the current owner, adapter and role")
        cache_operation = check_cache_call(self, model, function) if cache else None
        cache_user = (values or {}).get("user") if cache_operation else None
        if cache_operation and cache_user not in self.credential_users:
            raise Unsupported("cache operation requires a registered private account source")
        cache_sources = standalone_sources(self, function, values or {}) if cache and not cache_operation else ()
        identity = json.dumps([owner.adapter, owner.actor], ensure_ascii=True).encode()
        path = self.path(hashlib.sha256(identity).hexdigest() + ".sqlite3")
        preference = None
        if (
            not owner.writable
            and owner.preferences
            and not read_only
            and isinstance(model, type)
        ):
            preference = self.preferences.get(model)
        binding = None
        account = None
        profile_write = None
        subscription = (
            model is self.subscription_model and function is not None
            and function is self.subscription_write and not owner.writable
        )
        if subscription:
            if not (owner.preferences and owner.account_records and owner.subscription_event):
                raise Unsupported("subscription configuration requires its private command")
            account = account_columns(model.__table__)
            if account is None:
                raise Unsupported(ACCOUNT_ERROR)
        # Push stores per-role preferences, not a destination or permission to
        # send. Only the private account command owns a subscription event.
        push_settings = not owner.writable and isinstance(model, type) and model in self.push_models
        if push_settings:
            account = self.push_models[model]
            if account is None:
                raise Unsupported("invalid private push settings model")
            if not read_only and not (owner.preferences and owner.account_records and owner.subscription_event):
                raise Unsupported("push settings require the private account command")
        if model is self.profile_model and not owner.writable and not read_only:
            profile_write = self.profile_writes.get(function)
            if profile_write:
                if not owner.preferences or (profile_write == "profile" and not owner.account_records):
                    raise Unsupported("user profile update requires its private owner grant")
                account = account_columns(model.__table__)
                if account is None:
                    raise Unsupported(ACCOUNT_ERROR)
        if cache or role is not None or (
            not owner.writable and isinstance(model, type) and model in self.accounts
        ):
            account = self.accounts.get(model)
            if not owner.account_records or account is None:
                raise Unsupported(ACCOUNT_ERROR)
        if borrowed and account is None and record is None:
            raise Unsupported("joined operation requires a scoped owner record")
        if not owner.writable and isinstance(model, type) and model in self.bindings:
            binding = self.bindings[model]
            if not owner.uid_read or binding is None:
                raise Unsupported(BIND_ERROR)
        write = not read_only and (
            owner.writable
            or preference is not None
            or account is not None
            or cleanup is not None
            or record is not None
            or (binding is not None and owner.uid_write)
        )
        if not path.exists():
            if derived is not None:
                raise Unsupported(ACCOUNT_ERROR)
            template = self.path("empty.sqlite3")
            if write:
                self.clone_schema(template, path)
            else:
                path = template
        return Access(
            self, path, write, False, owner, task, preference, binding, account, cache,
            role=role, cleanup=cleanup, record=record, touch=touch, derived=derived, issuance=issuance,
            profile_write=profile_write, subscription=subscription, push_settings=push_settings,
            cache_operation=cache_operation, cache_user=cache_user, cache_sources=cache_sources,
            nested_read=self.index_reads.get(function) if borrowed and model is self.index_model else None,
        )

    def owner_files(self):
        return sorted(self.root.glob("[0-9a-f]" * 64 + ".sqlite3"))

    async def reconcile_owner_schemas(self):
        from plugin_orm_schema import snapshot, reconcile

        access = self.access()
        if not access.startup:
            raise Unsupported("owner schema reconciliation requires plugin startup")
        owners = self.owner_files()
        if not owners:
            return
        models = {
            t.name.casefold(): {column.name.casefold() for column in t.columns}
            for t in self.tables()
        }
        async with self.connection_engine(access) as db, db.begin() as conn:
            schema = await conn.run_sync(lambda sync: snapshot(sync.exec_driver_sql, models))
        for path in owners:
            access.path = self.path(path.name)
            async with self.connection_engine(access) as db, db.begin() as conn:
                await conn.run_sync(lambda sync: reconcile(sync.exec_driver_sql, schema, models))

    def publish_partition_schema(self, partition):
        from sqlalchemy.schema import CreateIndex, CreateTable

        empty = self.path(f"{partition}-empty.sqlite3")
        fd, name = tempfile.mkstemp(dir=self.root)
        os.close(fd)
        try:
            dialect = SQLiteDialect_aiosqlite()
            with closing(sqlite3.connect(name)) as db, db:
                for model in sorted(self.partition_models[partition], key=lambda m: m.__tablename__):
                    table = model.__table__
                    db.execute(str(CreateTable(table).compile(dialect=dialect)))
                    for index in sorted(table.indexes, key=lambda i: i.name):
                        db.execute(str(CreateIndex(index).compile(dialect=dialect)))
            os.replace(name, empty)
        finally:
            Path(name).unlink(missing_ok=True)

    def publish_empty_schema(self):
        # Plugin startup may seed records in its own store. A new actor inherits
        # table definitions, indexes and migration IDs only.
        original = self.path("schema.sqlite3")
        empty = self.path("empty.sqlite3")
        fd, name = tempfile.mkstemp(dir=self.root)
        os.close(fd)
        try:
            with closing(
                sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)
            ) as src:
                with closing(sqlite3.connect(name)) as dst, dst:
                    schema = src.execute(
                        "SELECT sql FROM sqlite_master WHERE type IN ('table','index') "
                        "AND sql IS NOT NULL AND name NOT GLOB 'sqlite_*' ORDER BY type DESC, name"
                    )
                    for (ddl,) in schema:
                        dst.execute(ddl)
                    dst.executemany(
                        "INSERT INTO _sayu_migrations VALUES (?)",
                        src.execute("SELECT digest FROM _sayu_migrations"),
                    )
            os.replace(name, empty)
        finally:
            Path(name).unlink(missing_ok=True)

    @staticmethod
    def clone_schema(template, destination):
        # Only startup operates on the template. Never copy an actor's database.
        if not template.is_file():
            raise Unsupported("plugin database migration has not completed")
        fd, name = tempfile.mkstemp(dir=template.parent)
        os.close(fd)
        try:
            with closing(
                sqlite3.connect(template.as_uri() + "?mode=ro", uri=True)
            ) as source:
                with closing(sqlite3.connect(name)) as target:
                    source.backup(target)
            os.replace(name, destination)
        finally:
            Path(name).unlink(missing_ok=True)

    @asynccontextmanager
    async def connection_engine(self, access, function=None, *, read_only=None, label=None):
        if read_only is None:
            read_only = not access.writable
        if read_only:
            slots = self.readers if function is not None else nullcontext()
            async with slots, self.open_engine(access) as db:
                yield db
            return
        if asyncio.current_task() is self.writer_task or _bound.get() is not None:
            raise Unsupported("nested writes must use the current ORM session")
        if label is None:
            label = function.__qualname__ if function is not None else "engine.begin"
        module = function.__module__ if function is not None else "gsuid_core.engine"
        core = (self.database is None or self.database.is_core) and isinstance(module, str) and (
            module.startswith("gsuid_core.") or module in {"plugin_orm_models", "plugin_account_models"}
        )
        async with self.writer.hold(core=core, label=label):
            self.writer_task = asyncio.current_task()
            try:
                async with self.open_engine(access) as db:
                    yield db
            finally:
                self.writer_task = None

    @asynccontextmanager
    async def gated_write(self, label="sqlite_gated_write"):
        async with self.writer.hold(core=True, label=label):
            yield

    @asynccontextmanager
    async def open_engine(self, access):
        access.check()
        self.opened = True
        # Schema changes and scoped row checks must share one transaction. For
        # ordinary owner writes, let SQLite start it at the first DML, as in
        # the pinned driver. A preceding read or savepoint need not start one.
        guarded = bool(access.preference or access.binding or access.account or access.cache)
        explicit_begin = access.immediate or guarded or (
            access.cleanup is None and access.record is None and access.writable
            and (access.startup or access.origin.account_records)
        )
        uri = access.path.as_uri() + ("?mode=rwc" if access.writable else "?mode=ro")
        db = create_async_engine(
            "sqlite+aiosqlite:///" + uri + "&uri=true",
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={"cached_statements": 0},
        )
        rejected = []
        if access.startup:
            @event.listens_for(db.sync_engine, "handle_error")
            def check_authorization(context):
                # Native migrations recover from SQLAlchemy errors. A refused
                # operation is a host policy failure, never a duplicate column.
                if rejected:
                    raise Unsupported("SQL operation outside the plugin database grant")

        # SQLite calls its authorizer on a driver thread. Capture the worker
        # invocation here, before crossing that boundary.
        protected = self.derived_mapping if issuance_scoped() and not access.startup else None

        def authorize(action, first, second, database, trigger):
            if not access.live() and not (
                action == sqlite3.SQLITE_TRANSACTION and first == "ROLLBACK"
            ):
                rejected.append(action)
                return sqlite3.SQLITE_DENY
            allowed = action in _READ
            if action == sqlite3.SQLITE_FUNCTION:
                allowed = (second or "").lower() not in {
                    "load_extension",
                    "readfile",
                    "writefile",
                    "fts3_tokenizer",
                }
            elif action == sqlite3.SQLITE_PRAGMA:
                allowed = (first or "").lower() in _INSPECTION
            elif action in _DML:
                allowed = access.writable and (
                    access.startup or first not in {"_sayu_migrations", "sqlite_master"}
                )
            elif action in _SCHEMA:
                allowed = access.startup and access.writable and not access.partition
            if access.preference and (action in _DML or action == sqlite3.SQLITE_READ):
                allowed = permits(
                    access.preference, action, first, second, database, trigger
                )
            if action in _DML or action == sqlite3.SQLITE_READ:
                if access.partition:
                    allowed = (allowed and database == "main" and not trigger
                               and any(first == m.__tablename__ for m in self.partition_models[access.partition]))
                elif not access.startup and (first or "").casefold() in {"coregroup", "coretag"}:
                    allowed = False
                elif access.cache_operation:
                    allowed = maintenance_permits(access, action, first, second, database, trigger)
                elif access.derived is not None:
                    allowed = access.derived.permits(action, first, second, database, trigger)
                elif (protected and action == sqlite3.SQLITE_UPDATE
                      and (first or "").casefold() == protected.table.casefold() and second == protected.value):
                    allowed = False
                elif access.touch is not None:
                    allowed = access.touch.permits(action, first, second, database, trigger)
                elif access.record is not None and (action in _DML or access.record.flushing or access.record.borrowed):
                    allowed = access.record.permits(action, first, second, database, trigger)
                elif access.cleanup is not None and (access.cleanup.executing or access.cleanup.used):
                    allowed = access.cleanup.permits(action, first, second, database, trigger)
                elif access.cleanup is not None and action in _DML:
                    allowed = False
                elif access.checking_cache_owner:
                    allowed = (
                        action == sqlite3.SQLITE_READ
                        and database == "main"
                        and (first or "").casefold() == access.checking_cache_owner
                        and not trigger
                        and (second in {"id", "user_id", "bot_id", "cookie"} or role_column(second))
                    )
                elif (
                    not access.startup
                    and not access.cache
                    and (first or "").casefold() in self.cache_tables
                ):
                    allowed = False
                elif access.account:
                    allowed = permits_account(
                        access, action, first, second, database, trigger
                    )
                    if allowed and access.subscription and action == sqlite3.SQLITE_UPDATE:
                        allowed = second in {"msg_id", "bot_self_id", "extra_message", "extra_data"}
                    if allowed and access.profile_write and action in _DML:
                        fields = {"language"} if access.profile_write == "language" else {"user_name", "user_icon"}
                        allowed = (
                            action == sqlite3.SQLITE_INSERT and access.profile_write == "profile"
                        ) or (action == sqlite3.SQLITE_UPDATE and second in fields)
                elif (
                    not access.startup
                    and not access.origin.writable
                    and (first or "").casefold() in self.account_tables
                ):
                    allowed = False
                elif access.binding:
                    allowed = permits_bind(
                        access, action, first, second, database, trigger
                    )
                elif (
                    not access.startup
                    and not access.origin.writable
                    and (first or "").casefold() in self.bind_tables
                ):
                    allowed = False
            if not allowed:
                rejected.append(action)
            return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

        @event.listens_for(db.sync_engine, "connect")
        def configure(connection, record):
            if access.cleanup is not None:
                access.cleanup.authorizer = authorize
            if access.record is not None:
                access.record.authorizer = authorize
            if explicit_begin or not access.writable or access.cleanup is not None or access.record is not None:
                connection.isolation_level = None
            if access.preference:
                connection.run_async(lambda driver: guard_preferences(driver, access))
            if access.binding:
                connection.run_async(lambda driver: guard_bind(driver, access))
            if (access.account and access.role is None and access.touch is None
                    and access.derived is None and not access.profile_write and not access.subscription
                    and not access.push_settings):
                connection.run_async(lambda driver: guard_account(driver, access))
                if access.issuance and access.writable:
                    connection.run_async(lambda driver: preserve_enrollment_keys(driver, access.account[0], self.derived_mapping))
            connection.run_async(lambda driver: driver.set_authorizer(authorize))

        @event.listens_for(db.sync_engine, "begin")
        def begin(conn):
            # Native SQLite SELECTs see an intervening commit after their cursor
            # closes. Owner/role validation and writes need a single snapshot.
            if explicit_begin:
                conn.exec_driver_sql("BEGIN IMMEDIATE" if access.immediate else "BEGIN")
            if (access.role is not None or access.touch is not None or access.cache_operation
                    or access.cache_sources or access.derived or access.profile_write or access.subscription
                    or access.push_settings):
                # Validate legacy schema and row ownership against the snapshot used by
                # the actual role method. The trusted setup itself installs TEMP triggers.
                async def guard_transaction(driver):
                    await driver.set_authorizer(None)
                    try:
                        if access.cache_operation:
                            await guard_maintenance(driver, access)
                        elif access.cache_sources:
                            await guard_sources(driver, access)
                        elif access.derived is not None:
                            await access.derived.guard(driver)
                        elif access.touch is not None:
                            await access.touch.guard(driver)
                        else:
                            await guard_account(driver, access)
                    finally:
                        await driver.set_authorizer(authorize)

                conn.connection.dbapi_connection.run_async(guard_transaction)

        @event.listens_for(db.sync_engine, "before_cursor_execute")
        def current(conn, cursor, statement, parameters, context, executemany):
            access.check()
            if access.derived is not None and statement != "BEGIN":
                access.derived.statement(statement, parameters, context, executemany)
            if access.touch is not None and statement != "BEGIN":
                access.touch.statement(statement, parameters, context, executemany)
            if access.cleanup is not None and access.cleanup.executing:
                access.cleanup.validate(statement, parameters, context, executemany)
            if access.record is not None:
                access.record.statement(conn, statement, parameters, context, executemany)

        @event.listens_for(db.sync_engine, "commit")
        def before_commit(conn):
            access.check()
            if access.derived is not None:
                access.derived.finish()
            if access.record is not None:
                access.record.disabled = True

        if access.record is not None:
            @event.listens_for(db.sync_engine, "rollback")
            def after_rollback(conn):
                access.record.disabled = True

        try:
            yield db
        except DBAPIError as exc:
            if (access.account or access.record) and str(exc.orig) == ACCOUNT_ERROR:
                raise Unsupported(ACCOUNT_ERROR) from exc
            if access.binding and str(exc.orig) == BIND_ERROR:
                raise Unsupported(BIND_ERROR) from exc
            if access.preference and str(exc.orig) == OWNER_ERROR:
                raise Unsupported(OWNER_ERROR) from exc
            if rejected:
                raise Unsupported(
                    "SQL operation outside the plugin database grant"
                ) from exc
            raise
        finally:
            await db.dispose()

    @asynccontextmanager
    async def connect(self):
        # Direct plugin-engine calls are needed by startup schema inspections.
        access = self.access(True)
        async with self.connection_engine(access) as db, db.connect() as conn:
            yield conn

    @asynccontextmanager
    async def begin(self):
        access = self.access()
        async with self.connection_engine(access) as db, db.begin() as conn:
            yield conn

    def tables(self):
        prefix = (self.plugin + ".", "plugins." + self.plugin + ".")
        models = sys.modules["gsuid_core.utils.database.models"]
        accounts = self.account_models
        base_id = sys.modules["gsuid_core.utils.database.base_models"].BaseIDModel
        base_model = sys.modules["gsuid_core.utils.database.base_models"].BaseModel
        bind = sys.modules["gsuid_core.utils.database.base_models"].Bind
        user = sys.modules["gsuid_core.utils.database.base_models"].User
        cache = sys.modules["gsuid_core.utils.database.base_models"].Cache
        push = sys.modules["gsuid_core.utils.database.base_models"].Push
        independent = self.database is not None and not self.database.is_core
        tables = set(self.database.metadata.tables.values()) if independent else {model.__table__ for model in (
            models.Subscribe, models.CoreUser, accounts.GsPush, models.CoreGroup, models.CoreTag
        )}
        todo = list(SQLModel.__subclasses__())
        seen = set()
        mapped_names = set()
        ambiguous = set()
        cleanups = {}
        records = {}
        touches = {}
        push_models = {}
        while todo:
            cls = todo.pop()
            if cls in seen:
                continue
            seen.add(cls)
            todo.extend(cls.__subclasses__())
            table = getattr(cls, "__table__", None)
            if getattr(cls, "__db_bind__", self.database if not independent else None) is not self.database:
                continue
            if "__table__" in vars(cls) and table is not None:
                physical_name = table.name.casefold()
                if physical_name in mapped_names:
                    ambiguous.add(physical_name)
                mapped_names.add(physical_name)
            if table is not None and (
                independent or cls in (accounts.GsUser, accounts.GsUID, accounts.GsCache, accounts.GsPush)
                or cls.__module__.startswith(prefix)
                or cls.__module__ in (self.plugin, "plugins." + self.plugin)
            ):
                tables.add(table)
                if issubclass(cls, push):
                    push_models[cls] = table
                if issubclass(cls, cache):
                    self.cache_tables.add(table.name.casefold())
                if is_role_record(cls, table, base_model):
                    self.role_models.add(cls)
                else:
                    if methods := declarations(cls, base_model):
                        cleanups[cls] = methods
                    if methods := record_declarations(cls, base_model):
                        records[cls] = methods
                if issubclass(cls, (user, cache)) or cls is accounts.GsUID or cls in self.role_models:
                    self.accounts[cls] = account_columns(table)
                    self.account_tables.add(table.name.casefold())
                    if (cls.__bases__ == (user,) and
                            (operations := touch_declarations(cls, self.accounts[cls]))):
                        touches[cls] = operations
                if issubclass(cls, bind):
                    self.bindings[cls] = uid_columns(table)
                    self.bind_tables.add(table.name.casefold())
                columns = preference_columns(cls, table, base_id)
                if columns:
                    self.preferences[cls] = (table.name, columns)
        reserved = self.account_tables | self.bind_tables | ambiguous | {
            models.Subscribe.__table__.name.casefold(), models.CoreUser.__table__.name.casefold()
        }
        self.push_models = {
            model: account_columns(table) if (
                table.name.casefold() not in reserved and "bot_id" in table.c
                and not table.c.bot_id.nullable
                and any(key == "uid" or key.endswith("_uid") for key in table.c.keys())
            ) else None
            for model, table in push_models.items()
        }
        self.credential_caches = {
            model
            for model, mapping in self.accounts.items()
            if model in seen
            and mapping is not None
            and model.__bases__ == (cache,)
            and mapping[0].casefold() not in ambiguous
            and getattr(model.get_gameid_name, "__func__", None) is cache.get_gameid_name.__func__
        }
        # The shared selector implements these inherited User operations.
        # Plugin-defined implementations still run through their own methods.
        inputs = (
            "user_exists", "select_data_by_uid", "cookie_validate",
            "get_user_cookie_by_uid", "get_user_attr_by_uid", "get_all_user",
        )
        self.credential_users = {
            model for model, mapping in self.accounts.items()
            if model in seen and mapping is not None and model.__bases__ == (user,)
            and mapping[0].casefold() not in ambiguous
            and {"id", "user_id", "bot_id", "cookie", "status"} <= mapping[1].keys()
            and getattr(model.get_gameid_name, "__func__", None) is user.get_gameid_name.__func__
        }
        self.default_cookie_users = {
            model for model in self.credential_users
            if model is accounts.GsUser or all(
                getattr(getattr(model, key), "__func__", None) is getattr(user, key).__func__
                for key in inputs
            )
        }
        self.cleanups = {
            model: ops for model, ops in cleanups.items()
            if model.__table__.name.casefold() not in reserved
        }
        self.touches = {model: f for model, f in touches.items()
                        if model.__table__.name.casefold() not in ambiguous}
        from player_sources import ROLE_SESSION_WRITEBACK

        mapping = FieldMapping(**ROLE_SESSION_WRITEBACK)
        self.derived_mapping = mapping if self.plugin == mapping.plugin else None
        self.derived_model = mapping.resolve(self.plugin, self.accounts, user, ambiguous)
        self.derived_operation = base_model.update_data_by_data.__func__.__wrapped__
        self.enrollment_insert = base_model.insert_data.__func__.__wrapped__
        self.records = {
            model: ops for model, ops in records.items()
            if model.__table__.name.casefold() not in reserved
        }
        return sorted(tables, key=lambda t: t.name)

    async def migrate(self, *, create=True, statements=None, cascade=True):
        access = self.access()
        if not access.startup:
            raise Unsupported("schema migration requires plugin startup")
        self.report = {
            "files": 0,
            "applied": 0,
            "already_applied": 0,
            "schema_present": 0,
            "reapplied": 0,
            "failed": 0,
        }
        paths = [access.path, *self.owner_files()]
        independent = self.database is not None and not self.database.is_core
        metadata = self.database.metadata if independent else SQLModel.metadata
        for path in paths:
            access.path = self.path(path.name)
            counts = dict.fromkeys(("applied", "already_applied", "schema_present", "reapplied"), 0)
            try:
                async with self.connection_engine(access) as db, db.begin() as conn:
                    if create:
                        await conn.run_sync(lambda sync: metadata.create_all(sync, tables=self.tables()))
                    # create_all leaves existing account tables untouched. Make
                    # the new nullable role available before startup callbacks.
                    fields = await conn.exec_driver_sql("PRAGMA table_info(gsuser)")
                    columns = {row[1].lower() for row in fields}
                    if not independent and columns and "pp_uid" not in columns:
                        await conn.exec_driver_sql("ALTER TABLE gsuser ADD COLUMN pp_uid VARCHAR")
                    await conn.exec_driver_sql(
                        "CREATE TABLE IF NOT EXISTS _sayu_migrations (digest TEXT PRIMARY KEY)"
                    )
                    ledger = set(
                        (
                            await conn.exec_driver_sql(
                                "SELECT digest FROM _sayu_migrations"
                            )
                        ).scalars()
                    )
                    for statement in self.migrations if statements is None else statements:
                        digest = hashlib.sha256(statement.encode()).hexdigest()
                        recorded = digest in ledger
                        match = _COLUMN_OP.match(statement.strip())
                        already = False
                        if match:
                            name, operation, column = match.groups()
                            info = await conn.exec_driver_sql(
                                f'PRAGMA table_info("{name}")'
                            )
                            cols = {r[1].lower() for r in info}
                            already = bool(cols) and (
                                (column.lower() in cols) == (operation.upper() == "ADD")
                            )
                        if not already:
                            # exec_list runs in order on every start. One declaration
                            # can recreate a column needed only by the next declaration.
                            try:
                                await conn.exec_driver_sql(statement)
                            except DBAPIError as exc:
                                # SQLite reports repeated CREATE without IF NOT EXISTS
                                # as a statement error. Never absorb a permission, IO,
                                # constraint or syntax failure.
                                if not (
                                    recorded
                                    and getattr(exc.orig, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR
                                    and re.fullmatch(r"(?:table|index|view|trigger) .+ already exists", str(exc.orig), re.S)
                                ):
                                    raise
                                already = True
                        if recorded:
                            counts["already_applied" if already else "reapplied"] += 1
                        else:
                            counts["schema_present" if already else "applied"] += 1
                            await conn.exec_driver_sql(
                                "INSERT INTO _sayu_migrations VALUES (?)", (digest,)
                            )
                            ledger.add(digest)
            except BaseException:
                self.report["failed"] += 1
                raise
            for key, count in counts.items():
                self.report[key] += count
            self.report["files"] += 1
        if cascade and self.databases is not None and not independent:
            await self.databases.setup()
        return dict(self.report)


def install_orm(package, data_root, plugin):
    global _runtime
    import plugin_orm_models as native
    from plugin_account_models import CoreGroup, CoreTag, GsCache, GsPush, GsUser, GsUID
    from plugin_account_cookie import get_random_cookie
    from plugin_core_user import CoreUser, PROFILE_WRITES

    from plugin_account_models import Subscribe
    from plugin_subscribe import install_owner_guard

    install_owner_guard(Subscribe)

    database = sys.modules["gsuid_core.utils.database"]
    database.__path__.append(str(Path(__file__).parent / "plugin_db_ports"))
    gate = import_module("gsuid_core.utils.database.write_gate")
    _runtime = PluginORM(data_root, plugin, gate.sqlite_write_gate)
    _runtime.native_cookie_selector = native.User.get_random_cookie.__func__.__wrapped__
    _runtime.index_model = GsUID
    _runtime.subscription_model = Subscribe
    _runtime.profile_model = CoreUser
    _runtime.profile_writes = PROFILE_WRITES
    _runtime.index_reads = {
        method.__func__.__wrapped__: GsUID._get_main_uid.__func__.__wrapped__
        for method in (GsUID.get_main_uid, GsUID.uid_exist)
    }
    _runtime.native_user_reads = (
        native.User.get_all_user.__func__.__wrapped__, native.User.select_data_by_uid.__func__.__wrapped__,
    )
    base = package("gsuid_core.utils.database.base_models")
    for name in ("BaseIDModel", "BaseBotIDModel", "BaseModel", "Bind", "User", "Cache", "Push"):
        model = getattr(native, name)
        model.__module__ = base.__name__
        setattr(base, name, model)
    base.with_session = with_session
    base.with_read_session = with_read_session
    base.with_session_budget = with_session_budget
    base._UPSERT_CHUNK = native._UPSERT_CHUNK
    from plugin_db_budget import DatabaseWriteTimeout

    base.DatabaseWriteTimeout = DatabaseWriteTimeout
    base.sqlite_gated_write = _runtime.gated_write
    base.sqlite_write_gate = gate.sqlite_write_gate
    base.sqlite_read_semaphore = _runtime.readers
    base.WriteGateTimeout = gate.WriteGateTimeout
    base.engine = SimpleNamespace(
        begin=_runtime.begin, connect=_runtime.connect, dialect=SQLiteDialect_aiosqlite()
    )
    base.is_sqlite_backend = native.is_sqlite_backend
    base.escape_like = native.escape_like
    from plugin_database import DatabaseScope

    scope = _runtime.databases = DatabaseScope(database, base, _runtime)

    def reflect_schema(function):
        @wraps(function)
        async def inspect_engine(engine):
            tables = await function(engine)
            if any(engine is bind.engine for bind in scope.api.iter_database_binds()):
                tables.pop("_sayu_migrations", None)
            return tables

        return inspect_engine

    base.get_all_table_ddl = reflect_schema(native.get_all_table_ddl)
    base.get_simple_schema_info = reflect_schema(native.get_simple_schema_info)
    _runtime.databases.publish_api(package("gsuid_core.utils.database.startup"))
    models = sys.modules["gsuid_core.utils.database.models"]
    for model in (GsUser, GsUID, GsCache, GsPush, CoreGroup, CoreTag, Subscribe, CoreUser):
        model.__module__ = models.__name__
        setattr(models, model.__name__, model)
    GsUser.get_random_cookie = classmethod(get_random_cookie)
    _runtime.account_models = models
    return _runtime


def install_account_facade(package, orm):
    """Expose the pinned provider lookup without granting it control of the ORM."""
    helper = "gsuid_core.utils._mihoyo_compat"
    sys.modules.pop(helper, None)
    compat = import_module(helper)
    models = sys.modules["gsuid_core.utils.database.models"]
    legacy = package("gsuid_core.utils.database._legacy_mihoyo_models")
    names = ("GsBind", "GsCache", "GsPush", "GsUID", "GsUser")
    legacy.__all__ = list(names)
    for name in names:
        model = vars(models).pop(name)
        # Pickle resolves the declaring module, not the public lookup that
        # can change when an account provider becomes active.
        model.__module__ = legacy.__name__
        setattr(legacy, name, model)
    # Startup migrations and owner checks must always use our mapped tables.
    orm.account_models = legacy

    def resolve(name):
        if name not in names:
            raise AttributeError(f"module {models.__name__!r} has no attribute {name!r}")
        return compat.resolve_mihoyo_symbol(
            models.__name__, name, "core_mihoyo.api." + name, lambda: vars(legacy)[name]
        )

    async def ensure_tables():
        if compat.get_core_mihoyo_api() is not None:
            return
        owner = plugin_bindings._current.get()
        if (orm is not _runtime or orm.retired or owner is None or not owner.account_records
                or not owner.uid_read or not owner.active or owner.task is not asyncio.current_task()):
            raise Unsupported(ACCOUNT_ERROR)
        # Materialize the migrated template only for this adapter and actor.
        # No global "already created" flag may cross an owner boundary.
        access = orm.access(model=legacy.GsUser)
        access.check()
        if not access.writable or access.startup:
            raise Unsupported(ACCOUNT_ERROR)
        with closing(sqlite3.connect(access.path.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {row[0].lower() for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if any(vars(legacy)[name].__table__.name.lower() not in tables for name in names[1:]):
                raise Unsupported("private account schema has not been migrated")
        with plugin_bindings._transaction(
            legacy.GsBind, owner.actor, owner.adapter, write=True, account=True
        ) as db:
            db.execute("SELECT pp_uid, mys_id FROM bindings LIMIT 0")

    compat.ensure_legacy_mihoyo_tables = ensure_tables
    models.__getattr__ = resolve
