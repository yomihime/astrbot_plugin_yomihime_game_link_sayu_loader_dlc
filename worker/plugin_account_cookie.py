"""Select a stored session in the active owner's account database."""

from collections import OrderedDict

from sqlalchemy import func, or_, select

from plugin_bindings import _current
from plugin_orm import _bound, with_bound_read_session, with_read_session, with_session
from plugin_orm_cache import RoleCacheCall, read_cache_source, require_owner_cookie
from port_errors import Unsupported


def _private_owner(model):
    from plugin_orm import _runtime
    from plugin_mys import _can_read_records

    owner = _current.get()
    if (
        model not in _runtime.credential_users
        or not owner
        or not owner.active
        or not owner.account_records
        or not _can_read_records(owner)
    ):
        raise Unsupported(
            "session selection requires the current private account owner"
        )
    return owner


def registered_cache(cache_model):
    from plugin_orm import _runtime

    return isinstance(cache_model, type) and cache_model in _runtime.credential_caches


async def get_random_cookie(cls, uid, cache_model=None, condition=None, game_name=None):
    _private_owner(cls)
    if condition is not None and type(condition) not in (dict, OrderedDict):
        raise TypeError("expected a condition mapping")
    # Freeze the selector before waiting for a connection or write lease.
    first = next(iter(condition.items()), None) if condition else None
    if registered_cache(cache_model):
        return await _cached_cookie(cache_model, cls, uid, game_name, first)
    return await _read_cookie(cls, uid, game_name, first, cache_model)


@with_bound_read_session
async def _read_cookie(user, session, uid, game_name, first, cache):
    return await _select_cookie(session, user, uid, game_name, first, cache, read_only=True)


@with_read_session
async def replacement_row(user, session, uid, game, first_id, cookie, row_id=None, *, return_first=False):
    """Resolve a selected cookie to the same owner's enrolled role and device."""
    from plugin_account_models import GsUser

    if user is not GsUser:
        raise Unsupported("replacement requires the registered service account model")
    owner = _private_owner(user)
    if (
        type(uid) not in (str, int)
        or type(cookie) is not str
        or not cookie
        or type(game) is not str
        or game not in ("gs", "sr")
        or type(first_id) is not int
        or (row_id is not None and type(row_id) is not int)
    ):
        raise Unsupported("expected a stored role and session identifier")
    role = getattr(user, user.get_gameid_name(game))
    owned_role = (
        user.user_id.collate("BINARY") == owner.actor,
        user.bot_id.collate("BINARY") == owner.adapter,
        role.collate("BINARY") == uid,
    )
    first = await session.scalar(select(user).where(*owned_role).limit(1))
    if first is None or first.id != first_id or not first.mys_id or not first.status:
        return None
    region_field = "region" if game == "gs" else f"{game}_region"
    region = getattr(user, region_field)
    query = select(user).where(
        *owned_role,
        user.cookie.collate("BINARY") == cookie,
        or_(user.status.is_(None), user.status == ""),
        user.mys_id.collate("BINARY") == first.mys_id,
        region.collate("BINARY") == getattr(first, region_field),
        *(
            getattr(user, key).collate("BINARY").is_(getattr(first, key))
            for key in ("device_id", "fp", "device_info")
        ),
    )
    if row_id is not None:
        query = query.where(user.id == row_id)
    selected = await session.scalar(query.limit(1))
    if selected is not None and return_first:
        return first
    return selected


async def mapped_role_row(user, target, game, stored):
    """Keep the index and credential in separately authorized owner reads."""
    from plugin_account_models import GsUID, GsUser

    owner = _private_owner(user)
    if user is not GsUser or await GsUID.get_main_uid(target, game) != stored.main_uid:
        return None
    row = await stored.select_row(user, stored.main_uid, game)
    if row is None or (row.user_id, row.bot_id) != (owner.actor, owner.adapter):
        return None
    # The table-specific grants cannot share a transaction. Check the role
    # on both sides of selection, before and after the authorized HTTP call.
    if await GsUID.get_main_uid(target, game) != stored.main_uid:
        return None
    return row


@with_session
async def _cached_cookie(cache, session, user, uid, game_name, first):
    return await _select_cookie(session, user, uid, game_name, first, cache)


async def _select_cookie(session, user, uid, game_name, first, cache, *, read_only=False):
    _, access = _bound.get()
    hooks = user not in access.root.default_cookie_users
    owner = _current.get()
    if type(uid) not in (int, str) or not str(uid).strip():
        raise ValueError("account queries require a role ID")
    if game_name is not None and type(game_name) is not str:
        raise ValueError("expected a game name")
    col_name = user.get_gameid_name(game_name)
    role = user.__table__.c[col_name]
    owned = (
        user.user_id.collate("BINARY") == owner.actor,
        user.bot_id.collate("BINARY") == owner.adapter,
    )
    matched = (*owned, role.collate("BINARY") == uid)
    row = (
        await session.execute(select(user.cookie, user.status).where(*matched).limit(1))
    ).first()
    if hooks:
        with read_cache_source(access, user):
            exists = await user.user_exists(uid, game_name)
            if row is None:
                return None
            if exists and await user.cookie_validate(uid, game_name):
                access.cookie_lookup = (col_name, uid)
                try:
                    selected = await user.get_user_cookie_by_uid(uid, game_name)
                finally:
                    access.cookie_lookup = None
                if selected is not None and not (type(selected) is str and selected == row.cookie):
                    await require_owner_cookie(owner, session, selected, {col_name: uid}, [user])
                return selected
    elif row is None:
        return None
    elif not row.status:
        return row.cookie

    if cache is not None:
        if read_only:
            raise Unsupported("session selection requires the registered credential cache methods")
        with RoleCacheCall(cache, col_name, uid, inserting=False).invoke(access):
            cached = await cache.select_cache_cookie(uid, game_name)
        if cached is not None:
            await require_owner_cookie(owner, session, cached, {col_name: uid}, [user])
            return cached

    if first is None and hooks:
        with read_cache_source(access, user):
            rows = await user.get_all_user()
            selected = next((r.cookie for r in rows if not r.status and r.cookie), None)
    else:
        selected = await session.scalar(candidate_query(user, owned, first))
    if selected is not None and cache is not None:
        await require_owner_cookie(owner, session, selected, {col_name: uid}, [user])
        with RoleCacheCall(cache, col_name, uid, inserting=True).invoke(access):
            await cache.insert_cache_data(selected, **{col_name: uid})
        await require_owner_cookie(owner, session, selected, {col_name: uid}, [user])
    return selected


def candidate_query(user, owned, first):
    query = select(user.cookie).where(*owned, user.cookie != "").limit(1)
    if first is None:
        return query.where(user.status.is_(None))
    if type(first) is not tuple or len(first) != 2:
        raise Unsupported("session selection requires one account condition")
    key, value = first
    if type(key) is not str or type(value) not in (str, bytes, int, float, bool, type(None)):
        raise Unsupported("session selection requires a scalar account condition")
    column = user.__table__.columns.get(key)
    if column is None:
        raise AttributeError(f"unknown account column {key!r}")
    return query.where(column == value, or_(user.status.is_(None), user.status == "")).order_by(func.random())
