"""Bind the pinned CoreUser model to either a lifecycle or a private owner grant."""

import asyncio
from functools import wraps

import plugin_bindings
import plugin_orm
from plugin_account_models import CoreUser
from plugin_user_language import require_owner
from port_errors import Unsupported


def _directory():
    # The lifecycle database never includes the private files of other actors.
    # A private owner, even one with write access, cannot issue directory reads.
    grant = plugin_orm._boot.get()
    if grant is None or plugin_bindings._current.get() is not None:
        raise Unsupported("profile directory requires plugin lifecycle permissions")
    grant.require()


def _owner(user_id, bot_id, *, write=None):
    if plugin_bindings._current.get() is None:
        _directory()
        return None
    owner = require_owner(user_id, bot_id)
    if write and not owner.writable and (
        not owner.preferences or (write == "profile" and not owner.account_records)
        or bot_id != owner.adapter
    ):
        raise Unsupported("user profile update requires its private owner grant")
    return owner


def _guard_directory(method):
    @wraps(method)
    async def checked(cls, *args, **kwargs):
        _directory()
        return await method(cls, *args, **kwargs)

    return classmethod(checked)


def _guard_user(method, *, writable=False):
    @wraps(method)
    async def checked(cls, bot_id, user_id, group_id, user_name, user_icon):
        _owner(user_id, bot_id, write="profile" if writable else None)
        return await method(cls, bot_id, user_id, group_id, user_name, user_icon)

    return classmethod(checked)


def _install(model):
    # Retain SQLModel's class identity and the original session decorators.
    groups = model.get_group_ids_for_user.__func__
    names = model.get_names_by_ids.__func__
    language = model.get_user_lang.__func__
    change_language = model.set_user_lang.__func__

    @wraps(groups)
    async def scoped_groups(cls, user_id, bot_id="", cap=50):
        if not user_id or cap <= 0:
            return []
        owner = _owner(user_id, bot_id or None)
        return await groups(cls, user_id, owner.adapter if owner else bot_id, cap)

    @wraps(names)
    async def scoped_names(cls, user_ids, bot_id=None):
        ids = tuple(user_ids or ())
        if not ids:
            return {}
        owner = _owner(ids[0], bot_id or None)
        if owner:
            for user_id in ids[1:]:
                require_owner(user_id, bot_id or None)
        return await names(cls, ids, owner.adapter if owner else bot_id)

    @wraps(language)
    async def scoped_language(cls, user_id, bot_id=None):
        owner = _owner(user_id, bot_id)
        return await language(cls, user_id, owner.adapter if owner else bot_id)

    @plugin_orm.with_session
    async def language_write(cls, session, user_id, bot_id, language):
        return await change_language(cls, user_id, bot_id, language)

    @wraps(change_language)
    async def scoped_change(cls, user_id, bot_id, language):
        owner = _owner(user_id, bot_id, write="language")
        if owner and not owner.writable:
            return await language_write(cls, user_id, bot_id, language)
        return await change_language(cls, user_id, bot_id, language)

    # Grant only these two root functions, never the inherited generic update.
    writes = {
        model._insert_user_if_changed.__func__.__wrapped__: "profile",
        language_write.__wrapped__: "language",
    }

    model.get_group_ids_for_user = classmethod(scoped_groups)
    model.get_names_by_ids = classmethod(scoped_names)
    model.get_user_lang = classmethod(scoped_language)
    model.set_user_lang = classmethod(scoped_change)
    # Native unchanged-profile checks are read-only. Require write authority
    # when it enters the transactional recheck, including for direct calls.
    model.insert_user = _guard_user(model.insert_user.__func__)
    model._insert_user_if_changed = _guard_user(model._insert_user_if_changed.__func__, writable=True)
    for name in (
        "get_all_data", "get_all_user", "get_all_user_list", "get_distinct_user_count",
        "get_group_all_user", "get_group_all_user_count", "clean_repeat_user",
    ):
        setattr(model, name, _guard_directory(getattr(model, name).__func__))
    return writes


PROFILE_WRITES = _install(CoreUser)


async def flush_sender(owner, nickname):
    """Finish the direct sender update before the current private grant expires."""
    if (owner is not plugin_bindings._current.get() or not owner.active or not owner.private
            or owner.task is not asyncio.current_task() or owner.task.cancelling()
            or not owner.preferences or not owner.account_records):
        return
    try:
        # The SDK sends no avatar. Keep any stored icon and let the native
        # model apply its missing-icon default only for a new row.
        previous = await CoreUser.base_select_data(
            bot_id=owner.adapter, user_id=owner.actor, group_id=None,
        )
        if previous is None or previous.user_name != nickname:
            await CoreUser.insert_user(
                owner.adapter, owner.actor, None, nickname, previous.user_icon if previous else None,
            )
    except Exception:
        from gsuid_core.logger import logger

        # Native bookkeeping is best effort and never replays the command.
        logger.warning("Unable to update the current sender profile")
