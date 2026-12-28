"""Offline comparison of scoped GsCore memory exports, counts and chunked SQL deletion."""

import asyncio
import sys
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import get_args
from unittest.mock import patch

from contracts.support.native_contract import offline

SCOPE = "user_global:101"
STAMP = datetime(2025, 3, 1, 12)


def probes(script="tests/contracts/ai/ai_bulk_contract.py"):
    return (("ai_core.memory.database.bulk_ops", script, (
        "JsonRow MemModel VectorKind GRAPH_MODELS MEMORY_MODELS TABLE_NAMES MENTIONS_TABLE VECTOR_KINDS MemCounts "
        "empty_counts counts_total chunk_scope_keys list_scope_keys count_by_scope_keys count_by_prefixes "
        "iter_rows list_mentions vector_batch delete_by_scope_keys"
    )),)


async def seed(maker):
    from gsuid_core.ai_core.memory.database import (
        AIMemEdge,
        AIMemEntity,
        AIMemEpisode,
        AIMemPreference,
        AIMemThread,
        fts,
        mem_episode_entity_mentions,
    )

    async with maker() as sql:
        rows = [AIMemEpisode(id=f"e{i:04d}", qdrant_id=f"q{i:04d}", scope_key=SCOPE, content=f"101: Journey {i}",
                             speaker_ids=["101"], valid_at=STAMP, created_at=STAMP) for i in range(501)]
        sql.add_all(rows)
        await fts.index_episodes(sql, rows)
        for name in ("Daisy", "Violet"):
            sql.add(AIMemEntity(id=name, name=name, scope_key=SCOPE, qdrant_id=name, created_at=STAMP, updated_at=STAMP))
        sql.add(AIMemThread(id="thread", scope_key=SCOPE, first_at=STAMP, last_at=STAMP))
        sql.add(AIMemPreference(id="pref", scope_key=SCOPE, user_id="101", preference_rule="Travel by train",
                                created_at=STAMP, updated_at=STAMP))
        await sql.flush()
        sql.add(AIMemEdge(id="edge", scope_key=SCOPE, qdrant_id="edge", source_entity_id="Daisy",
                          target_entity_id="Violet", fact="Daisy visited Violet", valid_at=STAMP, created_at=STAMP))
        await sql.execute(mem_episode_entity_mentions.insert(), [{"episode_id": "e0000", "entity_id": "Daisy"}])
        await sql.commit()


async def compare_rows():
    from gsuid_core.ai_core.memory.database import (
        AIMemEpisode,
        fts,
        mem_episode_entity_mentions,
    )
    from gsuid_core.ai_core.memory.database import bulk_ops as api
    from pydantic import JsonValue

    keys = [SCOPE]
    assert get_args(api.JsonRow) == (str, JsonValue)
    assert {get_args(t)[0] for t in get_args(api.MemModel)} == set(api.MEMORY_MODELS)
    assert get_args(api.VectorKind) == api.VECTOR_KINDS
    assert api.GRAPH_MODELS == api.MEMORY_MODELS[:-1]
    assert api.TABLE_NAMES == {m.__name__.lower(): m for m in api.MEMORY_MODELS}
    assert api.MENTIONS_TABLE == mem_episode_entity_mentions.name
    assert set(api.MemCounts.__annotations__) == set(api.empty_counts())
    report = dict(keys=await api.list_scope_keys(["user_global:"]),
                  counts=await api.count_by_scope_keys(keys),
                  partial=await api.count_by_prefixes(["user_global:10"], include_preferences=False),
                  chunks=[len(part) for part in api.chunk_scope_keys(["x"] * 401)])
    report["schema"] = (list(api.TABLE_NAMES), api.MENTIONS_TABLE, api.VECTOR_KINDS, sorted(api.MemCounts.__annotations__))
    assert report["keys"] == keys and report["chunks"] == [200, 200, 1]
    assert api.counts_total(report["counts"]) == 506 and api.counts_total(report["partial"]) == 505
    report["mentions"] = await api.list_mentions(["e0000", "missing"])
    assert report["mentions"] == [{"episode_id": "e0000", "entity_id": "Daisy"}]
    for model in api.MEMORY_MODELS:
        pages = [rows async for rows in api.iter_rows(model, keys, batch=200)]
        if model is AIMemEpisode:
            report["pages"] = [(len(rows), rows[0]["id"], rows[-1]["id"]) for rows in pages]
            assert [len(rows) for rows in pages] == [200, 200, 101]
        else:
            report[model.__name__] = pages
    for kind in api.VECTOR_KINDS:
        report[kind] = await api.vector_batch(kind, keys, "e0499" if kind == "episode" else "", 3)
        assert report[kind], kind
    progress = []
    report["deleted"] = await api.delete_by_scope_keys(keys, progress.append, include_preferences=False)
    assert report["deleted"] == report["partial"] and progress == [1, 1, 500, 1, 2], progress
    assert not await fts.match_episode_ids(keys, ["journeys"], 10)
    assert not await api.list_mentions(["e0000"])
    assert not await api.list_scope_keys(keys, include_preferences=False)
    assert await api.list_scope_keys(keys) == keys
    report["prefs"] = await api.delete_by_scope_keys(keys, progress.append)
    report["progress"] = progress
    assert report["prefs"]["preferences"] == 1 and await api.count_by_scope_keys(keys) == api.empty_counts()
    return report


async def rollback():
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts
    from gsuid_core.ai_core.memory.database import bulk_ops as api

    ep = await AIMemEpisode.create_episode(SCOPE, "101: Journey", ["101"], STAMP)
    progress = []

    async def interrupt(session, ids):
        await fts.delete_episode_ids(session, ids)
        raise RuntimeError("interrupted after FTS delete")

    with patch.object(api, "delete_episode_ids", interrupt):
        try:
            await api.delete_by_scope_keys([SCOPE], progress.append)
        except RuntimeError as exc:
            assert str(exc) == "interrupted after FTS delete"
        else:
            raise AssertionError("the failed delete was reported as successful")
    assert not progress and await fts.match_episode_ids([SCOPE], ["journeys"], 5) == [ep.id]
    assert await AIMemEpisode.get_by_id(ep.id)


async def command_queries(expected):
    from types import SimpleNamespace

    from contracts.storage.orm_retention_contract import raises
    from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind
    from gsuid_core.ai_core.memory.database import bulk_ops as api
    from gsuid_core.sv import SV
    from port_errors import Unsupported
    from sayu_api.delivery import delivery_scope
    from sayu_compat import dispatch

    @SV("bulk command").on_fullmatch("count", prefix=False, block=True)
    async def count(bot, ev):
        assert await api.list_scope_keys(["user_global:"]) == [SCOPE]
        # Cognition is also partitioned by bot account. The node in the
        # unbound fixture must not be visible on this live receiver.
        assert await api.count_by_scope_keys([SCOPE]) == dict(expected, cog_nodes=0)
        await AICogNode.upsert(kind=CogKind.SELF_NOTE, ref="local", scope_key=SCOPE, owner_user_id=ev.user_id)
        with raises(Unsupported):
            await api.count_by_scope_keys(["user_global:102"])
        with raises(Unsupported):
            await asyncio.create_task(api.count_by_scope_keys([SCOPE]))
        actual = await api.count_by_scope_keys([SCOPE])
        assert actual == expected, (expected, actual)
        await bot.send("ready")

    sender = dict(actor_id="101", adapter_id="a", bot_self_id="self",
                  message_id="current", conversation_kind="direct")
    request = dict(event=sender, capability_id="direct", private_image=True,
                   owner_action=True, ordered_reply=True)
    with delivery_scope(SimpleNamespace(OWNER_WRITES=("direct",)), request):
        assert await dispatch("count", **sender) == [{"text": "ready"}]


async def boundaries():
    from contracts.ai.ai_timeline_contract import route
    from contracts.storage.orm_retention_contract import raises
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts
    from gsuid_core.ai_core.memory.database import bulk_ops as api
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from target_transport import command_reply

    keys = [SCOPE]
    progress = []
    with binding_scope("101", "a", True):
        with raises(Unsupported):
            await api.delete_by_scope_keys(keys, progress.append)
        with raises(Unsupported):
            await anext(api.iter_rows(object, keys))
        with raises(Unsupported):
            await api.count_by_scope_keys(["user_global:102"])
        with raises(Unsupported):
            await api.list_scope_keys([""])
        with raises(Unsupported):
            await asyncio.create_task(api.count_by_scope_keys(keys))
        cursor = api.iter_rows(AIMemEpisode, keys, batch=1)
        assert await anext(cursor)
    with binding_scope("101", "a", True, preferences=True):
        with raises(Unsupported):
            await anext(cursor)
        for call in (api.delete_shared_preferences(progress.append), api.count_shared_preferences(),
                     api.insert_rows(AIMemEpisode, []), api.insert_mentions([]),
                     api.delete_vectors_by_scope_keys(keys), anext(api.iter_shared_preferences())):
            with raises(Unsupported):
                await call
        with command_reply(dict(route(), adapter_id="foreign"), ordered=True), raises(Unsupported):
            await api.count_by_scope_keys(["group:room"])
        with command_reply(dict(route(), actor_id="102"), ordered=True), raises(Unsupported):
            await api.delete_by_scope_keys(["group:room"], progress.append)
        with command_reply(route("room2"), ordered=True):
            foreign = await AIMemEpisode.create_episode("group:room2", "101: Journey", ["101"], STAMP)
        with command_reply(route(), ordered=True):
            await AIMemEpisode.create_episode("group:room", "101: Journey", ["101"], STAMP)
            assert await api.list_scope_keys(["group:room"]) == ["group:room"]
            with raises(Unsupported):
                await api.list_mentions([foreign.id])
            with raises(Unsupported):
                await api.vector_batch("episode", ["group:room2"], "", 10)
            with raises(Unsupported):
                await api.delete_by_scope_keys(["group:room", "group:room2"], progress.append)
            assert not progress
            assert (await api.delete_by_scope_keys(["group:room"], progress.append))["episodes"] == 1
        with command_reply(route("room2"), ordered=True):
            assert await fts.match_episode_ids(["group:room2"], ["journeys"], 2) == [foreign.id]
        with raises(Unsupported):
            await asyncio.create_task(api.delete_by_scope_keys(keys, progress.append))
        with raises(Unsupported):
            await api.delete_by_scope_keys(keys, progress.append)  # independent cognition grant
        assert progress == [1] and await fts.match_episode_ids(keys, ["journeys"], 1)
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True):
            assert await api.count_by_scope_keys(["user_global:" + actor]) == api.empty_counts()


async def inconsistent_backup():
    """Legacy links may point outside their episode's group, even within one owner file."""
    from contracts.storage.orm_retention_contract import raises
    from gsuid_core.ai_core.memory.database import (
        AIMemEdge,
        AIMemEntity,
        AIMemEpisode,
        fts,
    )
    from gsuid_core.ai_core.memory.database import bulk_ops as api
    from gsuid_core.ai_core.memory.database import mem_episode_entity_mentions as link
    from plugin_ai.identity import identity_session
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    keys = ["user_global:103"]
    progress = []
    with binding_scope("103", "a", True, preferences=True):
        ep = await AIMemEpisode.create_episode(keys[0], "103: Journey", ["103"], STAMP)
        async with identity_session(write=True) as sql:
            sql.add(AIMemEntity(id="foreign", name="Foreign", scope_key="group:room", qdrant_id="foreign"))
            await sql.flush()
            sql.add(AIMemEdge(id="bad", fact="cross", scope_key=keys[0], source_entity_id="foreign",
                              target_entity_id="foreign", qdrant_id="bad"))
            await sql.execute(link.insert(), dict(episode_id=ep.id, entity_id="foreign"))
            await sql.commit()
        with raises(Unsupported):
            await api.list_mentions([ep.id])
        with raises(Unsupported):
            await api.vector_batch("edge", keys, "", 1)
        with raises(Unsupported):
            await anext(api.iter_rows(AIMemEdge, keys))
        with raises(Unsupported):
            await api.delete_by_scope_keys(keys, progress.append)
        assert not progress and await fts.match_episode_ids(keys, ["journeys"], 1) == [ep.id]
        assert (await api.count_by_scope_keys(keys))["edges"] == 1


async def exercise(side, worker):
    sys.addaudithook(offline)
    native = side == "native"
    sys.path.insert(0, str(Path.cwd() if native else worker))
    if native:
        from gsuid_core.utils.database import base_models as db

        assert db._db_type == "sqlite" and Path(db.db_url).resolve().is_relative_to(Path.cwd())
        await db.init_database()
        maker = db.async_maker
    else:
        from plugin_ai.identity import identity_session
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        data = Path.cwd() / "data"
        install("fixture", "", data, source_root=Path.cwd())
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")

        def maker():
            return identity_session(write=True)

    try:
        from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind
        from gsuid_core.ai_core.memory.database import bulk_ops as api
        from gsuid_core.ai_core.memory.database import mem_episode_entity_mentions

        if native:
            async with db.engine.begin() as conn:
                for model in (*api.MEMORY_MODELS, AICogNode):
                    await conn.run_sync(model.__table__.create, checkfirst=True)
                await conn.run_sync(mem_episode_entity_mentions.create, checkfirst=True)
        else:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        with nullcontext() if native else binding_scope("101", "a", True, preferences=True):
            await seed(maker)
            report = await compare_rows()
            await rollback()
            await AICogNode.upsert(kind=CogKind.SELF_NOTE, ref="note", scope_key=SCOPE, owner_user_id="101")
            report["with_node"] = await api.count_by_prefixes(["user_global:"])
            assert report["with_node"]["cog_nodes"] == 1
        if not native:
            await command_queries(report["with_node"])
            await boundaries()
            await inconsistent_backup()
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()
    if not native:
        from contracts.storage.orm_retention_contract import raises
        from port_errors import Unsupported

        with raises(Unsupported):
            await api.count_by_scope_keys([SCOPE])
        with raises(Unsupported):
            api.empty_counts()
    return report
