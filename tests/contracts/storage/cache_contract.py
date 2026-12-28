"""Compare the fixed account cache against real isolated SQLite databases."""

import argparse
import asyncio
from collections import OrderedDict
from contextlib import nullcontext
from contextvars import copy_context
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

import build_local  # noqa: E402
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


async def check_replacement_row(users, scope, uid):
    from plugin_account_cookie import replacement_row

    first = await users.select_data_by_uid(uid, "gs")
    candidate = await replacement_row(users, uid, "gs", first.id, "fixture-secondary")
    assert candidate is not None and candidate.id != first.id

    async def pinned(*, return_first=False):
        return await replacement_row(
            users, uid, "gs", first.id, candidate.cookie, candidate.id, return_first=return_first
        )

    for field, changed in (
        ("mys_id", "different-account"),
        ("region", "wrong-region"),
        ("device_id", "different-device"),
        ("fp", "different-fingerprint"),
        ("device_info", "different-profile"),
        ("uid", "different-role"),
        ("cookie", "different-session"),
        ("status", "expired"),
    ):
        old = getattr(candidate, field)
        assert (
            await users.update_data_by_xx({"id": candidate.id}, **{field: changed}) == 0
        )
        assert await pinned() is None
        assert await pinned(return_first=True) is None
        assert await users.update_data_by_xx({"id": candidate.id}, **{field: old}) == 0
    with scope("other", "fixture"):
        assert await pinned() is None
        assert await pinned(return_first=True) is None
    with scope("one", "other"):
        assert await pinned() is None
        assert await pinned(return_first=True) is None
    assert (await pinned()).id == candidate.id
    assert (await pinned(return_first=True)).id == first.id
    # A duplicate is no longer eligible when the original owner row recovers.
    assert await users.update_data_by_xx({"id": first.id}, status=None) == 0
    assert await users.get_random_cookie(uid, game_name="gs") == first.cookie
    assert await pinned() is None and await pinned(return_first=True) is None
    assert await users.update_data_by_xx({"id": first.id}, status=first.status) == 0
    assert (await pinned()).id == candidate.id


async def plugin_account_source(mode, scope, reopen):
    from plugins.Fixture import GameCache, RoleCache, RoleUser

    uid = "fixture-game-role"
    primary, secondary = "fixture-game-first", "fixture-game-second"
    with scope():
        if not reopen:
            for cookie in (primary, secondary):
                await RoleUser.full_insert_data(
                    user_id="one", bot_id="fixture", game_uid=uid, region="local", cookie=cookie
                )
            assert await RoleUser.get_random_cookie(uid, GameCache, game_name="game") == primary
            ordered = OrderedDict([("region", "local"), ("ignored", "unused")])
            assert await RoleUser.get_random_cookie(uid, condition=ordered, game_name="game") == primary
            await RoleUser.mark_invalid(primary, "expired")
            assert await RoleUser.get_random_cookie(uid, condition=ordered, game_name="game") == secondary
            if mode == "loader":
                from port_errors import Unsupported

                class CustomOrder(OrderedDict):
                    def items(self):
                        raise AssertionError("untrusted selector executed")

                for bad, error in ((CustomOrder(ordered), TypeError), (OrderedDict(region=[]), Unsupported)):
                    try:
                        await RoleUser.get_random_cookie(uid, condition=bad, game_name="game")
                    except error:
                        pass
                    else:
                        raise AssertionError("invalid account selector was accepted")
            assert await RoleUser.get_random_cookie(uid, GameCache, {"region": "local"}, "game") == secondary
            await RoleUser.mark_invalid(secondary, "limit30")
        assert await GameCache.select_cache_cookie(uid, "game") == secondary
        assert await RoleUser.get_random_cookie(uid, GameCache, {"missing": "ignored"}, "game") == secondary
        if mode == "loader":
            from port_errors import Unsupported

            with scope("another", "fixture"):
                assert await RoleUser.get_random_cookie(uid, GameCache, game_name="game") is None
            try:
                await RoleCache.insert_cache_data(secondary, game_uid=uid)
            except Unsupported:
                pass
            else:
                raise AssertionError("a cache accepted an undeclared role")
        if reopen:
            assert await GameCache.delete_error_cache(user=RoleUser)
            assert await GameCache.select_cache_cookie(uid, "game") == secondary
            assert await GameCache.delete_all_cache(RoleUser)
            assert await GameCache.select_cache_cookie(uid, "game") is None
            assert await RoleUser.get_random_cookie(uid, game_name="game") == secondary
    return "cleared_and_limit_reset" if reopen else "cached_by_declared_role"


async def selection(mode, scope, reopen):
    from plugins.Fixture import RoleCache, RoleUser
    from gsuid_core.utils.api.mys_api import mys_api
    from gsuid_core.utils.database.models import GsCache, GsUser

    uid, other_uid = "101", "102"
    identifiers = {
        None: "none",
        "fixture-primary": "primary",
        "fixture-secondary": "secondary",
    }
    selected = GsUser.get_random_cookie
    report = {"plugin_account_source": await plugin_account_source(mode, scope, reopen)}
    report["plugin_session_policy"] = await plugin_session_policy(mode, scope, reopen)
    report["plugin_cache_policy"] = await plugin_cache_policy(mode, scope, reopen)
    with scope():
        if not reopen:
            for value in ("fixture-primary", "fixture-secondary"):
                await GsUser.full_insert_data(
                    user_id="one",
                    bot_id="fixture",
                    uid=uid,
                    mys_id="fixture-owner-account",
                    region="cn_gf01",
                    cookie=value,
                )
            report["valid_precedes_condition"] = identifiers[
                await selected(uid, GsCache, {"unknown": "x"})
            ]
            assert report["valid_precedes_condition"] == "primary"
            assert await selected(uid, RoleCache, {"region": []}) == "fixture-primary"
            assert await selected(uid, object(), {"region": []}) == "fixture-primary"
            assert await RoleCache.select_cache_cookie(uid, "gs") is None
            await GsUser.mark_invalid("fixture-primary", "expired")
            assert await GsCache.select_cache_cookie(uid, "gs") is None
            report["empty_condition"] = identifiers[await selected(uid)]
            report["public_api"] = identifiers[
                await mys_api.get_ck(uid, "RANDOM", "gs")
            ]
            report["owner_api"] = identifiers[await mys_api.get_ck(uid, "OWNER", "gs")]
            assert (
                report["empty_condition"],
                report["public_api"],
                report["owner_api"],
            ) == ("secondary", "secondary", "primary")
            if mode == "loader":
                await check_replacement_row(GsUser, scope, uid)
            try:
                await selected(uid, condition={"absent_field": "x"})
            except AttributeError:
                report["unknown_field"] = "AttributeError"
            else:
                raise AssertionError("invalid selection field succeeded")
            report["wrong_region"] = identifiers[
                await selected(uid, condition={"region": "missing"})
            ]
            assert report["wrong_region"] == "none"
            value = await selected(
                uid, GsCache, {"region": "cn_gf01", "unused": "ignored"}, "gs"
            )
            assert (
                value == "fixture-secondary"
                and await GsCache.select_cache_cookie(uid, "gs") == value
            )
            assert await RoleCache.select_cache_cookie(uid, "gs") is None
            assert await selected(uid, RoleCache, {"region": "cn_gf01"}, "gs") == value
            await GsUser.full_insert_data(
                user_id="one", bot_id="fixture", zzz_uid=other_uid,
                cookie="fixture-zenless", status="expired",
            )
            assert await RoleCache.insert_cache_data("fixture-zenless", zzz_uid=other_uid)
            await RoleUser.full_insert_data(
                user_id="one", bot_id="fixture", zzz_uid=other_uid,
                status="expired", cookie="fixture-unrelated-source",
            )
            if mode == "loader":
                from port_errors import Unsupported

                try:
                    await RoleUser.get_random_cookie(other_uid, RoleCache, game_name="zzz")
                except Unsupported:
                    pass
                else:
                    raise AssertionError("used a cached session from another account table")
            else:
                assert await RoleUser.get_random_cookie(other_uid, RoleCache, game_name="zzz") == "fixture-zenless"
            await GsUser.mark_invalid(value, "expired")
        report["cached_before_filter"] = identifiers[
            await selected(uid, GsCache, {"unknown": "ignored"}, "gs")
        ]
        assert report["cached_before_filter"] == "secondary"
        report["custom_cache"] = {
            "role_hit": identifiers[await selected(uid, RoleCache, {"region": []}, "gs")],
            "other_column": await RoleCache.select_cache_cookie(other_uid, "zzz") == "fixture-zenless",
        }
        assert report["custom_cache"] == {"role_hit": "secondary", "other_column": True}
        if mode == "loader":
            from port_errors import Unsupported

            for actor, adapter in (("other", "fixture"), ("one", "other")):
                with scope(actor, adapter):
                    assert await RoleCache.select_cache_cookie(uid, "gs") is None
                    try:
                        await RoleCache.insert_cache_data("fixture-secondary", uid=uid)
                    except Unsupported:
                        pass
                    else:
                        raise AssertionError("an unrelated owner cached a session")
            with scope(account=False):
                try:
                    await RoleCache.select_cache_cookie(uid, "gs")
                except Unsupported:
                    pass
                else:
                    raise AssertionError("a cache read lacked an account grant")
        if reopen:
            assert await RoleCache.refresh_cache(uid, "gs")
            assert await RoleCache.select_cache_cookie(uid, "gs") is None
            assert await RoleCache.select_cache_cookie(other_uid, "zzz") == "fixture-zenless"
            assert await GsCache.select_cache_cookie(uid, "gs") == "fixture-secondary"
            assert await RoleCache.delete_error_cache(GsUser)
            # The pinned User.get_all_error_cookie looks only through the
            # default get_all_user result, which excludes rows with a status.
            assert await RoleCache.select_cache_cookie(other_uid, "zzz") == "fixture-zenless"
            assert await RoleCache.delete_all_cache(GsUser)
            assert await RoleCache.select_cache_cookie(other_uid, "zzz") is None
            assert await GsCache.select_cache_cookie(uid, "gs") == "fixture-secondary"
        assert await selected(uid) is None
        if reopen:
            await GsUser.update_data_by_xx(
                {"cookie": "fixture-secondary"}, cookie="fixture-secondary-new"
            )
            if mode == "native":
                assert await selected(uid, GsCache) == "fixture-secondary"
                stale_result = "previous_session"
            else:
                from port_errors import Unsupported

                try:
                    await selected(uid, GsCache)
                except Unsupported:
                    stale_result = "denied"
                else:
                    raise AssertionError(
                        "returned a cache entry with no matching account"
                    )
            await GsCache.refresh_cache(uid)
            await GsUser.full_insert_data(
                user_id="one",
                bot_id="fixture",
                uid=other_uid,
                region="cn_gf01",
                cookie="fixture-other-role",
            )
            assert (
                await selected(uid, condition={"region": "cn_gf01"})
                == "fixture-other-role"
            )
            if mode == "loader":
                from port_errors import Unsupported

                try:
                    await selected(uid, GsCache, {"region": "cn_gf01"})
                except Unsupported:
                    assert await GsCache.select_cache_cookie(uid, "gs") is None
                    cross_role = "denied_empty_cache"
                else:
                    raise AssertionError("session cached for a role it does not own")
            else:
                assert (
                    await selected(uid, GsCache, {"region": "cn_gf01"})
                    == "fixture-other-role"
                )
                assert (
                    await GsCache.select_cache_cookie(uid, "gs") == "fixture-other-role"
                )
                cross_role = "saved_other_role_session"
            report["scope_differences"] = {
                "stale_entry": stale_result,
                "cross_role": cross_role,
            }
        if mode == "loader":
            with scope("other", "fixture"):
                assert await selected(uid, GsCache) is None
            with scope("one", "other"):
                assert await selected(uid) is None
            from port_errors import Unsupported

            for cache_model in (None, GsCache):
                try:
                    await asyncio.create_task(selected(uid, cache_model))
                except Unsupported:
                    pass
                else:
                    raise AssertionError("child task inherited session access")
    return report


async def plugin_cache_policy(mode, scope, reopen):
    from plugins.Fixture import session_cache as plugin

    user, cache = plugin.RoleUser, plugin.PolicyCache
    role, active = "cache-policy-role", "fixture-cache-active"
    read = ("read", role, "game")
    write = ("write", ("game_uid", role))
    async def selected():
        return await user.get_random_cookie(role, cache, {"region": "cache-policy"}, "game")

    observed = {}
    with scope():
        if not reopen:
            for cookie in ("fixture-cache-first", active):
                await user.full_insert_data(
                    user_id="one", bot_id="fixture", game_uid=role, region="cache-policy", cookie=cookie,
                )
            plugin.cache_calls.clear()
            assert await selected() == "fixture-cache-first" and not plugin.cache_calls
            await user.mark_invalid("fixture-cache-first", "expired")
            for policy in ("defer", "undecided", "store"):
                plugin.cache_policy = policy
                plugin.cache_calls.clear()
                if policy == "undecided":
                    try:
                        await selected()
                    except ValueError as exc:
                        assert str(exc) == "fixture cache undecided"
                    else:
                        raise AssertionError("cache hook error was lost")
                else:
                    assert await selected() == active
                observed[policy] = list(plugin.cache_calls)
                assert observed[policy] == ([read, write, ("duplicate",)] if policy == "store" else [read, write])
                assert await cache.select_cache_cookie(role, "game") == (active if policy == "store" else None)
            failed_role = "cache-policy-failure"
            for cookie, status in (("fixture-error-first", "expired"), ("fixture-error-second", None)):
                await user.full_insert_data(
                    user_id="one", bot_id="fixture", game_uid=failed_role, region="after-store",
                    cookie=cookie, status=status,
                )
            plugin.cache_policy = "after-store"
            try:
                await user.get_random_cookie(failed_role, cache, {"region": "after-store"}, "game")
            except LookupError as exc:
                assert str(exc) == "fixture write completed"
            else:
                raise AssertionError("a completed inner write masked the hook error")
            finally:
                plugin.cache_policy = "store"
        failed_value = await cache.select_cache_cookie("cache-policy-failure", "game")
        observed["after_store_failure"] = failed_value is not None
        assert failed_value == "fixture-error-second"
        plugin.cache_calls.clear()
        assert await selected() == active
        observed["hit"] = list(plugin.cache_calls)
        assert observed["hit"] == [read]
        if reopen and mode == "loader":
            from port_errors import Unsupported

            with scope("another", "fixture"):
                assert await user.get_random_cookie(role, cache, game_name="game") is None
            await user.update_data_by_xx({"cookie": active}, cookie="fixture-cache-rotated")
            plugin.cache_reads.clear()
            try:
                await selected()
            except Unsupported:
                assert not plugin.cache_reads
            else:
                raise AssertionError("callback received a cache row after credential rotation")
    return observed


async def scoped_cookie_lookup(mode, role, primary):
    from unittest.mock import patch
    from plugins.Fixture.session_cache import ReviewCache, ReviewUser, RoleUser

    key = dict(user_id="one", bot_id="fixture", game_uid=role)
    calls = []

    async def lookup(cls, uid, game_name=None):
        assert (uid, game_name) == (role, "game")
        if mode == "loader":
            from gsuid_core.utils.database.base_models import with_read_session
            from port_errors import Unsupported

            @with_read_session
            async def custom(model, session, **filters):
                raise AssertionError("an unrelated ORM callback was invoked")

            for attempt in (
                cls.select_rows(game_uid=uid),
                cls.select_rows(**{**key, "user_id": "other"}),
                cls.select_rows(**{**key, "bot_id": "other"}),
                cls.select_rows(**{**key, "game_uid": "other"}),
                cls.select_rows(**key, status=None),
                RoleUser.select_rows(**key),
                cls.update_data_by_data(key, {"status": "expired"}),
                custom(cls, **key),
                asyncio.create_task(cls.select_rows(**key)),
            ):
                try:
                    await attempt
                except Unsupported:
                    pass
                else:
                    raise AssertionError("cookie lookup exceeded the current owner and role")
        row = await cls.base_select_data(**key)
        calls.append(row.game_uid == uid)
        return row.cookie

    with patch.object(ReviewUser, "get_user_cookie_by_uid", classmethod(lookup)):
        for cache in (None, ReviewCache):
            assert await ReviewUser.get_random_cookie(role, cache, game_name="game") == primary
    assert calls == [True, True]
    if mode == "loader":
        from port_errors import Unsupported

        # The same selector is not a grant to read during another hook.
        with patch.object(ReviewUser, "cookie_validate", classmethod(lookup)):
            try:
                await ReviewUser.get_random_cookie(role, game_name="game")
            except Unsupported:
                pass
            else:
                raise AssertionError("bound lookup leaked into the validation hook")
    return len(calls)


async def plugin_session_policy(mode, scope, reopen):
    from plugins.Fixture.session_cache import ReviewCache, ReviewUser, cleanup_calls, selection_calls

    keep, drop = "fixture-policy-keep", "fixture-policy-drop"
    expected = [("errors", "ReviewUser"), ("rows", "ReviewUser", False)]
    observed = {}
    with scope():
        role = "review-priority"
        primary, last = "fixture-review-primary", "fixture-review-last"
        primary_calls = [("exists", role, "game"), ("valid", role, "game")]
        if not reopen:
            for cookie in (primary, "fixture-review-backup", last):
                await ReviewUser.full_insert_data(user_id="one", bot_id="fixture", game_uid=role, cookie=cookie)
            observed["scoped_lookup"] = await scoped_cookie_lookup(mode, role, primary)
            cleanup_calls.clear()
            selection_calls.clear()
            assert await ReviewUser.get_random_cookie(role, ReviewCache, game_name="game") == primary
            assert selection_calls == [*primary_calls, ("bound", role, "game")] and not cleanup_calls
            observed["bound"] = list(selection_calls)
            await ReviewUser.mark_invalid(primary, "expired")
            selection_calls.clear()
            assert await ReviewUser.get_random_cookie(role, condition={"cookie": last}, game_name="game") == last
            assert selection_calls == primary_calls and not cleanup_calls
            selection_calls.clear()
            assert await ReviewUser.get_random_cookie(role, game_name="game") == last
            assert selection_calls == primary_calls and cleanup_calls == [("rows", "ReviewUser", True)]
            cleanup_calls.clear()
            selection_calls.clear()
            assert await ReviewUser.get_random_cookie(role, ReviewCache, game_name="game") == last
            assert selection_calls == primary_calls and cleanup_calls == [("rows", "ReviewUser", True)]
            observed["cache_fill"] = [*selection_calls, *cleanup_calls]
        cleanup_calls.clear()
        selection_calls.clear()
        assert await ReviewUser.get_random_cookie(role, ReviewCache, game_name="game") == last
        assert selection_calls == primary_calls and not cleanup_calls
        observed["cache_hit"] = list(selection_calls)
        if not reopen:
            for role, cookie, status in (("review-one", keep, "undecided"), ("review-two", drop, "discard")):
                await ReviewUser.full_insert_data(
                    user_id="one", bot_id="fixture", game_uid=role, cookie=cookie, status=status,
                )
                assert await ReviewCache.insert_cache_data(cookie, game_uid=role)
            cleanup_calls.clear()
            try:
                await ReviewCache.delete_error_cache(ReviewUser)
            except ValueError as exc:
                assert str(exc) == "fixture policy undecided"
                observed["error"] = [type(exc).__name__, *cleanup_calls]
            else:
                raise AssertionError("cleanup ignored the policy error")
            assert cleanup_calls == expected
            assert await ReviewCache.select_cache_cookie("review-one", "game") == keep
            assert await ReviewCache.select_cache_cookie("review-two", "game") == drop
            await ReviewUser.mark_invalid(keep, "retain")
            cleanup_calls.clear()
            assert await ReviewCache.delete_error_cache(ReviewUser)
            assert cleanup_calls == expected
            observed["cleanup"] = list(cleanup_calls)
        assert await ReviewCache.select_cache_cookie("review-one", "game") == keep
        assert await ReviewCache.select_cache_cookie("review-two", "game") is None
        if mode == "loader":
            with scope("another", "fixture"):
                assert await ReviewUser.get_random_cookie(role, ReviewCache, game_name="game") is None
                assert await ReviewCache.select_cache_cookie("review-one", "game") is None
            assert await ReviewUser.get_random_cookie("never-enrolled", game_name="game") is None
    return observed


async def exercise(mode, archive, legacy, selection_phase=None):
    sys.addaudithook(offline)
    work = Path.cwd()
    source = work / "gsuid_core/plugins" if mode == "native" else work / "plugins"
    if selection_phase:
        fixture = build_local.ROOT / "tests/cache_fixture/Fixture"
        shutil.copytree(
            fixture, source / "Fixture", dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    if mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
        if selection_phase:
            from gsuid_core.gss import gss

            for entry in gss.load_plugin(source / "Fixture"):
                gss.cached_import(*entry)
        from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
        from gsuid_core.utils.database import startup

        await startup.create_core_tables()
        await ensure_legacy_mihoyo_tables()

        def scope(*args, **kwargs):
            return nullcontext()
    else:
        sys.path.insert(0, str(archive))
        from plugin_bindings import binding_scope
        from port_errors import Unsupported
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        data = work / "private"
        source.mkdir(exist_ok=True)
        install("Fixture", "gs", data, source_root=source)
        runtime = PluginRuntime(data)
        with management_scope(writable=True):
            if selection_phase:
                await runtime.start(source, "Fixture")
            else:
                runtime.install(source, "Fixture")
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        orm = runtime.orm

        def scope(actor="one", adapter="fixture", private=True, account=True):
            return binding_scope(actor, adapter, private, account_records=account)

    from gsuid_core.utils.database.models import GsCache, GsUser

    if selection_phase:
        try:
            return await selection(mode, scope, selection_phase == "reopen")
        finally:
            if mode == "loader":
                await runtime.stop()
            else:
                await base_models.engine.dispose()

    uid, sr = "100000007", "100000017"
    first, second = "synthetic-first", "synthetic-second"
    with scope():
        for value in (first, second):
            await GsUser.full_insert_data(
                user_id="one",
                bot_id="fixture",
                uid=uid,
                sr_uid=sr,
                cookie=value,
            )
        assert await GsCache.select_cache_cookie(uid, None) is None
        assert await GsCache.insert_cache_data(first, uid=uid)
        assert await GsCache.insert_cache_data(first, sr_uid=sr)
        assert await GsCache.select_cache_cookie(uid, "gs") == first
        assert await GsCache.select_cache_cookie(sr, "sr") == first
        assert await GsCache.refresh_cache(uid)
        assert await GsCache.select_cache_cookie(uid, "gs") is None
        assert await GsCache.select_cache_cookie(sr, "sr") == first

    result = {"matching_uid_sr_refresh": True}
    if mode == "native":
        from sqlalchemy import text

        async with base_models.engine.begin() as conn:
            await conn.execute(
                text("CREATE UNIQUE INDEX test_cache_sr ON gscache(sr_uid)")
            )
        db_path = None
    else:
        identity = hashlib.sha256(json.dumps(["fixture", "one"]).encode()).hexdigest()
        db_path = orm.root / (identity + ".sqlite3")
        with sqlite3.connect(db_path) as db:
            db.execute("CREATE UNIQUE INDEX test_cache_sr ON gscache(sr_uid)")

    from sqlalchemy.exc import IntegrityError

    with scope():
        try:
            await GsCache.insert_cache_data(second, sr_uid=sr)
        except IntegrityError:
            pass
        else:
            raise AssertionError("expected real uniqueness failure")
        assert await GsCache.select_cache_cookie(sr, "sr") == first
        assert await GsCache.insert_cache_data(second, uid=uid)
        assert await GsCache.select_cache_cookie(uid, None) == second
    result["constraint_rollback_and_reopen"] = True
    if mode == "native":
        async with base_models.engine.begin() as conn:
            await conn.execute(
                text("UPDATE gsuser SET status='invalid' WHERE cookie=:c"), {"c": first}
            )
        assert await GsCache.delete_error_cache(GsUser)
        # get_all_error_cookie calls get_all_user(without_error=True), whose
        # default query discards the error row before filtering for errors.
        assert await GsUser.get_all_error_cookie() == []
        assert await GsCache.select_cache_cookie(sr, "sr") == first
        assert await GsCache.select_cache_cookie(uid, None) == second
        async with base_models.engine.begin() as conn:
            await conn.execute(
                text("UPDATE gsuser SET status='limit30' WHERE cookie=:c"),
                {"c": second},
            )
        assert await GsCache.delete_all_cache(GsUser)
        assert await GsCache.select_cache_cookie(uid, None) is None
        async with base_models.engine.begin() as conn:
            statuses = dict(
                (await conn.execute(text("SELECT cookie,status FROM gsuser"))).all()
            )
        assert statuses == {first: "invalid", second: None}
        return {
            **result,
            "error_cleanup_returns_true_but_retains_invalid": True,
            "global_cleanup_clears_limit30": True,
        }

    async def denied(coro):
        try:
            await coro
        except Unsupported:
            return
        raise AssertionError("unexpected cache permission")

    from sqlalchemy import text

    with sqlite3.connect(db_path) as db:
        db.executemany(
            "UPDATE gsuser SET status=? WHERE cookie=?",
            [("invalid", first), ("limit30", second)],
        )
    for name, adapter in (("two", "fixture"), ("one", "other")):
        with scope(name, adapter):
            assert await GsCache.select_cache_cookie(uid, None) is None
            await denied(GsCache.insert_cache_data(second, uid=uid))
    for private, account in ((True, False), (False, True)):
        with scope(private=private, account=account):
            await denied(GsCache.select_cache_cookie(uid, None))
            await denied(GsCache.refresh_cache(uid))
    with scope():
        await denied(GsCache.insert_cache_data("unassociated", uid=uid))
        await denied(GsCache.insert_cache_data(first, uid="999"))
        await denied(GsCache.insert_cache_data(first, uid=uid, id=123))
        await denied(GsCache.full_insert_data(cookie=first, uid=uid))
        if legacy:
            await denied(GsCache.delete_error_cache(GsUser))
            await denied(GsCache.delete_all_cache(GsUser))
        else:
            assert await GsCache.delete_error_cache(GsUser)
            assert await GsCache.select_cache_cookie(uid, None) == second
            assert await GsCache.select_cache_cookie(sr, "sr") == first
            assert await GsCache.delete_all_cache(GsUser)
            assert await GsCache.select_cache_cookie(uid, None) is None
            assert await GsCache.select_cache_cookie(sr, "sr") is None
            # Recreate the two cache entries for the independent read-denial cases.
            assert await GsCache.insert_cache_data(second, uid=uid)
            assert await GsCache.insert_cache_data(first, sr_uid=sr)
        assert await GsCache.select_cache_cookie(uid, None) == second
        assert await GsCache.select_cache_cookie(sr, "sr") == first
        await denied(asyncio.create_task(GsCache.select_cache_cookie(uid, None)))

        # This private profile engine grants no raw account table access.
        async def raw():
            async with orm.connect() as conn:
                await conn.execute(text("SELECT cookie FROM gscache"))

        await denied(raw())
        from gsuid_core.utils.database.base_models import with_session

        @with_session
        async def insert_object(cls, session):
            session.add(GsCache(cookie="unassociated", uid=uid))

        await denied(insert_object(GsCache))
        expired = copy_context()
    with binding_scope("one", "fixture", True, writable=True):
        await denied(insert_object(None))
        await denied(GsCache.refresh_cache(uid))
    await denied(
        expired.run(asyncio.create_task, GsCache.select_cache_cookie(uid, None))
    )
    await denied(GsCache.select_cache_cookie(uid, None))
    with sqlite3.connect(db_path) as db:
        assert dict(db.execute("SELECT cookie,status FROM gsuser")) == {
            first: "invalid",
            second: "limit30" if legacy else None,
        }
        db.execute("INSERT INTO gscache(uid,cookie) VALUES(?,?)", ("999", first))
        db.execute(
            "UPDATE gsuser SET user_id=?, uid=? WHERE cookie=?", ("two", "998", second)
        )
        db.execute("INSERT INTO gscache(uid,cookie) VALUES(?,?)", ("998", second))
    with scope():
        await denied(GsCache.select_cache_cookie("998", None))
        await denied(GsCache.insert_cache_data(second, uid="998"))
        await denied(GsCache.select_cache_cookie("999", None))
        assert await GsCache.refresh_cache("999")
        assert await GsCache.select_cache_cookie("999", None) is None
    result["owner_adapter_account_and_maintenance_grants"] = True
    result["maintenance"] = "legacy_denial" if legacy else "owner_cache_cleared_and_limit_reset"
    result["denied_misfiled_account_and_orphan_read_owner_can_evict"] = True
    result["denied_constructor_stale_scope_and_foreign_task"] = True
    # Simulate an older existing owner file with user rows but no cache table.
    with sqlite3.connect(db_path) as db:
        db.execute("DROP TABLE gscache")
    with management_scope(writable=True):
        async with orm.startup():
            await orm.migrate()
    with scope():
        assert await GsCache.select_cache_cookie(uid, None) is None
        assert await GsCache.insert_cache_data(first, uid=uid)
        assert await GsCache.select_cache_cookie(uid, None) == first
    result["existing_owner_migrated_and_user_preserved"] = True
    with sqlite3.connect(db_path) as db:
        db.execute("ALTER TABLE gscache ADD COLUMN legacy TEXT")
    with scope():
        await denied(GsCache.select_cache_cookie(uid, None))
    result["unknown_existing_schema_fails_closed"] = True
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--child", choices=("native", "loader"))
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--expect-legacy", action="store_true", help="Require the old Loader maintenance refusal")
    parser.add_argument("--selection-only", action="store_true", help="compare session selection, cache and reopen")
    parser.add_argument("--selection-phase", choices=("write", "reopen"), help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    if opts.child:
        report = asyncio.run(exercise(opts.child, opts.worker, opts.expect_legacy, opts.selection_phase))
    else:
        reference = opts.reference.resolve()
        with tempfile.TemporaryDirectory() as dirname:
            temp = Path(dirname)
            sources = copy_reference(reference, temp / "native")
            (temp / "loader").mkdir()
            build_local.LOCAL = reference.parent
            spec = json.loads((build_local.ROOT / "profiles/lock.json").read_bytes())[
                "genshin"
            ]
            archive = opts.worker.resolve() if opts.worker else temp / "worker.pyz"
            if opts.worker is None:
                archive.write_bytes(build_local.worker_archive(spec, offline=True))
            report = {
                "reference_commit": REFERENCE_COMMIT,
                "reference_files": sources,
                "worker_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
            for mode, exe in (
                ("native", sys.executable),
                ("loader", opts.loader_python.resolve()),
            ):
                out = temp / (mode + ".json")
                command = [
                    str(exe),
                    "-IB",
                    "-X",
                    "utf8",
                    str(Path(__file__).resolve()),
                    "--child",
                    mode,
                    *(["--expect-legacy"] if opts.expect_legacy else []),
                    "--worker",
                    str(archive),
                    "--output",
                    str(out),
                ]
                if opts.selection_only:
                    phases = {}
                    for phase in ("write", "reopen"):
                        subprocess.run(
                            command + ["--selection-phase", phase],
                            cwd=temp / mode,
                            check=True,
                            timeout=120,
                        )
                        phases[phase] = json.loads(out.read_bytes())
                    report[mode] = phases
                else:
                    subprocess.run(command, cwd=temp / mode, check=True, timeout=120)
                    report[mode] = json.loads(out.read_bytes())
            if opts.selection_only:
                report["scope_differences"] = {
                    mode: report[mode]["reopen"].pop("scope_differences")
                    for mode in ("native", "loader")
                }
    opts.output.write_text(json.dumps(report, indent=2), encoding="utf8")
    if not opts.child and opts.selection_only:
        assert report["native"] == report["loader"], "session contract differs; see the saved comparison"


if __name__ == "__main__":
    main()
