"""Discover native model roles and migrate only the plugin's own SQLite files."""

import hashlib
import re
import sqlite3
import sys

from plugin_orm_accounts import account_columns, is_role_record
from plugin_orm_bind import uid_columns
from plugin_orm_cleanup import declarations
from plugin_orm_preferences import preference_columns
from plugin_orm_records import declarations as record_declarations
from plugin_orm_touch import declarations as touch_declarations
from port_errors import Unsupported
from sqlalchemy.exc import DBAPIError
from sqlmodel import SQLModel

_COLUMN_OP = re.compile(
    r'ALTER\s+TABLE\s+"?(\w+)"?\s+(ADD|DROP)\s+COLUMN\s+"?(\w+)"?\b', re.I
)


def tables(orm):
    prefix = (orm.plugin + ".", "plugins." + orm.plugin + ".")
    models = sys.modules["gsuid_core.utils.database.models"]
    accounts = orm.account_models
    base_id = sys.modules["gsuid_core.utils.database.base_models"].BaseIDModel
    base_model = sys.modules["gsuid_core.utils.database.base_models"].BaseModel
    bind = sys.modules["gsuid_core.utils.database.base_models"].Bind
    user = sys.modules["gsuid_core.utils.database.base_models"].User
    cache = sys.modules["gsuid_core.utils.database.base_models"].Cache
    push = sys.modules["gsuid_core.utils.database.base_models"].Push
    independent = orm.database is not None and not orm.database.is_core
    bound_base = orm.database._cached_base_models.get(base_model) if independent else None
    tables = set(orm.database.metadata.tables.values()) if independent else {model.__table__ for model in (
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
        target = orm.databases.declared_bind(cls) or orm.databases.primary.database
        if target is not orm.database:
            continue
        if "__table__" in vars(cls) and table is not None:
            physical_name = table.name.casefold()
            if physical_name in mapped_names:
                ambiguous.add(physical_name)
            mapped_names.add(physical_name)
        if table is not None and (
            independent or cls in (accounts.GsUser, accounts.GsUID, accounts.GsCache, accounts.GsPush)
            or cls.__module__.startswith(prefix)
            or cls.__module__ in (orm.plugin, "plugins." + orm.plugin)
        ):
            # The shared BaseIDModel receives a new core bind on reload.
            # Pin the inherited bind on each concrete plugin model so
            # saved classes cannot follow it into a different generation.
            if (not independent and issubclass(cls, base_id)
                    and (cls.__module__.startswith(prefix)
                         or cls.__module__ in (orm.plugin, "plugins." + orm.plugin))
                    and "__db_bind__" not in vars(cls)):
                cls.__db_bind__ = orm.database
            tables.add(table)
            if issubclass(cls, push):
                push_models[cls] = table
            if issubclass(cls, cache):
                orm.cache_tables.add(table.name.casefold())
            parent = bound_base if bound_base and cls.__bases__ == (bound_base,) else base_model
            if is_role_record(cls, table, parent):
                orm.role_models.add(cls)
            else:
                if methods := declarations(cls, parent):
                    cleanups[cls] = methods
                if methods := record_declarations(cls, parent):
                    records[cls] = methods
            if issubclass(cls, (user, cache)) or cls is accounts.GsUID or cls in orm.role_models:
                orm.accounts[cls] = account_columns(table)
                orm.account_tables.add(table.name.casefold())
                if (cls.__bases__ == (user,) and
                        (operations := touch_declarations(cls, orm.accounts[cls]))):
                    touches[cls] = operations
            if issubclass(cls, bind):
                orm.bindings[cls] = uid_columns(table)
                orm.bind_tables.add(table.name.casefold())
            columns = preference_columns(cls, table, base_id)
            if columns:
                orm.preferences[cls] = (table.name, columns)
    reserved = orm.account_tables | orm.bind_tables | ambiguous | {
        models.Subscribe.__table__.name.casefold(), models.CoreUser.__table__.name.casefold()
    }
    if independent:
        # Raw SQL and session factories don't carry a model or operation.
        # Limit their ordinary write grant to known, unprivileged tables.
        restricted = reserved | orm.cache_tables | {
            "coregroup", "coretag", "sqlite_master", "_sayu_migrations",
            *(t.name.casefold() for t in push_models.values()),
            *(name.casefold() for name, _ in orm.preferences.values()),
            *(m.__table__.name.casefold() for m in cleanups.keys() | records.keys()),
        }
        orm.plugin_tables = frozenset(
            t.name.casefold() for t in tables if t.schema is None and t.name.casefold() not in restricted
        )
    orm.push_models = {
        model: account_columns(table) if (
            table.name.casefold() not in reserved and "bot_id" in table.c
            and not table.c.bot_id.nullable
            and any(key == "uid" or key.endswith("_uid") for key in table.c.keys())
        ) else None
        for model, table in push_models.items()
    }
    orm.credential_caches = {
        model
        for model, mapping in orm.accounts.items()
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
    orm.credential_users = {
        model for model, mapping in orm.accounts.items()
        if model in seen and mapping is not None and model.__bases__ == (user,)
        and mapping[0].casefold() not in ambiguous
        and {"id", "user_id", "bot_id", "cookie", "status"} <= mapping[1].keys()
        and getattr(model.get_gameid_name, "__func__", None) is user.get_gameid_name.__func__
    }
    orm.default_cookie_users = {
        model for model in orm.credential_users
        if model is accounts.GsUser or all(
            getattr(getattr(model, key), "__func__", None) is getattr(user, key).__func__
            for key in inputs
        )
    }
    orm.cleanups = {
        model: ops for model, ops in cleanups.items()
        if model.__table__.name.casefold() not in reserved
    }
    orm.touches = {model: f for model, f in touches.items()
                    if model.__table__.name.casefold() not in ambiguous}
    mapping = orm.derived_mapping
    if mapping is not None:
        orm.derived_model = mapping.resolve(orm.plugin, orm.accounts, user, ambiguous)
    orm.derived_operation = base_model.update_data_by_data.__func__.__wrapped__
    orm.update_by_fields = base_model.update_data_by_xx.__func__.__wrapped__
    orm.upsert_chunk = base_id._upsert_chunk.__func__.__wrapped__
    orm.enrollment_insert = base_model.insert_data.__func__.__wrapped__
    orm.records = {
        model: ops for model, ops in records.items()
        if model.__table__.name.casefold() not in reserved
    }
    return sorted(tables, key=lambda t: t.name)


async def migrate(orm, *, create=True, statements=None, cascade=True):
    access = orm.access()
    if not access.startup:
        raise Unsupported("schema migration requires plugin startup")
    orm.report = {
        "files": 0,
        "applied": 0,
        "already_applied": 0,
        "schema_present": 0,
        "reapplied": 0,
        "failed": 0,
    }
    paths = [access.path, *orm.owner_files()]
    independent = orm.database is not None and not orm.database.is_core
    metadata = orm.database.metadata if independent else SQLModel.metadata
    for path in paths:
        access.path = orm.path(path.name)
        counts = dict.fromkeys(("applied", "already_applied", "schema_present", "reapplied"), 0)
        try:
            async with orm.connection_engine(access) as db, db.begin() as conn:
                if create:
                    await conn.run_sync(lambda sync: metadata.create_all(sync, tables=orm.tables()))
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
                for statement in orm.migrations if statements is None else statements:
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
            orm.report["failed"] += 1
            raise
        for key, count in counts.items():
            orm.report[key] += count
        orm.report["files"] += 1
    if cascade and orm.databases is not None and not independent:
        await orm.databases.setup()
    return dict(orm.report)
