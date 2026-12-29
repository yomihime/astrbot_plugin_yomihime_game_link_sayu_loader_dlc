"""Offline differential for GsCore memory stores, vector retrieval, and local ranking."""

import asyncio
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from contracts.ai.fixtures import (
    counting_provider, in_memory, installed, managed_database, select_side, vector_index,
)
from contracts.support.worker_cases import compare_archive, denied, denied_call, refused


def probes(script="tests/contracts/ai/ai_retrieval_contract.py"):
    return (
        ("ai_core.rag.reranker", script, "get_reranker reset_reranker rerank_results"),
        ("ai_core.memory.vector", script, (
            "MEMORY_EPISODES_COLLECTION MEMORY_ENTITIES_COLLECTION MEMORY_EDGES_COLLECTION "
            "upsert_episode_vector upsert_entity_vector upsert_edge_vector search_episodes "
            "search_entities search_edges ensure_memory_collections"
        )),
        ("ai_core.memory.vector.ops", script, (
            "split_episode_role_chunks split_episode_vector_chunks episode_chunk_point_ids "
            "episode_vector_rewrite_ids rich_entity_tags normalize_entity_vector_summary "
            "build_edge_index_text embed_texts_dense retrieve_episode_dense_vectors delete_episode_vectors_by_ids"
        )),
        ("ai_core.memory.retrieval", script, "system1_search System1Result dual_route_retrieve MemoryContext"),
        ("ai_core.memory.retrieval.dual_route", script, (
            "MemoryContext PreferencePrompt coalesce_ts compute_edge_confidence dual_route_retrieve "
            "get_reranker schedule_touch_edges_accessed system1_search"
        )),
        ("ai_core.memory.retrieval.prompt_render", script, "MemoryContext.to_prompt_text"),
        ("ai_core.rag.base", script, (
            "get_dimension get_strict_dimension is_enable_ai is_enable_rerank get_point_id calculate_hash"
        )),
        ("ai_core.rag.qlocal", script, "LocalQdrant.local_collection_map LocalQdrant.close"),
    )


SCOPE = "user_global:fixture"
EPISODE, ENTITY, EDGE, TARGET = (str(UUID(int=i)) for i in range(1, 5))


@asynccontextmanager
async def native_database():
    from gsuid_core.ai_core.memory.database import AIMemPreference, fts, models
    from gsuid_core.ai_core.state_store.models import AIPersistentState
    from gsuid_core.utils.database.models import CoreUser

    async with in_memory(models.AIMemEpisode, models.AIMemEntity, models.AIMemEdge, models.AIMemThread,
                         CoreUser, AIPersistentState, AIMemPreference) as maker:
        with patch.object(fts, "_FTS_READY", False):
            yield maker


async def write_points():
    from gsuid_core.ai_core.memory import vector

    await vector.upsert_episode_vector(EPISODE, "甲甲乙", SCOPE, 100, ["fixture"])
    await vector.upsert_entity_vector(ENTITY, "甲", "甲甲甲乙", SCOPE, False, None, ["测试"], created_at_ts=100)
    await vector.upsert_edge_vector(EDGE, "甲喜欢丙", SCOPE, 100, None, ENTITY, TARGET)


async def query_points():
    from gsuid_core.ai_core.memory import retrieval, vector

    return dict(episodes=await vector.search_episodes("甲", [SCOPE]),
                entities=await vector.search_entities("甲", [SCOPE]),
                edges=await vector.search_edges("甲", [SCOPE]),
                system1=asdict(await retrieval.system1_search("甲", [SCOPE])))


async def disabled():
    from gsuid_core.ai_core import rag
    from gsuid_core.ai_core.memory import retrieval, vector
    from gsuid_core.ai_core.memory.retrieval import dual_route as route
    from gsuid_core.ai_core.memory.vector import ops
    from gsuid_core.ai_core.rag import reranker

    exports = {}
    for mod in (rag, vector, retrieval, route):
        exports[mod.__name__] = sorted(mod.__all__)
        assert all(hasattr(mod, key) for key in mod.__all__)
    assert route.get_reranker() is None and route.schedule_touch_edges_accessed([]) is None
    assert not rag.is_enable_ai()
    assert rag.get_dimension() == rag.DEFAULT_DIMENSION
    assert rag.client is rag.embedding_provider is rag.embedding_model is None
    try:
        rag.get_strict_dimension()
    except RuntimeError as exc:
        dimension_error = str(exc)
    else:
        raise AssertionError("strict dimension required an embedding provider")
    assert await vector.ensure_memory_collections() == []
    await write_points()
    result = await query_points()
    result["rag"] = dict(
        dimension=rag.get_dimension(), strict=dimension_error, point=rag.get_point_id("甲"),
        digest=rag.calculate_hash({"title": "库存", "count": 8}), rerank=rag.is_enable_rerank(),
        tools=await rag.search_tools("库存"), knowledge=await rag.query_knowledge("库存"),
        images=await rag.search_images("库存"), listed=await rag.get_image_list(),
        build_image=rag.build_image_text({}), build_knowledge=rag.build_knowledge_text({}),
        startup=await rag.init_all(), reranked=await rag.rerank_results("库存", []),
    )
    assert not any(result[key] for key in ("episodes", "entities", "edges"))
    reranker.reset_reranker()
    assert reranker.get_reranker() is None
    assert await reranker.rerank_results("test", [], 2) is None
    try:
        await ops.embed_texts_dense(["甲"])
    except RuntimeError as exc:
        result["uninitialized"] = str(exc)
    else:
        raise AssertionError("missing embedding provider")
    text = "甲乙丙\n" * 120
    result.update(exports=exports, roles=ops.split_episode_role_chunks(text, max_chars=60),
                  chunks=ops.split_episode_vector_chunks(text, max_chars=60),
                  ids=ops.episode_chunk_point_ids(EPISODE, text),
                  rewrite=sorted(ops.episode_vector_rewrite_ids([(EPISODE, text)], {EPISODE: 9})),
                  tags=ops.rich_entity_tags(["", None, "a", "a", "乙"]),
                  summary=ops.normalize_entity_vector_summary("甲乙丙", is_speaker=False),
                  index=ops.build_edge_index_text("甲喜欢乙", target_tags=["分类"]),
                  event=route.coalesce_ts(dict(valid_at_ts=12, event_at_ts=16)),
                  confidence=route.compute_edge_confidence(2, .5))
    return result


async def retrieve(query, intent="point_latest"):
    from gsuid_core.ai_core.memory.retrieval import dual_route_retrieve

    mem = await dual_route_retrieve(query, "fixture", enable_system2=True, inject_preferences=False, memory_intent=intent)
    context = asdict(mem)
    context["cover_ids"] = sorted(context["cover_ids"])
    return dict(context=context, prompt=mem.to_prompt_text(600, query=query))


async def lexical(maker):
    from gsuid_core.ai_core.memory.database.models import AIMemEpisode

    when = datetime(2025, 3, 7, tzinfo=timezone.utc)
    async with maker() as session:
        session.add(AIMemEpisode(id=TARGET, scope_key=SCOPE, qdrant_id=TARGET, content="stock ledger",
                                 speaker_ids=["fixture"], valid_at=when, created_at=when))
        await session.commit()
    found = await retrieve("stock")
    assert found["context"]["episodes"][0]["id"] == TARGET
    return dict(found=found, missing=await retrieve("absent"), none=await retrieve("stock", "none"))


async def local_vectors(unclosed=None):
    from gsuid_core.ai_core.memory import vector
    from gsuid_core.ai_core.memory.vector import ops
    from gsuid_core.ai_core.rag import base
    from gsuid_core.ai_core.rag.qlocal import LocalQdrant

    loader = unclosed is not None
    if loader:
        denied_call(lambda: LocalQdrant(Path("forbidden")))
        with patch.object(base, "embedding_provider", counting_provider()), refused():
            LocalQdrant(Path(":memory:"))
    async with vector_index(name="fixture"):
        collections = await vector.ensure_memory_collections(spawn_background=False)
        await write_points()
        points = await query_points()
        assert points["episodes"][0]["id"] == EPISODE
        assert points["entities"], "entity lookup"
        assert points["edges"], "edge lookup"
        payload = dict(created=collections, collections=sorted(base.client.local_collection_map()), points=points,
                       vectors=await ops.retrieve_episode_dense_vectors([EPISODE]), retrieved=await retrieve("甲"),
                       filtered=await vector.search_episodes("甲", [SCOPE], speaker_id="other"))
        assert payload["vectors"] and not payload["filtered"]
        assert payload["retrieved"]["prompt"] and payload["created"] == [vector.MEMORY_EPISODES_COLLECTION]
        if loader:
            from plugin_bindings import binding_scope

            await denied(lambda: vector.search_episodes("甲", ["user_global:other"]))
            with binding_scope("other", "example", True, writable=True), refused():
                await vector.search_episodes("甲", ["user_global:other"])
            await denied(lambda: asyncio.create_task(vector.search_episodes("甲", [SCOPE])))
            with patch.object(base, "client", object()), refused():
                await vector.search_episodes("甲", [SCOPE])
        await ops.delete_episode_vectors_by_ids([EPISODE])
        assert not await vector.search_episodes("甲", [SCOPE])
        if loader:
            other_client = LocalQdrant(Path(":memory:"))
            unclosed.append(other_client)
            with patch.object(base, "client", other_client):
                await vector.ensure_memory_collections(spawn_background=False)
                await write_points()
                assert other_client.local_collection_map()
        return payload


async def observe(kind, archive, sdk):
    select_side(kind, archive)
    if kind == "native":
        async with native_database() as maker:
            result = dict(disabled=await disabled(), lexical=await lexical(maker))
            if sdk:
                result["vectors"] = await local_vectors()
            return result

    from plugin_bindings import binding_scope

    unclosed = []
    async with installed() as runtime:
        from gsuid_core.ai_core.memory.retrieval import dual_route as route
        from plugin_ai.identity import identity_session

        result = dict(disabled=await disabled())
        await denied(lambda: retrieve("stock"))
        async with managed_database(runtime):
            with binding_scope("fixture", "example", True, writable=True):
                result["lexical"] = await lexical(lambda: identity_session(write=True))
                await denied(lambda: route.dual_route_retrieve("stock", "other", enable_system2=False))
                denied_call(lambda: route.schedule_touch_edges_accessed([EDGE]))
                if sdk:
                    result["vectors"] = await local_vectors(unclosed)
        if not sdk:
            assert "pydantic_ai" not in sys.modules
    for old in unclosed:
        assert old._client is None
        assert not old._inner._client.collections
        with refused():
            old.local_collection_map()
    return result


def run_case(parser):
    compare_archive(parser, observe, switch="--local-vectors")
