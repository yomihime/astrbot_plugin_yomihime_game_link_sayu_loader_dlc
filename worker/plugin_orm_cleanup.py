"""Execute a mapped plugin model's owner-filtered DELETE without general DML."""

from dataclasses import dataclass
from inspect import signature
from itertools import permutations
import sqlite3

from sqlalchemy import String, and_, bindparam, delete
from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.sql.dml import Delete
from sqlmodel.sql.sqltypes import AutoString

from plugin_orm_accounts import account_columns
from plugin_orm_preferences import guard_physical_table
from port_errors import Unsupported


ERROR = "record cleanup requires a mapped DELETE for the current private owner"
KEYS = ("user_id", "bot_id", "uid")


def owned_columns(model, base):
    table = model.__table__
    if model.__bases__ != (base,) or not all(
        key in table.c
        and not table.c[key].nullable
        and isinstance(table.c[key].type, (String, AutoString))
        for key in KEYS
    ):
        return None
    return account_columns(table)


def declarations(model, base):
    table = model.__table__
    physical = owned_columns(model, base)
    if physical is None:
        return {}
    methods = {}
    for member in vars(model).values():
        if not isinstance(member, classmethod):
            continue
        function = getattr(member.__func__, "__wrapped__", None)
        if function is None or not hasattr(function, "__code__"):
            continue
        keys = tuple(signature(function).parameters)[2:]
        if set(keys) not in (set(KEYS), set(KEYS[:2])):
            continue
        statements = {}
        for order in permutations(keys):
            condition = and_(*(table.c[k] == bindparam(k) for k in order))
            sql = str(delete(table).where(condition).compile(dialect=dialect()))
            statements[sql] = order
        methods[function] = (physical, keys, statements)
    return methods


@dataclass
class Cleanup:
    physical: tuple
    keys: tuple
    statements: dict
    values: dict
    executing: bool = False
    used: bool = False
    ordinary: bool = False
    failed: bool = False
    authorizer: object = None

    def validate(self, statement, parameters, context, many):
        order = self.statements.get(statement)
        if (
            not self.executing
            or self.used
            or many
            or not context.isdelete
            or not order
            or parameters != tuple(self.values[key] for key in order)
        ):
            raise Unsupported(ERROR)
        self.used = True

    def permits(self, action, table, column, database, trigger):
        return (
            self.executing
            and self.used
            and not trigger
            and database == "main"
            and table == self.physical[0]
            and (
                action == sqlite3.SQLITE_DELETE
                or (action == sqlite3.SQLITE_READ and column in self.keys)
            )
        )


class DeleteSession:
    def __init__(self, session, access):
        self._session = session
        self._access = access

    def __getattr__(self, name):
        cleanup = self._access.cleanup
        self._access.check()
        if cleanup.executing or cleanup.used:
            cleanup.failed = True
            raise Unsupported(ERROR)
        cleanup.ordinary = True
        return getattr(self._session, name)

    async def execute(self, statement, *args, **kwargs):
        self._access.check()
        cleanup = self._access.cleanup
        if cleanup.used or cleanup.failed:
            cleanup.failed = True
            raise Unsupported(ERROR)
        if not isinstance(statement, Delete):
            cleanup.ordinary = True
            return await self._session.execute(statement, *args, **kwargs)
        if cleanup.ordinary or args or kwargs:
            cleanup.failed = True
            raise Unsupported(ERROR)

        def check_schema(conn):
            async def guard(driver):
                await driver.set_authorizer(None)
                try:
                    await guard_cleanup(driver, cleanup)
                finally:
                    await driver.set_authorizer(cleanup.authorizer)

            conn.connection.dbapi_connection.run_async(guard)

        try:
            connection = await self._session.connection()
            # Only a DELETE needs an atomic schema/ownership snapshot. Reads
            # that already worked keep their previous transaction semantics.
            await connection.exec_driver_sql("BEGIN")
            await connection.run_sync(check_schema)
            cleanup.executing = True
            result = await self._session.execute(statement)
            try:
                return Deleted(result.rowcount)
            finally:
                result.close()
        except BaseException:
            cleanup.failed = True
            raise
        finally:
            cleanup.executing = False


@dataclass(frozen=True)
class Deleted:
    rowcount: int


async def guard_cleanup(driver, cleanup):
    table, columns = cleanup.physical
    await guard_physical_table(driver, table, columns.keys(), column_types=columns)
    async with driver.execute(
        "SELECT type,wr FROM pragma_table_list WHERE schema='main' AND name=?", (table,)
    ) as cursor:
        if await cursor.fetchall() != [("table", 0)]:
            raise Unsupported(ERROR)
    async with driver.execute(f'PRAGMA main.table_xinfo("{table}")') as cursor:
        required = {row[1] for row in await cursor.fetchall() if row[3]}
        if not set(KEYS) <= required:
            raise Unsupported(ERROR)
    await guard_references(driver, table)
    async with driver.execute(
        f'SELECT 1 FROM main."{table}" WHERE user_id COLLATE BINARY IS NOT ? '
        "OR bot_id COLLATE BINARY IS NOT ? LIMIT 1",
        (cleanup.values["user_id"], cleanup.values["bot_id"]),
    ) as cursor:
        if await cursor.fetchone():
            raise Unsupported(ERROR)
    if "uid" in cleanup.values:
        await guard_role_comparison(driver, table, cleanup.values["uid"])


async def guard_references(driver, table):
    async with driver.execute(
        """SELECT 1 FROM pragma_table_list t, pragma_foreign_key_list(t.name, 'main') fk
           WHERE t.schema='main' AND t.type='table' AND fk."table"=? COLLATE NOCASE LIMIT 1""",
        (table,),
    ) as cursor:
        if await cursor.fetchone():
            raise Unsupported("record cleanup cannot cascade to another table")


async def guard_role_comparison(driver, table, uid):
    # Native SQL uses the column's comparison rules. Refuse physical schemas
    # whose collation could include roles outside an exact identifier match.
    sql = f'SELECT 1 FROM main."{table}" WHERE uid = ? AND uid COLLATE BINARY IS NOT ? LIMIT 1'
    async with driver.execute(sql, (uid, uid)) as cursor:
        if await cursor.fetchone():
            raise Unsupported(ERROR)
