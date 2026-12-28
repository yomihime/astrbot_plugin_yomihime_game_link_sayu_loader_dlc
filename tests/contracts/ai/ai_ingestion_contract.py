"""Compare private knowledge mounts and disabled-AI observation windows on disposable SQLite."""

import asyncio
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

SCOPE = "user_global:101"
START = datetime(2025, 2, 1, 12, tzinfo=timezone.utc)


def probes(script="tests/contracts/ai/ai_ingestion_contract.py"):
    mounts = "expand_hub run_cognition_mount rebuild_cognition_mount"
    return (
        ("ai_core.cognition", script, mounts),
        ("ai_core.cognition.hub", script, mounts + (
            " MountStats ExpandResult render_expand_result title_tokens title_subject_tokens "
            "plugin_article_ref make_world_ref classify_slot select_attachment resolve_canonical_from_knowledge"
        )),
        ("ai_core.cognition.nodes", script, (
            "AICogNode.list_world_hubs_by_title AICogNode.list_env_nodes_by_canon AICogNode.list_world_canons_in_scope "
            "AICogAttachment AICogAttachment.list_for_node AICogAttachment.list_for_nodes AICogAttachment.find_by_refs "
            "AICogAttachment.list_plugin_refs"
        )),
        ("ai_core.memory.ingestion", script, "IngestionWorker extract_cluster extract_window ingest_window route_window"),
        ("ai_core.memory.ingestion.worker", script, (
            "split_observe_windows filter_group_scope_records ingest_window extract_window IngestionWorker "
            "IngestionWorker.is_ready IngestionWorker.ingest_replay_window IngestionWorker.flush_all "
            "IngestionWorker.request_priority_flush IngestionWorker.peek_buffers IngestionWorker.stop "
            "IngestionWorker.drop_frozen_buffers IngestionWorker.wait_frozen_flush_idle"
        )),
        ("ai_core.memory.ingestion.algebra", script, "extract_cluster infer_short_term_ttl_days"),
        ("ai_core.memory.ingestion.window_router", script, "route_window format_window_line is_assistant_record"),
    )


async def seed(native):
    from gsuid_core.ai_core.cognition.nodes import AICogNode, AICogAttachment, AICogEdge
    from gsuid_core.ai_core.memory.database import AIMemThread, AIMemEntity, AIMemEpisode, AIMemEdge, AIMemPreference

    if native:
        from gsuid_core.ai_core.database.models import AIKnowledgeChunk
        from gsuid_core.ai_core.state_store.models import AIPersistentState
        from gsuid_core.utils.database import base_models as base
        from gsuid_core.utils.database.models import CoreUser

        async with base.engine.begin() as db:
            for model in (AIMemThread, AIMemEntity, AIMemEpisode, AIMemEdge, AIMemPreference, CoreUser, AIPersistentState,
                          AICogNode, AICogAttachment, AICogEdge, AIKnowledgeChunk):
                await db.run_sync(lambda c: model.__table__.create(c, checkfirst=True))
        session = base.async_maker()
    else:
        from plugin_ai.store import state_session

        session = state_session(AIMemEntity, partition="ai-identity", write=True)
    async with session as sql:
        sql.add(AIMemEntity(id="plant", scope_key=SCOPE, name="Violet", qdrant_id="plant"))
        await sql.commit()


async def knowledge():
    from gsuid_core.ai_core import cognition, register
    from gsuid_core.ai_core.cognition import CogScope, hub
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment
    from gsuid_core.ai_core.configs.ai_config import ai_config

    scope = CogScope("101", "a")
    item = dict(id="sample", plugin="fixture", source="plugin", title="Violet - notes", tags=["Violet"],
                entity="Violet", content="A flower in the garden.")
    before = list(register._ENTITIES)
    register.ai_entity(dict(item))
    assert register._ENTITIES == before
    report = {}
    # AI is off. Supply synthetic already-registered rows to exercise the
    # mount without enabling an agent or installing a plugin.
    rows = [item, dict(item, id="other", title="Violet - overview", content="Botany"),
            {"source": "skill_doc"}, {"source": "image"}]
    with patch.object(register, "_ENTITIES", rows):
        original = ai_config.get_config

        def disabled(key):
            return SimpleNamespace(data=False) if key == "cognition_mount_enable" else original(key)

        with patch.object(ai_config, "get_config", disabled):
            report["disabled"] = asdict(await cognition.run_cognition_mount())
        for tag, action in (("mount", cognition.run_cognition_mount), ("again", hub.run_cognition_mount),
                            ("rebuilt", cognition.rebuild_cognition_mount)):
            stats = await action()
            report[tag] = asdict(stats)
            assert (stats.hubs, stats.attachments, stats.linked_env) == (1, 2, 1), stats
            # With AI disabled rag.knowledge is the native shell. Its constant
            # is unavailable, so both untitled rows take the image branch.
            assert not stats.last_error and (stats.skipped_skill_doc, stats.skipped_image) == (0, 2), stats
        assert len(await AICogAttachment.list_plugin_refs()) == 2
        expansion = await cognition.expand_hub("Violet notes", [], scope=scope)
        assert len(expansion.cards) == 1 and "flower" in expansion.selected_text
        report["expansion"] = asdict(expansion)
        report["render"] = hub.render_expand_result("Violet notes", expansion)
        hit = cognition.CognitiveHit(cognition.CogKind.KNOWLEDGE, "kb_fixture:violet - notes", "", "", 1.0)
        report["hit"] = asdict(await hub.expand_hub("", [hit], scope=scope))
        rows.pop(1)
        report["pruned"] = asdict(await cognition.run_cognition_mount())
        assert len(await AICogAttachment.list_plugin_refs()) == 1
        report["refs"] = [hub.make_world_ref("fixture", "Violet"), hub.plugin_article_ref("fixture", "Violet - notes")]
        assert hub.resolve_canonical_from_knowledge("Orchid - notes", ["Orchid"]) == "Orchid"
    return report


def observation(i, content="a new observation", **kwargs):
    from gsuid_core.ai_core.memory.observer import ObservationRecord

    return ObservationRecord(content, "101", None, SCOPE, START + timedelta(seconds=i), "direct",
                             bot_id="a", speaker_name="Test User", **kwargs)


async def windows():
    from gsuid_core.ai_core.agent_run.budget_ctx import get_budget_scope_context
    from gsuid_core.ai_core.memory import ingestion as api
    from gsuid_core.ai_core.memory.database import AIMemEpisode, AIMemEntity
    from gsuid_core.ai_core.memory.ingestion import worker, window_router, algebra

    records = [observation(0, "A new observation", reply_preview="hello", at_targets=("101",)),
               observation(300, "replace command arguments", command_hit=True), observation(601, "Last observation")]
    chunks = worker.split_observe_windows(records[::-1], max_messages=2, idle_seconds=800, max_age_seconds=1200)
    assert [len(c) for c in chunks] == [2, 1]
    assert worker.filter_group_scope_records("group:g", [replace(records[0], personal_credential=True)]) == []
    report = {"empty": await api.ingest_window([], SCOPE), "route": await api.route_window(SCOPE, records, []),
              "line": window_router.format_window_line(0, records[0], lang="en"),
              "short": await api.route_window(SCOPE, [observation(0, "hi")], [], force_settle=True),
              "ttl": [algebra.infer_short_term_ttl_days(n) for n in (None, 0, 1, 14, 15)]}
    assert [c["lines"] for c in report["route"]["clusters"]] == [[0, 1], [2]]
    previous = get_budget_scope_context()
    report["written"] = await api.ingest_window(records, SCOPE, force_settle=True)
    assert previous == get_budget_scope_context() and report["written"]["episodes"] == 2
    assert "replace command arguments" not in records[1].raw_content
    assert await AIMemEntity.find_by_user_id(SCOPE, "101")
    report["cluster"] = await api.extract_cluster(SCOPE, records, [0], thread_ref=None, topic_title="", episode_id="")
    assert report["cluster"] == {"entities": 0, "edges": 0, "preferences": 0, "thread_id": ""}
    assert await api.extract_window(scope_key=SCOPE, records=records) is None
    rows = await AIMemEpisode.search_by_tokens(SCOPE, ["observation"])
    # The outer token lookup uses IN without an ordering clause. Compare
    # actual delivery order through the native session API.
    assert len(rows) == 2 and rows[0].session_id == rows[1].session_id
    rows = await AIMemEpisode.get_session(rows[0].session_id)
    assert [r.turn_index for r in rows] == [0, 1]
    report["turns"] = [(r.content, r.turn_index) for r in rows]
    engine = api.IngestionWorker()
    assert not engine.is_ready and engine.peek_buffers([SCOPE]) == []
    engine.request_priority_flush(SCOPE)
    await engine.flush_all()
    assert not engine.drop_frozen_buffers() and await engine.wait_frozen_flush_idle(0)
    try:
        await engine.ingest_replay_window(SCOPE, records)
    except RuntimeError as exc:
        report["stopped"] = str(exc)
    else:
        raise AssertionError("a stopped worker accepted replay")
    await engine.stop()
    return report


async def denied():
    from gsuid_core.ai_core import cognition
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment, AICogEdge, AICogNode, CogEdgeKind
    from gsuid_core.ai_core.memory import ingestion as api
    from gsuid_core.ai_core.memory.database import AIMemEpisode
    from contracts.storage.orm_retention_contract import raises
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sayu_api.delivery import delivery_scope

    event = dict(actor_id="101", adapter_id="a", message_id="test", bot_self_id="bot", group_id="room",
                 group_role="member", conversation_kind="group")
    public = dict(event=event, private_image=False, public_command=True, ordered_reply=True, capability_id="query")
    with delivery_scope(SimpleNamespace(OWNER_WRITES=("account",)), public):
        with raises(Unsupported):
            await cognition.run_cognition_mount()
        with raises(Unsupported):
            await api.ingest_window([replace(observation(0), group_id="room", scope_key="group:room")], "group:room")

    with binding_scope("101", "a", True):
        with raises(Unsupported):
            await api.ingest_window([observation(1)], SCOPE)
        with raises(Unsupported):
            await cognition.rebuild_cognition_mount()
        with raises(Unsupported):
            await cognition.run_cognition_mount()
    with binding_scope("101", "a", True, preferences=True):
        with raises(Unsupported):
            api.IngestionWorker().start()
        with raises(Unsupported):
            cognition.hub.spawn_cognition_mount()
        with raises(Unsupported):
            await AICogAttachment.delete_all()
        with raises(Unsupported):
            await api.ingest_window([observation(1)], "user_global:102")
        with raises(Unsupported):
            await api.ingest_window([replace(observation(1), speaker_id="102")], SCOPE)
        with raises(Unsupported):
            await asyncio.create_task(api.ingest_window([observation(2)], SCOPE))
        with raises(Unsupported):
            await cognition.expand_hub("Violet", [], scope=cognition.CogScope("102", "a"))
        from gsuid_core.ai_core.database.models import AIKnowledgeChunk

        # A missing document now follows the native no-op path. Exercise
        # the publication boundary with an actual private SQL record.
        assert await cognition.hub.mount_one_manual_document("absent") is None
        row = AIKnowledgeChunk(id="draft#0", doc_id="draft", title="Violet", content="owner only",
                               source="agent", tags='["hub:Violet"]')
        assert await AIKnowledgeChunk.upsert_many([row]) == 1
        with raises(Unsupported):
            await cognition.hub.mount_one_manual_document("draft")
        with raises(Unsupported):
            await cognition.hub.maybe_attach_web_record(title="Violet", summary="no source",
                                                         record_id="missing", as_of="")
        with raises(Unsupported):
            await cognition.hub.attach_article_to_hub(node_query="Violet", title="private", content="unpublished")
        # An unrelated link must survive a denied rebuild, along with the index itself.
        plant, = await AICogNode.list_world_hubs_by_title("Violet")
        attachment, = await AICogAttachment.list_for_nodes([plant.id])
        assert attachment.handle == "kb_plugin:sample" and not attachment.writable
        note = await AICogNode.upsert(kind=cognition.CogKind.SELF_NOTE, ref="note", title="keep",
                                     scope_key=SCOPE, owner_user_id="101", source="self_action")
        assert await AICogEdge.link(note, plant.id, CogEdgeKind.SUPPORTS)
        with raises(Unsupported):
            await cognition.rebuild_cognition_mount()
        assert await AICogEdge.neighbors(note)
        assert len(await AICogAttachment.list_plugin_refs()) == 1
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True, preferences=True):
            assert not await AICogAttachment.list_plugin_refs()
            assert not await AIMemEpisode.search_by_tokens("user_global:" + actor, ["observation"])
    with binding_scope("102", "a", True, preferences=True):
        await AICogNode.upsert(kind=cognition.CogKind.SELF_NOTE, ref="world:shadow", title="keep",
                               scope_key="user_global:102", owner_user_id="102", source="self_action")
        await cognition.run_cognition_mount()
        with raises(Unsupported):
            await cognition.rebuild_cognition_mount()
        assert await AICogNode.get(cognition.CogKind.SELF_NOTE, "world:shadow")


async def exercise(side, worker):
    sys.addaudithook(offline)
    native = side == "native"
    if native:
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core.utils.database import base_models as base

        assert base._db_type == "sqlite" and Path(base.db_url).resolve().is_relative_to(Path.cwd())
        await base.init_database()
    else:
        sys.path.insert(0, str(worker))
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from sayu_compat import install
        from service_settings import management_scope

        data = Path.cwd() / "data"
        install("fixture", "", data, source_root=Path.cwd())
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
    try:
        from gsuid_core.ai_core.gate import is_ai_enabled

        assert not is_ai_enabled()
        if not native:
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
        with nullcontext() if native else binding_scope("101", "a", True, preferences=True):
            await seed(native)
            report = await knowledge()
            report.update(await windows())
        if not native:
            await denied()
            from gsuid_core.ai_core import cognition
            from gsuid_core.ai_core.memory.ingestion import IngestionWorker

            old = IngestionWorker()
    finally:
        if native:
            await base.engine.dispose()
        else:
            await runtime.stop()
    if not native:
        from contracts.storage.orm_retention_contract import raises
        from port_errors import Unsupported

        with raises(Unsupported):
            old.peek_buffers([SCOPE])
        with raises(Unsupported):
            await cognition.run_cognition_mount()
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
