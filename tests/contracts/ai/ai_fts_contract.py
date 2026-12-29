"""Offline FTS5 indexing, artifact reconciliation, lexical recall and private store access."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from contracts.ai.fixtures import (
    in_memory,
    installed,
    managed_database,
    memory_database,
    memory_scope,
    select_side,
)
from contracts.support.worker_cases import denied, denied_call, raises, refused


def probes(script="tests/contracts/ai/ai_fts_contract.py::ai_lexical"):
    return (
        ("ai_core.memory.database.fts", script, (
            "fts_supported ensure_fts_table index_episode index_episodes delete_episode_ids match_episode_ids"
        )),
        ("ai_core.memory.retrieval.lexical", script, (
            "extra_tokens_from_hits memory_scope_key turn_near_seed expand_topic_session_turns lexical_search_episodes "
            "attribute_pin_episodes episodes_in_time_window user_episodes_chrono_sample spread_topic_episodes "
            "compact_event_lines build_fact_sweep expand_lexical_recall"
        )),
    )


@asynccontextmanager
async def reference(*extra_models):
    from gsuid_core.ai_core.planning import outputs_fts as fts
    from gsuid_core.ai_core.planning.models import AIAgentArtifact
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord

    root = Path.cwd() / "artifacts"
    async with in_memory(AIAgentArtifact, AIToolOutputRecord, *extra_models, checkfirst=False):
        store = fts.OutputsFtsStore(Path.cwd() / "test.db")
        try:
            with patch.object(fts, "ARTIFACT_ROOT", root), patch.object(fts, "_DEFAULT_STORE", store):
                yield root
        finally:
            store.close()


async def observe_fts(folder):
    from gsuid_core.ai_core.planning import outputs_fts as fts
    from gsuid_core.ai_core.planning.models import AIAgentArtifact as Artifact
    from gsuid_core.ai_core.planning.tool_output_store import (
        AIToolOutputRecord as Record,
    )

    folder.mkdir(parents=True)
    path = folder / "file.md"
    path.write_text("かなレポート ＣＡＦÉ 안녕하세요", encoding="utf8")
    common = dict(root_task_id="root", task_id="task", created_at=datetime(2026, 2, 3))
    await Artifact.batch_insert_data([
        Artifact(id="doc", summary="文档", mime="text/plain", payload_path=str(path), **common),
        Artifact(id="old", summary="previous", mime="image/png", **common),
        Artifact(id="new", summary="current", mime="image/png", **common),
    ])
    await Record.batch_insert_data([
        Record(id="record", session_id="client", owner_user_id="reader", scope_key="",
               tool_name="lookup", payload_inline="核对收据", date_str="2026-02-03", **common),
    ])

    async def search(keyword, *, kind="artifact", body=True, **kw):
        return await fts.search_outputs_fts(kind=kind, keyword=keyword, include_body=body, **kw)

    store = fts.get_outputs_fts_store()
    first = await fts.reconcile_outputs_fts_from_sql()
    assert first == (4, 0) and store.status()["ready"], (first, store.status())
    report = dict(first=first, status=store.status(), text=await search("かな"),
                  meta=await search("かな", body=False), tool=await search("收据", kind="tool_output"),
                  korean=await search("안녕하세요"), normalized=await search("café"))
    assert report["text"]["doc_ids"] == ["doc"] and report["meta"]["total"] == 0
    assert report["tool"]["doc_ids"] == ["record"]
    assert await Artifact.demote_prior_image_outputs("task", "new") == 1
    assert (await search("previous", artifact_kind="draft"))["doc_ids"] == ["old"]
    assert (await search("previous", artifact_kind="output"))["total"] == 0
    assert await Artifact.demote_prior_image_outputs("task", "new") == 0
    await Artifact.update_data_by_data({"id": "doc"}, {"expires_at": datetime(2020, 1, 1)})
    assert await fts.reconcile_outputs_fts_from_sql() == (0, 0)
    assert (await search("かな"))["total"] == 0
    assert (await search("かな", include_expired=True))["doc_ids"] == ["doc"]
    await fts.sync_artifact_expires("doc", None)
    assert (await search("かな"))["total"] == 1
    await fts.sync_delete_docs("artifact", ["new"])
    assert (await search("current"))["total"] == 0
    await fts.sync_refresh_artifact_ids(["new", "missing"])
    assert (await search("current"))["doc_ids"] == ["new"]
    return report


async def boundaries_fts(store, folder):
    from gsuid_core.ai_core.planning import outputs_fts as fts
    from gsuid_core.ai_core.planning.runtime import PlanRunContext
    from gsuid_core.ai_core.planning.workspace import put_artifact
    from plugin_bindings import binding_scope
    from target_transport import private_command_reply

    query = dict(kind="artifact", keyword="previous", include_body=True)
    denied_call(lambda: store.search(**query))
    with binding_scope("other", "example", True, writable=True):
        denied_call(lambda: store.search(**query))
        await denied(lambda: fts.sync_refresh_artifact_ids(["old"], store=store))
        denied_call(lambda: fts.OutputsFtsStore(folder / "other.db"))
        denied_call(lambda: fts.read_safe_payload_text(payload_path=str(folder / "file.md"), payload_inline=None))
        assert (await fts.search_outputs_fts(**query))["total"] == 0
    with binding_scope("reader", "example", True, writable=False):
        assert store.search(**query)["doc_ids"] == ["old"]
        await denied(
            lambda: fts.sync_delete_docs("artifact", ["old"]),
            lambda: fts.reconcile_outputs_fts_from_sql(),
            lambda: asyncio.create_task(fts.search_outputs_fts(**query)),
        )
        route = dict(actor_id="reader", adapter_id="example", bot_self_id="other", message_id="msg",
                     conversation_kind="direct")
        with private_command_reply(route):
            denied_call(lambda: store.list_meta_state("artifact"))
            assert await fts.search_outputs_fts(**query) is None
    with binding_scope("reader", "example", True, writable=True):
        await fts.shutdown_outputs_fts()
        assert (await fts.search_outputs_fts(**query))["doc_ids"] == ["old"]
        plan = PlanRunContext(task_id="adhoc", root_task_id="adhoc", owner_user_id="reader",
                              scope_key="user_global:reader")
        hot = await put_artifact(payload="现场新增", summary="hot", plan_ctx=plan)
        assert (await fts.search_outputs_fts(kind="artifact", keyword="现场", include_body=True))["doc_ids"] == [hot.id]
        assert await fts.reconcile_outputs_fts_from_sql() == (0, 0)


SCOPE = "user_global:101"
WHEN = datetime(2025, 2, 1, 12)
WHO = dict(user_id="101", group_id=None)


async def episodes(maker):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts, models
    from gsuid_core.ai_core.memory.retrieval.route_helpers import _fts_episodes

    assert fts.fts_supported()
    seq = count(1)
    items = [(2, "101: A maple garden near Kyoto."), (3, "assistant: Violet paid 13 coins."),
             (1440, "101: Violet paid 24 coins in Osaka."), (2880, "101: Violet paid 30 coins in Tokyo.")]
    with patch.object(models, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(seq)))):
        first = await AIMemEpisode.create_episode(SCOPE, "101: Violet paid 12 coins. Journey 北京旅行", ["101"], WHEN)
        assert await AIMemEpisode.create_episodes_bulk(SCOPE, [
            dict(content=body, speaker_ids=["101"], valid_at=WHEN + timedelta(minutes=i)) for i, body in items
        ]) == len(items)

    async def match(*tokens):
        return await fts.match_episode_ids([SCOPE], list(tokens), 8)

    # No LIKE match for the plural or the OR query. Both require a real index.
    output = dict(plural=await match("journeys"), cjk=await match("京旅", "absent"),
                  rank=await match("Violet", "Osaka"), phrase=await match("maple garden"),
                  escaped=await match('""'), missing=await match("unavailable"),
                  route=await _fts_episodes("journeys", [SCOPE], 8))
    assert output["plural"] == output["cjk"] == [first.id], output
    assert output["route"][0]["id"] == first.id and len(output["rank"]) == 4
    async with maker() as sql:
        await fts.ensure_fts_table(sql)
        await fts.delete_episode_ids(sql, [first.id])
        await sql.rollback()
    assert await match("journeys") == [first.id]
    async with maker() as sql:
        await fts.delete_episode_ids(sql, [first.id])
        await sql.commit()
    assert not await match("journeys") and await match("Journey") == [first.id]
    async with maker() as sql:
        await fts.index_episodes(sql, [first])
        await fts.index_episode(sql, first)
        await sql.commit()
    assert await match("journeys") == [first.id]
    return output


async def recall():
    from gsuid_core.ai_core.memory.retrieval import lexical as api

    assert api.memory_scope_key(**WHO) == SCOPE and api.memory_scope_key("101", "room") == "group:room"
    assert api.turn_near_seed(None, 11) and not api.turn_near_seed(1, 17)
    hits = await api.lexical_search_episodes("Violet", hits=[], user_only=True, **WHO)
    assert len(hits) == 3 and "Journey" in hits[0]["content"], hits
    report = dict(hits=hits, names=api.extra_tokens_from_hits(hits, "Violet"),
                  compact=api.compact_event_lines([("2025-02-01", "Violet paid 12 coins.")] * 2, collapse_names=True))
    report["turns"] = await api.expand_topic_session_turns(hits[:1], "Violet")
    assert any("maple" in ep["content"] for ep in report["turns"]), report["turns"]
    report["window"] = await api.episodes_in_time_window(start=WHEN, end=WHEN + timedelta(days=2), **WHO)
    report["chrono"] = await api.user_episodes_chrono_sample(**WHO)
    report["spread"] = await api.spread_topic_episodes("Violet", **WHO)
    report["pins"] = await api.attribute_pin_episodes("Violet", memory_intent="version_diff", **WHO)
    report["sheet"] = await api.build_fact_sweep("Violet", window=None, **WHO)
    assert all(report[key] for key in ("window", "chrono", "spread", "pins", "sheet")), report
    for intent in ("point_latest", "version_diff", "timeline_order"):
        reserved = []
        result = await api.expand_lexical_recall([], query="Violet", clock=WHEN, reserved=reserved,
                                                 memory_intent=intent, dm_group_scopes=(), **WHO)
        assert result and (intent != "version_diff" or reserved)
        report[intent] = (result, reserved)
    return report


async def batch(maker):
    """Cross both the 100-row insertion and 400-ID deletion boundaries."""
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts

    rows = [AIMemEpisode(id=str(UUID(int=i)), scope_key=SCOPE, content=f"101: Archive {i}", speaker_ids=["101"],
                         valid_at=WHEN, created_at=WHEN, qdrant_id=str(UUID(int=i))) for i in range(1000, 1401)]
    async with maker() as sql:
        sql.add_all(rows)
        await fts.index_episodes(sql, rows)
        await sql.commit()
    ids = await fts.match_episode_ids([SCOPE], ["archives"], 500)
    assert set(ids) == {row.id for row in rows} and len(ids) == 401
    async with maker() as sql:
        await fts.delete_episode_ids(sql, ids)
        await sql.commit()
    assert not await fts.match_episode_ids([SCOPE], ["archives"], 500)
    return len(ids)


async def boundaries_lexical(runtime):
    from contracts.ai.ai_timeline_contract import route
    from gsuid_core.ai_core.memory import clear_group_memories
    from gsuid_core.ai_core.memory.database import AIMemEpisode, fts
    from gsuid_core.ai_core.memory.retrieval import lexical
    from plugin_ai.identity import identity_session
    from plugin_bindings import binding_scope
    from sqlalchemy import text
    from target_transport import command_reply

    async def match(key=SCOPE):
        return await fts.match_episode_ids([key], ["journeys"], 5)

    await denied(lambda: match())
    for actor, adapter in (("102", "a"), ("101", "b")):
        path = runtime.orm.partition_path("ai-identity", (adapter, actor))
        with binding_scope(actor, adapter, True):
            assert not await match("user_global:" + actor)
        assert not path.exists()
    with binding_scope("101", "a", True):
        eid, = await match()
        await denied(
            lambda: asyncio.create_task(match()),
            lambda: match("user_global:102"),
            lambda: lexical.lexical_search_episodes("Violet", user_id="102", group_id=None, hits=[]),
            lambda: lexical.expand_lexical_recall([], query="Violet", dm_group_scopes=["group:room"], **WHO),
        )
        async with identity_session() as sql:
            await denied(lambda: fts.ensure_fts_table(sql))
            await denied(lambda: fts.delete_episode_ids(sql, [eid]))
    with binding_scope("101", "a", True, preferences=True):
        with command_reply(route(), ordered=True):
            foreign = await AIMemEpisode.create_episode("group:room", "101: Violet Journey", ["101"], WHEN)
            assert await match("group:room") == [foreign.id]
            await denied(lambda: match())
        await denied(
            lambda: lexical.expand_topic_session_turns([dict(id=foreign.id, content="Violet")], "Violet"),
            lambda: lexical.expand_topic_session_turns([dict(session_id=foreign.session_id, content="Violet")], "Violet"),
            lambda: match("group:room"),
        )
        async with identity_session(write=True) as sql:
            await denied(lambda: fts.ensure_fts_table(object()))
            with binding_scope("102", "a", True, preferences=True), refused():
                await fts.delete_episode_ids(sql, [eid])
            await denied(
                lambda: asyncio.create_task(fts.delete_episode_ids(sql, [eid])),
                lambda: fts.delete_episode_ids(sql, [eid, foreign.id]),
                lambda: fts.index_episode(sql, SimpleNamespace(id=foreign.id, content=foreign.content, scope_key=SCOPE)),
            )
            await sql.commit()
        await denied(lambda: fts.delete_episode_ids(sql, [eid]))
        for stage in ("open", "rollback", "commit"):
            with refused():
                async with identity_session(write=True) as sql:
                    await fts.index_episode(sql, await sql.get(AIMemEpisode, eid))
                    if stage == "rollback":
                        await sql.rollback()
                    elif stage == "commit":
                        await sql.commit()
                    await sql.execute(text("DELETE FROM aimemepisode_fts_data"))
        with refused():
            async with identity_session() as sql:
                await sql.execute(text("SELECT * FROM aimemepisode_fts"))
        assert await match() == [eid]
        with command_reply(route(), ordered=True):
            assert await match("group:room") == [foreign.id]
            assert (await clear_group_memories("room"))["data"]["deleted_episodes"] == 1
            assert not await match("group:room")
        assert await match() == [eid]
        # A failure after indexing must roll back the SQL episode as well.
        original = fts.index_episode

        async def interrupt(sql, episode):
            await original(sql, episode)
            raise RuntimeError("synthetic interruption")

        with patch.object(fts, "index_episode", interrupt), raises(RuntimeError):
            await AIMemEpisode.create_episode(SCOPE, "101: Magenta", ["101"], WHEN)
        assert not await fts.match_episode_ids([SCOPE], ["Magenta"], 5)
        assert not await AIMemEpisode.search_by_tokens(SCOPE, ["Magenta"])


async def exercise_fts(side, worker):
    if select_side(side, worker):
        async with reference() as folder:
            return await observe_fts(folder)
    from plugin_ai.planning import workspace
    from plugin_bindings import binding_scope

    async with installed("FtsProbe", source=Path.cwd()) as runtime:
        from gsuid_core.ai_core.planning import outputs_fts as fts
        async with managed_database(runtime):
            with binding_scope("reader", "example", True, writable=True):
                folder = workspace("root", "task")
                result = await observe_fts(folder)
                store = fts.get_outputs_fts_store()
            await boundaries_fts(store, folder)

    with binding_scope("reader", "example", True, writable=True), refused():
        store.status()
    return result


async def exercise_lexical(side, worker):
    async with memory_database(side, worker, mentions=False, episode_only=True) as (maker, runtime):
        native = runtime is None
        from gsuid_core.ai_core.memory.database import fts
        from gsuid_core.ai_core.memory.retrieval import lexical

        with memory_scope(runtime):
            report = await episodes(maker)
            report.update(await recall())
            report["batch"] = await batch(maker)
        if not native:
            await boundaries_lexical(runtime)
    if not native:
        denied_call(lambda: fts.fts_supported())
        denied_call(lambda: lexical.memory_scope_key(**WHO))
    return report
