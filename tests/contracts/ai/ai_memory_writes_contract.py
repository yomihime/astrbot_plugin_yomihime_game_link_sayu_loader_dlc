"""Compare scoped memory SQL, relationships, private timestamps and FTS rollback offline."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from itertools import count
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
START = datetime(2025, 1, 1, 12)
NOW = START + timedelta(days=75)


def probes(script="tests/contracts/ai/ai_memory_writes_contract.py"):
    return (("ai_core.memory.database.models", script, (
        "AIMemEpisode.assign_thread AIMemEpisode.get_speaker_map_by_ids AIMemEpisode.purge_episodes_by_ids "
        "AIMemEntity.find_existing AIMemEntity.prefetch_hybrid_name_ids AIMemEntity.extract_and_upsert "
        "AIMemEntity.purge_orphans_by_ids AIMemEntity.collect_capacity_overflow AIMemEntity.get_created_ts_map "
        "AIMemEdge.touch_accessed AIMemEdge.apply_decay AIMemEdge.expire_due_edges "
        "AIMemEdge.archive_stale_staging_edges AIMemEdge.purge_by_ids AIMemEdge.collect_capacity_overflow "
        + " ".join(read_cases(None))
    )),)


def read_cases(ep, scope=SCOPE):
    one, many = dict(scope_key=scope), dict(scope_keys=[scope])
    date_range = dict(start=START, end=NOW)
    period = dict(start_at=START, end_at=NOW)
    thread = dict(thread_id="thread")
    return {
        "AIMemEpisode.get_by_id": dict(episode_id="next"),
        "AIMemEpisode.get_one": dict(episode_id="next"),
        "AIMemEpisode.search_by_all_tokens": dict(one, tokens=["Journey"]),
        "AIMemEpisode.search_by_valid_at_range": dict(one, **date_range),
        "AIMemEpisode.search_by_valid_at_range_scopes": dict(many, **date_range),
        "AIMemEpisode.list_recent_by_scopes": many,
        "AIMemEpisode.list_timeline_by_scopes": many,
        "AIMemEpisode.list_turn_context_for_episode": dict(ep=ep),
        "AIMemEpisode.list_following_assistant_map": dict(many, user_episodes=[ep]),
        "AIMemEpisode.count_by_valid_at_range": dict(one, **date_range),
        "AIMemEpisode.search_user_day_openers": dict(one, **date_range),
        "AIMemEpisode.neighbors_by_time": dict(one, valid_at=START),
        "AIMemEpisode.list_by_scope": one,
        "AIMemEpisode.list_by_thread": dict(one, **thread),
        "AIMemEpisode.get_period_stats": dict(many, **period),
        "AIMemEpisode.list_ingested_documents": one,
        "AIMemEpisode.list_ingested_document_heads": one,
        "AIMemEpisode.list_document_chunks": dict(one, title="Trip"),
        "AIMemEpisode.list_by_sessions": dict(session_ids=["first-session"]),
        "AIMemEpisode.session_map_by_ids": dict(episode_ids=["first", "next"]),
        "AIMemEpisode.list_threadless_sessions": one,
        "AIMemEntity.find_by_user_id": dict(one, user_id="101"),
        "AIMemEntity.list_speakers_by_scope": one,
        "AIMemEntity.list_top_topics_in_period": dict(many, **period),
        "AIMemEntity.get_frequent_names": one,
        "AIMemEntity.get_names_by_ids": dict(entity_ids=["violet", "daisy"]),
        "AIMemEntity.list_distinct_scope_keys": {},
        "AIMemEntity.list_catalog_by_scopes": many,
        "AIMemEntity.list_in_date_range_by_scopes": dict(many, start_dt=START, end_dt=NOW),
        "AIMemEntity.list_page_by_scope": dict(one, offset=0, limit=2),
        "AIMemEntity.get_group_scopes_for_user": dict(user_id="101"),
        "AIMemEntity.get_ids_for_user_in_scopes": dict(many, user_id="101"),
        "AIMemThread.get_by_id": thread,
        "AIMemThread.list_in_period": dict(many, **period),
        "AIMemThread.list_by_scope": one,
        "AIMemThread.list_by_scopes": many,
        "AIMemThread.list_active": one,
        "AIMemThread.list_active_or_dormant": one,
        "AIMemEdge.get_for_entities": dict(one, entity_ids=["violet"]),
        "AIMemEdge.list_pair_versions": dict(one, pairs=[("violet", "daisy")]),
        "AIMemEdge.list_thread_milestones": dict(one, **thread),
        "AIMemEdge.list_milestones_for_threads": dict(many, thread_ids=["thread"]),
        "AIMemEdge.list_active_facts_for_threads": dict(many, thread_ids=["thread"]),
        "AIMemEdge.list_by_scopes_date_range": dict(many, start_dt=START, end_dt=NOW),
        "AIMemEdge.list_active_by_scopes": many,
        "AIMemEdge.prefetch_active_edges": dict(one, source_entity_ids=["violet"]),
        "AIMemEdge.search_by_tokens": dict(one, tokens=["Violet"]),
        "AIMemEdge.get_confidence_inputs": dict(edge_ids=["one", "two"]),
    }


def observed(value):
    from sqlmodel import SQLModel

    if isinstance(value, SQLModel):
        return value.model_dump(mode="json", exclude={"created_at", "updated_at"})
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: observed(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [observed(item) for item in value]
    if isinstance(value, frozenset):
        return sorted(value)
    return value


async def reads():
    from gsuid_core.ai_core.memory.database import models

    ep = await models.AIMemEpisode.get_by_id("next")
    results = {}
    for key, fields in read_cases(ep).items():
        model, method = key.split(".")
        results[key] = observed(await getattr(getattr(models, model), method)(**fields))
    assert results["AIMemEpisode.list_document_chunks"][0]["id"] == "first"
    assert results["AIMemThread.get_by_id"]["milestone_count"] == 2
    assert results["AIMemEntity.get_ids_for_user_in_scopes"] == [str(UUID(int=99))]
    assert [row["id"] for row in results["AIMemEntity.list_page_by_scope"]] == ["daisy", str(UUID(int=99))]
    assert results["AIMemEdge.list_active_facts_for_threads"]["thread"][0]["id"] == "four"
    return results


def edge(eid, scope=SCOPE, *, offset=0, **fields):
    from gsuid_core.ai_core.memory.database import AIMemEdge

    return AIMemEdge(id=eid, qdrant_id="vector-" + eid, scope_key=scope, fact="Violet met Daisy",
                     source_entity_id="violet", target_entity_id="daisy", created_at=START,
                     valid_at=START + timedelta(minutes=offset), **fields)


async def seed(maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, AIMemEntity, AIMemThread, fts
    from gsuid_core.ai_core.memory.database import mem_episode_entity_mentions as mentions

    async with maker() as sql:
        episodes = [AIMemEpisode(id=eid, qdrant_id=eid, scope_key=SCOPE, speaker_ids=["101"], content=content,
                                 session_id=eid + "-session", thread_id="thread" if eid == "first" else None,
                                 valid_at=START + timedelta(minutes=i), created_at=START)
                    for i, (eid, content) in enumerate((("first", "101: 【文档】Trip\nJourney"), ("next", "101: Blossom")))]
        sql.add_all(episodes)
        await fts.index_episodes(sql, episodes)
        sql.add(AIMemThread(id="thread", scope_key=SCOPE, first_at=START, last_at=START, milestone_count=2))
        for name in ("Violet", "Daisy", "Loose"):
            sql.add(AIMemEntity(id=name.lower(), qdrant_id=name.lower(), name=name, scope_key=SCOPE,
                                created_at=START, updated_at=START))
        await sql.flush()
        sql.add_all([edge("one", thread_id="thread", edge_kind="milestone"),
                     edge("two", thread_id="thread", edge_kind="milestone", offset=1),
                     edge("three", expired_at=START + timedelta(days=5), offset=2),
                     edge("four", thread_id="thread", resolution_state="staging", offset=3)])
        await sql.execute(mentions.insert(), [dict(episode_id="first", entity_id=eid) for eid in ("loose", "violet")])
        await sql.commit()


async def entities(maker):
    from gsuid_core.ai_core.memory.database import AIMemEntity as Entity, bulk_ops, models

    assert (await Entity.find_existing(SCOPE, "Violet")).id == "violet"
    assert await Entity.find_existing(SCOPE, "Unseen") is None
    data = [dict(name="user_101", is_speaker=True, user_id="101", summary="Reader"),
            dict(name="Daisy", tag=["flower"], summary="Garden")]
    report = dict(prefetch=await Entity.prefetch_hybrid_name_ids(SCOPE, data))
    assert data[0]["name"] == "101" and not report["prefetch"]

    # Pagination orders only by updated_at. Give the two writes distinct
    # instants even on a system whose wall clock returns the same tick twice.
    ticks = count(1)

    class EntityClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = START.replace(tzinfo=timezone.utc) + timedelta(seconds=next(ticks))
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    async with maker() as sql:
        with (
            patch.object(models, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=99))),
            patch.object(models, "datetime", EntityClock),
        ):
            names, payloads, created = await Entity.extract_and_upsert(sql, SCOPE, data, "next", ["101"])
        await sql.commit()
    assert created == 1 and names["Daisy"] == "daisy" and len(payloads) == 2
    for payload in payloads:
        assert payload.pop("created_at_ts") is not None
    report.update(names=names, payloads=payloads, created=created)
    report["mentions"] = sorted(await bulk_ops.list_mentions(["next"]), key=lambda item: item["entity_id"])
    assert len(report["mentions"]) == 2
    async with maker() as sql:
        result = await Entity.extract_and_upsert(sql, SCOPE, [dict(name="Alias", kind="person")],
                                                "next", [], hybrid_name_ids={"Alias": "daisy"})
        assert result[0] == {"Alias": "daisy"} and result[2] == 0
        await sql.rollback()
    report["entity_overflow"] = await Entity.collect_capacity_overflow(3)
    assert report["entity_overflow"] == [("loose", SCOPE, "loose")]
    assert await Entity.purge_orphans_by_ids(["loose"]) == 1
    assert await bulk_ops.list_mentions(["first"]) == [dict(episode_id="first", entity_id="violet")]
    assert await Entity.find_existing(SCOPE, "Loose") is None
    return report


async def graph(maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, AIMemEdge, AIMemThread, AIMemEntity
    from gsuid_core.ai_core.memory.database import bulk_ops, fts

    report = dict(assigned=await AIMemEpisode.assign_thread("next", "thread"),
                  missing=await AIMemEpisode.assign_thread("missing", "thread"),
                  speakers=await AIMemEpisode.get_speaker_map_by_ids(["next", "missing"]),
                  times=await AIMemEntity.get_created_ts_map(["violet", "missing"]))
    assert report["assigned"] and not report["missing"]
    assert (await AIMemEpisode.get_by_id("next")).thread_id == "thread"
    assert report["speakers"] == {"next": ["101"]} and report["times"] == {"violet": 1735732800.0}
    report["edge_overflow"] = await AIMemEdge.collect_capacity_overflow(2)
    await AIMemEdge.touch_accessed(["two"])
    report["decayed"] = await AIMemEdge.apply_decay(decay_factor=0.7, scope_prefix="user_global:")
    report["expired"] = await AIMemEdge.expire_due_edges(now=NOW)
    report["staging"] = await AIMemEdge.archive_stale_staging_edges(now=NOW)
    assert report["decayed"] == 3 and report["expired"][0][0] == "vector-three"
    assert report["staging"][0][0] == "vector-four"
    assert await AIMemEdge.purge_by_ids(["vector-one"]) == 1
    assert (await AIMemThread.get_by_id("thread")).milestone_count == 1
    async with maker() as sql:
        assert await sql.get(AIMemEdge, "one") is None
        rows = [await sql.get(AIMemEdge, key) for key in ("two", "three", "four")]
        report["edges"] = [(r.id, r.resolution_state, r.decay_score, r.last_accessed is not None) for r in rows]
    assert report["edges"][0] == ("two", "active", 1.0, True)

    original = fts.delete_episode_ids

    async def interrupt(session, ids):
        await original(session, ids)
        raise RuntimeError("interrupted after index delete")

    with patch.object(fts, "delete_episode_ids", interrupt), raises(RuntimeError):
        await AIMemEpisode.purge_episodes_by_ids(["first"])
    assert await fts.match_episode_ids([SCOPE], ["journeys"], 5) == ["first"]
    assert await bulk_ops.list_mentions(["first"]) and await AIMemEpisode.get_by_id("first")
    report["purged"] = await AIMemEpisode.purge_episodes_by_ids(["first", "first"])
    assert report["purged"] == 2 and not await bulk_ops.list_mentions(["first"])
    assert not await AIMemEpisode.get_by_id("first") and not await fts.match_episode_ids([SCOPE], ["journeys"], 5)
    return report


async def boundaries():
    from contracts.ai.ai_timeline_contract import route
    from gsuid_core.ai_core.memory import privacy
    from gsuid_core.ai_core.memory.database import AIMemEpisode as Episode, AIMemEntity as Entity, AIMemEdge as Edge
    from gsuid_core.ai_core.memory.database import AIMemThread, fts, models
    from plugin_ai.identity import identity_session
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from target_transport import command_reply

    with binding_scope("101", "a", True):
        assert (await Entity.find_existing(SCOPE, "Violet")).id == "violet"
        for call in (Episode.assign_thread("next", "thread"), Episode.purge_episodes_by_ids(["next"]),
                     Edge.touch_accessed(["two"]), Edge.apply_decay(), Edge.purge_by_ids(["vector-two"])):
            with raises(Unsupported):
                await call
        async with identity_session() as sql:
            with raises(Unsupported):
                await Entity.extract_and_upsert(sql, SCOPE, [], "next", [])
    with binding_scope("101", "a", True, preferences=True):
        with command_reply(route("room2"), ordered=True):
            room = "group:room2"
            ep = await Episode.create_episode(room, "101: Journey", ["101"], START)
            async with identity_session(write=True) as sql:
                for key, scope in (("local", room), ("own-bot", "self:bot:persona"), ("other-bot", "self:bot2")):
                    sql.add(Entity(id=key, name=key, scope_key=scope, created_at=START, qdrant_id=key))
                sql.add(AIMemThread(id="other-thread", scope_key=room))
                sql.add(edge("other", room, expired_at=START))
                await sql.commit()
            assert await privacy.load_episode_speaker_map(["next", ep.id]) == {ep.id: ["101"]}
            assert set(await Entity.get_created_ts_map(["local", "violet", "other-bot", "own-bot"])) == {"local", "own-bot"}
            old = [dict(id=eid, scope_key="self:bot") for eid in ("own-bot", "other-bot", "violet")]
            assert set(await privacy._load_missing_self_entity_ts(old, 1)) == {"own-bot"}
        with command_reply(route(), ordered=True):
            assert not await privacy.load_episode_speaker_map([ep.id])
            assert not await Entity.get_created_ts_map(["local"])
        assert await Episode.get_speaker_map_by_ids([ep.id, "next"]) == {"next": ["101"]}
        assert set(await Entity.get_created_ts_map(["local", "violet", "own-bot"])) == {"violet"}
        assert await Episode.get_by_id(ep.id) is None and await AIMemThread.get_by_id("other-thread") is None
        assert await Episode.session_map_by_ids([ep.id, "next"]) == {"next": "next-session"}
        assert not await Episode.list_by_sessions([ep.session_id])
        assert await Entity.get_names_by_ids(["local", "violet"]) == {"violet": "Violet"}
        assert set(await Edge.get_confidence_inputs(["two", "other"])) == {"two"}
        assert await Entity.list_distinct_scope_keys() == [SCOPE]
        async with identity_session(write=True) as sql:
            # Imported data may include another speaker in the same scope,
            # or an old edge pointing into a different conversation.
            sql.add(Entity(id="guest", name="Guest", scope_key=SCOPE, user_id="102", is_speaker=True,
                           qdrant_id="guest"))
            sql.add(edge("legacy", thread_id="other-thread"))
            await sql.commit()
        async with identity_session(write=True) as sql:
            with raises(Unsupported):
                await Entity.extract_and_upsert(sql, SCOPE, [dict(name="New"), dict(name="Guest")],
                                                "next", [], hybrid_name_ids={})
            await sql.commit()
        assert await Entity.find_existing(SCOPE, "New") is None
        for key, fields in read_cases(ep, room).items():
            if {"scope_key", "scope_keys", "ep"}.intersection(fields):
                model, method = key.split(".")
                with raises(Unsupported):
                    await getattr(getattr(models, model), method)(**fields)
        for call in (Episode.get_session(ep.session_id), Episode.get_one(ep.id), Entity.get_group_scopes_for_user("102"),
                     Episode.create_episode(SCOPE, "bad", [], START, thread_id="other-thread"),
                     Episode.create_episodes_bulk(SCOPE, [dict(content="bad", speaker_ids=[], valid_at=START)],
                                                  thread_id="other-thread")):
            with raises(Unsupported):
                await call
        for call in (Episode.assign_thread("next", "other-thread"), Episode.assign_thread(ep.id, "thread"),
                     Episode.purge_episodes_by_ids(["next", ep.id]), Entity.find_existing(room, "local"),
                     Entity.purge_orphans_by_ids(["local"]), Entity.purge_orphans_by_ids(["violet"]),
                     Edge.touch_accessed(["legacy", "other"]), Edge.purge_by_ids(["vector-two", "vector-other"]),
                     Edge.purge_by_ids(["vector-legacy"]),
                     Edge.apply_decay(scope_prefix="group:room2")):
            with raises(Unsupported):
                await call
        with raises(Unsupported):
            await asyncio.create_task(Episode.purge_episodes_by_ids(["next"]))
        with raises(Unsupported):
            await Entity.extract_and_upsert(object(), SCOPE, [], "next", [])
        async with identity_session(write=True) as sql:
            for call in (Entity.extract_and_upsert(sql, SCOPE, [], ep.id, []),
                         Entity.extract_and_upsert(sql, SCOPE, [dict(name="x", user_id="102")], "next", []),
                         Entity.extract_and_upsert(sql, SCOPE, [], "next", [], hybrid_name_ids={"x": "local"})):
                with raises(Unsupported):
                    await call
        with raises(Unsupported):
            await Entity.extract_and_upsert(sql, SCOPE, [], "next", [])
        assert not await Edge.expire_due_edges(now=NOW)
        await Edge.apply_decay()
        async with identity_session() as sql:
            assert (await sql.get(Edge, "legacy")).last_accessed is None
        assert await fts.match_episode_ids([SCOPE], ["blossoms"], 1) == ["next"]
        with command_reply(route("room2"), ordered=True):
            assert await fts.match_episode_ids([room], ["journeys"], 1) == [ep.id]
            async with identity_session() as sql:
                untouched = await sql.get(Edge, "other")
                assert untouched.last_accessed is None and untouched.invalid_at is None and untouched.decay_score == 1.0
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True, preferences=True):
            assert not await Episode.get_speaker_map_by_ids(["next"])
            assert not await Entity.get_created_ts_map(["violet"])
            with raises(Unsupported):
                await Episode.purge_episodes_by_ids(["next"])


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
        from gsuid_core.ai_core.memory.database import AIMemEdge, bulk_ops, mem_episode_entity_mentions

        if native:
            async with db.engine.begin() as conn:
                for model in bulk_ops.MEMORY_MODELS:
                    await conn.run_sync(model.__table__.create, checkfirst=True)
                await conn.run_sync(mem_episode_entity_mentions.create, checkfirst=True)
        else:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        with nullcontext() if native else binding_scope("101", "a", True, preferences=True):
            await seed(maker)
            report = await entities(maker)
            report["reads"] = await reads()
            report.update(await graph(maker))
        if not native:
            await boundaries()
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()
    if not native:
        from port_errors import Unsupported

        with raises(Unsupported):
            await AIMemEdge.touch_accessed([])
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
