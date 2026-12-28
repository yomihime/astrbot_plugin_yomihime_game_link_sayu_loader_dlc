"""Compare an offline tool-enabled plugin against the native tool registry."""

from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

PLUGIN = "LocalTools"


async def observe(plugin, loader):
    from contracts.ai.ai_index_cases import tool_search
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage
    from gsuid_core.ai_core import gate, register, trigger_bridge
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.models import Event

    event = Event(
        user_id="reader", user_type="direct", user_pm=6, bot_id="local",
        bot_self_id="receiver", msg_id="one", text="original",
    )

    def context(ev):
        return RunContext(
            deps=ToolContext(ev=ev, allow_user_outbound=False), model=None, usage=RunUsage()
        )

    assert plugin.calls == ["ready"] and await register.run_ai_register_hooks() == 0
    assert gate.is_ai_enabled()
    assert await plugin.local_words(context(event), text=" text ") == "TEXT"
    names = ("local_words", "show_label", "replace_label", "identify_item")
    catalogue = [register.find_tool_base(n) for n in names]
    assert all(catalogue)
    _, show, edit, match = catalogue
    assert {n for n in names if n in trigger_bridge._MCP_TRIGGER_REGISTRY} == set(names[1:])
    assert show.check_in_wrapper and not match.code_callable
    assert edit.effective_pm() == 3
    schema = show.tool.function_schema.json_schema
    assert schema["properties"]["command"]["enum"] == ["show", "show all", ""]
    ctx = context(event)
    result = [await show.tool.function(ctx, text="show all blue", at_user_id="<@friend>")]
    assert "show all|blue" in result[0]
    assert plugin.calls[-1] == ["reader", "show all", "blue", "friend", 6]
    assert event.text == "original"
    if loader:
        from port_errors import Unsupported
        from target_transport import UnsupportedMessage, command_reply

        with TestCase().assertRaises(Unsupported):
            gate.require_ai_enabled("llm_model")
        command = command_reply(dict(
            adapter_id="local", bot_self_id="receiver", actor_id="reader",
            message_id="one", conversation_kind="direct",
        ), ordered=True)
    else:
        command = nullcontext()

    with command:
        result.append(await show.tool.function(ctx, text="red", command="show"))
        result.append(await show.tool.function(ctx, text="red", command="other"))
        result.append(await edit.tool.function(ctx))
        result.append(await match.tool.function(ctx, text="item=book"))
        assert len(plugin.calls) == 4 and "book" in result[-1]
        assert "changed" not in plugin.calls
        if loader:
            forged = deepcopy(event)
            forged.user_pm = 0
            with TestCase().assertRaises(Unsupported):
                await edit.tool.function(context(forged))
            forged.user_pm = 6
            forged.user_id = "another"
            with TestCase().assertRaises(UnsupportedMessage):
                await show.tool.function(context(forged), text="foreign")
    retrieval, index = await tool_search(catalogue, loader=loader, plugin=PLUGIN)
    return {
        "retrieval": retrieval,
        "index": index,
        "schema": schema,
        "tools": [[tb.name, tb.plugin, tb.category, tb.covers, tb.aliases, tb.effective_pm()] for tb in catalogue],
        "output": result,
        "calls": plugin.calls,
    }


async def exercise(side, archive):
    sys.addaudithook(offline)
    work = Path.cwd()
    source = work / "gsuid_core/plugins"
    folder = source / PLUGIN
    folder.mkdir(parents=True)
    fixture = Path(__file__).resolve().parents[3] / "tests/trigger_tool_fixture.py"
    (folder / "__init__.py").write_bytes(fixture.read_bytes())
    if side == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.ai_core.configs.ai_config import ai_config
        from gsuid_core.ai_core.register import run_ai_register_hooks
        from gsuid_core.gss import gss

        assert ai_config.set_config("enable", True)
        entry, = gss.load_plugin(folder)
        plugin = gss.cached_import(*entry)
        assert await run_ai_register_hooks() == 1
        return await observe(plugin, False)

    sys.path.insert(0, str(archive))
    import game_profile
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    assert game_profile.PACKAGE == PLUGIN and game_profile.OFFLINE and game_profile.LOCAL_AI_TOOLS
    data = work / "data"
    install(PLUGIN, "", data, source_root=source, runtime_mode="package")
    def fail_import(name, exc):
        raise ImportError(name) from exc

    runtime = PluginRuntime(data, on_import_error=fail_import)
    with management_scope(writable=True):
        await runtime.start(source, PLUGIN)
    try:
        from gsuid_core.ai_core import register, trigger_bridge
        plugin = sys.modules[next(iter(runtime.modules))]
        result = await observe(plugin, True)
        old = register.find_tool_base("show_label")
    finally:
        await runtime.stop()
    assert not trigger_bridge._MCP_TRIGGER_REGISTRY and not register._TOOL_REGISTRY
    with TestCase().assertRaises(Unsupported):
        old.effective_pm()
    with TestCase().assertRaises(Unsupported):
        await old.tool.function(None, text="retired")
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={"index": ("qdrant_client", "sdk unavailable")})
