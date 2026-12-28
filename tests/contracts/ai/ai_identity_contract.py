"""Offline comparison of pinned identity tools with disposable owner-private tables."""

import argparse
import ast
import asyncio
from contextlib import asynccontextmanager, chdir
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import registry
from sqlmodel import SQLModel

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from sayu_build.ai.identity import source  # noqa: E402
from sayu_build.ai.store import source as store_source  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402

GROUP = "group:room"


def event(actor="101", *, group="room", pm=6):
    ev = SimpleNamespace(user_id=actor, bot_id="a", group_id=group, user_type="group" if group else "direct",
                         user_pm=pm, bot_self_id="bot77", msg_id="message1", session_id="")
    return SimpleNamespace(deps=SimpleNamespace(ev=ev, bot=SimpleNamespace(bot_id=ev.bot_id)))


def message(*, group="room", role="member"):
    return dict(actor_id="101", adapter_id="a", message_id="message1", bot_self_id="bot77",
                group_id=group, group_role=role if group else None, conversation_kind="group" if group else "direct")


@asynccontextmanager
async def oracle():
    """Load original algorithms and SQL on in-memory SQLite, without Core startup."""
    from gsuid_core.ai_core.state_store.models import AIPersistentState
    from gsuid_core.utils.database.models import CoreUser
    from gsuid_core.utils.database import base_models as base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    tables = registry()

    class Model(SQLModel, registry=tables):
        pass

    def transaction(fn):
        async def wrapped(cls, *args, **kwargs):
            async with maker.begin() as session:
                return await fn(cls, session, *args, **kwargs)
        return wrapped

    def load(name):
        path = name.replace(".", "/") + ".py"
        module = ModuleType("gsuid_core.ai_core." + name)
        module.__package__ = module.__name__.rpartition(".")[0]
        sys.modules[module.__name__] = module
        tree = ast.parse((store_source if name == "state_store.store" else source)(path))
        if name == "memory.database.models":
            # Only the declared types and normal SQL lookups are used.
            # Keep native methods intact. Do not boot indexers or vector stores.
            for node in tuple(tree.body):
                if isinstance(node, ast.ImportFrom) and node.module == "sqlmodel":
                    node.names = [a for a in node.names if a.name != "SQLModel"]
                elif (isinstance(node, ast.ImportFrom) and node.module.startswith(
                        ("gsuid_core.ai_core.memory.", "gsuid_core.utils.database."))):
                    tree.body.remove(node)
                elif getattr(node, "name", "") == "_cursor_in_tx":
                    tree.body.remove(node)
            module.SQLModel = Model
            module._db_type = "sqlite"
            module.with_session = module.with_read_session = transaction
            module.async_maker = maker
        if name.startswith("buildin_tools."):
            for node in tree.body:
                if isinstance(node, ast.AsyncFunctionDef):
                    node.decorator_list.clear()
        exec(compile(tree, path, "exec"), vars(module))
        return module

    payloads = []

    async def capture_payload(point_id, fields):
        payloads.append((point_id, fields))

    try:
        with patch.dict(sys.modules), patch.object(base, "engine", engine), patch.object(base, "async_maker", maker):
            # Observe the handoff in the native reference without contacting a vector service.
            ops = ModuleType("gsuid_core.ai_core.memory.vector.ops")
            ops.set_entity_payload = capture_payload
            sys.modules[ops.__name__] = ops
            state = load("state_store.store")
            sys.modules["gsuid_core.ai_core.state_store"] = state
            models = load("memory.database.models")
            async with engine.begin() as conn:
                await conn.run_sync(tables.metadata.create_all)
                await conn.run_sync(CoreUser.__table__.create)
                await conn.run_sync(AIPersistentState.__table__.create)
            yield SimpleNamespace(models=models, profile=load("memory.group_profile"), identity=load("memory.identity"),
                                  mentions=load("mention_resolver"), tools=load("buildin_tools.identity_tools"),
                                  favor=load("buildin_tools.favorability_manager"), maker=maker)
            assert payloads
    finally:
        await engine.dispose()


async def cases(api):
    from target_transport import command_reply

    identity, profile, tools = api.identity, api.profile, api.tools
    direct, member = event(group=None), event()
    result = {
        "invalid": [identity.alias_rejection_reason(name) for name in ("", "１２", "bot", "admin", "Orchid")],
        "direct": [await tools.remember_user_alias(direct, "Rose"), await tools.forget_user_alias(direct, "Rose"),
                   await tools.list_group_members(direct)],
        "favor": api.favor._set_favor_master_only(direct.deps.ev),
    }
    assert result["invalid"] == ["invalid", "invalid", "generic", "protected", None]
    assert not result["favor"][0]
    with command_reply(message(), ordered=True):
        assert await profile.record_member_alias(GROUP, "Rose", "201") == ["201"]
        assert await profile.record_member_alias(GROUP, "Ｒｏｓｅ", "202") == ["202", "201"]
        result["conflict"] = await profile.get_member_aliases(GROUP)
        await profile.record_member_alias(GROUP, "Rose", "201", exclusive=True)
        assert await profile.get_member_aliases(GROUP) == {"Rose": ["201"]}
        await identity.ensure_speaker_entity(GROUP, "201", display_name="Netra")
        assert await identity.sync_group_profile_alias_to_entity(GROUP, "Rose", "201") == "promoted"
        assert await identity.has_other_member_alias_holder(GROUP, "Rose", exclude_user_id="202")
        assert await identity.collides_with_other_group_member(GROUP, "202", "Netra")
        stages = [await identity.record_entity_alias(GROUP, "201", "Lily", window_id=tag)
                  for tag in ("first", "first", "second")]
        assert stages == ["pending", "pending", "promoted"]
        entity = await api.models.AIMemEntity.find_by_user_id(GROUP, "201")
        assert entity.get_aliases() == ["Rose", "Lily"] and not entity.get_pending_aliases()
        roster = await identity.list_group_member_roster(GROUP, query="Lily")
        assert roster[0]["confirmed_aliases"] == ["Rose"] and roster[0]["observed_aliases"] == ["Lily"]
        result["roster"] = identity.format_group_member_roster(roster, lang="en")
        result["mention"] = await api.mentions.resolve_mentioned_users("Hello Rose", group_id="room")
        assert "201" in result["mention"]
        assert [e.user_id for e in await identity.resolve_member_by_query(GROUP, "lily")] == ["201"]
        assert [e.user_id for e in await identity.resolve_member_entities(GROUP, "Rose")] == ["201"]
    with command_reply(message(group="other"), ordered=True):
        assert await identity.resolve_member_entities("group:other", "Rose") == []
    # Synthetic authority to compare tool bodies. Test the actual host's
    # unprivileged group delivery separately below.
    with command_reply(message(), ordered=True):
        result["member"] = [
            await tools.remember_user_alias(member, "123"),
            await tools.remember_user_alias(member, "bot"),
            await tools.remember_user_alias(member, "admin"),
            await tools.remember_user_alias(member, "Rose"),
            await tools.remember_user_alias(member, "Rose", "201", replace=True),
            await tools.remember_user_alias(member, "Iris"),
            await tools.list_group_members(member, "iris", limit=0),
            await tools.forget_user_alias(member, "Iris"),
            await tools.forget_user_alias(member, "Iris", "101"),
        ]
    with command_reply(message(role="admin"), ordered=True):
        admin = event(pm=3)
        result["admin"] = [
            await tools.remember_user_alias(admin, "Rose", "202", replace=True),
            await tools.list_group_members(admin, "Rose"),
            await tools.forget_user_alias(admin, "Rose"),
        ]
    with command_reply(message(), ordered=True):
        assert not await profile.get_member_aliases(GROUP)
        assert not await api.mentions.resolve_mentioned_users("Hello Rose", group_id="room")
        await profile.record_member_alias(GROUP, "Garden", "201")
    return result


async def memory_rows(models, maker=None):
    from plugin_ai.store import state_session

    start, at, end = datetime(2025, 1, 1), datetime(2025, 1, 2), datetime(2025, 1, 3)
    context = maker() if maker else state_session(models.AIMemEpisode, partition="ai-identity", write=True)
    async with context as session:
        episode = models.AIMemEpisode(content="hello", scope_key=GROUP, qdrant_id="a", valid_at=at)
        topic = models.AIMemEntity(name="pond", scope_key=GROUP, qdrant_id="c", entity_kind="topic")
        episode.mentioned_entities = [topic]
        session.add(episode)
        session.add(models.AIMemEpisode(content="assistant: hidden", scope_key=GROUP, qdrant_id="b",
                                        valid_at=at + timedelta(seconds=1)))
        thread = models.AIMemThread(title="fishing", scope_key=GROUP, first_at=at, last_at=at)
        session.add(thread)
        session.add(models.AIMemEdge(scope_key=GROUP, source_entity_id=topic.id, target_entity_id=topic.id,
                                     thread_id=thread.id, fact="freshwater", valid_at=at, qdrant_id="d"))
        await session.commit()
    assert await models.AIMemEpisode.get_period_stats([GROUP], start, end) == (at, at, 1)
    same, replies = await models.AIMemEpisode.list_turn_context_for_episode(episode)
    assert [row.content for row in same + replies] == ["hello", "assistant: hidden"]
    assert (await models.AIMemThread.list_active_or_dormant(GROUP))[0].title == "fishing"
    ranked = await models.AIMemEntity.list_top_topics_in_period([GROUP], start, end)
    assert [(row.name, n) for row, n in ranked] == [("pond", 1)]
    facts = await models.AIMemEdge.list_active_facts_for_threads([GROUP], [thread.id])
    assert facts[thread.id][0].fact == "freshwater"


async def boundaries(api):
    from gsuid_core.utils.database.models import CoreUser
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sayu_api.delivery import delivery_scope
    from target_transport import command_reply

    profile = SimpleNamespace(OWNER_WRITES=("account",))
    public = dict(event=message(), private_image=False, public_command=True, ordered_reply=True, capability_id="query")
    with delivery_scope(profile, public):
        for call in (api.tools.list_group_members(event()), api.tools.remember_user_alias(event(), "Iris"),
                     api.tools.forget_user_alias(event(), "Garden", "101")):
            with raises(Unsupported):
                await call
    private = dict(event=message(group=None), private_image=True, owner_action=True, ordered_reply=True,
                   capability_id="account")
    with delivery_scope(profile, private):
        await CoreUser.insert_user("a", "101", None, "Local", "/api/fixture")
        assert await api.identity.lookup_core_user_profile("101") == ("Local", "/api/fixture")
        assert await api.identity.lookup_core_user_profile("101", "room", strict_group=True) == ("", "")
        assert await api.identity.batch_lookup_core_users(["101", "202"]) == {
            "101": ("Local", "/api/fixture"), "202": ("", ""),
        }
        with raises(Unsupported):
            await api.tools.list_group_members(event())
        with raises(Unsupported):
            await api.identity.ensure_speaker_entity(GROUP, "405", sync_vector=True)
        with raises(Unsupported):
            await api.models.AIMemEntity.find_by_user_id(GROUP, "405")
        assert await api.profile.get_member_aliases(GROUP) == {"Garden": ["201"]}
        with raises(Unsupported):
            await asyncio.create_task(api.profile.get_member_aliases(GROUP))
        ev = event(pm=0, group=None)
        allowed, reason = api.favor._set_favor_master_only(ev.deps.ev)
        assert not allowed and await api.favor.set_user_favorability(ev, 42) == reason
    with binding_scope("101", "a", True, preferences=True), command_reply(message(), ordered=True):
        assert await api.models.AIMemEntity.find_by_user_id(GROUP, "405") is None
        with raises(Unsupported):
            await api.tools.remember_user_alias(event(pm=0), "admin")
        with raises(Unsupported):
            await api.tools.list_group_members(event("303"))
        with raises(Unsupported):
            await api.tools.list_group_members(event(group="other"))
        with patch.object(api.identity, "sync_group_profile_alias_to_entity", side_effect=Unsupported):
            with raises(Unsupported):
                await api.tools.remember_user_alias(event(), "rollback")
        assert await api.profile.get_member_aliases(GROUP) == {"Garden": ["201"]}
    for actor, adapter in (("303", "a"), ("101", "b")):
        with (binding_scope(actor, adapter, True, preferences=True),
              command_reply(dict(message(), actor_id=actor, adapter_id=adapter), ordered=True)):
            assert await api.identity.lookup_core_user_profile("101") == ("", "")
            assert not await api.identity.list_group_member_roster(GROUP)
            assert not await api.profile.get_member_aliases(GROUP)
            assert not await api.mentions.resolve_mentioned_users("Garden", group_id="room")
    with binding_scope("101", "a", True):
        with raises(Unsupported):
            await api.profile.record_member_alias(GROUP, "Wrong", "303")


async def run(worker, root, loader_only):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope
    from target_transport import command_reply

    data = root / "data"
    previous = None
    for reopen in (False, True):
        install("probe", "", data, source_root=root)
        runtime = PluginRuntime(data)
        runtime.install(root, "probe")
        try:
            from gsuid_core.ai_core import buildin_tools, mention_resolver
            from gsuid_core.ai_core.buildin_tools import favorability_manager
            from gsuid_core.ai_core.memory import group_profile, identity
            from gsuid_core.ai_core.memory.database import models

            assert {"aimementity", "mem_episode_entity_mentions"}.isdisjoint(SQLModel.metadata.tables)
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            api = SimpleNamespace(profile=group_profile, identity=identity, models=models,
                                  tools=buildin_tools, favor=favorability_manager, mentions=mention_resolver)
            with binding_scope("101", "a", True, preferences=True):
                if reopen:
                    with raises(Unsupported):
                        await previous.profile.get_member_aliases(GROUP)
                    with raises(Unsupported):
                        await previous.models.AIMemEntity.list_speakers_by_scope(GROUP)
                    assert await group_profile.get_member_aliases(GROUP) == {"Garden": ["201"]}
                    with command_reply(message(), ordered=True):
                        assert (await identity.resolve_member_by_query(GROUP, "Garden"))[0].user_id == "201"
                    continue
                expected = None
                if not loader_only:
                    async with oracle() as original:
                        expected = await cases(original)
                        with command_reply(message(), ordered=True):
                            await memory_rows(original.models, original.maker)
                actual = await cases(api)
                if expected is not None:
                    for key, value in expected.items():
                        assert actual[key] == value, (key, actual[key], value)
                with command_reply(message(), ordered=True):
                    await memory_rows(models)
            await boundaries(api)
            previous = api
        finally:
            await runtime.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--loader-only", action="store_true")
    args = parser.parse_args()
    archive = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder),
          patch.object(tempfile, "tempdir", folder)):
        asyncio.run(run(archive, Path(folder), args.loader_only))
    print("Passed private identity and group authorization checks",
          "(worker only)" if args.loader_only else "(including native comparison)")
