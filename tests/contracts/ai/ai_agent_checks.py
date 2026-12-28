"""Offline plugin calls against the pinned AI-off entrypoints."""

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path


@dataclass
class LocalContext:
    deps: object


def supplied_history(agent):
    from gsuid_core.webconsole.chat_with_history_api import (
        ChatHistoryTurn, ChatWithHistoryRequest, _load_request_history, _visible_eval_text, http_dynamic_tools,
    )

    request = ChatWithHistoryRequest(history=[
        ChatHistoryTurn(role="system", content="ignored"),
        ChatHistoryTurn(role="user", content="inventory", timestamp=10),
        ChatHistoryTurn(role="assistant", content="three"),
    ], enable_tools=True)
    assert http_dynamic_tools(as_judge=False, enable_tools=request.enable_tools)
    assert not http_dynamic_tools(as_judge=True, enable_tools=True)
    assert _visible_eval_text("<reply #2>\nthree") == "three"
    replies = []
    for guard in (False, True):
        _load_request_history(agent, request.history, guard_on=guard)
        messages = [[(p.part_kind, p.content) for p in m.parts] for m in agent.history]
        assert len(messages) == 2 and messages[0][0] == ("system-prompt", agent.system_prompt)
        assert "inventory" in messages[0][1][1] and messages[1] == [("text", "three")]
        replies.append(messages)
    return replies


async def agents(loader, sdk_tools):
    from fixture.agents import LocalModel, disabled, local_agent
    from gsuid_core.ai_core import agent_node, gate
    from gsuid_core.ai_core.capability_agents import run_capability_agent
    from gsuid_core.ai_core.configs.models import get_model_for_task, get_model_by_full_name
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
    from gsuid_core.ai_core.handle_ai import handle_inbox_turn, interactive_llm_in_use, run_passive_interactive_chat
    from gsuid_core.ai_core.image_understand import understand_image
    from gsuid_core.ai_core.inbox.turn import single_turn_from_event, current_turn
    from gsuid_core.models import Event

    failures = [disabled]
    for call in (lambda: get_model_for_task("low"), lambda: get_model_by_full_name("openai++fixture")):
        try:
            call()
        except gate.AIDisabledError as exc:
            failures.append((exc.capability, str(exc)))
    assert failures == [disabled] * 3 and disabled[0] == "llm_model"
    model = LocalModel()
    agent = local_agent(model)
    assert agent.model is model and not agent.is_running and not await agent.refresh_model_if_changed()
    assert not agent.last_run_sent_visible_reply and not agent.last_run_sent_image
    assert agent.last_run_tool_outcomes == (frozenset(), frozenset()) and agent.last_run_visible_texts == ()
    assert agent.get_assembled_capability_domains() == []
    assert agent.rotate_session_affinity_id() != agent.rotate_session_affinity_id()
    auto = GsCoreAIAgent(openai_chat_model=model, scope_key="group:sample")
    assert auto.is_subagent and auto.session_id.startswith("auto_")
    auto.close_session_logger()
    ev = Event(user_type="direct", user_id="fixture", bot_id="example", text="资料汇总")
    agent.bind_budget_scope(ev)
    node = agent_node.AgentNode("fixture.runner", "报表", "汇总", allow_task_backfill=False)
    agent_node.register_agent_node(node)
    history = []
    supplied = []
    try:
        for call in (lambda: agent.run(user_message="原始资料", ev=ev, output_type=str),
                     lambda: understand_image("", prompt="标题"), lambda: run_capability_agent(node.node_id, "test", ev)):
            try:
                await call()
            except gate.AIDisabledError as exc:
                failures.append((exc.capability, str(exc)))
        assert [capability for capability, _ in failures[3:]] == ["agent_run", "image_understand", "llm_model"]
        assert not model.calls and not agent.history
        if sdk_tools:
            from pydantic_ai.models.test import TestModel

            adapter = TestModel()
            sdk = GsCoreAIAgent(openai_chat_model=adapter)
            try:
                await sdk.run("sample")
            except gate.AIDisabledError as exc:
                assert exc.capability == "agent_run"
            else:
                raise AssertionError("AI-off gate accepted an SDK model")
            finally:
                sdk.close_session_logger()
            agent.append_proactive_assistant_turn("汇总", "manual", "fixture")
            agent.extract_history()
            history = [[(part.part_kind, part.content) for part in m.parts] for m in agent.history]
            assert len(history) == 2 and history[-1] == [("text", "汇总")]
            supplied = supplied_history(agent)
    finally:
        agent.close_session_logger()
        agent_node.unregister_agent_node(node.node_id)

    missing = await run_capability_agent("unknown", "test", None)
    assert "unknown" in missing
    if loader:
        from plugin_bindings import binding_scope
    with binding_scope("fixture", "example", True) if loader else nullcontext():
        turn = single_turn_from_event(ev, "fixture")
        assert not interactive_llm_in_use()
        outcome = await handle_inbox_turn(turn, None)
        assert not outcome.reached_model and not outcome.error and not outcome.answered
        assert current_turn() is None
        status = (await run_passive_interactive_chat(None, ev)).status
        assert status == "disabled"
    return dict(failures=failures, missing=missing, history=history, supplied=supplied, status=status,
                attrs=[agent.max_history, agent.max_iterations, agent.max_tokens, agent.session_id, agent.task_level,
                       agent.dynamic_tools, auto.max_history, auto.max_tokens, auto.session_id[:-8]])


async def observe_memory():
    from gsuid_core.ai_core import memory
    from gsuid_core.ai_core.memory import observer

    assert memory.get_ingestion_worker() is None
    queue = memory.get_observation_queue()
    assert queue.empty()
    now = datetime(2025, 9, 1, 3, tzinfo=timezone.utc)
    key = memory.make_scope_key(memory.ScopeType.GROUP, "warehouse")
    for content, sid, deny in [("库存明天更新", "fixture", []), ("库存明天更新", "fixture", []),
                               ("", "fixture", []), ("已拉黑", "fixture", ["warehouse"]),
                               ("同一实例回复", "self", [])]:
        await memory.observe(content, sid, "warehouse", "self", deny, timestamp=now, speaker_name="插件")
    assert queue.qsize() == 1
    rows = observer.snapshot_pending_records([key])
    assert len(rows) == 1 and rows[0].raw_content == "库存明天更新"
    pending = observer.pending_episodes_for_scopes([key])
    row = queue.get_nowait()
    assert isinstance(row, memory.ObservationRecord) and row.scope_key == key and queue.empty()
    queue.task_done()
    assert not observer.snapshot_pending_records([key])
    prompt = memory.MemoryContext(
        conflicts=["本月盘点时间待定"], preferences=[dict(preference_rule="先展示数量", target_context="报表")],
        events=[dict(summary="昨日入库", source="milestone", event_at="", stated_at="2025-08-31")],
    ).to_prompt_text(1200, memory_intent="timeline_order")
    assert "昨日入库" in prompt and "先展示数量" in prompt and "本月盘点时间待定" in prompt
    await memory.observe("昨晚完成了第一批盘点", "fixture", None, "self", [], timestamp=now)
    await memory.observe("另一人的消息", "different", None, "self", [], timestamp=now)
    found = await memory.dual_route_retrieve("", "fixture", enable_system2=False, clock_at=now)
    rendered = found.to_prompt_text(1500, now=now)
    assert "昨晚" in rendered and "另一人" not in rendered and len(found.episodes) == 1
    filtered = await memory.dual_route_retrieve("查询", "fixture", enable_system2=False, memory_intent="none")
    assert not filtered.episodes
    while not queue.empty():
        queue.get_nowait()
        queue.task_done()
    return dict(pending=pending, rendered=rendered, scopes=found.retrieval_meta, ids=found.pool_ids,
                empty=memory.MemoryContext().to_prompt_text(600), prompt=prompt,
                line=observer.format_pending_line(row), tier=row.value_tier)


async def personas():
    from types import SimpleNamespace

    from gsuid_core.ai_core import persona as p
    from gsuid_core.ai_core.agent_node import get_tool_scope, persona_capability_spec
    from gsuid_core.ai_core.interaction_scaffold import build_turn_graph
    from gsuid_core.ai_core.persona import persona_config_manager as manager

    name = "报表角色"
    char = p.Persona.get(name)
    assert isinstance(char.files, p.PersonaFiles) and not char.exists()
    try:
        await char.load_content()
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("unexpected persona data")
    await char.save_content("初始内容")
    await p.save_persona(name, "帮忙整理每月报表。")
    loaded = await p.load_persona(name)
    assert loaded == await char.load_content() == "帮忙整理每月报表。"
    assert not p.get_persona_avatar_path(name) and not p.get_persona_audio_path(name)
    asset = b"fixture"
    paths = [await char.save_avatar(asset), await char.save_image(asset), await char.save_audio(asset, "wav")]
    assert paths == [p.get_persona_avatar_path(name), p.get_persona_image_path(name), p.get_persona_audio_path(name)]
    assert all(Path(path).read_bytes() == asset for path in paths)
    assert name in p.list_available_personas() and name in manager.get_all_configs()
    assert isinstance(char.get_metadata(), p.PersonaMetadata)
    assert manager.set_keywords(name, ["库房", name, "库房"])[0]
    assert manager.set_chat_style(name, 75)[0]
    cfg = manager.get_config(name)
    for field, value in (("private_scope", "specific"), ("target_users", ["fixture"]), ("group_scope", "all")):
        assert cfg.set_config(field, value)
    assert manager.get_persona_for_session("example:bot:self:group:room") == name
    assert manager.get_persona_for_session("example:bot:self:private:other") is None
    assert p.persona_name_from_event(SimpleNamespace(session_id="example:bot:self:private:fixture")) == name
    assert manager.set_enabled_tools(name, ["read"])[0]
    assert manager.set_capability_agents(name, ["inventory"])[0]
    assert persona_capability_spec(name) == (False, frozenset({"inventory"}), frozenset())
    scope = get_tool_scope(name)
    assert scope.plugin_enabled("read") and not scope.plugin_enabled("other")
    assert scope.tool_enabled("unregistered")
    assert build_turn_graph("库房，今天怎么样", persona_name=name, is_tome=False, user_type="group").call_to_self
    config = manager.get_persona_config_dict(name)
    assert config["chat_style"] == 75
    prompt = await p.build_persona_prompt(name, group_description="库存房", extra_stable_context="盘点",
                                          clock_date="2025年9月1日")
    assert "库房" in prompt and "库存房" in prompt and loaded in prompt and "2025年9月1日" in prompt
    return dict(meta=p.get_persona_metadata(name), markdown=loaded,
                assets=[Path(f).name for f in paths], role=await p.load_persona("智能助手"),
                keywords=config["keywords"], prompt=hashlib.sha256(prompt.encode()).hexdigest())


async def self_tools(sdk_tools):
    import json
    from gsuid_core.ai_core import agent_node
    from gsuid_core.ai_core.buildin_tools import create_subagent, get_self_info, get_self_persona_info
    from gsuid_core.ai_core.capability_agents.delegation_contracts import DELEGATION_INFLIGHT_KEY
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event
    from gsuid_core.utils.resource_manager import RM

    ev = Event(user_type="direct", user_id="other", bot_id="example")
    deps = ToolContext(ev=ev)
    if sdk_tools:
        from pydantic_ai import RunContext
        from pydantic_ai.usage import RunUsage

        ctx = RunContext(deps=deps, model=None, usage=RunUsage())
    else:
        ctx = LocalContext(deps)
    info = await get_self_info(ctx)
    assert "GsCore v0.13.0" in info and "所在场景: 私聊" in info and ev.session_id in info
    name = "报表角色"
    card = await get_self_persona_info(ctx, "card", name)
    assert card == "帮忙整理每月报表。"
    config = json.loads(await get_self_persona_info(ctx, "config", name))
    assert "introduction" not in config and "chat_style" in config
    media = []
    for kind in ("image", "avatar", "audio"):
        handle, suffix = (await get_self_persona_info(ctx, kind, name)).split("（", 1)
        try:
            assert await RM.get(handle) == b"fixture"
        finally:
            RM.unregister(handle)
        media.append(suffix)
    missing = await get_self_persona_info(ctx, "card", "missing-role")
    node = agent_node.AgentNode("memory_curator", "归类", "归档")
    agent_node.register_agent_node(node)
    try:
        receipts = [await create_subagent(ctx, "整理报告", key) for key in ("", "absent", node.node_id)]
        assert "未指定" in receipts[0] and "未匹配" in receipts[1] and "AIDisabledError" in receipts[2]
        deps.extra[DELEGATION_INFLIGHT_KEY] = True
        receipts.append(await create_subagent(ctx, "等待", node.node_id))
    finally:
        agent_node.unregister_agent_node(node.node_id)
    return [media, card, missing, receipts]


async def self_notes():
    from types import SimpleNamespace
    from gsuid_core.ai_core.buildin_tools.self_info import update_self_note
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.outbound import write_decision_memo
    from gsuid_core.ai_core.self_cognition import (
        add_self_note, get_self_model, default_self_ontology, ensure_self_ontology,
    )
    from gsuid_core.ai_core.cognition.nodes import AICogNode, CogKind
    from gsuid_core.ai_core.memory.scope import self_scope_key
    from gsuid_core.ai_core.state_store import state_get_value
    from gsuid_core.models import Event

    args = ("example", "report")
    ontology = await ensure_self_ontology(*args)
    assert ontology == default_self_ontology() and "GsCore" in ontology
    assert not await add_self_note(*args, "  ")
    assert not await add_self_note(*args, "无效", field="invalid")
    for note in ("库存复查", "按月回访", "库存复查"):
        assert await add_self_note(*args, note, owner_user_id="fixture")
    value = await get_self_model(*args)
    assert value["self_notes"] == ["按月回访", "库存复查"]
    assert await ensure_self_ontology(*args) == ontology
    scope = self_scope_key(*args)
    digest = hashlib.sha1(f"{scope}|fixture|库存复查".encode()).hexdigest()[:16]
    row = await AICogNode.get(CogKind.SELF_NOTE, "self:example:self_notes:" + digest)
    assert row and row.summary == "库存复查" and row.scope_key == scope
    ctx = SimpleNamespace(deps=ToolContext(ev=Event(user_type="direct", user_id="fixture", bot_id="example")))
    reply = await update_self_note(ctx, "盘点完提醒", "commitment")
    saved = await state_get_value("user_global:fixture", "self_model")
    assert saved["commitments"] == ["盘点完提醒"]
    await write_decision_memo(bot_self_id="example", text="复核", owner_user_id="fixture", ref="fixture:check")
    memo = await AICogNode.get(CogKind.SELF_NOTE, "fixture:check")
    assert memo and memo.source == "decision_memo" and memo.summary == "复核"
    return value, row.source, reply, memo.title


async def first_save(runtime):
    """Compare the first-write default pack in disposable, independent databases."""
    from gsuid_core.ai_core import persona
    from gsuid_core.ai_core.meme.pack_model import AiMemePack, AiPersonaMemeBind, DEFAULT_PACK_ID

    name = "fixture-report"

    async def verify(session):
        row = await session.get(AiPersonaMemeBind, (name, DEFAULT_PACK_ID))
        assert row is not None and row.position == 0
        pack = await session.get(AiMemePack, DEFAULT_PACK_ID)
        assert pack is not None
        return [pack.name, row.position, await persona.load_persona(name)]

    if runtime is None:
        from gsuid_core.utils.database import base_models
        from gsuid_core.ai_core.cognition.nodes import AICogNode
        from gsuid_core.ai_core.state_store import AIPersistentState
        from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
        from unittest.mock import patch

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            maker = async_sessionmaker(engine, expire_on_commit=False)
            with (base_models.core_db.override_for_test(engine), patch.object(base_models, "async_maker", maker),
                  patch.object(base_models, "engine", engine)):
                async with engine.begin() as conn:
                    await conn.run_sync(AiMemePack.__table__.create)
                    await conn.run_sync(AiPersonaMemeBind.__table__.create)
                    await conn.run_sync(AIPersistentState.__table__.create)
                    await conn.run_sync(AICogNode.__table__.create)
                await persona.save_persona(name, "初次写入")
                async with AsyncSession(engine) as session:
                    return [*await verify(session), await self_notes()]
        finally:
            await engine.dispose()
    from plugin_bindings import binding_scope
    from plugin_ai.store import state_session
    from port_errors import Unsupported
    from gsuid_core.ai_core.self_cognition import add_self_note, get_self_model

    async with runtime.orm.startup():
        await runtime.orm.migrate()
    with binding_scope("fixture", "example", True, writable=False):
        try:
            await persona.save_persona(name, "越权")
        except Unsupported:
            assert not persona.Persona(name).exists()
        else:
            raise AssertionError("unauthorized first write")
    with binding_scope("fixture", "example", True, writable=True):
        await persona.save_persona(name, "初次写入")
        async with state_session(AiPersonaMemeBind, partition="ai-persona") as session:
            result = await verify(session)
        result.append(await self_notes())
        try:
            await add_self_note("example", "report", "越权", owner_user_id="other")
        except Unsupported:
            assert "越权" not in (await get_self_model("example", "report"))["self_notes"]
        else:
            raise AssertionError("self note accepted a foreign owner")
    with binding_scope("other", "example", True):
        assert not (await get_self_model("example", "report"))["self_notes"]
        async with state_session(AiPersonaMemeBind, partition="ai-persona") as session:
            assert await session.get(AiPersonaMemeBind, (name, DEFAULT_PACK_ID)) is None
    return result


async def agent_checks(runtime, sdk_tools):
    return dict(agent=await agents(runtime is not None, sdk_tools), memory=await observe_memory(),
                persona=await personas(), self_tools=await self_tools(sdk_tools), pack=await first_save(runtime))


async def verify_agent_boundaries():
    from types import SimpleNamespace
    from fixture.agents import local_agent, LocalModel
    from gsuid_core.ai_core import memory, persona
    from gsuid_core.ai_core import agent_node
    from gsuid_core.ai_core.buildin_tools import create_subagent
    from gsuid_core.ai_core.buildin_tools.self_info import get_self_info
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.self_cognition import add_self_note
    from gsuid_core.ai_core.gs_agent import create_agent
    from gsuid_core.ai_core.image_understand import understand_image
    from gsuid_core.models import Event
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    async def refused(call):
        try:
            await call()
        except Unsupported:
            return
        raise AssertionError("unavailable AI operation accepted")

    role = persona.Persona("fixture-report")
    ev = Event(user_type="direct", user_id="other", bot_id="example")
    ctx = LocalContext(ToolContext(ev=ev))
    node = agent_node.AgentNode("fixture.queue", "汇总", "汇总")
    agent_node.register_agent_node(node)
    try:
        await refused(lambda: create_subagent(ctx, "汇总", node.node_id))
    finally:
        agent_node.unregister_agent_node(node.node_id)
    await refused(lambda: add_self_note("example", "report", "unbound"))
    agent = local_agent(LocalModel())
    await refused(lambda: role.save_content("越权"))
    assert await role.load_content() == "初次写入"
    for name in ("../escape", ".", "nested/file", "nested\\file", "x:other"):
        try:
            persona.Persona(name)
        except (ValueError, Unsupported):
            continue
        raise AssertionError("persona path escaped")
    await refused(lambda: memory.dual_route_retrieve("仓库", "fixture", enable_system2=False, group_id="room"))
    try:
        persona.persona_name_from_event(SimpleNamespace(session_id="HTTP_AGENT:bot:self:private:fixture"))
    except Unsupported:
        pass
    else:
        raise AssertionError("unknown HTTP identity received a fallback persona")
    with binding_scope("fixture", "example", True):
        await refused(lambda: get_self_info(ctx))
        owned = memory.get_observation_queue()
        await memory.observe("私有数据", "fixture", None, "self", [], timestamp=datetime(2025, 9, 1))
        assert owned.qsize() == 1
    with binding_scope("other", "example", True):
        assert memory.get_observation_queue().empty()
        for method in (owned.get_nowait, owned.task_done, lambda: owned.queue):
            try:
                method()
            except Unsupported:
                continue
            raise AssertionError("queue crossed delivery partition")
    assert memory.get_observation_queue().empty()
    agent.close_session_logger()

    async def retired():
        for method in (owned.qsize, lambda: owned.queue, role.exists, memory.get_observation_queue, create_agent,
                       persona.persona_config_manager.get_all_configs):
            try:
                method()
            except Unsupported:
                continue
            raise AssertionError("retired agent access")
        await refused(lambda: agent.run("旧代"))
        await refused(lambda: understand_image(""))
        await refused(lambda: create_subagent(ctx, "旧代"))
        await refused(lambda: get_self_info(ctx))
        await refused(role.load_content)

    return retired
