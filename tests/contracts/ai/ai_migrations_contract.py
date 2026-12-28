"""Compare GsCore's foreground memory migrations on disposable private tables."""

import asyncio
from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_timeline_contract import route  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_migrations_contract.py"):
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


async def cases(native, maker):
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.memory import group_profile
    from gsuid_core.ai_core.memory.database import AIMemEntity, AIMemEpisode, AIMemThread
    from gsuid_core.ai_core.migrations import memory_alias_cleanup_v1 as alias
    from gsuid_core.ai_core.migrations import memory_entity_grounding_v1 as ground
    from gsuid_core.ai_core.migrations import memory_nondestructive_v2_1 as repair
    from gsuid_core.ai_core.state_store import state_get_value

    for module, (_, _, names) in zip((alias, ground, repair), probes()):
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
        from port_errors import Unsupported

        outside = Path.cwd() / "outside.bak"
        with raises(Unsupported):
            await repair.migrate_memory_nondestructive_v2_1(backup_db_path=outside, spawn_vector_backfill=False)
        assert not outside.exists()
        with raises(Unsupported):
            await repair.migrate_memory_nondestructive_v2_1()
        assert not backup_path(None).exists() and not audit_path(None).exists()
        assert await repair.get_migration_v2_1_report() is None
        async with maker() as session:
            assert (await session.get(AIMemEntity, "item")).is_speaker
        with raises(Unsupported):
            await ground.migrate_memory_entity_grounding_v1()
        with raises(Unsupported):
            await asyncio.create_task(ground.get_grounding_migration_state())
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
    from gsuid_core.ai_core.memory.database import AIMemEntity, AIMemEdge
    from gsuid_core.ai_core.migrations import memory_entity_grounding_v1 as ground
    from gsuid_core.ai_core.migrations import memory_nondestructive_v2_1 as repair
    from plugin_ai.migrations import audit_path, backup_path
    from port_errors import Unsupported

    async def unexpected_call(*args):
        raise AssertionError("unavailable vector work must be rejected before contacting a model")

    scope = "group:room2"
    async with maker() as session:
        session.add(AIMemEntity(scope_key=scope, id="long", name="Moon", qdrant_id="long", summary="x" * 160))
        await session.commit()
    with raises(Unsupported):
        await ground.migrate_memory_entity_grounding_v1(llm_caller=unexpected_call)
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
    with raises(Unsupported):
        await ground.migrate_memory_entity_grounding_v1(spawn_background=False)
    assert await ground.get_grounding_migration_state() is None
    with raises(Unsupported):
        await repair.migrate_memory_nondestructive_v2_1(spawn_vector_backfill=False)
    assert not backup_path(None).exists() and not audit_path(None).exists()
    assert await repair.get_migration_v2_1_report() is None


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
        from port_errors import Unsupported
        from sayu_compat import install
        from service_settings import management_scope
        from target_transport import command_reply

        data = Path.cwd() / "data"
        install("fixture", "", data, source_root=Path.cwd())
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")

        def maker():
            return identity_session(write=True)

    try:
        from gsuid_core.ai_core.memory.database import bulk_ops, mem_episode_entity_mentions
        from gsuid_core.ai_core.migrations import memory_entity_grounding_v1 as ground
        from gsuid_core.ai_core.migrations import memory_nondestructive_v2_1 as repair
        from gsuid_core.ai_core.state_store.models import AIPersistentState
        from gsuid_core.utils.database.models import CoreUser

        with nullcontext() if native else management_scope(writable=True):
            if native:
                async with db.engine.begin() as conn:
                    for model in (*bulk_ops.MEMORY_MODELS, CoreUser, AIPersistentState):
                        await conn.run_sync(model.__table__.create, checkfirst=True)
                    await conn.run_sync(mem_episode_entity_mentions.create, checkfirst=True)
            else:
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            with nullcontext() if native else binding_scope("101", "a", True, preferences=True):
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
                    with raises(Unsupported):
                        await ground.migrate_memory_entity_grounding_v1(spawn_background=False)
            return result
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
