"""Owner-private access to declared credential cache tables."""

import sqlite3

from sqlalchemy import select
from port_errors import Unsupported


# Identifiers declared on the pinned GsUser model. A plugin can select the
# subset it stores in its cache, including a game absent from the built-in cache.
CACHE_ROLES = frozenset({"uid", "sr_uid", "bb_uid", "bbb_uid", "zzz_uid", "wd_uid", "mys_id"})
_METHODS = {"select_cache_cookie", "refresh_cache", "insert_cache_data"}
_MAINTENANCE = {"delete_all_cache", "delete_error_cache"}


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
    from plugin_account_models import GsUser
    from plugin_orm_accounts import guard_owner_rows
    from plugin_orm_cleanup import guard_references
    from plugin_orm_preferences import guard_physical_table

    user, fields = access.root.accounts[GsUser]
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
            'SELECT 1 FROM gsuser WHERE status = ? AND status COLLATE BINARY IS NOT ? LIMIT 1',
            ("limit30", "limit30"),
        ) as cur:
            if await cur.fetchone():
                raise Unsupported("account status comparison differs from the declared model")


def maintenance_permits(access, action, table, column, database, trigger):
    if not access.maintaining_cache or database != "main" or trigger:
        return False
    if access.cache_operation == "select_role_cookie":
        if (table or "").lower() == "gsuser":
            return action == sqlite3.SQLITE_READ
        return table == access.account[0] and action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT)
    if table == access.account[0]:
        return action == sqlite3.SQLITE_DELETE or (action == sqlite3.SQLITE_READ and column == "cookie")
    if (table or "").lower() != "gsuser":
        return False
    if access.cache_operation == "delete_error_cache":
        return action == sqlite3.SQLITE_READ
    return ((action == sqlite3.SQLITE_READ and column in {"id", "status"})
            or (action == sqlite3.SQLITE_UPDATE and column == "status"))


async def require_owner_cookie(owner, session, cookie, roles):
    from plugin_account_models import GsUser

    if (
        type(cookie) is not str
        or not cookie
        or not roles
        or not roles.keys() <= CACHE_ROLES
        or any(type(v) not in (str, int) or not str(v) for v in roles.values())
    ):
        raise Unsupported("credential cache requires an existing owner account")
    query = (
        select(GsUser.id)
        .where(
            GsUser.user_id.collate("BINARY") == owner.actor,
            GsUser.bot_id.collate("BINARY") == owner.adapter,
            GsUser.cookie.collate("BINARY") == cookie,
            *(
                getattr(GsUser, key).collate("BINARY") == value
                for key, value in roles.items()
            ),
        )
        .limit(1)
    )
    if await session.scalar(query) is None:
        raise Unsupported("credential cache requires an existing owner account")


async def verify_cookie(access, session, cookie, roles):
    # Only this fixed, parameterized ownership check can read GsUser in the
    # same SQLite transaction. The native cache method still sees one table.
    access.checking_cache_owner = True
    try:
        await require_owner_cookie(access.origin, session, cookie, roles)
    finally:
        access.checking_cache_owner = False


async def call_cache(access, function, model, session, values, args, kwargs):
    if access.cache_operation:
        from plugin_account_models import GsUser
        from plugin_orm_models import User

        if access.cache_operation != "select_role_cookie" and values["user"] is not GsUser:
            raise Unsupported("account cache maintenance requires the fixed private user model")
        access.maintaining_cache = True
        try:
            if access.cache_operation == "select_role_cookie":
                return await function(model, session, *args, **kwargs)
            if access.cache_operation == "delete_error_cache":
                # The public GsUser enumeration facade requires a profile-wide
                # administrator grant. Bind the two pinned model operations
                # directly to this already validated private transaction.
                class PrivateUserRows:
                    get_all_error_cookie = classmethod(User.get_all_error_cookie.__func__)

                    @staticmethod
                    async def get_all_user(without_error=True):
                        return await User.get_all_user.__func__.__wrapped__(GsUser, session, without_error)

                return await function(model, session, PrivateUserRows)
            return await function(model, session, GsUser)
        finally:
            access.maintaining_cache = False
    if function.__name__ == "insert_cache_data":
        await verify_cookie(access, session, values["cookie"], values.get("data", {}))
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
