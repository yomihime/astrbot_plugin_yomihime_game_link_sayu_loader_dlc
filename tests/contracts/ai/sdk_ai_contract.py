"""Compare SDK and legacy AI declarations in one offline plugin registry."""

import asyncio
import re
import sys
from dataclasses import asdict
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from unittest import TestCase

from contracts.support.native_contract import offline
from contracts.support.worker_cases import denied, denied_call

PLUGIN = "LocalTools"


async def local_declarations():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests/ai_fixture/plugins"))
    import fixture
    from gsuid_core.ai_core import agent_node as nodes
    from gsuid_core.ai_core import trigger_bridge as bridge
    from gsuid_core.ai_core.agent_node import registry
    from gsuid_core.ai_core.mcp import format_mcp_tool_id, parse_mcp_tool_id
    from gsuid_core.ai_core.memory import ScopeType, make_scope_key, memory_config
    from gsuid_core.ai_core.memory.scope import (
        scope_key_for_conversation,
        self_scope_key,
    )
    from gsuid_core.models import Event, Message

    sent = []

    class LocalBot:
        bot_self_id = "local"

        async def send(self, reply, **kwargs):
            sent.append(str(reply))

        reply = send_option = receive_resp = send

    bot = LocalBot()
    assert bridge.ai_return("ordinary") is None
    await fixture.sample(bot, Event(text="ordinary"))
    assert len(sent) == 4 and sent[1:] == ["reply", "choices", "prompt"]
    assert "first ordinary" not in str(sent)
    ordinary = sent.copy()
    assert bridge._AI_CALL_CONTEXT.get() is None
    assert not bridge._MCP_TRIGGER_REGISTRY

    async def replay(word):
        return await bridge.run_trigger_via_mockbot(bot, Event(text=word), fixture.sample)

    pair = await asyncio.gather(replay("one"), replay("two"))
    for word, output in zip(("one", "two"), pair):
        assert output.splitlines() == [
            "first " + word, "second " + word, f"local {word} [at消息]", "reply", "choices", "prompt",
        ]

    async def failing(proxy, ev):
        bridge.ai_return("discard me")
        raise ValueError("test")

    async def nested(proxy, ev):
        assert isinstance(proxy, bridge.MockBot)
        bridge.ai_return("outer")
        try:
            await bridge.run_trigger_via_mockbot(proxy, ev, failing)
        except ValueError as exc:
            assert str(exc) == "test"
        else:
            raise AssertionError("replay swallowed an exception")
        await proxy.reply("done")

    assert await bridge.run_trigger_via_mockbot(bot, Event(), nested) == "outer\ndone"
    assert bridge._AI_CALL_CONTEXT.get() is None

    async def media(proxy, ev):
        await proxy.send([b"local", Message("record", b"sound"), Message("video", b"video"),
                          Message("file", "fixture.txt|YQ==")])

    hints = await bridge.run_trigger_via_mockbot(bot, Event(), media)
    ids = re.findall(r"(?:img|aud|vid|fil)_[0-9a-f]{16}", hints)
    assert len(set(ids)) == 4
    extra = {"source": "mcp_server"}
    summary = await bridge.run_trigger_via_mockbot(bot, Event(), media, extra)
    assert len(extra["mcp_image_ids"]) == 1 and extra["mcp_image_ids"][0].startswith("img_")
    assert "img_" not in summary and "YQ==" not in summary
    assert sent == ordinary

    node = nodes.get_node("reports")
    assert node is fixture.node and node.plugin == "fixture"
    assert nodes.get_node("absent") is None
    nodes.register_agent_node(nodes.AgentNode("charts", "图表生成", "First", plugin="fixture"))
    replacement = nodes.AgentNode("charts", "图表生成", "Final", plugin="fixture", match_keywords=["daily report"],
                                  prompt_builder=lambda: "custom", boundary_override="local")
    nodes.register_agent_node(replacement)
    assert nodes.list_nodes(include_persona=True) == [node, replacement]
    matches = [nodes.resolve_node(hint, default="charts") for hint in (
        "REPORTS", "daily report", "code", "unicode", "https://example.invalid/report", "", "missing"
    )]
    assert matches == ["reports", "charts", "reports", "", "", "charts", ""]
    packs = nodes.list_static_packs()
    packs["reports"].clear()
    assert nodes.resolve_pack_tool_names(["reports", nodes.DYNAMIC_PACK, "unknown", "reports"]) == ["chart", "summary"]
    assert nodes.has_dynamic_pack([nodes.DYNAMIC_PACK])
    policies = []
    for raw in ([], ["*", "!fixture"], ["fixture"], ["all"]):
        scope = nodes.ToolScope.from_spec(raw)
        policies.append([scope.plugin_enabled("fixture"), scope.plugin_enabled("core"), scope.is_open])
        assert nodes.parse_enabled_tools_spec(raw) == nodes.parse_capability_agent_spec(raw)
    task_prompt = nodes.compose_task_prompt(replacement)
    assert task_prompt.startswith("custom\n\nlocal")
    scope_keys = [make_scope_key(kind, "  local ", " second ") for kind in ScopeType]
    scope_keys.extend([self_scope_key(" ", " "), scope_key_for_conversation(None, "user"),
                       scope_key_for_conversation("room", "user")])
    tool_id = format_mcp_tool_id("local", "one - two")
    assert parse_mcp_tool_id(tool_id) == ("local", "one - two")
    try:
        parse_mcp_tool_id("invalid")
    except ValueError as exc:
        invalid_id = str(exc)
    else:
        raise AssertionError("malformed tool id accepted")
    observation = dict(
        scope_keys=scope_keys, window=memory_config.window_max_messages,
        tool_id=tool_id, invalid_id=invalid_id,
        ordinary=ordinary, pair=pair, media=re.sub(r"_[0-9a-f]{16}", "_ID", hints), mcp=summary,
        node=asdict(node), matches=matches, policies=policies, packs=nodes.list_static_packs(),
        owners=registry.owning_nodes_of_tools(["summary", "unknown"]),
        task=task_prompt, default=nodes.compose_plain_session_prompt(node),
        roster=nodes.format_capability_roster(), catalog=nodes.tool_catalog(),
        defaults=nodes.get_tool_scope(None).is_open,
    )
    assert nodes.unregister_agent_node("reports")
    assert not nodes.unregister_agent_node("reports")
    assert nodes.unregister_nodes_of_plugin("fixture") == 1
    assert not nodes.list_nodes()
    return observation


def registries(source, loader):
    from gsuid_core.ai_core import entity_index, register
    from gsuid_core.ai_core.skills import operations as skills

    for owner in (PLUGIN, PLUGIN, "Shared"):
        register.ai_alias("正式名称", "常用简称", scope="local", plugin=owner)
    assert entity_index.lookup_surface("常用简称").plugins == [PLUGIN, "Shared"]
    removed = register.unregister_aliases_of_plugin(PLUGIN)
    assert entity_index.lookup_surface("常用简称").plugins == ["Shared"]
    assert register.get_aliases_for_scope("local") == {"常用简称": ["正式名称"]}
    assert register.unregister_aliases_of_plugin("Shared") > removed
    assert not register.get_aliases_for_scope("local") and not entity_index.lookup_surface("常用简称")
    register.ai_alias("正式名称", "常用简称", plugin=PLUGIN)

    for revision in ("first", "second"):
        register.ai_image(dict(id="same", plugin=PLUGIN, tags=["sample"], content=revision, path="local.png"))
    assert [item["content"] for item in register.get_image_entities() if item["id"] == "same"] == ["second"]
    assert register.unregister_entities_of_plugin(PLUGIN) == 1
    assert register.get_image_entity("same") is None

    folder = source / PLUGIN / "manual"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: sample\ndescription: Sample\n---\nBody", encoding="utf8")
    register.ai_skill(folder, plugin=PLUGIN)
    assert skills.get_skill_source("sample") == ("plugin", PLUGIN)
    if loader:
        denied_call(lambda: skills.unregister_plugin_skill_directories("Shared"))
    assert skills.unregister_plugin_skill_directories(PLUGIN) == 1
    assert "sample" not in skills.skills
    assert skills.unregister_plugin_skill_directories(PLUGIN) == 0
    return removed


async def probe(source, loader, retained):
    import msgspec
    from gscore_sdk import Context, Event, MockContext, Plugin, make_mock_event
    from gscore_sdk.plugin import replay_in_process_sdk_ai_tools
    from gsuid_core.ai_core import register
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.startup import _init_plugin_ai_registers

    if loader:
        from port_errors import Unsupported

        assert version("gscore-sdk") == "0.1.2"
    assert ai_config.set_config("enable", False)
    plugin = Plugin(PLUGIN)
    hooks = []

    @plugin.ai_tool(category="meta", covers=["add numbers"], aliases=["sum"], visible_rule="admin_only")
    async def sdk_sum(ctx: Context, ev: Event, a: int, /, b: int = 1) -> str:
        """Add two numbers for the current user."""
        assert ev is ctx.ev
        return f"{ev.user_id}:{a + b}"

    @plugin.ai_tool(visible_rule="capability_only")
    async def sdk_payload(ctx: str) -> str:
        """Return the supplied payload."""
        return "sdk:" + ctx

    assert plugin.replay_host_ai_tools() == replay_in_process_sdk_ai_tools() == 0
    assert register.find_tool_base("sdk_sum") is None
    report = dict(catalog=msgspec.to_builtins(plugin.build_catalog().tools))
    assert ai_config.set_config("enable", True)
    report["aliases"] = registries(source, loader)
    if find_spec("pydantic_ai") is None:
        assert loader
        with TestCase().assertRaises((Unsupported, ModuleNotFoundError)) as failure:
            await _init_plugin_ai_registers()
        if isinstance(failure.exception, ModuleNotFoundError):
            assert failure.exception.name == "pydantic_ai"
        else:
            assert "pydantic" in str(failure.exception).lower()
        assert register.find_tool_base("sdk_sum") is None
        return dict(report, tools="PydanticAI unavailable")

    from gsuid_core.ai_core.models import ToolContext
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage

    @register.on_ai_register
    async def delayed():
        hooks.append(register.find_tool_base("sdk_sum") is None)

        @register.ai_tools(plugin="Legacy", category="self")
        async def legacy_payload(ctx: str) -> str:
            """Echo a legacy payload."""
            return "legacy:" + ctx

    await _init_plugin_ai_registers()
    await _init_plugin_ai_registers()
    assert hooks == [True] and replay_in_process_sdk_ai_tools() == 0

    @plugin.ai_tool(visible_rule="master_operator", approval="master")
    async def sdk_approved() -> str:
        """Require an external approval."""
        raise AssertionError("approval was bypassed")

    tools = [register.find_tool_base(name) for name in ("sdk_sum", "sdk_payload", "legacy_payload", "sdk_approved")]
    add, payload, legacy, approved = tools
    assert add.plugin == PLUGIN and add.category == legacy.category == "common"
    assert add.effective_pm() == approved.effective_pm() == 0 and payload.hide_from_main
    assert set(add.tool.function_schema.json_schema["properties"]) == {"a", "b"}
    event = make_mock_event("test", user_id="reader")
    run = RunContext(deps=ToolContext(ev=event), model=None, usage=RunUsage())
    assert await add.tool.prepare_tool_def(run) is None
    assert await approved.tool.prepare_tool_def(run) is None
    event.user_pm = 0
    assert await add.tool.prepare_tool_def(run) is not None
    assert await approved.tool.prepare_tool_def(run) is None
    run.deps.allow_user_outbound = True
    assert await payload.tool.prepare_tool_def(run) is None
    run.deps.allow_user_outbound = False
    assert await payload.tool.prepare_tool_def(run) is not None
    values = [
        await add.tool.function(run, a=5),
        await payload.tool.function(run, ctx="value"),
        await legacy.tool.function(run, ctx="value"),
        await plugin.dispatch_tool("sdk_sum", {"a": 3, "b": 2, "ctx": "fake", "ev": "fake"}, ctx=MockContext(event)),
    ]
    assert values == ["reader:6", "sdk:value", "legacy:value", "reader:5"]
    if loader:
        await denied(lambda: approved.tool.function(run))
        await denied(lambda: plugin.dispatch_tool("sdk_approved", {}))

        async def disable_during_check():
            assert ai_config.set_config("enable", False)
            return True, ""

        @register.ai_tools(plugin="Legacy", check_func=disable_during_check)
        async def checked_payload() -> str:
            """Never enter the handler after a hot disable."""
            raise AssertionError("disabled tool ran")

        await denied(
            lambda: checked_payload(run),
            lambda: add.tool.function(run, a=2),
            lambda: plugin.dispatch_tool("sdk_payload", {"ctx": "late"}),
        )
        assert ai_config.set_config("enable", True)
    assert register.unregister_tools_of_plugin(PLUGIN) == 3
    assert register.find_tool_base("legacy_payload") is legacy
    assert replay_in_process_sdk_ai_tools() == 3 and plugin.replay_host_ai_tools() == 0
    retained.extend((register, add.tool, run, _init_plugin_ai_registers))
    return dict(report, tools=dict(values=values, schemas=[
        [tb.name, tb.plugin, tb.category, tb.effective_pm(), tb.tool.function_schema.json_schema] for tb in tools
    ]))


OPTIONAL_DEPENDENCIES = {"tools": ("pydantic_ai", "PydanticAI unavailable")}


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    source = root / "gsuid_core/plugins"
    if side == "native":
        sys.path.insert(0, str(root))
        return await probe(source, False, [])

    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    data = root / "data"
    sayu_compat.install(PLUGIN, "", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    retained = []
    with management_scope(writable=True):
        runtime.install(source, PLUGIN)
        try:
            report = await probe(source, True, retained)
        finally:
            await runtime.stop()
    if retained:
        register, tool, run, replay = retained
        assert not register._TOOL_REGISTRY and not register._PLUGIN_ALIAS_OWNERSHIP
        await denied(
            tool.prepare_tool_def(run),
            tool.function(run, a=1),
            replay(),
        )
    return report
