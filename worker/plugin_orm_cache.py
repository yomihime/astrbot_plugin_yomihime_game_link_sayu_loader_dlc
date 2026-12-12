"""Owner-private access to declared credential cache tables."""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import insert, select
from port_errors import Unsupported


_METHODS = {"select_cache_cookie", "refresh_cache", "insert_cache_data"}
_MAINTENANCE = {"delete_all_cache", "delete_error_cache"}


def role_column(name):
    return isinstance(name, str) and (name in {"uid", "mys_id"} or name.endswith("_uid"))


@contextmanager
def read_cache_source(access, user):
    access.reading_cache_user = user
    try:
        yield
    finally:
        access.reading_cache_user = None


@dataclass(frozen=True)
class RoleCacheCall:
    model: type
    column: str
    uid: str | int
    inserting: bool

    @contextmanager
    def invoke(self, access):
        # Plugin overrides run without the selector's two-table SQL grant.
        access.cache_callback = self
        access.maintaining_cache = False
        try:
            yield
        finally:
            access.cache_callback = None
            access.maintaining_cache = True

    async def leaf(self, access, function, session, values):
        from plugin_orm_models import Cache

        lookup = function is Cache.select_cache_cookie.__func__.__wrapped__
        if lookup:
            game = values.get("game_name")
            if game is not None and type(game) is not str:
                raise Unsupported("credential cache lookup requires a game name")
            column = Cache.get_gameid_name.__func__(self.model, game)
            uid = values["uid"]
        elif self.inserting and function is Cache.insert_cache_data.__func__.__wrapped__:
            roles = values.get("data", {})
            if len(roles) != 1:
                raise Unsupported("session selection requires its enrolled role")
            column, uid = next(iter(roles.items()))
        else:
            raise Unsupported("operation is outside the current role cache callback")
        if (type(column) is not str or column != self.column
                or type(uid) not in (str, int) or str(uid) != str(self.uid)):
            raise Unsupported("session selection requires its enrolled role")
        table = self.model.__table__
        access.maintaining_cache = True
        try:
            if lookup:
                query = select(table.c.cookie).where(table.c[column].collate("BINARY") == uid)
                cookie = await session.scalar(query.limit(1))
                if cookie is None:
                    return None
            else:
                cookie = values["cookie"]
            await require_owner_cookie(access.origin, session, cookie, {column: uid}, [access.cache_user])
            if lookup:
                return cookie
            async with session.begin_nested():
                await session.execute(insert(table).values(cookie=cookie, **{column: uid}))
            # The pinned SQLite driver starts no outer write for the selector's
            # preceding SELECTs. Releasing this first write savepoint persists
            # the insert, even if the plugin subsequently raises. Our explicit
            # owner-check transaction contains only this validated cache write.
            access.check()
            await session.commit()
            return True
        finally:
            access.maintaining_cache = False


def standalone_sources(runtime, function, values):
    if function.__name__ == "insert_cache_data":
        roles = values.get("data", {}).keys()
    elif function.__name__ == "select_cache_cookie":
        game = values.get("game_name")
        if game is not None and type(game) is not str:
            return ()
        roles = {"uid" if not game or game == "gs" else f"{game}_uid"}
    else:
        return ()
    return tuple(
        model for model in runtime.credential_users
        if roles and roles <= runtime.accounts[model][1].keys()
    )


async def guard_sources(driver, access):
    from plugin_orm_preferences import guard_physical_table

    for model in access.cache_sources:
        table, columns = access.root.accounts[model]
        await guard_physical_table(driver, table, columns.keys(), column_types=columns)


def check_cache_call(runtime, model, function):
    from plugin_account_cookie import _cached_cookie
    from plugin_orm_models import Cache

    if model not in runtime.credential_caches:
        raise Unsupported("credential cache requires a registered private table")
    if function is _cached_cookie.__wrapped__:
        return "select_role_cookie"
    name = getattr(function, "__name__", None)
    if (
        name not in _METHODS | _MAINTENANCE
        or getattr(Cache, name).__func__.__wrapped__ is not function
    ):
        raise Unsupported("credential cache operation requires a separate grant")
    return name if name in _MAINTENANCE else None


async def guard_maintenance(driver, access):
    from plugin_orm_accounts import guard_owner_rows
    from plugin_orm_cleanup import guard_references
    from plugin_orm_preferences import guard_physical_table

    user, fields = access.root.accounts[access.cache_user]
    cache, cache_fields = access.account
    for table, declared in ((user, fields), (cache, cache_fields)):
        await guard_physical_table(driver, table, declared.keys(), column_types=declared)
        await guard_references(driver, table)
    await guard_owner_rows(driver, user, [("user_id", access.origin.actor), ("bot_id", access.origin.adapter)])
    if access.cache_operation == "delete_all_cache":
        # An expression index could turn a status reset into ON CONFLICT
        # REPLACE. The pinned account definition declares no unique indexes.
        async with driver.execute("SELECT 1 FROM pragma_index_list(?) WHERE [unique] LIMIT 1", (user,)) as cur:
            if await cur.fetchone():
                raise Unsupported("account cache maintenance requires the declared user schema")
        async with driver.execute(
            f'SELECT 1 FROM "{user}" WHERE status = ? AND status COLLATE BINARY IS NOT ? LIMIT 1',
            ("limit30", "limit30"),
        ) as cur:
            if await cur.fetchone():
                raise Unsupported("account status comparison differs from the declared model")


def maintenance_permits(access, action, table, column, database, trigger):
    if database != "main" or trigger:
        return False
    source = access.root.accounts[access.cache_user][0]
    if access.reading_cache_user:
        return table == source and action == sqlite3.SQLITE_READ
    if not access.maintaining_cache:
        return False
    if access.cache_operation == "select_role_cookie":
        if table == source:
            return action == sqlite3.SQLITE_READ
        return table == access.account[0] and action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT)
    if table == access.account[0]:
        return action == sqlite3.SQLITE_DELETE or (action == sqlite3.SQLITE_READ and column == "cookie")
    if table != source:
        return False
    if access.cache_operation == "delete_error_cache":
        return False
    return ((action == sqlite3.SQLITE_READ and column in {"id", "status"})
            or (action == sqlite3.SQLITE_UPDATE and column == "status"))


async def require_owner_cookie(owner, session, cookie, roles, sources, *, access=None):
    if (
        type(cookie) is not str
        or not cookie
        or not roles
        or not all(role_column(name) for name in roles)
        or any(type(v) not in (str, int) or not str(v) for v in roles.values())
    ):
        raise Unsupported("credential cache requires an existing owner account")
    for model in sources:
        table = model.__table__
        cols = table.c
        if not all(name in cols for name in roles):
            continue
        query = select(cols.id).where(
            cols.user_id.collate("BINARY") == owner.actor,
            cols.bot_id.collate("BINARY") == owner.adapter,
            cols.cookie.collate("BINARY") == cookie,
            *(cols[name].collate("BINARY") == value for name, value in roles.items()),
        ).limit(1)
        if access is not None:
            access.checking_cache_owner = table.name.casefold()
        try:
            if await session.scalar(query) is not None:
                return
        finally:
            if access is not None:
                access.checking_cache_owner = None
    raise Unsupported("credential cache requires an existing owner account")


async def verify_cookie(access, session, cookie, roles):
    # A standalone Cache call supplies no User class. Confirm the exact role
    # and credential in one declared source belonging to this owner.
    await require_owner_cookie(
        access.origin, session, cookie, roles, access.cache_sources, access=access
    )


async def call_cache(access, function, model, session, values, args, kwargs):
    if access.cache_operation:
        user = access.cache_user
        if access.cache_operation == "delete_error_cache":
            with read_cache_source(access, user):
                errors = await error_cookies(user, session)

            class SelectedErrors:
                @staticmethod
                async def get_all_error_cookie():
                    return errors

            user = SelectedErrors
        access.maintaining_cache = True
        try:
            if access.cache_operation == "select_role_cookie":
                return await function(model, session, *args, **kwargs)
            return await function(model, session, user)
        finally:
            access.maintaining_cache = False
    if function.__name__ == "insert_cache_data":
        roles = values.get("data", {})
        if not roles.keys() <= access.account[1].keys():
            raise Unsupported("credential cache requires a declared role column")
        await verify_cookie(access, session, values["cookie"], roles)
    elif (
        type(values["uid"]) not in (str, int)
        or not str(values["uid"])
        or (
            values.get("game_name") is not None and type(values["game_name"]) is not str
        )
    ):
        raise Unsupported("credential cache lookup requires a scalar role identifier")
    result = await function(model, session, *args, **kwargs)
    if function.__name__ == "select_cache_cookie" and result is not None:
        column = model.get_gameid_name(values["game_name"])
        await verify_cookie(access, session, result, {column: values["uid"]})
    return result


async def error_cookies(user, session):
    from plugin_account_models import GsUser
    from plugin_orm_models import User

    if user is GsUser:
        # The public built-in enumeration facade has a separate admin grant.
        # Use the fixed private row query on this transaction.
        class PrivateUserRows:
            get_all_error_cookie = classmethod(User.get_all_error_cookie.__func__)

            @staticmethod
            async def get_all_user(without_error=True):
                return await User.get_all_user.__func__.__wrapped__(GsUser, session, without_error)

        user = PrivateUserRows
    errors = tuple(await user.get_all_error_cookie())
    if any(type(value) is not str for value in errors):
        raise Unsupported("credential cache cleanup requires a list of session strings")
    return errors
