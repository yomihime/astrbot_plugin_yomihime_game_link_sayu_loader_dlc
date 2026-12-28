"""Compare SDK and legacy AI declarations in one offline plugin registry."""

from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

PLUGIN = "LocalTools"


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
        from port_errors import Unsupported

        with TestCase().assertRaises(Unsupported):
            skills.unregister_plugin_skill_directories("Shared")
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

    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage
    from gsuid_core.ai_core.models import ToolContext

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
        with TestCase().assertRaises(Unsupported):
            await approved.tool.function(run)
        with TestCase().assertRaises(Unsupported):
            await plugin.dispatch_tool("sdk_approved", {})

        async def disable_during_check():
            assert ai_config.set_config("enable", False)
            return True, ""

        @register.ai_tools(plugin="Legacy", check_func=disable_during_check)
        async def checked_payload() -> str:
            """Never enter the handler after a hot disable."""
            raise AssertionError("disabled tool ran")

        with TestCase().assertRaises(Unsupported):
            await checked_payload(run)
        with TestCase().assertRaises(Unsupported):
            await add.tool.function(run, a=2)
        with TestCase().assertRaises(Unsupported):
            await plugin.dispatch_tool("sdk_payload", {"ctx": "late"})
        assert ai_config.set_config("enable", True)
    assert register.unregister_tools_of_plugin(PLUGIN) == 3
    assert register.find_tool_base("legacy_payload") is legacy
    assert replay_in_process_sdk_ai_tools() == 3 and plugin.replay_host_ai_tools() == 0
    retained.extend((register, add.tool, run, _init_plugin_ai_registers))
    return dict(report, tools=dict(values=values, schemas=[
        [tb.name, tb.plugin, tb.category, tb.effective_pm(), tb.tool.function_schema.json_schema] for tb in tools
    ]))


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
    from port_errors import Unsupported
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
        for call in (tool.prepare_tool_def(run), tool.function(run, a=1), replay()):
            with TestCase().assertRaises(Unsupported):
                await call
    return report


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={"tools": ("pydantic_ai", "PydanticAI unavailable")})
