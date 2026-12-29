"""Compare directory queries, profile flush and owner visibility for CoreUser."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from unittest import TestCase

from contracts.config.user_language_contract import run_case as compare_language
from contracts.support.runtime_fixture import installed_runtime, select_side
from contracts.support.worker_cases import denied


@asynccontextmanager
async def directory_store(side, worker, package, folder):
    work = select_side(side, worker)
    if side == "native":
        from gsuid_core.utils.database import base_models as db

        await db.init_database()
        try:
            from gsuid_core.utils.database.startup import create_core_tables

            await create_core_tables()
            yield None
        finally:
            await db.engine.dispose()
    else:
        async with installed_runtime(work, package, work / folder, source_root=work) as runtime:
            yield runtime


async def directory(phase):
    from gsuid_core.utils.database.models import CoreGroup, CoreUser

    if phase == 1:
        assert await CoreUser.get_all_user() == []
        assert await CoreUser.get_distinct_user_count() == 0
        for group in ("blue", "red", "empty"):
            assert await CoreGroup.insert_group("local", group) == 1
        for adapter, user, group, name in (
            ("local", "reader", "blue", "First"),
            ("local", "reader", "red", "Second"),
            ("local", "writer", "blue", "Writer"),
            ("remote", "reader", "blue", "Third"),
            ("local", "solo", None, None),
        ):
            assert await CoreUser.insert_user(adapter, user, group, name, None) == 1
        assert await CoreUser.set_user_lang("reader", "local", "ja") == 0
        assert await CoreUser.clean_repeat_user() == 0
        await CoreGroup.update_group_counts()
    rows = await CoreUser.get_all_user()
    assert all(isinstance(r, CoreUser) for r in rows)
    assert len(rows) == 5 and [r.id for r in rows] == [r.id for r in await CoreUser.get_all_data()]
    ids = sorted(await CoreUser.get_all_user_list())
    assert ids == ["reader", "solo", "writer"] and await CoreUser.get_distinct_user_count() == 3
    names = await CoreUser.get_names_by_ids(ids)
    assert names == {"reader": "First", "writer": "Writer"}
    assert await CoreUser.get_names_by_ids(ids, "remote") == {"reader": "Third"}
    assert await CoreUser.get_user_lang("reader", "local") == "ja"
    memberships = await CoreUser.get_group_ids_for_user("reader")
    assert sorted(memberships) == ["blue", "red"]
    counts = {}
    for group, expected in (("blue", 3), ("red", 1), ("empty", 0), (None, 1)):
        members = await CoreUser.get_group_all_user(group)
        assert len(members) == await CoreUser.get_group_all_user_count(group) == expected
        assert all(r.group_id == group and isinstance(r, CoreUser) for r in members)
        counts[str(group)] = [r.id for r in members]
    saved = {g.group_id: g.group_count for g in await CoreGroup.get_all_group()}
    assert saved == {"blue": 3, "red": 1, "empty": 0}
    result = dict(
        users=[r.model_dump() for r in rows],
        distinct=ids,
        names=names,
        memberships=memberships,
        groups=counts,
        stored_counts=saved,
    )
    if phase == 2:
        # The pinned query does not select id. Preserve the native failure
        # when a duplicate actually requires deletion and compare persisted rows.
        await CoreUser.full_insert_data(
            user_id="reader", bot_id="local", group_id="blue", user_name="Duplicate"
        )
        try:
            await CoreUser.clean_repeat_user()
        except AttributeError as exc:
            result["cleanup_error"] = [type(exc).__name__, str(exc)]
        else:
            raise AssertionError("duplicate did not reach the native cleanup error")
        assert len(await CoreUser.get_all_user()) == 6
    return result


async def check(mode, phase, worker):
    async with directory_store(mode, worker, "directory_probe", "profile") as runtime:
        if runtime is None:
            return {"shared": await directory(phase)}
        from gsuid_core.utils.database.models import CoreUser
        from plugin_bindings import binding_scope
        from service_settings import management_scope

        rejected = 0
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
                result = await directory(phase)
                for call in (CoreUser.get_all_user, lambda: CoreUser.get_names_by_ids(["reader"])):
                    await denied(asyncio.create_task(call()))
                    rejected += 1
            await denied(CoreUser.get_all_user_list())
            rejected += 1

        guarded = (
            CoreUser.get_all_data,
            CoreUser.get_all_user,
            CoreUser.get_all_user_list,
            CoreUser.get_distinct_user_count,
            lambda: CoreUser.get_group_all_user("blue"),
            lambda: CoreUser.get_group_all_user_count("blue"),
            CoreUser.clean_repeat_user,
        )
        for private, writable in ((False, False), (True, False), (True, True)):
            with binding_scope("reader", "local", private, writable=writable):
                for call in guarded:
                    await denied(call())
                    rejected += 1
                if private:
                    assert await CoreUser.get_names_by_ids(["reader"]) == {}
                    assert await CoreUser.get_group_ids_for_user("reader") == []
        assert rejected == 24
        return {"shared": result, "denied": rejected}


def run_core_directory(parser):
    compare_language(parser, exercise=check)


async def exercise_inbound_profile(side, worker):
    async with directory_store(side, worker, "ProfileFixture", "private") as runtime:
        if runtime is not None:
            from service_settings import management_scope

            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        return await inbound(runtime is None)


async def inbound(native):
    if not native:
        import game_profile
        from plugin_bindings import binding_scope
        from port_errors import Unsupported
        from sayu_api.delivery import delivery_scope
        from sayu_compat import HANDLED_NO_OUTPUT, NoMatch, dispatch
        from service_settings import management_scope

    from gsuid_core import handler
    from gsuid_core.bot import _Bot
    from gsuid_core.models import Message, MessageReceive
    from gsuid_core.utils.database.models import CoreGroup, CoreUser

    actor, adapter = "reader", "fixture"
    rejects = TestCase().assertRaises

    def owner():
        return (
            nullcontext()
            if native
            else binding_scope(
                actor,
                adapter,
                True,
                preferences=True,
                account_records=True,
            )
        )

    async def receive(mid, nickname, capability="account", group="", override=None):
        if native:
            frame = MessageReceive(
                user_id=actor,
                bot_id=adapter,
                bot_self_id="receiver",
                user_type="direct",
                msg_id=mid,
                sender={"nickname": nickname},
                content=[Message("text", "unmatched fixture input")],
            )
            await handler.handle_event(_Bot(adapter), frame)
            await handler._flush_user_group_buffer()
        else:
            event = dict(
                actor_id=actor,
                adapter_id=adapter,
                bot_self_id="receiver",
                message_id=mid,
                conversation_kind="group" if group else "direct",
                group_id=group,
            )
            if nickname:
                event["sender_name"] = nickname
            public = capability == "query"
            request = dict(
                event=event,
                capability_id=capability,
                ordered_reply=True,
                public_command=public,
                owner_action=not public,
                private_image=not public,
            )
            with delivery_scope(game_profile, request):
                identity = dict(event, sender_name=override) if override else event
                if mid == "new":
                    assert await dispatch("change-snapshot", **identity) is HANDLED_NO_OUTPUT
                    return
                with rejects(NoMatch):
                    await dispatch("unmatched fixture input", **identity)

    async def rows():
        with owner():
            result = await CoreUser.select_rows(bot_id=adapter, user_id=actor)
            return [(u.user_name, u.user_icon, u.language, u.group_id) for u in result]

    try:
        assert await rows() == []
        await receive("one", "First")
        first = await rows()
        assert first == [("First", "1", None, None)]
        with owner():
            await CoreUser.set_user_lang(actor, adapter, "ja")
        await receive("two", "Second")
        await receive("three", "Second")
        updated = await rows()
        assert updated == [("Second", "1", "ja", None)]
        with owner():
            names = await CoreUser.get_names_by_ids([actor], adapter)
            assert names == {actor: "Second"}
        if not native:
            cases = [
                ("absent", None, {}),
                ("forged", "Trusted", {"override": "Invented"}),
                ("public", "Public", {"capability": "query"}),
                ("group", "Group", {"capability": "query", "group": "room"}),
            ]
            if "direct" in game_profile.OWNER_WRITES:
                cases.append(("preference", "Preference", {"capability": "direct"}))
            for label, nickname, options in cases:
                await receive(label, nickname, **options)
                assert await rows() == updated, label
            with owner():
                with rejects(Unsupported):
                    await CoreGroup.get_all_group()
                with rejects(Unsupported):
                    await CoreUser.get_names_by_ids(["other"])
                await CoreUser.insert_user(adapter, actor, None, "Second", "keep-icon")
            from gsuid_core.sv import SV

            seen = []

            async def change_snapshot(bot, event):
                seen.append(await CoreUser.get_names_by_ids([actor]))
                event.sender["nickname"] = "From callback"

            with management_scope(writable=True):
                SV("Profile testing").on_fullmatch("change-snapshot", prefix=False)(change_snapshot)
            await receive("new", "Latest")
            assert seen == [{actor: "Second"}]
            assert await rows() == [("Latest", "keep-icon", "ja", None)]
            for user, platform in (("other", adapter), (actor, "other")):
                with binding_scope(user, platform, True):
                    assert await CoreUser.get_names_by_ids([user]) == {}
        return dict(first=first, updated=updated, names=names)
    finally:
        if native:
            await handler._flush_user_buffer_on_shutdown()
