"""Access to a single mapped account table in the caller's private database."""

import re
import sqlite3

from sqlalchemy import String
from sqlalchemy.dialects.sqlite import dialect
from sqlmodel.sql.sqltypes import AutoString

from plugin_orm_preferences import guard_physical_table
from port_errors import Unsupported


ACCOUNT_ERROR = "account records require the matching private owner"


def is_role_record(model, table, base):
    """Recognize account-local role rows from ownership metadata, independently of game fields."""
    if model.__bases__ != (base,) or not {"id", "user_id", "bot_id", "uid"} <= set(
        table.c.keys()
    ):
        return False
    return all(
        isinstance(table.c[key].type, (String, AutoString))
        and not table.c[key].nullable
        for key in ("user_id", "bot_id", "uid")
    ) and any(
        not index.unique and tuple(index.columns.keys()) == ("uid",)
        for index in table.indexes
    )


def account_columns(table):
    fields = frozenset(table.c.keys())
    if (
        table.schema is not None
        or table.foreign_keys
        or not all(
            re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", n) for n in (table.name, *fields)
        )
        or tuple(table.primary_key.columns.keys()) != ("id",)
    ):
        return None
    sqlite = dialect()
    return table.name, {
        col.name: col.type.compile(dialect=sqlite).upper() for col in table.c
    }


async def guard_role_shape(driver, table, columns, *, indexed=True):
    # A role method can read its owner's other roles. Writes must preserve every other
    # role, including when SQLite resolves a conflict using REPLACE.
    if {"rowid", "oid", "_rowid_"} & {name.casefold() for name in columns}:
        raise Unsupported("role records require an unambiguous row identity")
    async with driver.execute(
        "SELECT type, wr FROM pragma_table_list WHERE schema='main' AND name=? COLLATE NOCASE",
        (table,),
    ) as cursor:
        if await cursor.fetchall() != [("table", 0)]:
            raise Unsupported("role records require an ordinary rowid table")
    async with driver.execute(f'PRAGMA main.table_xinfo("{table}")') as cursor:
        not_null = {row[1] for row in await cursor.fetchall() if row[3]}
        if not {"user_id", "bot_id", "uid"} <= not_null:
            raise Unsupported("role records require non-null ownership keys")
    async with driver.execute(
        "SELECT idx.[unique], idx.partial, "
        "(SELECT count(*)=1 AND min(name)='uid' FROM pragma_index_info(idx.name)) "
        "FROM pragma_index_list(?) AS idx",
        (table,),
    ) as cursor:
        indexes = await cursor.fetchall()
        if any(unique for unique, _, _ in indexes) or (indexed and (0, 0, 1) not in indexes):
            raise Unsupported("role records require an independent indexed role key")


async def guard_account(driver, access, *, indexed=True):
    table, columns = access.account
    await guard_physical_table(driver, table, columns.keys(), column_types=columns)
    if access.role is not None:
        await guard_role_shape(driver, table, columns, indexed=indexed)
    keys = [("user_id", access.origin.actor), ("bot_id", access.origin.adapter)]
    keys = [(key, value) for key, value in keys if key in columns]
    if not keys:
        # Alias tables have no sender fields. Their file is allocated per actor
        # and adapter by PluginORM.access().
        return
    await guard_owner_rows(driver, table, keys)
    if access.writable:
        for key, value in keys:
            await driver.create_function(f"_sayu_{key}", 0, lambda v=value: v)
        invalid = " OR ".join(
            f'NEW."{key}" COLLATE BINARY IS NOT _sayu_{key}()' for key, _ in keys
        )
        for op in ("INSERT", "UPDATE"):
            async with driver.execute(
                f'CREATE TEMP TRIGGER IF NOT EXISTS _sayu_account_{op} BEFORE {op} ON main."{table}" '
                f"WHEN {invalid} BEGIN SELECT RAISE(ABORT, '{ACCOUNT_ERROR}'); END"
            ):
                pass
        if access.role is not None:
            await driver.create_function("_sayu_role", 0, lambda: access.role)
            for op, sides in (
                ("INSERT", ("NEW",)),
                ("UPDATE", ("OLD", "NEW")),
                ("DELETE", ("OLD",)),
            ):
                invalid = " OR ".join(
                    f"{side}.uid COLLATE BINARY IS NOT _sayu_role()" for side in sides
                )
                if op == "INSERT":
                    # Guard explicit primary-key conflicts, including SQLite's implicit -1 sentinel.
                    invalid += (
                        f' OR EXISTS (SELECT 1 FROM "{table}" WHERE id=NEW.id '
                        "AND uid COLLATE BINARY IS NOT _sayu_role())"
                    )
                async with driver.execute(
                    f'CREATE TEMP TRIGGER IF NOT EXISTS _sayu_role_{op} BEFORE {op} ON main."{table}" '
                    f"WHEN {invalid} BEGIN SELECT RAISE(ABORT, '{ACCOUNT_ERROR}'); END"
                ):
                    pass


async def guard_owner_rows(driver, table, keys):
    mismatch = " OR ".join(f'"{key}" COLLATE BINARY IS NOT ?' for key, _ in keys)
    async with driver.execute(
        f'SELECT 1 FROM main."{table}" WHERE {mismatch} LIMIT 1',
        tuple(value for _, value in keys),
    ) as cursor:
        if await cursor.fetchone():
            raise Unsupported(ACCOUNT_ERROR)


def permits_account(access, action, table, column, database, trigger):
    name, fields = access.account
    if database != "main" or (table or "").casefold() != name.casefold():
        return False
    if action == sqlite3.SQLITE_READ:
        return not column or column in fields
    if not access.writable or trigger:
        return False
    if action == sqlite3.SQLITE_UPDATE:
        if access.role is not None and column in {"id", "uid", "user_id", "bot_id"}:
            return False
        return column != "id" and column in fields
    return action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE)
