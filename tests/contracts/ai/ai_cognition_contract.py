"""Exercise native and built private AI cognition reads in separate offline processes."""

import asyncio
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from contracts.support.native_contract import offline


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

        async with base.engine.begin() as db:
            for model in (CoreUser, CoreDataAnalysis, AIPersistentState, AIGroupUserActivityStats,
                          AIMemEpisode, AIMemEntity, AIMemThread, AIMemEdge, AICogNode):
                await db.run_sync(model.__table__.create, checkfirst=True)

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
        await boundaries(ctx, tools, entry)
    return report


async def denied(call):
    from port_errors import Unsupported

    try:
        await call
    except Unsupported:
        return
    raise AssertionError("missing authorization was ignored")


async def boundaries(ctx, tools, entry):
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


async def exercise(side, worker):
    sys.addaudithook(offline)

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core.utils.database import base_models as base

        assert base._db_type == "sqlite" and Path(base.db_url).resolve().is_relative_to(Path.cwd())
        await base.init_database()
        try:
            return await check_cognition(None)
        finally:
            await base.engine.dispose()
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "CognitionProbe").mkdir(parents=True)
    (source / "CognitionProbe/__init__.py").touch()
    sayu_compat.install("CognitionProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "CognitionProbe")
    from service_settings import management_scope

    try:
        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
        report = await check_cognition(runtime)
        from gsuid_core.ai_core.buildin_tools import (
            lookup_person_memory,
            search_cognition,
        )
        from gsuid_core.ai_core.models import ToolContext
        from plugin_bindings import binding_scope
        ctx = Context(ToolContext(ev=event()))
    finally:
        await runtime.stop()
    with binding_scope("123", "test", True):
        await denied(search_cognition(ctx, "mint", kinds="self_note"))
        await denied(lookup_person_memory(ctx, "me"))
    return report
