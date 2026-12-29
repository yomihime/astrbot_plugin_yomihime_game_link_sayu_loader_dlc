"""Cognition tools, private node snapshots and natural-key restoration."""

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from inspect import signature
from pathlib import Path
from typing import get_type_hints

from contracts.ai.ai_fts_contract import reference
from contracts.ai.ai_timeline_contract import route
from contracts.ai.fixtures import (
    create_tables,
    installed,
    managed_database,
    migrate,
    native_database,
    plugin_probe,
    select_side,
)
from contracts.support.worker_cases import denied, refused


def probes(script="tests/contracts/ai/ai_cognition_contract.py::ai_nodes"):
    return (("ai_core.cognition.nodes", script, (
        "CogNodeExportRow CogEdgeExportRow CogAttExportRow CogAttachmentDict attachment_to_dict "
        "AICogNode.delete_by_ref AICogNode.purge_scope_keys AICogNode.count_by_scope_keys "
        "AICogNode.list_scope_keys_by_prefixes AICogNode.export_by_scope_keys AICogNode.restore_exported "
        "AICogAttachment.find_by_node_and_title AICogAttachment.find_writable_by_title"
    )),)


@dataclass
class Context:
    deps: object


def event(actor="123", group=None):
    from gsuid_core.models import Event

    return Event(user_id=actor, bot_id="test", bot_self_id="456", group_id=group,
                 user_type="group" if group else "direct", msg_id="probe")


async def seed(runtime):
    from gsuid_core.ai_core.cognition.nodes import AICogNode
    from gsuid_core.ai_core.memory.database.models import (
        AIMemEdge,
        AIMemEntity,
        AIMemEpisode,
        AIMemThread,
    )
    from gsuid_core.ai_core.state_store.models import AIPersistentState
    from gsuid_core.ai_core.statistics.models import AIGroupUserActivityStats
    from gsuid_core.utils.database.global_val_models import CoreDataAnalysis
    from gsuid_core.utils.database.models import CoreUser

    if runtime:
        from plugin_ai.store import state_session

        def session(cls, name):
            return state_session(cls, partition=name, write=True)
    else:
        from gsuid_core.utils.database import base_models as base

        await create_tables(base.engine, CoreUser, CoreDataAnalysis, AIPersistentState, AIGroupUserActivityStats,
                            AIMemEpisode, AIMemEntity, AIMemThread, AIMemEdge, AICogNode)

        def session(cls, name):
            return base.async_maker()

    stamp = datetime(2024, 3, 14, 12)
    scope = "user_global:123"
    async with session(AIMemEntity, "ai-identity") as db:
        for uid, label in (("123", "River"), ("987", "Hidden")):
            db.add(AIMemEntity(id=uid, scope_key="user_global:" + uid, name=label, is_speaker=True,
                               user_id=uid, aliases_json='["Riv"]', summary=label + " profile", qdrant_id=uid,
                               created_at=stamp, updated_at=stamp))
        db.add(AIMemThread(id="t", scope_key=scope, title="Seedling", summary="Grows mint", first_at=stamp,
                           last_at=stamp, episode_count=1, participant_uids_json='["123"]'))
        db.add(AIMemEpisode(id="e", scope_key=scope, content="River planted mint", qdrant_id="e",
                            speaker_ids=["123"], valid_at=stamp, created_at=stamp, thread_id="t"))
        db.add(AIMemEntity(id="group-member", scope_key="group:room", name="Elm", is_speaker=True, user_id="555",
                           qdrant_id="group-member", created_at=stamp, updated_at=stamp))
        await db.commit()
        db.add(AIMemEdge(id="f", scope_key=scope, fact="喜欢薄荷", source_entity_id="123",
                         target_entity_id="123", valid_at=stamp, qdrant_id="f", thread_id="t"))
        for key, fact in (("g1", "喜欢游泳"), ("g2", "薪资保密")):
            db.add(AIMemEdge(id=key, scope_key="group:room", fact=fact, source_entity_id="group-member",
                             target_entity_id="group-member", valid_at=stamp, qdrant_id=key))
        await db.commit()
    async with session(AIGroupUserActivityStats, "ai-statistics") as db:
        db.add(AIGroupUserActivityStats(date="2024-03-14", group_id="room", user_id="123",
                                        ai_interaction_count=2, message_count=21))
        await db.commit()


async def check_cognition(runtime):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core.cognition import CogKind, MemoryWrite, remember
    from gsuid_core.ai_core.cognition.nodes import AICogNode
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.state_store.store import state_set_value

    if runtime:
        from plugin_bindings import binding_scope
    report = {}
    ctx = Context(ToolContext(ev=event()))
    search = tools.search_cognition
    person = tools.lookup_person_memory
    period = tools.get_period_overview
    with binding_scope("123", "test", True, writable=True) if runtime else nullcontext():
        await seed(runtime)
        entry = MemoryWrite(kind=CogKind.SELF_NOTE, ref="note", scope_key="self:456", owner_user_id="123",
                            title="garden", summary="water mint", source="self_action")
        row_id = await remember(entry)
        assert row_id and await remember(entry) == row_id
        assert (await AICogNode.get(CogKind.SELF_NOTE, "note")).summary == "water mint"
        assert await AICogNode.purge_source_before("self_action", before_ts=0) == 0
        await state_set_value("user:123", "record:basket",
                              {f"row{i}": {"title": f"blue sky {i}"} for i in range(12)})
        report["person"] = await person(ctx, "我")
        report["alias"] = await person(ctx, "Riv", include_history=True)
        report["restricted"] = [await person(ctx, "987"), await person(ctx, "456"), await person(ctx, "")]
        report["period"] = await period(ctx, "2024-03-01", "2024-03-31")
        report["dates"] = [
            await period(ctx, "2024-03-02", "2024-03-01"),
            await period(ctx, "2024-03-01", "2024-03-31", user_id="987"),
        ]
        report["record"] = await search(ctx, "sky", kinds="record")
        report["next"] = await search(ctx, "sky", kinds=["record"], offset=10)
        report["seen"] = await search(ctx, "sky", kinds="record")
        report["note"] = await search(ctx, "mint", kinds="self_note")
        report["image"] = await search(ctx, "mint", kinds="image")
        report["disabled_knowledge"] = await search(ctx, "unavailable", kinds="knowledge")
        report["browse"] = await search(ctx, entity_kind="person")
        report["date_range"] = await search(ctx, date_from="2024-03-01", date_to="2024-03-31")
        report["thread"] = await search(ctx, "mint", kinds="thread")
        report["bad"] = [
            await search(ctx, ""), await search(ctx, "mint", entity_kind="wrong"),
            await search(ctx, "mint", date_from="2024-13-01"), await search(ctx, source_seq=37),
        ]
        assert "Hidden" not in str(report)
        assert "blue sky" in report["record"] and "water mint" in report["note"]
        assert "River" in report["person"] and "Seedling" in report["period"]
        if runtime:
            from target_transport import command_reply
            group = command_reply(dict(actor_id="123", adapter_id="test", bot_self_id="456", group_id="room",
                                       message_id="probe", conversation_kind="group"), ordered=True)
        with group if runtime else nullcontext():
            ctx.deps.ev = event(group="room")
            report["member"] = await person(ctx, "555")
            report["group_period"] = await period(ctx, "2024-03-01", "2024-03-31")
            assert "喜欢游泳" in report["member"] and "薪资保密" not in report["member"]
            if runtime:
                assert "blue sky" not in await search(ctx, "sky", kinds="record")
                ctx.deps.ev = event(group="external")
                await denied(person(ctx, "555"))
                await denied(search(ctx, "sky", kinds="record"))
        ctx.deps.ev = event()
    if runtime:
        await boundaries_cognition(ctx, tools, entry)
    return report


async def boundaries_cognition(ctx, tools, entry):
    from gsuid_core.ai_core.cognition import remember
    from gsuid_core.ai_core.cognition.nodes import AICogNode
    from plugin_bindings import binding_scope

    await denied(tools.search_cognition(ctx, "sky", kinds="record"))
    with binding_scope("888", "test", True, writable=True):
        await denied(tools.lookup_person_memory(ctx, "我"))
        await denied(tools.get_period_overview(ctx, "2024-03-01", "2024-03-31"))
        await denied(remember(entry))
        await denied(tools.search_cognition(ctx, "sky", kinds="record"))
        ctx.deps.ev = event("888")
        assert "blue sky" not in await tools.search_cognition(ctx, "sky", kinds="record")
        assert await AICogNode.get(entry.kind, entry.ref) is None
    with binding_scope("123", "test", True, writable=False):
        ctx.deps.ev = event()
        await denied(remember(entry))
        ctx.deps.ev = event("888")
        await denied(tools.search_cognition(ctx, "unavailable", kinds="outbound"))
        await denied(tools.search_cognition(ctx, "unavailable", kinds="knowledge"))
        ctx.deps.ev = event()
        assert "water mint" in await tools.search_cognition(ctx, "mint")
        ctx.deps.events_by_seq[9] = event("888")
        await denied(tools.search_cognition(ctx, "sky", source_seq=9, kinds="record"))
        ctx.deps.events_by_seq.clear()
        await denied(asyncio.create_task(tools.lookup_person_memory(ctx, "me")))
        ctx.deps.ev = event(group="external")
        await denied(tools.lookup_person_memory(ctx, "me"))


SCOPE = "user_global:101"


def note(ref, **overrides):
    from gsuid_core.ai_core.cognition.nodes import CogNodeExportRow

    return CogNodeExportRow(kind="self_note", ref=ref, title="笔记", summary="摘要", scope_key=SCOPE,
                            owner_user_id="101", handle="", source="memory", as_of="", canon="",
                            created_at=1, updated_at=2, decay=0.8) | overrides


def edge(src, dst):
    from gsuid_core.ai_core.cognition.nodes import CogEdgeExportRow

    return CogEdgeExportRow(src_kind=src["kind"], src_ref=src["ref"], dst_kind=dst["kind"],
                            dst_ref=dst["ref"], confidence=0.75, edge_kind="related", created_at=3)


def attachment():
    from gsuid_core.ai_core.cognition.nodes import CogAttExportRow

    return CogAttExportRow(node_kind="entity", node_ref="world:bay", title="Bay Guide", summary="摘要",
                           slot="资料", as_of="", source="plugin", writable=False, handle="kb_plugin:bay",
                           ref="bay", created_at=4, updated_at=5)


async def observe_nodes(native):
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment as Att
    from gsuid_core.ai_core.cognition.nodes import AICogNode as Node
    from gsuid_core.ai_core.cognition.nodes import (
        CogAttachmentDict,
        CogKind,
        attachment_to_dict,
    )

    assert tuple(signature(Node.restore_exported).parameters) == ("nodes", "edges", "attachments")
    assert get_type_hints(Node.restore_exported)["return"] is int
    if native:
        from gsuid_core.utils.database import base_models as db
        mount = nullcontext()
        writer = db.async_maker()
    else:
        from plugin_ai.ingestion import private_mount
        from plugin_ai.store import state_session
        mount = private_mount()
        writer = state_session(Node, partition="ai-cognition", write=True)

    hub = note("world:bay", scope_key="", owner_user_id="", source="plugin", kind="entity")
    rows = [note(f"n{i}") for i in range(401)]
    edges = [edge(rows[0], rows[-1]), edge(rows[-1], hub)]
    with mount:
        assert await Node.restore_exported([hub, *rows], edges, [attachment()]) == 402
    world = await Node.get(CogKind.ENTITY, hub["ref"])
    exported = await Node.export_by_scope_keys([""])
    assert exported == ([hub], [edges[-1]], [attachment()])
    # Seed a second, writable article without invoking a web or model provider.
    async with writer as session:
        session.add(Att(node_id=world.id, ref="article", title="News", source="web", writable=True))
        await session.commit()
    assert await Att.find_writable_by_title(world.id, "bay guide") is None
    assert await Att.find_by_node_and_title(world.id + 1, "NEWS") is None
    articles = [attachment_to_dict(await Att.find_by_node_and_title(world.id, "  BAY Guide ")),
                attachment_to_dict(await Att.find_writable_by_title(world.id, " news "))]
    assert articles[0]["ref"] == "bay" and articles[1]["ref"] == "article"
    assert all(item.keys() == CogAttachmentDict.__required_keys__ for item in articles)
    keys = await Node.list_scope_keys_by_prefixes(["user_", "user_global:", "user_"])
    assert keys == [SCOPE] and not await Node.list_scope_keys_by_prefixes(["user%", "user__"])
    count = await Node.count_by_scope_keys(keys)
    assert count == 401 and await Node.count_by_scope_keys([]) == 0
    assert await Node.export_by_scope_keys([]) == ([], [], [])
    snapshot = await Node.export_by_scope_keys(keys)
    assert snapshot == (rows, edges, [])
    before = await Node.get(CogKind.SELF_NOTE, "n0")
    assert await Node.purge_scope_keys(keys) == count and await Node.purge_scope_keys(keys) == 0
    assert not (await Node.export_by_scope_keys([""]))[1]
    assert await Node.restore_exported([note("placeholder")], [], []) == 1
    for _ in range(2):
        assert await Node.restore_exported(*snapshot) == count
    assert before.id != (await Node.get(CogKind.SELF_NOTE, "n0")).id
    for expected in (1, 0):
        assert await Node.delete_by_ref(CogKind.SELF_NOTE, "placeholder") == expected
    assert await Node.export_by_scope_keys(keys) == snapshot
    assert await Node.restore_exported([note("n0", summary="更新")], [], []) == 1
    assert (await Node.get(CogKind.SELF_NOTE, "n0")).summary == "更新"
    return dict(count=count, keys=keys, articles=articles, world=exported, edges=snapshot[1])


async def boundaries_nodes():
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment as Att
    from gsuid_core.ai_core.cognition.nodes import AICogEdge as Edge
    from gsuid_core.ai_core.cognition.nodes import AICogNode as Node
    from gsuid_core.ai_core.cognition.nodes import CogKind
    from plugin_ai.store import state_session
    from plugin_bindings import binding_scope
    from service_settings import management_scope
    from target_transport import command_reply

    await denied(lambda: Node.count_by_scope_keys([SCOPE]))
    for write, manage in ((True, False), (False, True)):
        with binding_scope("101", "a", True, writable=write), management_scope(writable=manage):
            assert await Node.count_by_scope_keys([SCOPE]) == 401
            await denied(
                Node.restore_exported([], [], []),
                Node.purge_scope_keys([SCOPE]),
                Node.delete_by_ref(CogKind.SELF_NOTE, "n1"),
            )
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True):
            assert not await Node.list_scope_keys_by_prefixes(["user_global:"])
            assert await Att.find_by_node_and_title(1, "News") is None
    with binding_scope("101", "a", True, writable=True), management_scope(writable=True):
        await denied(lambda: asyncio.create_task(Node.export_by_scope_keys([SCOPE])))
        with command_reply(route("room"), ordered=True):
            group = "group:room"
            assert await Node.restore_exported([note("n0", scope_key=group)], [], []) == 1
            assert await Node.count_by_scope_keys([group]) == 1
            persona = "self:bot:test_1"
            assert await Node.restore_exported([note("p", scope_key=persona)], [], []) == 1
            assert await Node.list_scope_keys_by_prefixes(["self:bot:test_"]) == [persona]
            assert await Node.purge_scope_keys([persona]) == 1
            for key in (SCOPE, "group:room2", "self:other:persona"):
                with refused():
                    await Node.export_by_scope_keys([key])
        with command_reply(dict(route("room"), bot_self_id="other"), ordered=True):
            assert not await Node.count_by_scope_keys([group])
        with command_reply(dict(route("room"), actor_id="102"), ordered=True), refused():
            await Node.count_by_scope_keys([group])
        with command_reply(route("room2"), ordered=True):
            assert await Node.get(CogKind.SELF_NOTE, "n0") is None
        await denied(
            Node.purge_scope_keys([""]),
            Node.purge_scope_keys([SCOPE, "group:room"]),
            Node.delete_by_ref(CogKind.SELF_NOTE, "n0"),
            Node.restore_exported([note("n0", owner_user_id="")], [], []),
            Node.restore_exported([note("invalid", kind="artifact", owner_user_id="")], [], []),
            Node.restore_exported([note("n0", summary="bad")], [], [attachment()]),
        )
        # The later chunk must not leave earlier updates committed.
        changes = [note(f"n{i}", summary="bad") for i in range(200)]
        await denied(lambda: Node.restore_exported([*changes, note("foreign", owner_user_id="102")], [], []))
        assert (await Node.get(CogKind.SELF_NOTE, "n0")).summary == "更新"
        # Legacy rows in a damaged partition must not be exposed by a JOIN.
        local = await Node.get(CogKind.SELF_NOTE, "n0")
        async with state_session(Node, partition="ai-cognition", write=True) as session:
            foreign = Node(**note("foreign", scope_key="group:other"))
            session.add(foreign)
            await session.flush()
            session.add(Edge(src_id=local.id, dst_id=foreign.id))
            session.add(Att(node_id=foreign.id, ref="bad", title="Bad", writable=True))
            await session.commit()
        await denied(
            Node.export_by_scope_keys([SCOPE]),
            Node.purge_scope_keys([SCOPE]),
            Node.list_scope_keys_by_prefixes(["group:"]),
            Node.delete_by_ref(CogKind.SELF_NOTE, "foreign"),
            Node.restore_exported([], [edge(note("foreign"), note("n1"))], []),
            Att.find_by_node_and_title(foreign.id, "missing"),
            Att.find_writable_by_title(foreign.id, "bad"),
        )
        assert await Node.count_by_scope_keys([SCOPE]) == 401
        async with state_session(Node, partition="ai-cognition", write=True) as session:
            session.add(Node(**note("mixed", owner_user_id="102")))
            await session.commit()
        await denied(
            Node.count_by_scope_keys([SCOPE]),
            Node.list_scope_keys_by_prefixes(["user_global:"]),
            Node.export_by_scope_keys([SCOPE]),
            Node.purge_scope_keys([SCOPE]),
        )


async def exercise_cognition(side, worker):
    async with plugin_probe(side, worker, "CognitionProbe") as runtime:
        if runtime is None:
            async with native_database():
                return await check_cognition(None)
        await migrate(runtime)
        report = await check_cognition(runtime)
        from gsuid_core.ai_core.buildin_tools import (
            lookup_person_memory,
            search_cognition,
        )
        from gsuid_core.ai_core.models import ToolContext
        from plugin_bindings import binding_scope

        ctx = Context(ToolContext(ev=event()))
    with binding_scope("123", "test", True):
        await denied(search_cognition(ctx, "mint", kinds="self_note"))
        await denied(lookup_person_memory(ctx, "me"))
    return report


async def exercise_nodes(side, worker):
    if select_side(side, worker):
        from gsuid_core.ai_core.cognition.nodes import AICogAttachment, AICogEdge, AICogNode

        async with reference(AICogNode, AICogEdge, AICogAttachment):
            return await observe_nodes(True)
    from plugin_bindings import binding_scope

    async with installed(source=Path.cwd()) as runtime:
        async with managed_database(runtime):
            with binding_scope("101", "a", True, writable=True):
                report = await observe_nodes(False)
        await boundaries_nodes()
        return report
