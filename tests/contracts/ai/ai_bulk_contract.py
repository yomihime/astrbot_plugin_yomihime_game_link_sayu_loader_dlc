"""Scoped memory export, deletion, migration and rollback in disposable stores."""

import asyncio
import json
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime
from pathlib import Path
from typing import get_args
from unittest.mock import patch

from contracts.ai.ai_timeline_contract import route
from contracts.ai.fixtures import memory_database, memory_scope
from contracts.support.worker_cases import denied, denied_call, refused


def probes(script="tests/contracts/ai/ai_bulk_contract.py"):
    return (("ai_core.memory.database.bulk_ops", script, (
        "JsonRow MemModel VectorKind GRAPH_MODELS MEMORY_MODELS TABLE_NAMES MENTIONS_TABLE VECTOR_KINDS MemCounts "
        "empty_counts counts_total chunk_scope_keys list_scope_keys count_by_scope_keys count_by_prefixes "
        "iter_rows list_mentions vector_batch delete_by_scope_keys"
    )),)


def migration_probes(script="tests/contracts/ai/ai_bulk_contract.py::ai_migrations"):
    return (
        ("ai_core.migrations.memory_alias_cleanup_v1", script, "AliasCleanupReport migrate_memory_alias_cleanup_v1"),
        ("ai_core.migrations.memory_entity_grounding_v1", script, (
            "GroundingMigrationState get_grounding_migration_state migrate_memory_entity_grounding_v1 "
            "stop_grounding_migration"
        )),
        ("ai_core.migrations.memory_nondestructive_v2_1", script, (
            "MigrationV21Report get_migration_v2_1_report migrate_memory_nondestructive_v2_1"
        )),
    )


SCOPE = "user_global:101"
STAMP = datetime(2025, 3, 1, 12)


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

    from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind
    from gsuid_core.ai_core.memory.database import bulk_ops as api
    from gsuid_core.sv import SV
    from sayu_api.delivery import delivery_scope
    from sayu_compat import dispatch

    @SV("bulk command").on_fullmatch("count", prefix=False, block=True)
    async def count(bot, ev):
        assert await api.list_scope_keys(["user_global:"]) == [SCOPE]
        # Cognition is also partitioned by bot account. The node in the
        # unbound fixture must not be visible on this live receiver.
        assert await api.count_by_scope_keys([SCOPE]) == dict(expected, cog_nodes=0)
        await AICogNode.upsert(kind=CogKind.SELF_NOTE, ref="local", scope_key=SCOPE, owner_user_id=ev.user_id)
        await denied(lambda: api.count_by_scope_keys(["user_global:102"]))
        await denied(lambda: asyncio.create_task(api.count_by_scope_keys([SCOPE])))
        actual = await api.count_by_scope_keys([SCOPE])
        assert actual == expected, (expected, actual)
        await bot.send("ready")

    sender = dict(actor_id="101", adapter_id="a", bot_self_id="self",
                  message_id="current", conversation_kind="direct")
    request = dict(event=sender, capability_id="direct", private_image=True,
                   owner_action=True, ordered_reply=True)
    with delivery_scope(SimpleNamespace(OWNER_WRITES=("direct",)), request):
        assert await dispatch("count", **sender) == [{"text": "ready"}]


async def boundaries_bulk():
    from contracts.ai.ai_timeline_contract import route
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts
    from gsuid_core.ai_core.memory.database import bulk_ops as api
    from plugin_bindings import binding_scope
    from target_transport import command_reply

    keys = [SCOPE]
    progress = []
    with binding_scope("101", "a", True):
        await denied(
            lambda: api.delete_by_scope_keys(keys, progress.append),
            lambda: anext(api.iter_rows(object, keys)),
            lambda: api.count_by_scope_keys(["user_global:102"]),
            lambda: api.list_scope_keys([""]),
            lambda: asyncio.create_task(api.count_by_scope_keys(keys)),
        )
        cursor = api.iter_rows(AIMemEpisode, keys, batch=1)
        assert await anext(cursor)
    with binding_scope("101", "a", True, preferences=True):
        await denied(lambda: anext(cursor))
        await denied(
            api.delete_shared_preferences(progress.append),
            api.count_shared_preferences(),
            api.insert_rows(AIMemEpisode, []),
            api.insert_mentions([]),
            api.delete_vectors_by_scope_keys(keys),
            anext(api.iter_shared_preferences()),
        )
        with command_reply(dict(route(), adapter_id="foreign"), ordered=True), refused():
            await api.count_by_scope_keys(["group:room"])
        with command_reply(dict(route(), actor_id="102"), ordered=True), refused():
            await api.delete_by_scope_keys(["group:room"], progress.append)
        with command_reply(route("room2"), ordered=True):
            foreign = await AIMemEpisode.create_episode("group:room2", "101: Journey", ["101"], STAMP)
        with command_reply(route(), ordered=True):
            await AIMemEpisode.create_episode("group:room", "101: Journey", ["101"], STAMP)
            assert await api.list_scope_keys(["group:room"]) == ["group:room"]
            await denied(
                lambda: api.list_mentions([foreign.id]),
                lambda: api.vector_batch("episode", ["group:room2"], "", 10),
                lambda: api.delete_by_scope_keys(["group:room", "group:room2"], progress.append),
            )
            assert not progress
            assert (await api.delete_by_scope_keys(["group:room"], progress.append))["episodes"] == 1
        with command_reply(route("room2"), ordered=True):
            assert await fts.match_episode_ids(["group:room2"], ["journeys"], 2) == [foreign.id]
        await denied(lambda: asyncio.create_task(api.delete_by_scope_keys(keys, progress.append)))
        with refused():
            await api.delete_by_scope_keys(keys, progress.append)  # independent cognition grant
        assert progress == [1] and await fts.match_episode_ids(keys, ["journeys"], 1)
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True):
            assert await api.count_by_scope_keys(["user_global:" + actor]) == api.empty_counts()


async def inconsistent_backup():
    """Legacy links may point outside their episode's group, even within one owner file."""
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
        await denied(
            lambda: api.list_mentions([ep.id]),
            lambda: api.vector_batch("edge", keys, "", 1),
            lambda: anext(api.iter_rows(AIMemEdge, keys)),
            lambda: api.delete_by_scope_keys(keys, progress.append),
        )
        assert not progress and await fts.match_episode_ids(keys, ["journeys"], 1) == [ep.id]
        assert (await api.count_by_scope_keys(keys))["edges"] == 1


def cognition_models():
    from gsuid_core.ai_core.cognition.nodes import AICogNode

    return (AICogNode,)


async def cases(native, maker):
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.memory import group_profile
    from gsuid_core.ai_core.memory.database import (
        AIMemEntity,
        AIMemEpisode,
        AIMemThread,
    )
    from gsuid_core.ai_core.migrations import memory_alias_cleanup_v1 as alias
    from gsuid_core.ai_core.migrations import memory_entity_grounding_v1 as ground
    from gsuid_core.ai_core.migrations import memory_nondestructive_v2_1 as repair
    from gsuid_core.ai_core.state_store import state_get_value

    for module, (_, _, names) in zip((alias, ground, repair), migration_probes(), strict=True):
        assert module.__all__ == names.split()
    assert not await ground.get_grounding_migration_state()
    assert not await repair.get_migration_v2_1_report()
    scope = "group:room"
    async with maker() as session:
        session.add(AIMemEpisode(scope_key=scope, id="ep", content="-> 回复101", qdrant_id="ep"))
        session.add(AIMemEntity(scope_key=scope, id="reply", name="Reply", qdrant_id="reply",
                                user_id="101", entity_kind="speaker", tag=["speaker"], is_speaker=True))
        session.add(AIMemEntity(scope_key=scope, id="item", name="Map", qdrant_id="item",
                                entity_kind="item", tag=["speaker", "item"], is_speaker=True))
        session.add(AIMemThread(scope_key=scope, id="thread"))
        if not native:
            session.add(AIMemThread(scope_key="group:room2", id="hidden"))
        await session.commit()
    assert await group_profile.record_member_alias(scope, "Rose", "101") == ["101"]
    assert ai_config.set_config("enable", False)
    skipped = await alias.migrate_memory_alias_cleanup_v1()
    assert skipped["skipped"]
    cleaned = await alias.migrate_memory_alias_cleanup_v1(force=True)
    assert cleaned.keys() == alias.AliasCleanupReport.__annotations__.keys()
    assert cleaned["entities_demoted"] == 1 and cleaned["profile_aliases_pruned"] == 1, cleaned
    assert not await group_profile.get_member_aliases(scope)
    marker_scope = "system:migrations"
    if not native:
        from plugin_ai import migrations

        marker_scope = migrations.marker_scope(marker_scope)
    marker = await state_get_value(marker_scope, "memory_alias_cleanup_v1")
    assert marker["version"] == 1 and marker["entities_demoted"] == marker["profile_aliases_pruned"] == 1
    assert await alias.migrate_memory_alias_cleanup_v1() == skipped
    assert await state_get_value(marker_scope, "memory_alias_cleanup_v1") == marker
    assert await alias.migrate_memory_alias_cleanup_v1(force=True) == dict(skipped, skipped=False)
    assert not ai_config.get_config("enable").data
    if not native:
        from plugin_ai.migrations import audit_path, backup_path

        outside = Path.cwd() / "outside.bak"
        with refused():
            await repair.migrate_memory_nondestructive_v2_1(backup_db_path=outside, spawn_vector_backfill=False)
        assert not outside.exists()
        await denied(lambda: repair.migrate_memory_nondestructive_v2_1())
        assert not backup_path(None).exists() and not audit_path(None).exists()
        assert await repair.get_migration_v2_1_report() is None
        async with maker() as session:
            assert (await session.get(AIMemEntity, "item")).is_speaker
        await denied(lambda: ground.migrate_memory_entity_grounding_v1())
        await denied(lambda: asyncio.create_task(ground.get_grounding_migration_state()))
    report = await repair.migrate_memory_nondestructive_v2_1(spawn_vector_backfill=False)
    assert report.keys() == repair.MigrationV21Report.__annotations__.keys()
    assert report == await repair.get_migration_v2_1_report()
    assert report == await repair.migrate_memory_nondestructive_v2_1(spawn_vector_backfill=False)
    assert report["non_human_speakers_demoted"] == report["threads_archived"] == 1
    assert report["pending_payload_patch_entity_ids"] == ["item"]
    backup, audit = Path(report["backup_path"]), Path(report["audit_log_path"])
    assert all(p.resolve().is_relative_to(Path.cwd()) and p.is_file() for p in (backup, audit))
    with closing(sqlite3.connect(backup.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT id FROM aimemthread").fetchall() == [("thread",)]
        assert db.execute("SELECT id FROM aimementity WHERE is_speaker").fetchall() == [("item",)]
    changes = [json.loads(line) for line in audit.read_text(encoding="utf8").splitlines()]
    assert [v["action"] for v in changes] == ["demote_non_human_speaker", "transition_thread_status"]
    async with maker() as session:
        assert not (await session.get(AIMemEntity, "item")).is_speaker
        assert not (await session.get(AIMemEntity, "reply")).user_id
        assert (await session.get(AIMemThread, "thread")).status == "archived"
        if not native:
            assert (await session.get(AIMemThread, "hidden")).status == "active"
    state = await ground.migrate_memory_entity_grounding_v1(spawn_background=False)
    assert state.keys() == ground.GroundingMigrationState.__annotations__.keys()
    assert state["status"] == "done" and await ground.get_grounding_migration_state() == state
    assert state == await ground.migrate_memory_entity_grounding_v1()
    await ground.stop_grounding_migration()
    return {
        "aliases": cleaned, "audit": changes,
        "report": {k: v for k, v in report.items() if k not in ("migrated_at", "duration_ms", "backup_path",
                                                                "audit_log_path")},
        "grounding": {k: v for k, v in state.items() if k != "updated_at"},
    }


async def rejected_work(maker):
    from gsuid_core.ai_core.memory.database import AIMemEdge, AIMemEntity
    from gsuid_core.ai_core.migrations import memory_entity_grounding_v1 as ground
    from gsuid_core.ai_core.migrations import memory_nondestructive_v2_1 as repair
    from plugin_ai.migrations import audit_path, backup_path

    async def unexpected_call(*args):
        raise AssertionError("unavailable vector work must be rejected before contacting a model")

    scope = "group:room2"
    async with maker() as session:
        session.add(AIMemEntity(scope_key=scope, id="long", name="Moon", qdrant_id="long", summary="x" * 160))
        await session.commit()
    await denied(lambda: ground.migrate_memory_entity_grounding_v1(llm_caller=unexpected_call))
    assert await ground.get_grounding_migration_state() is None
    async with maker() as session:
        entity = await session.get(AIMemEntity, "long")
        assert entity.summary == "x" * 160
        entity.summary = ""
        session.add(AIMemEntity(scope_key=scope, id="short", name="Sun", qdrant_id="short", user_id="999"))
        await session.flush()
        session.add(AIMemEdge(scope_key=scope, id="edge", qdrant_id="edge", source_entity_id="long",
                              target_entity_id="short", fact="Moon and Sun", resolution_state="active"))
        await session.commit()
    await denied(lambda: ground.migrate_memory_entity_grounding_v1(spawn_background=False))
    assert await ground.get_grounding_migration_state() is None
    await denied(lambda: repair.migrate_memory_nondestructive_v2_1(spawn_vector_backfill=False))
    assert not backup_path(None).exists() and not audit_path(None).exists()
    assert await repair.get_migration_v2_1_report() is None


def migration_models():
    from gsuid_core.ai_core.state_store.models import AIPersistentState
    from gsuid_core.utils.database.models import CoreUser

    return CoreUser, AIPersistentState


async def exercise_bulk(side, worker):
    async with memory_database(side, worker, extra_models=cognition_models) as (maker, runtime):
        native = runtime is None
        from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind
        from gsuid_core.ai_core.memory.database import bulk_ops as api

        with memory_scope(runtime):
            await seed(maker)
            report = await compare_rows()
            await rollback()
            await AICogNode.upsert(kind=CogKind.SELF_NOTE, ref="note", scope_key=SCOPE, owner_user_id="101")
            report["with_node"] = await api.count_by_prefixes(["user_global:"])
            assert report["with_node"]["cog_nodes"] == 1
        if not native:
            await command_queries(report["with_node"])
            await boundaries_bulk()
            await inconsistent_backup()
    if not native:
        await denied(lambda: api.count_by_scope_keys([SCOPE]))
        denied_call(lambda: api.empty_counts())
    return report


async def exercise_migrations(side, worker):
    async with memory_database(side, worker, extra_models=migration_models, manage=True) as (maker, runtime):
        native = runtime is None
        from gsuid_core.ai_core.migrations import memory_entity_grounding_v1 as ground
        from gsuid_core.ai_core.migrations import memory_nondestructive_v2_1 as repair

        if not native:
            from plugin_bindings import binding_scope
            from target_transport import command_reply

        with memory_scope(runtime):
            with nullcontext() if native else command_reply(route(), ordered=True):
                result = await cases(native, maker)
            if not native:
                with command_reply(route("room2"), ordered=True):
                    assert not await ground.get_grounding_migration_state()
                    assert not await repair.get_migration_v2_1_report()
                    await rejected_work(maker)
        if not native:
            with binding_scope("102", "a", True):
                assert not await repair.get_migration_v2_1_report()
                await denied(lambda: ground.migrate_memory_entity_grounding_v1(spawn_background=False))
        return result
