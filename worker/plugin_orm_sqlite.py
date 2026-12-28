"""SQLite connection, authorizer and transaction hooks for one ORM grant."""

import sqlite3
from contextlib import asynccontextmanager, closing

from plugin_orm_accounts import ACCOUNT_ERROR, guard_account, permits_account
from plugin_orm_bind import BIND_ERROR, guard_bind, permits_bind
from plugin_orm_cache import (
    guard_maintenance,
    guard_sources,
    maintenance_permits,
    role_column,
)
from plugin_orm_derived import preserve_enrollment_keys
from plugin_orm_preferences import OWNER_ERROR, guard_preferences, permits
from plugin_orm_receipts import scoped as issuance_scoped
from port_errors import Unsupported
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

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


def memory_uri(key):
    from uuid import UUID

    if type(key) is not UUID:
        raise Unsupported("expected a private SQLite memory identifier")
    return "file:sayu-" + key.hex + "?mode=memory&cache=shared"


def enable_wal(connection):
    """Set journal mode on new files and at migration, never on a reader."""
    with closing(connection.cursor()) as cursor:
        cursor.execute("PRAGMA journal_mode")
        if cursor.fetchone()[0].lower() != "wal":
            cursor.execute("PRAGMA journal_mode=WAL")
            if cursor.fetchone()[0].lower() != "wal":
                raise RuntimeError("sqlite journal_mode did not switch to wal")


def _authorizer(orm, access, rejected):
    # SQLite calls its authorizer on a driver thread. Capture the worker
    # invocation here, before crossing that boundary.
    protected = orm.derived_mapping if issuance_scoped() and not access.startup else None

    def authorize(action, first, second, database, trigger):
        # RELEASE can commit the first SQLite savepoint even without BEGIN.
        # Observe raw SQL as well as SQLAlchemy's transaction methods.
        if ((action == sqlite3.SQLITE_TRANSACTION and first == "COMMIT")
                or (action == sqlite3.SQLITE_SAVEPOINT and first == "RELEASE")):
            access.replayable = False
        if not access.live() and not (
            action == sqlite3.SQLITE_TRANSACTION and first == "ROLLBACK"
        ):
            rejected.append(action)
            return sqlite3.SQLITE_DENY
        if access.partition == "ai-identity":
            index = getattr(access, "episode_index", None)
            if index and index.permits(action, first, second, database, trigger):
                return sqlite3.SQLITE_OK
        allowed = action in _READ
        if action == sqlite3.SQLITE_FUNCTION:
            allowed = (second or "").lower() not in {
                "load_extension",
                "readfile",
                "writefile",
                "fts3_tokenizer",
            }
        elif action == sqlite3.SQLITE_PRAGMA:
            pragma = (first or "").lower()
            allowed = pragma in _INSPECTION or (
                second is None and pragma in {"query_only", "journal_mode", "busy_timeout"}
            )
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
                           and any(first == m.__tablename__ for m in orm.partition_models[access.partition]))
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
                and (first or "").casefold() in orm.cache_tables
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
                and (first or "").casefold() in orm.account_tables
            ):
                allowed = False
            elif access.binding:
                allowed = permits_bind(
                    access, action, first, second, database, trigger
                )
            elif (
                not access.startup
                and not access.origin.writable
                and (first or "").casefold() in orm.bind_tables
            ):
                allowed = False
            if action in _DML and access.plugin_tables is not None:
                allowed = (
                    allowed and database == "main" and not trigger
                    and (first or "").casefold() in access.plugin_tables
                )
        if not allowed:
            access.replayable = False
            rejected.append(action)
        return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

    return authorize


@asynccontextmanager
async def open_engine(orm, access):
    if access.root is not orm:
        raise Unsupported("database grant belongs to a different store")
    access.check()
    if access.writable and access.partition and access.partition.startswith("ai-"):
        from plugin_ai.store import upgrade_private_tables

        upgrade_private_tables(access)
    orm.opened = True
    # Schema changes and scoped row checks must share one transaction. For
    # ordinary owner writes, let SQLite start it at the first DML, as in
    # the pinned driver. A preceding read or savepoint need not start one.
    guarded = bool(access.preference or access.binding or access.account or access.cache)
    explicit_begin = access.immediate or guarded or (
        access.cleanup is None and access.record is None and access.writable
        and (access.startup or access.origin.account_records)
    )
    if orm.test_grant is not None:
        if not access.startup or access.origin is not orm.test_grant:
            raise Unsupported("test database requires an active startup grant")
        uri = memory_uri(orm.test_key)
    else:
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

    authorize = _authorizer(orm, access, rejected)

    @event.listens_for(db.sync_engine, "connect")
    def configure(connection, record):
        if access.startup and access.writable and not access.partition and orm.test_grant is None:
            enable_wal(connection)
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
                connection.run_async(lambda driver: preserve_enrollment_keys(driver, access.account[0], orm.derived_mapping))
        if not access.writable:
            # NullPool discards this connection. Never expose the setter to
            # plugin SQL, including in a private in-memory test binding.
            with closing(connection.cursor()) as cursor:
                cursor.execute("PRAGMA query_only=ON")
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
        access.replayable = False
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
