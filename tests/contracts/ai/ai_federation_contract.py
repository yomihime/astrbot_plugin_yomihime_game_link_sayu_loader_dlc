"""Compare native scope filtering, isolated journal migration and federated SQL recall."""

from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import asyncio
import sys
import time

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/ai/ai_federation_contract.py"):
    return (
        ("ai_core.memory.privacy", script, (
            "resolve_user_group_scopes load_episode_speaker_map resolve_user_entity_ids enforce_memory_privacy"
        )),
        ("ai_core.migrations.cross_group_isolation_v1", script, (
            "get_isolation_watermark_ts ensure_isolation_watermark_ts migrate_cross_group_isolation"
        )),
        ("ai_core.journal.manager", script, "archive_and_reset_legacy_self_shards"),
        ("ai_core.cognition.facade", script, "search_cognition knowledge_hit_handle"),
        ("ai_core.cognition.extra_backends", script, "search_outbound"),
        ("ai_core.migrations.persona_scope_v1", script, (
            "get_legacy_owner_persona pick_default_persona migrate_legacy_persona_scopes"
        )),
        ("ai_core.memory.scope", script, "self_scope_read_keys"),
        ("ai_core.database.models", script, "UserFavorability.reassign_legacy_persona"),
        ("ai_core.self_cognition", script, (
            "overwrite_self_model_field retrieve_self_episodes note_applies_to_speaker "
            "collect_speaker_preference_rules render_speaker_preference_tail load_speaker_preference_tail"
        )),
        ("ai_core.buildin_tools.subagent", script, "looks_like_incomplete_subagent_delivery"),
        ("ai_core.buildin_tools.self_info", script, "query_self_episodes"),
        ("ai_core.context_assembly", script, "history_line_is_assistant suffix_allowed_blocks"),
        ("ai_core.capability_agents.runner", script, (
            "is_capability_error_text normalize_capability_error format_delegator_persona_ref "
            "delegator_persona_ref delegator_persona_name capability_tools task_system_prompt"
        )),
    )


async def journal():
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.journal import storage, manager
    from gsuid_core.ai_core.migrations import cross_group_isolation_v1 as migration
    from gsuid_core.ai_core.state_store import state_get_value

    key = ("system:migrations", "cross_group_isolation_v1")
    assert ai_config.set_config("enable", False)
    assert not ai_config.get_config("enable").data
    await migration.migrate_cross_group_isolation()
    assert not await state_get_value(*key)
    before = time.time()
    assert before <= await migration.ensure_isolation_watermark_ts() <= time.time()
    path = storage._save_shard_sync("Old", storage.ShardDocument(storage.SELF_SHARD_ID, persistent=["Legacy diary"]))
    raw = path.read_bytes()
    assert ai_config.set_config("enable", True)
    try:
        await migration.migrate_cross_group_isolation()
        marker = await state_get_value(*key)
        assert marker["version"] == 1 and marker["journals_archived"] == ["Old"]
        assert marker["migrated_at_ts"] == migration.get_isolation_watermark_ts()
        assert await migration.ensure_isolation_watermark_ts() == marker["migrated_at_ts"]
        assert path.with_name("self.legacy_v1.bak").read_bytes() == raw
        assert "Legacy diary" not in path.read_text(encoding="utf8")
        assert await manager.archive_and_reset_legacy_self_shards() == []
        await migration.migrate_cross_group_isolation()
        assert await state_get_value(*key) == marker
    finally:
        assert ai_config.set_config("enable", False)
    for group, user, text in (("", "101", "maple notebook"), ("room", "", "maple group notes")):
        entry = storage.JournalEntry(1735740000, "2025-01-01", "11:00", "Note", text,
                                     group_id=group, requested_by=user)
        await manager.record_journal_entry(entry, target_personas=["Reader"])
    return marker["journals_archived"]


async def recall():
    from gsuid_core.ai_core.cognition import CogKind, CogScope, search_cognition
    from gsuid_core.ai_core.cognition.facade import knowledge_hit_handle
    from gsuid_core.ai_core.database.outbound import OutboundAudit
    from gsuid_core.ai_core.memory import privacy
    from gsuid_core.ai_core.memory.database import AIMemEpisode
    from gsuid_core.ai_core.memory.retrieval.prompt_render import MemoryContext

    scope = CogScope("101", bot_id="example", persona_name="Reader")
    row = await AIMemEpisode.create_episode(
        "user_global:101", "101: My maple tea.", ["101"], datetime(2025, 1, 1, 14)
    )
    assert await privacy.load_episode_speaker_map([row.id, "missing"]) == {row.id: ["101"]}
    assert not await privacy.resolve_user_group_scopes("101", bot_id="example")
    assert not await privacy.resolve_user_entity_ids("101", [])
    mem = MemoryContext(episodes=[dict(id=row.id, scope_key=row.scope_key, content=row.content)])
    assert await privacy.enforce_memory_privacy(mem, group_id=None, user_id="101", watermark_ts=0) is mem
    assert mem.is_private and len(mem.episodes) == 1
    for key, text in (("direct:101", "maple report"), ("room", "maple group report")):
        await OutboundAudit.record(session_id="test", group_id=key, text=text, image_handles="",
                                   topic="tea", target_user="", target_name="", owner_user_id="101", ts=1735740000)
    kinds = frozenset((CogKind.JOURNAL, CogKind.OUTBOUND))
    hits = await search_cognition("maple", scope=scope, kinds=kinds)
    assert {item.kind for item in hits} == kinds
    assert not any("group" in item.summary for item in hits)
    old = await search_cognition("maple", scope=scope, kinds=frozenset({CogKind.OUTBOUND}),
                                 date_from="2024-01-01", date_to="2024-12-31")
    assert old == []
    episodes = await search_cognition("maple", scope=scope, kinds=frozenset({CogKind.EPISODE}))
    assert any("maple tea" in item.summary for item in episodes)
    return dict(sources=[(h.kind.value, h.summary) for h in hits], privacy=[e["content"] for e in mem.episodes],
                memory=[e.summary for e in episodes], handle=knowledge_hit_handle("plugin", "item", "doc", 2))


async def delegation(ev):
    from gsuid_core.ai_core import agent_node
    from gsuid_core.ai_core.capability_agents import runner
    from gsuid_core.ai_core.context_assembly import history_line_is_assistant, suffix_allowed_blocks
    from gsuid_core.ai_core.control.lines import THREAD_SENT_MARK

    assert history_line_is_assistant("ok " + THREAD_SENT_MARK) and not history_line_is_assistant("ok")
    graph = SimpleNamespace(is_group=True, call_to_self=False, ellipsis_followup=False,
                            task_management=False, quoted_tome=False)
    ctx = SimpleNamespace(turn_graph=graph)
    unaddressed = suffix_allowed_blocks(ctx)
    graph.quoted_tome = True
    addressed = suffix_allowed_blocks(ctx)
    assert "memory" not in unaddressed and "memory" in addressed and "inbox_pending" in unaddressed
    graph.is_group = False
    assert suffix_allowed_blocks(ctx) is None
    assert not runner.is_capability_error_text("done")
    error = runner.normalize_capability_error("执行出错: offline")
    assert error.startswith(runner.CAPABILITY_AGENT_ERROR_PREFIX) and runner.normalize_capability_error(error) == error
    assert runner.delegator_persona_name(ev) == "Reader"
    assert runner.delegator_persona_name(ev, " Assistant ") == "Assistant"
    assert not runner.delegator_persona_ref("unknown")
    ref = runner.format_delegator_persona_ref("Reader")
    assert ref == runner.delegator_persona_ref("Reader") and "Reader" in ref
    node = agent_node.AgentNode("audit_table", "Table", "Inspect tables",
                                tool_names=["run_code", "get_self_persona_info"])
    agent_node.register_agent_node(node)
    try:
        prompt = await runner.task_system_prompt(node, ev)
        assert ref in prompt
        assert runner.capability_tools("missing-agent", ev) == []
        tools = [tool.name for tool in runner.capability_tools(node.node_id, ev)]
        assert "run_code" not in tools
        return [tools, sorted(unaddressed), sorted(addressed), ref, error]
    finally:
        agent_node.unregister_agent_node(node.node_id)


async def self_memory():
    from gsuid_core.ai_core import self_cognition as memory
    from gsuid_core.ai_core.buildin_tools.self_info import query_self_episodes
    from gsuid_core.ai_core.buildin_tools.subagent import looks_like_incomplete_subagent_delivery
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.database.models import UserFavorability as Score
    from gsuid_core.ai_core.memory.database import AIMemEpisode
    from gsuid_core.ai_core.memory.database.preference import AIMemPreference as Preference
    from gsuid_core.ai_core.memory.scope import self_scope_read_keys
    from gsuid_core.ai_core.migrations import persona_scope_v1 as migration
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.persona.config import persona_config_manager as manager
    from gsuid_core.ai_core.persona.persona import Persona
    from gsuid_core.ai_core.state_store import state_get_value
    from gsuid_core.models import Event

    await Persona.get("Reader").save_content("Example")
    assert manager.set_channel_scopes("Reader", private_scope="all", group_scope="all")[0]
    assert migration.pick_default_persona(manager.get_all_configs()) == "Reader"
    assert not migration.get_legacy_owner_persona()
    assert not await memory.overwrite_self_model_field("bot", "", "invalid", [])
    assert await memory.overwrite_self_model_field("bot", "", "preferences_learned", [
        " Use short replies ", "Use short replies", "用户:102 likes tea", " ",
    ])
    await Score.get_or_create_user_favorability("101", "example", "", "Test")
    await migration.migrate_legacy_persona_scopes()
    assert not migration.get_legacy_owner_persona()
    assert ai_config.set_config("enable", True)
    try:
        await migration.migrate_legacy_persona_scopes()
        assert migration.get_legacy_owner_persona() == "Reader"
        await migration.migrate_legacy_persona_scopes()
    finally:
        assert ai_config.set_config("enable", False)
    assert not await state_get_value("self:bot", "self_model")
    assert (await memory.get_self_model("bot", "Reader"))["preferences_learned"] == [
        "Use short replies", "用户:102 likes tea",
    ]
    assert await Score.get_user_favorability("101", "example", "Reader")
    assert not await Score.get_user_favorability("101", "example", "")
    assert self_scope_read_keys("bot", "Reader") == ["self:bot:Reader", "self:bot"]
    assert self_scope_read_keys("bot", "Other") == ["self:bot:Other"]
    for scope, year, content in (
        ("self:bot", 2020, "old notes"), ("self:bot", 2100, "later notes"),
        ("self:bot:Other", 2101, "other notes"), ("self:bot:Reader", 2102, "new\nnotes"),
    ):
        await AIMemEpisode.create_episode(scope, content, ["101"], datetime(year, 1, 1))
    episodes = await memory.retrieve_self_episodes("bot", "Reader")
    assert "new notes" in episodes and "later notes" in episodes
    assert "other notes" not in episodes and "old notes" not in episodes
    ev = Event(user_id="101", user_type="direct", bot_id="example", bot_self_id="bot", msg_id="m")
    assert manager.get_persona_for_session(ev.session_id) == "Reader"
    ctx = SimpleNamespace(deps=ToolContext(ev=ev))
    assert await query_self_episodes(ctx, 2) == episodes
    assert not memory.note_applies_to_speaker("用户:102 likes tea", "101")
    assert memory.note_applies_to_speaker("用户:102 likes tea", "102")
    assert memory.render_speaker_preference_tail([]) == ""
    await Preference.upsert("user_global:101", "101", "general", "Read books", "do", False)
    tail = await memory.load_speaker_preference_tail("bot", "Reader", "101", query="books")
    assert "Read books" in tail and "Use short replies" in tail and "tea" not in tail
    # Native updates asynchronously. Observe the actual row in either implementation.
    for _ in range(100):
        rows = await Preference.get_active(["user_global:101"])
        if rows and rows[0].last_applied_at:
            break
        await asyncio.sleep(0.01)
    assert rows[0].last_applied_at
    assert looks_like_incomplete_subagent_delivery("我去翻")
    assert not looks_like_incomplete_subagent_delivery("已登记 artifact")
    return [episodes, tail, await delegation(ev)]


async def boundaries():
    from gsuid_core.ai_core.cognition import CogKind, CogScope, search_cognition
    from gsuid_core.ai_core.memory import privacy
    from gsuid_core.ai_core.migrations import cross_group_isolation_v1 as migration
    from gsuid_core.ai_core.state_store import state_get_value
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    with raises(Unsupported):
        await privacy.resolve_user_group_scopes("102")
    with raises(Unsupported):
        await privacy.resolve_user_entity_ids("101", ["group:other"])
    for scope in (CogScope("102"), CogScope("101", group_id="room"), CogScope("101", bot_id="other")):
        with raises(Unsupported):
            await search_cognition("maple", scope=scope, kinds=frozenset({CogKind.JOURNAL}))
    with binding_scope("102", "example", True, preferences=True):
        before = time.time()
        assert before <= migration.get_isolation_watermark_ts() <= time.time()
        assert not await state_get_value("system:migrations", "cross_group_isolation_v1")
        from gsuid_core.ai_core.migrations.persona_scope_v1 import get_legacy_owner_persona
        from gsuid_core.ai_core.self_cognition import load_speaker_preference_tail, retrieve_self_episodes

        assert not get_legacy_owner_persona()
        assert not await retrieve_self_episodes("bot", "Reader")
        with raises(Unsupported):
            await load_speaker_preference_tail("bot", "Reader", "101")


async def exercise(side, worker):
    sys.addaudithook(offline)
    native = side == "native"
    sys.path.insert(0, str(Path.cwd() if native else worker))
    if native:
        from gsuid_core.utils.database import base_models as db

        assert db._db_type == "sqlite" and Path(db.db_url).resolve().is_relative_to(Path.cwd())
        await db.init_database()
    else:
        import game_profile
        from plugin_runtime import PluginRuntime
        from plugin_bindings import binding_scope
        from service_settings import management_scope
        from sayu_compat import install

        data = Path.cwd() / "data"
        assert game_profile.OFFLINE and game_profile.LOCAL_AI_TOOLS
        install(game_profile.PACKAGE, "", data, source_root=Path.cwd(), runtime_mode="package")
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), game_profile.PACKAGE)
    try:
        from gsuid_core.ai_core.database.outbound import OutboundAudit
        from gsuid_core.ai_core.database.models import UserFavorability
        from gsuid_core.ai_core.memory.database.models import (
            AIMemEpisode, AIMemEntity, AIMemThread, AIMemEdge,
        )
        from gsuid_core.ai_core.memory.database.preference import AIMemPreference
        from gsuid_core.ai_core.state_store.models import AIPersistentState
        from gsuid_core.utils.database.models import CoreUser

        with nullcontext() if native else management_scope(writable=True):
            if native:
                async with db.engine.begin() as connection:
                    for model in (CoreUser, AIPersistentState, UserFavorability, OutboundAudit, AIMemEpisode, AIMemEntity,
                                  AIMemThread, AIMemEdge, AIMemPreference):
                        await connection.run_sync(model.__table__.create, checkfirst=True)
            else:
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            with nullcontext() if native else binding_scope("101", "example", True, preferences=True):
                result = {"migration": await journal(), "recall": await recall()}
                result["self"] = await self_memory()
                if not native:
                    await boundaries()
                return result
    finally:
        if native:
            await db.engine.dispose()
        else:
            await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
