"""Compare private memory drawers, participants, entity edits and FTS repair offline."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from inspect import iscoroutinefunction, signature
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

SCOPE = "user_global:101"
START = datetime(2025, 3, 1, 8)


def probes(script="tests/contracts/ai/ai_curation_contract.py"):
    return (("webconsole.ai_memory_curation", script, (
        "EntityEdgeCounts ParticipantInfo ReconcileResult batch_entity_edge_counts load_entity_detail_payload "
        "merge_entity_records patch_entity_record reconcile_scope_index_full resolve_participants_batch "
        "resolve_thread_participants_batch split_entity_records"
    )),)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        stamp = START + timedelta(days=3)
        return stamp.replace(tzinfo=timezone.utc).astimezone(tz) if tz else stamp


async def seed(maker):
    from gsuid_core.ai_core.memory.database import AIMemEdge, AIMemEpisode, AIMemEntity, AIMemThread
    from gsuid_core.ai_core.memory.database import mem_episode_entity_mentions
    from gsuid_core.utils.database.models import CoreUser

    await CoreUser.insert_user("a", "101", None, "Local", "/api/local")
    async with maker() as sql:
        for key, name, uid, speaker, avatar in (
            ("alice", "Alice", "101", True, "1"),
            ("other", "Other name", "101", False, "/api/other"),
            ("rose", "Rose", "202", True, "https://example.invalid/rose"),
            ("place", "Garden", None, False, ""),
        ):
            row = AIMemEntity(id=key, scope_key=SCOPE, name=name, user_id=uid, is_speaker=speaker,
                              avatar_url=avatar, created_at=START, updated_at=START + timedelta(days=int(not speaker)),
                              qdrant_id=key)
            if key == "alice":
                row.set_aliases(["Lily"])
                row.set_pending_aliases([dict(alias=a, hits=1, windows=["one"]) for a in ("Daisy", "Orchid")])
            sql.add(row)
        thread = AIMemThread(id="story", scope_key=SCOPE, first_at=START, last_at=START)
        thread.set_participant_uids(["202", "101", "303"])
        sql.add(thread)
        for i in range(257):
            body = "Journey" if i == 256 else "Petals " + str(i) + " " + "草" * 260
            sql.add(AIMemEpisode(id=f"ep{i:03}", scope_key=SCOPE, content=body, qdrant_id=f"q{i:03}",
                                 valid_at=START + timedelta(minutes=i), created_at=START))
        await sql.flush()
        await sql.execute(mem_episode_entity_mentions.insert(), [
            {"episode_id": f"ep{i:03}", "entity_id": "alice"} for i in range(21)
        ])
        for i, (src, dst, state) in enumerate((
            ("alice", "alice", "active"), ("alice", "rose", "active"), ("place", "alice", "active"),
            ("alice", "rose", "staging"), ("alice", "alice", "contradicted"), ("rose", "alice", "retracted"),
            ("alice", "place", "superseded"), ("alice", "alice", "active"), ("rose", "place", "active"),
        )):
            sql.add(AIMemEdge(id=f"e{i}", qdrant_id=f"e{i}", scope_key=SCOPE, fact=f"fact {i}", thread_id=thread.id,
                              resolution_state=state, source_entity_id=src, target_entity_id=dst,
                              invalid_at=START if i == 7 else None, superseded_by_id="e2" if i == 6 else None,
                              valid_at=START + timedelta(minutes=i), created_at=START))
        await sql.commit()
    return thread


async def read(api, thread):
    assert api.__all__ == probes()[0][2].split()
    signatures = {name: str(signature(getattr(api, name))) for name in api.__all__
                  if iscoroutinefunction(getattr(api, name))}
    assert len(signatures) == 8
    assert not await api.batch_entity_edge_counts([])
    assert not await api.resolve_participants_batch([])
    assert not await api.resolve_thread_participants_batch([])
    assert await api.load_entity_detail_payload("missing") is None
    counts = await api.batch_entity_edge_counts(["alice", "place", "", "missing", "alice"])
    assert counts["alice"] == api.EntityEdgeCounts(self_edge_count=3, relation_edge_count=5)
    assert counts["missing"] == api.EntityEdgeCounts(self_edge_count=0, relation_edge_count=0)
    detail = await api.load_entity_detail_payload("alice")
    assert [len(detail[key]) for key in (
        "edges", "self_attributes", "relations", "rumors_and_conflicts", "history_edges"
    )] == [8, 1, 2, 2, 3]
    assert [e["direction"] for e in detail["relations"]] == ["incoming", "outgoing"]
    assert len(detail["episodes"]) == 20 and detail["episodes"][0]["id"] == "ep020"
    assert all(len(row["content"]) == 240 for row in detail["episodes"])
    participants = await api.resolve_participants_batch([
        (SCOPE, [" 202", "", "101 ", "303", "101"]), (SCOPE, []), ("", ["101"]),
    ])
    assert participants == [[
        api.ParticipantInfo(user_id="202", name="Rose", avatar_url="https://example.invalid/rose"),
        api.ParticipantInfo(user_id="101", name="Alice", avatar_url="/api/local"),
        api.ParticipantInfo(user_id="303", name="303", avatar_url=""),
    ], [], [api.ParticipantInfo(user_id="101", name="Local", avatar_url="/api/local")]], participants
    assert await api.resolve_thread_participants_batch([thread]) == {"story": participants[0]}
    return dict(signatures=signatures, counts=counts, detail=detail, participants=participants)


async def edit(api):
    from gsuid_core.ai_core.memory.database import fts
    from gsuid_core.ai_core.rag import base

    assert base.client is None
    failures = [
        await api.merge_entity_records("alice", "alice"),
        await api.merge_entity_records("missing", "alice"),
        await api.merge_entity_records("alice", "missing"),
        await api.patch_entity_record("missing", name="Test"),
        await api.patch_entity_record("alice", name="  "),
        await api.patch_entity_record("alice", name="Rose"),
        await api.patch_entity_record("alice", name="Invalid", entity_kind="item"),
        await api.split_entity_records("alice", edge_ids=[], new_name="One"),
        await api.split_entity_records("alice", edge_ids=["e1"], new_name="Garden"),
    ]
    assert all(not ok and reason and payload is None for ok, reason, payload in failures)
    with patch.object(api, "datetime", Clock), patch.object(api, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=9))):
        ok, reason, renamed = await api.patch_entity_record("alice", name="  Iris ", summary=" hello ")
        assert ok and reason == "ok" and renamed["aliases"] == ["Lily", "Alice"]
        ok, reason, edited = await api.patch_entity_record(
            "alice", aliases=[" Iris ", "Lily", ""], promote_pending_alias="Daisy", dismiss_pending_alias="Orchid")
        assert ok and edited["aliases"] == ["Lily", "Daisy"] and not edited["pending_aliases"]
        ok, reason, moved = await api.split_entity_records("alice", edge_ids=["e0", "e2", "e2"], new_name="Tree",
                                                          entity_kind="ITEM", summary=" Maple ")
        assert ok and moved["moved_edges"] == 2 and moved["new_entity"]["entity_kind"] == "item"
    assert (await api.batch_entity_edge_counts(["alice"]))["alice"]["relation_edge_count"] == 4
    assert not await fts.match_episode_ids([SCOPE], ["journeys"], 1)
    repaired = await api.reconcile_scope_index_full(SCOPE)
    assert set(repaired) == set(api.ReconcileResult.__annotations__) and repaired.pop("elapsed_ms") >= 0
    assert repaired == dict(scope_key=SCOPE, fts_rows=257, vectors_repaired=0)
    assert await fts.match_episode_ids([SCOPE], ["journeys"], 1) == ["ep256"]
    return dict(failures=failures, renamed=renamed, edited=edited, moved=moved, repaired=repaired)


async def index_rollback(api, maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts

    # Leave a stale FTS-only posting, then fail after replacing the first page.
    orphan = await AIMemEpisode.create_episode(SCOPE, "Blossom", ["101"], START)
    async with maker() as sql:
        await sql.delete(await sql.get(AIMemEpisode, orphan.id))
        await sql.commit()
    assert await fts.match_episode_ids([SCOPE], ["blossoms"], 1) == [orphan.id]
    original = api.index_episodes

    class PageFailure(RuntimeError):
        pass

    async def fail_after_page(session, rows):
        assert len(rows) == 256
        await original(session, rows)
        raise PageFailure("interrupted after private FTS page")

    with patch.object(api, "index_episodes", fail_after_page), raises(PageFailure):
        await api.reconcile_scope_index_full(SCOPE)
    assert await fts.match_episode_ids([SCOPE], ["blossoms"], 1) == [orphan.id]
    assert await fts.match_episode_ids([SCOPE], ["journeys"], 1) == ["ep256"]
    assert (await api.reconcile_scope_index_full(SCOPE))["fts_rows"] == 257
    assert not await fts.match_episode_ids([SCOPE], ["blossoms"], 1)


async def inconsistent_links(api, maker):
    """A legacy edge, mention or secondary reference may cross private scopes."""
    from gsuid_core.ai_core.memory.database import AIMemEntity, AIMemEdge, AIMemThread, mem_episode_entity_mentions
    from port_errors import Unsupported
    from sqlmodel import select

    async with maker() as sql:
        sql.add(AIMemThread(id="elsewhere", scope_key="group:room"))
        sql.add(AIMemEntity(id="mention", scope_key="group:room", name="Mention", qdrant_id="mention"))
        for key in ("endpoint", "linked"):
            sql.add(AIMemEntity(id=key, scope_key=SCOPE, name=key, qdrant_id=key))
        await sql.flush()
        sql.add(AIMemEdge(id="bad", scope_key=SCOPE, source_entity_id="endpoint", target_entity_id="room",
                          fact="cross-scope edge", qdrant_id="bad"))
        sql.add(AIMemEdge(id="ref", scope_key=SCOPE, source_entity_id="linked", target_entity_id="linked",
                          fact="cross-scope thread", thread_id="elsewhere", qdrant_id="ref"))
        await sql.execute(mem_episode_entity_mentions.insert(), dict(entity_id="mention", episode_id="ep001"))
        await sql.commit()
    with raises(Unsupported):
        await api.batch_entity_edge_counts(["endpoint"])
    with raises(Unsupported):
        await api.load_entity_detail_payload("endpoint")
    # The drawer rejects the thread after the SQL flush. Neither the entity
    # rename nor the attempted new split entity should survive the failure.
    with raises(Unsupported):
        await api.patch_entity_record("linked", name="Rejected")
    with raises(Unsupported):
        await api.split_entity_records("linked", edge_ids=["ref"], new_name="Uncommitted")
    async with maker() as sql:
        assert (await sql.get(AIMemEntity, "linked")).name == "linked"
        assert (await sql.get(AIMemEdge, "ref")).source_entity_id == "linked"
        assert not (await sql.execute(select(AIMemEntity.id).where(AIMemEntity.name == "Uncommitted"))).first()


async def boundaries(api, maker):
    from contracts.ai.ai_timeline_contract import route
    from gsuid_core import ai_core
    from gsuid_core.ai_core.memory.database import AIMemEntity, AIMemEpisode, AIMemThread, fts
    from gsuid_core.ai_core.rag import base
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from target_transport import command_reply

    with raises(Unsupported):
        await api.resolve_participants_batch([])
    with binding_scope("101", "a", True):
        before = await api.load_entity_detail_payload("alice")
        for call in (
            api.patch_entity_record("alice", name="Denied"), api.merge_entity_records("alice", "place"),
            api.split_entity_records("alice", edge_ids=["e1"], new_name="Denied"),
            api.reconcile_scope_index_full(SCOPE), asyncio.create_task(api.load_entity_detail_payload("alice")),
        ):
            with raises(Unsupported):
                await call
    with binding_scope("101", "a", True, preferences=True):
        for call in (
            api.patch_entity_record("rose", name="Denied"), api.merge_entity_records("alice", "place"),
            api.split_entity_records("alice", edge_ids=["e1", "e8"], new_name="Denied"),
            api.reconcile_scope_index_full(SCOPE, vectors_only=True),
            api.resolve_participants_batch([(SCOPE, ["101"]), ("group:room", ["202"])]),
            api.resolve_thread_participants_batch([AIMemThread(scope_key="group:room")]),
        ):
            with raises(Unsupported):
                await call
        with patch.object(base, "client", object()):
            with raises(Unsupported):
                await api.reconcile_scope_index_full(SCOPE)
            with raises(Unsupported):
                await api.patch_entity_record("alice", name="Denied")
        stores = {object(): (("a", "101", "another-bot", ""), None, None)}
        with patch.object(ai_core, "_local_vectors", stores, create=True), raises(Unsupported):
            await api.patch_entity_record("alice", summary="Denied")
        assert await api.load_entity_detail_payload("alice") == before
        with command_reply(dict(route(), actor_id="102"), ordered=True), raises(Unsupported):
            await api.batch_entity_edge_counts(["alice"])
        with command_reply(route(), ordered=True):
            ep = await AIMemEpisode.create_episode("group:room", "Orchid", ["101"], START)
            async with maker() as sql:
                sql.add(AIMemEntity(id="room", scope_key="group:room", name="Group", user_id="101", qdrant_id="room"))
                await sql.commit()
            assert (await api.resolve_participants_batch([("group:room", ["101"])]))[0][0]["name"] == "Group"
            ok, _, detail = await api.patch_entity_record("room", summary="New summary")
            assert ok and detail["summary"] == "New summary"
            for call in (
                api.load_entity_detail_payload("alice"), api.batch_entity_edge_counts(["room", "alice"]),
                api.patch_entity_record("room", aliases=["Alias"]), api.patch_entity_record("alice", name="Denied"),
                api.reconcile_scope_index_full(SCOPE),
            ):
                with raises(Unsupported):
                    await call
        await index_rollback(api, maker)
        await inconsistent_links(api, maker)
        with command_reply(route(), ordered=True):
            assert await fts.match_episode_ids(["group:room"], ["orchids"], 1) == [ep.id]
            with raises(Unsupported):
                await api.load_entity_detail_payload("mention")
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True):
            assert await api.load_entity_detail_payload("alice") is None
            assert await api.resolve_participants_batch([("user_global:" + actor, ["101"])]) == [
                [dict(user_id="101", name="101", avatar_url="")]
            ]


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
        from gsuid_core.ai_core.memory.database import bulk_ops, mem_episode_entity_mentions
        from gsuid_core.webconsole import ai_memory_curation as api

        if native:
            from gsuid_core.utils.database.models import CoreUser

            async with db.engine.begin() as conn:
                for model in (*bulk_ops.MEMORY_MODELS, CoreUser):
                    await conn.run_sync(model.__table__.create, checkfirst=True)
                await conn.run_sync(mem_episode_entity_mentions.create, checkfirst=True)
        else:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        with nullcontext() if native else binding_scope("101", "a", True, writable=True):
            thread = await seed(maker)
        with nullcontext() if native else binding_scope("101", "a", True, preferences=True):
            report = await read(api, thread)
            report.update(await edit(api))
        if not native:
            await boundaries(api, maker)
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()
    if not native:
        from port_errors import Unsupported

        with binding_scope("101", "a", True), raises(Unsupported):
            await api.batch_entity_edge_counts([])
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
