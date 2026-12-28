"""Compare verified direct sender observations with the native inbound flush."""

from contextlib import nullcontext
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


async def exercise(side, worker):
    sys.addaudithook(offline)
    native = side == "native"
    root = Path.cwd()
    sys.path.insert(0, str(root if native else worker))
    if native:
        from gsuid_core.utils.database import base_models as db

        await db.init_database()
        from gsuid_core.utils.database.startup import create_core_tables

        await create_core_tables()
    else:
        import game_profile
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from port_errors import Unsupported
        from sayu_api.delivery import delivery_scope
        from sayu_compat import HANDLED_NO_OUTPUT, NoMatch, dispatch, install
        from service_settings import management_scope

        data = root / "private"
        install("ProfileFixture", "", data, source_root=root)
        runtime = PluginRuntime(data)
        runtime.install(root, "ProfileFixture")
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()

    from gsuid_core import handler
    from gsuid_core.bot import _Bot
    from gsuid_core.models import Message, MessageReceive
    from gsuid_core.utils.database.models import CoreGroup, CoreUser

    actor, adapter = "reader", "fixture"
    rejects = TestCase().assertRaises

    def owner():
        return nullcontext() if native else binding_scope(
            actor, adapter, True, preferences=True, account_records=True,
        )

    async def receive(mid, nickname, capability="account", group="", override=None):
        if native:
            frame = MessageReceive(
                user_id=actor, bot_id=adapter, bot_self_id="receiver", user_type="direct", msg_id=mid,
                sender={"nickname": nickname}, content=[Message("text", "unmatched fixture input")],
            )
            await handler.handle_event(_Bot(adapter), frame)
            await handler._flush_user_group_buffer()
        else:
            event = dict(actor_id=actor, adapter_id=adapter, bot_self_id="receiver", message_id=mid,
                         conversation_kind="group" if group else "direct", group_id=group)
            if nickname:
                event["sender_name"] = nickname
            public = capability == "query"
            request = dict(event=event, capability_id=capability, ordered_reply=True, public_command=public,
                           owner_action=not public, private_image=not public)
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
            await receive("absent", None)
            await receive("forged", "Trusted", override="Invented")
            await receive("public", "Public", "query")
            await receive("group", "Group", "query", "room")
            if "direct" in game_profile.OWNER_WRITES:
                await receive("preference", "Preference", "direct")
            assert await rows() == updated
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
            await db.engine.dispose()
        else:
            await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
