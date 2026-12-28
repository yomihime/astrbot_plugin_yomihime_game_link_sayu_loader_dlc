"""Compare scoped thread recall, archived dialogue and knowledge pagination offline."""

import asyncio
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import timedelta, timezone
from importlib.util import find_spec
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import UUID

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_memory_writes_contract import SCOPE, START, edge  # noqa: E402
from contracts.ai.ai_timeline_contract import context, route  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_thread_handles_contract.py"):
    return (
        ("ai_core.memory.retrieval.thread_recall", script, (
            "session_aggregate_score expand_kept_sessions chrono_diverse_episodes "
            "recall_thread_candidates recall_span_threads sample_equidistant tokens_too_close "
            "format_utc_local_day filter_dm_thread_edges edge_state_tag compose_thread_summary"
        )),
        ("ai_core.planning.handle_resolver", script, (
            "kbdoc_char_offsets resolve_thread_handle resolve_episode_handle"
        )),
    )


async def seed(maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, AIMemThread
    from gsuid_core.ai_core.database.models import AIKnowledgeChunk

    async with maker() as sql:
        sql.add(AIMemThread(id="story", scope_key=SCOPE, title="Violet", aliases=["小紫"], summary="旅行",
                            first_at=START, last_at=START, episode_count=3, milestone_count=1, n_sessions=1,
                            participant_uids_json='["101"]'))
        for key, seconds, text in (("first", 0, "101: Violet"), ("part", 0, "101: Journey"),
                                   ("answer", 2, "assistant: Welcome"), ("next", 30, "101: Orchard")):
            sql.add(AIMemEpisode(id=key, qdrant_id=key, scope_key=SCOPE, speaker_ids=["101"], content=text,
                                 session_id="free" if key == "next" else "original",
                                 thread_id=None if key == "next" else "story",
                                 valid_at=START + timedelta(seconds=seconds), created_at=START))
        sql.add(edge("arrival", thread_id="story", edge_kind="milestone", source_episode_id="first",
                     event_at=START - timedelta(days=2)))
        sql.add(edge("follow", thread_id="story", resolution_state="staging"))
        await sql.commit()
    chunks = [AIKnowledgeChunk(id=f"doc#{i}", doc_id="doc", chunk_index=i, source=source, content=text)
              for i, source, text in ((2, "agent", "Second"), (1, "plugin", "ignored"), (0, "manual", "中文🌱"))]
    assert await AIKnowledgeChunk.upsert_many(chunks) == 3


async def recall():
    from gsuid_core.ai_core.memory.retrieval import thread_recall as api
    from gsuid_core.ai_core.memory.vector import ops

    report = dict(score=api.session_aggregate_score([0.1, 0.3]), empty=api.session_aggregate_score([]))
    assert report["score"] > 0.3 and report["empty"] == 0
    assert await api.recall_span_threads("", [], "", None) == ([], [])
    episodes, cues = await api.recall_span_threads("Violet", [SCOPE], "101", None)
    assert [ep["id"] for ep in episodes] == ["first", "next"] and cues[0]["turn_episode_id"] == "first"
    assert episodes[0]["event_at"] == "2024-12-30"
    report.update(episodes=episodes, cues=cues)
    # Supply ranks only. Resolve missing session IDs and expand full turns via SQL.
    hits = [dict(episodes[0], session_id="", content="truncated"),
            dict(episodes[1], id="orphan", session_id="", content="101: Lantern")]
    with patch.object(ops, "search_episodes", return_value=hits) as search:
        found = await api.recall_thread_candidates("Violet", [SCOPE], n=1, top_k=3, thread_bonus={"original": 1.0})
        search.assert_awaited_once_with("Violet", [SCOPE], top_k=3, score_threshold=0.0)
    assert {ep["id"] for ep in found} == {"first", "part", "next", "orphan"}
    assert all(ep["content"] != "truncated" for ep in found)
    report["candidates"] = found
    report["sample"] = api.expand_kept_sessions(["one", "absent", "two"], {"one": found, "two": found}, cap_per=2)
    assert len(report["sample"]) == 2
    assert api.sample_equidistant(found, 2) == [found[0], found[-1]]
    assert api.tokens_too_close({"Journey"}, {"Journey", "Violet"})
    fact = edge("tentative", resolution_state="staging")
    report["summary"] = api.compose_thread_summary("", milestones=[fact])
    assert api.edge_state_tag("staging") + fact.fact in report["summary"]
    assert api.format_utc_local_day(START) == "2025-01-01"
    return report


async def local_vectors(maker):
    if find_spec("qdrant_client") is None:
        return "sdk unavailable"
    from gsuid_core.ai_core.memory import vector
    from gsuid_core.ai_core.memory.database import AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval.thread_recall import recall_thread_candidates
    from gsuid_core.ai_core.rag import base
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider
    from gsuid_core.ai_core.rag.embedding_registry import EmbeddingProviderEntry, register_embedding_provider
    from gsuid_core.ai_core.rag.qlocal import LocalQdrant
    from gsuid_core.ai_core.rag.qmodels import Distance, Modifier, SparseVectorParams, VectorParams

    class Count(EmbeddingProvider):
        @property
        def dimension(self):
            return 3

        @property
        def max_input_tokens(self):
            return 8192

        def embed_sync(self, texts):
            return [[float(text.count(c)) for c in "甲乙丙"] for text in texts]

    key = str(UUID(int=63))
    async with maker() as sql:
        sql.add(AIMemEpisode(id=key, qdrant_id=key, scope_key=SCOPE, session_id="original", thread_id="story",
                             speaker_ids=["101"], content="101: 甲乙丙", valid_at=START + timedelta(minutes=1)))
        await sql.commit()
    register_embedding_provider(EmbeddingProviderEntry("count", Count, plugin="fixture"))
    base.embedding_provider = Count()
    base.client = LocalQdrant(Path(":memory:"))
    try:
        # Index just the short hit. Native startup would backfill every SQL
        # record and hide whether recall really expanded the matching session.
        await base.client.create_collection(
            collection_name=vector.MEMORY_EPISODES_COLLECTION,
            vectors_config={"dense": VectorParams(size=3, distance=Distance.COSINE)},
            sparse_vectors_config={"sparse": SparseVectorParams(modifier=Modifier.IDF)},
            on_disk_payload=False,
        )
        await vector.upsert_episode_vector(key, "甲", SCOPE, 100, ["101"])
        found = await recall_thread_candidates("甲", [SCOPE])
        assert {ep["id"] for ep in found} == {"first", "part", "next", key}
        assert next(ep["content"] for ep in found if ep["id"] == key) == "101: 甲乙丙"
        return found
    finally:
        await base.client.close()
        base.client = base.embedding_provider = None


@dataclass
class Call:
    deps: object
    tool_call_id: str = "fixture"
    messages: tuple = ()


async def handles():
    from gsuid_core.ai_core.buildin_tools import read_handle
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.planning import handle_resolver as api

    offsets = await api.kbdoc_char_offsets("doc")
    assert offsets == {0: 0, 2: 4}
    assert not await api.kbdoc_char_offsets("absent")
    for hid in ("episode:", "thread:", "thread:missing", "episode:missing", "kb_kbdoc:absent"):
        assert await api.resolve_handle(hid) is None
    report = dict(offsets=offsets)
    for hid in ("thread:story", "episode:first", "episode:answer", "kb_kbdoc:doc"):
        resolved = await api.resolve_handle(hid)
        assert resolved.size_bytes == len(resolved.payload_inline.encode())
        report[hid] = asdict(resolved)
    story = report["thread:story"]["payload_inline"]
    assert "旅行" in story and "Welcome" not in story
    assert "Welcome" in report["episode:first"]["payload_inline"]
    assert "助手旧回复" in report["episode:answer"]["payload_inline"]
    assert report["kb_kbdoc:doc"]["payload_inline"] == "中文🌱\nSecond"
    assert not await api.resolve_episode_handle("episode:first", max_valid_at=START - timedelta(seconds=1))
    cut = await api.resolve_episode_handle("episode:first", max_valid_at=START.replace(tzinfo=timezone.utc))
    assert "Journey" in cut.payload_inline and "Welcome" not in cut.payload_inline
    ctx = Call(ToolContext(ev=context().deps.ev, extra={"turn_clock": START.isoformat()}))
    report["read"] = await read_handle(ctx, handle_ids=["episode:first", "thread:story"])
    assert "Journey" in report["read"] and "Welcome" not in report["read"] and "旅行" in report["read"]
    report["page"] = await read_handle(ctx, "kb_kbdoc:doc", offset=offsets[2])
    assert "Second" in report["page"] and "中文" not in report["page"]
    return report


async def group_views(maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, AIMemThread
    from gsuid_core.ai_core.memory.retrieval import thread_recall as api
    from gsuid_core.ai_core.planning import handle_resolver as handles

    group = "group:room"
    async with maker() as sql:
        sql.add(AIMemThread(id="shared", scope_key=group, first_at=START, last_at=START, title="Garden",
                            summary="Combined", participant_uids_json='["101","102"]'))
        sql.add(AIMemEpisode(id="mixed", qdrant_id="mixed", scope_key=group, speaker_ids=["101", "102"],
                             content="One(101): Lilac\nTwo(102): Daisy", valid_at=START, thread_id="shared"))
        await sql.commit()
    fallback, cues = await api.recall_span_threads("Garden", [group], "101", "room")
    assert not cues and [item["id"] for item in fallback] == ["mixed"]
    assert not api.filter_dm_thread_edges([edge("unrelated", group)], user_entity_ids=frozenset())
    view = dict(viewer_user_id="101", is_private=True)
    result = {}
    for hid, resolve in (("episode:mixed", handles.resolve_episode_handle),
                         ("thread:shared", handles.resolve_thread_handle)):
        full = await resolve(hid)
        assert "Daisy" in full.payload_inline
        cropped = await resolve(hid, **view)
        assert "Lilac" in cropped.payload_inline and "Daisy" not in cropped.payload_inline
        assert "Combined" not in cropped.payload_inline
        result[hid] = asdict(cropped)
    return result


async def boundaries(maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval import thread_recall as api
    from gsuid_core.ai_core.planning import handle_resolver as handles
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from target_transport import command_reply

    with raises(Unsupported):
        await handles.resolve_handle("episode:first")
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True):
            assert not await handles.kbdoc_char_offsets("doc")
            assert await handles.resolve_handle("thread:story") is None
            assert await handles.resolve_handle("episode:first") is None
    with binding_scope("101", "a", True):
        assert not await handles.resolve_episode_handle("episode:mixed", viewer_user_id="101", is_private=True)
        assert not await handles.resolve_thread_handle("thread:shared", viewer_user_id="101", is_private=True)
        for call in (api.recall_thread_candidates("Violet", [SCOPE, "group:room"]),
                     api.recall_span_threads("Violet", [SCOPE], "102", None),
                     handles.resolve_thread_handle("thread:story", viewer_user_id="102"),
                     handles.resolve_episode_handle("episode:first", viewer_user_id="102")):
            with raises(Unsupported):
                await call
        with raises(Unsupported):
            await asyncio.create_task(handles.kbdoc_char_offsets("doc"))
        with command_reply(route(), ordered=True):
            assert await handles.resolve_handle("episode:first") is None
            assert await handles.resolve_handle("thread:story") is None
            assert not await handles.kbdoc_char_offsets("doc")
            with raises(Unsupported):
                await api.recall_span_threads("Violet", [SCOPE], "101", "room")
    # Both keys are authorized on this delivery, but the caller selected
    # only one. A reused session ID cannot pull the other key's rows in.
    with binding_scope("101", "a", True, preferences=True), command_reply(route(), ordered=True):
        async with maker() as sql:
            for key, scope in (("public", "group:room"), ("personal", "user_in_group:101@room")):
                sql.add(AIMemEpisode(id=key, scope_key=scope, qdrant_id=key, session_id="collision",
                                     content=f"One(101): {key}", speaker_ids=["101"], valid_at=START))
            await sql.commit()
        selected = await api.recall_thread_candidates("One", ["group:room"])
        assert [ep["id"] for ep in selected] == ["public"]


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
        from target_transport import command_reply

        data = Path.cwd() / "data"
        install("fixture", "", data, source_root=Path.cwd())
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")

        def maker():
            return identity_session(write=True)

    try:
        from gsuid_core.ai_core.memory.database import bulk_ops

        if native:
            async with db.engine.begin() as conn:
                for model in bulk_ops.MEMORY_MODELS:
                    await conn.run_sync(model.__table__.create, checkfirst=True)
        else:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        with nullcontext() if native else binding_scope("101", "a", True, preferences=True):
            await seed(maker)
            report = await recall()
            report.update(await handles())
            report["vectors"] = await local_vectors(maker)
            with nullcontext() if native else command_reply(route(), ordered=True):
                report.update(await group_views(maker))
        if not native:
            await boundaries(maker)
        return report
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={"vectors": ("qdrant_client", "sdk unavailable")})
