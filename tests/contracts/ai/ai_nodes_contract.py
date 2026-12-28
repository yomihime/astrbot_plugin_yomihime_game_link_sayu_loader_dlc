"""Compare private cognition snapshots and natural-key restoration on offline SQLite."""

import asyncio
from contextlib import nullcontext
from inspect import signature
from pathlib import Path
import sys
from typing import get_type_hints

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.ai.ai_fts_contract import reference  # noqa: E402
from contracts.ai.ai_timeline_contract import route  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

SCOPE = "user_global:101"


def probes(script="tests/contracts/ai/ai_nodes_contract.py"):
    return (("ai_core.cognition.nodes", script, (
        "CogNodeExportRow CogEdgeExportRow CogAttExportRow CogAttachmentDict attachment_to_dict "
        "AICogNode.delete_by_ref AICogNode.purge_scope_keys AICogNode.count_by_scope_keys "
        "AICogNode.list_scope_keys_by_prefixes AICogNode.export_by_scope_keys AICogNode.restore_exported "
        "AICogAttachment.find_by_node_and_title AICogAttachment.find_writable_by_title"
    )),)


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


async def observe(native):
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment as Att, AICogNode as Node, CogKind
    from gsuid_core.ai_core.cognition.nodes import CogAttachmentDict, attachment_to_dict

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
    assert await Node.delete_by_ref(CogKind.SELF_NOTE, "placeholder") == 1
    assert await Node.delete_by_ref(CogKind.SELF_NOTE, "placeholder") == 0
    assert await Node.export_by_scope_keys(keys) == snapshot
    assert await Node.restore_exported([note("n0", summary="更新")], [], []) == 1
    assert (await Node.get(CogKind.SELF_NOTE, "n0")).summary == "更新"
    return dict(count=count, keys=keys, articles=articles, world=exported, edges=snapshot[1])


async def boundaries():
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment as Att, AICogEdge as Edge, AICogNode as Node, CogKind
    from plugin_ai.store import state_session
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from service_settings import management_scope
    from target_transport import command_reply

    with raises(Unsupported):
        await Node.count_by_scope_keys([SCOPE])
    for write, manage in ((True, False), (False, True)):
        with binding_scope("101", "a", True, writable=write), management_scope(writable=manage):
            assert await Node.count_by_scope_keys([SCOPE]) == 401
            for call in (Node.restore_exported([], [], []), Node.purge_scope_keys([SCOPE]),
                         Node.delete_by_ref(CogKind.SELF_NOTE, "n1")):
                with raises(Unsupported):
                    await call
    for actor, adapter in (("102", "a"), ("101", "b")):
        with binding_scope(actor, adapter, True):
            assert not await Node.list_scope_keys_by_prefixes(["user_global:"])
            assert await Att.find_by_node_and_title(1, "News") is None
    with binding_scope("101", "a", True, writable=True), management_scope(writable=True):
        with raises(Unsupported):
            await asyncio.create_task(Node.export_by_scope_keys([SCOPE]))
        with command_reply(route("room"), ordered=True):
            group = "group:room"
            assert await Node.restore_exported([note("n0", scope_key=group)], [], []) == 1
            assert await Node.count_by_scope_keys([group]) == 1
            persona = "self:bot:test_1"
            assert await Node.restore_exported([note("p", scope_key=persona)], [], []) == 1
            assert await Node.list_scope_keys_by_prefixes(["self:bot:test_"]) == [persona]
            assert await Node.purge_scope_keys([persona]) == 1
            for key in (SCOPE, "group:room2", "self:other:persona"):
                with raises(Unsupported):
                    await Node.export_by_scope_keys([key])
        with command_reply(dict(route("room"), bot_self_id="other"), ordered=True):
            assert not await Node.count_by_scope_keys([group])
        with command_reply(dict(route("room"), actor_id="102"), ordered=True), raises(Unsupported):
            await Node.count_by_scope_keys([group])
        with command_reply(route("room2"), ordered=True):
            assert await Node.get(CogKind.SELF_NOTE, "n0") is None
        for call in (Node.purge_scope_keys([""]), Node.purge_scope_keys([SCOPE, "group:room"]),
                     Node.delete_by_ref(CogKind.SELF_NOTE, "n0"),
                     Node.restore_exported([note("n0", owner_user_id="")], [], []),
                     Node.restore_exported([note("invalid", kind="artifact", owner_user_id="")], [], []),
                     Node.restore_exported([note("n0", summary="bad")], [], [attachment()])):
            with raises(Unsupported):
                await call
        # The later chunk must not leave earlier updates committed.
        changes = [note(f"n{i}", summary="bad") for i in range(200)]
        with raises(Unsupported):
            await Node.restore_exported([*changes, note("foreign", owner_user_id="102")], [], [])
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
        for call in (Node.export_by_scope_keys([SCOPE]), Node.purge_scope_keys([SCOPE]),
                     Node.list_scope_keys_by_prefixes(["group:"]), Node.delete_by_ref(CogKind.SELF_NOTE, "foreign"),
                     Node.restore_exported([], [edge(note("foreign"), note("n1"))], []),
                     Att.find_by_node_and_title(foreign.id, "missing"), Att.find_writable_by_title(foreign.id, "bad")):
            with raises(Unsupported):
                await call
        assert await Node.count_by_scope_keys([SCOPE]) == 401
        async with state_session(Node, partition="ai-cognition", write=True) as session:
            session.add(Node(**note("mixed", owner_user_id="102")))
            await session.commit()
        for call in (Node.count_by_scope_keys([SCOPE]), Node.list_scope_keys_by_prefixes(["user_global:"]),
                     Node.export_by_scope_keys([SCOPE]), Node.purge_scope_keys([SCOPE])):
            with raises(Unsupported):
                await call


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        async with reference():
            from gsuid_core.ai_core.cognition.nodes import AICogNode, AICogEdge, AICogAttachment
            from gsuid_core.utils.database import base_models as db

            async with db.engine.begin() as conn:
                for model in (AICogNode, AICogEdge, AICogAttachment):
                    await conn.run_sync(model.__table__.create)
            return await observe(True)
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "data"
    install("fixture", "", data, source_root=root)
    runtime = PluginRuntime(data)
    runtime.install(root, "fixture")
    try:
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
            with binding_scope("101", "a", True, writable=True):
                report = await observe(False)
        await boundaries()
        return report
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
