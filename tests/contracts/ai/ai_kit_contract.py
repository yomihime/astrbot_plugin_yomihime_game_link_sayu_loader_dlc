"""Compare the native kit catalog, local slot lifecycle and context rendering."""

from contextlib import ExitStack
from pathlib import Path
import sys
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


async def statistics_events(manager, loader):
    from gsuid_core.ai_core.statistics.error_events import append_error_event, events_dir, read_error_events

    manager.record_error("read", "first\n  item")
    today = manager._today
    append_error_event(today, "", "second")
    assert events_dir().is_dir()
    entries = read_error_events(today, today)
    result = [(row["error_type"], row["message"]) for row in entries]
    assert result == [("read", "first item"), ("unknown", "second")]
    if loader:
        from unittest import TestCase
        from plugin_bindings import binding_scope
        from port_errors import Unsupported

        with TestCase().assertRaises(Unsupported):
            append_error_event("../foreign", "bad")
        with binding_scope("another", "test", True, preferences=True):
            assert not read_error_events(today, today)
        with binding_scope("reader", "test", True):
            with TestCase().assertRaises(Unsupported):
                manager.record_error("denied")
        assert read_error_events(today, today) == entries
    return result


async def observe(loader):
    from gsuid_core.ai_core import hooks, kits
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.kits.compose import compose_dynamic_context
    from gsuid_core.ai_core.relationship import view_from_score
    from gsuid_core.models import Event

    active = {
        "mood": 2, "self_cognition": 2, "group_profile": 2, "planning_context": 2, "inbox": 1, "evidence": 1,
        "scaffold": 1, "statistics": 1, "persona_identity": 1,
    }
    enabled = [slot.default_kit_id for slot in kits.KIT_SLOTS if slot.name in active]
    count = sum(active.values())
    kits.clear_kits()
    hooks.clear_hooks()
    with patch.object(ai_config.get_config("enable"), "data", False):
        assert await kits.load_enabled_kits() == [] and not kits.list_kits()

    with ExitStack() as config:
        for key in ("enable", "agent_hooks_enable"):
            config.enter_context(patch.object(ai_config.get_config(key), "data", True))
        for slot in kits.KIT_SLOTS:
            if slot.name not in active:
                config.enter_context(patch.object(ai_config.get_config(f"kit_slots.{slot.name}"), "data", kits.OFF))
        assert await kits.load_enabled_kits() == enabled
        assert await kits.load_enabled_kits() == [] and hooks.hook_count() == count
        catalog = [(k.kit_id, k.slot, k.display_name, k.sealed, k.owns_tools, k.init_step is not None)
                   for k in kits.list_kits()]
        assert len(catalog) == len(kits.KIT_SLOTS)
        from gsuid_core.ai_core.kits import evidence, favorability, memory, scaffold
        from gsuid_core.ai_core.memory.retrieval.prompt_render import MemoryContext
        from gsuid_core.ai_core.statistics import statistics_manager
        from gsuid_core.ai_core.persona import placeholder_preview as preview, save_persona

        await save_persona("pilot", "Read local notes.")
        example = preview.active_placeholder_preview()
        assert example["shared"]["date"]
        result_preview = preview.preview_persona("pilot")
        assert result_preview["values"]["char_name"] == "pilot"

        standalone = scaffold.ScaffoldKit("fixture", "scaffold", "fixture")
        idle = hooks.AgentHookContext(point=hooks.AgentHookPoint.COMPOSE_CONTEXT)
        await standalone.inject_style(idle)
        assert not idle.blocks
        idle.recent_report_titles = ("月度汇总",)
        await standalone.inject_style(idle)
        assert "月度汇总" in idle.blocks["report_titles"]
        ev = Event(user_id="reader", bot_id="test", bot_self_id="fixture", user_type="direct",
                   msg_id="first", raw_text="mint", text="mint", user_pm=6)
        ctx = hooks.AgentHookContext(point=hooks.AgentHookPoint.COMPOSE_CONTEXT, ev=ev, persona_name="pilot",
                                     query="mint", recent_report_titles=("one", "two", "three", "four"))
        text, actionable = await compose_dynamic_context(ctx)
        assert "pilot" in text and "two、three、four" in text and "one" not in text and not actionable
        ctx.relationship = view_from_score(45, False, vibe="friendly", callbacks=("coffee",))
        await favorability.KIT.inject(ctx)
        assert "coffee" in ctx.blocks["relationship"]
        ctx.intent = "kit_test"
        await hooks.fire_hooks(hooks.AgentHookPoint.CLASSIFY, ctx)
        assert statistics_manager._bot_state.intents["kit_test"] == 1
        result = dict(catalog=catalog, slots=kits.slot_health(), text=text, blocks=ctx.blocks, report=idle.blocks,
                      errors=await statistics_events(statistics_manager, loader),
                      preview=result_preview, enabled_names=preview.enabled_persona_names(),
                      memory=memory.format_retrieved_memory(idle, MemoryContext()),
                      query=memory.retrieve_query_for_search("mint"), prefetch=memory.should_prefetch_memory(ctx),
                      scope=memory.cog_scope_from_ctx(ctx).group_id, elapsed=evidence._fmt_rel(100, 80))
        if loader:
            from port_errors import Unsupported

            for kit in kits.list_kits():
                if kit.kit_id in enabled:
                    continue
                try:
                    kits.enable_kit(kit.kit_id)
                except Unsupported:
                    assert not kits.occupants_of(kit.slot)
                else:
                    raise AssertionError(kit.kit_id)
            assert hooks.hook_count() == count
        assert kits.unload_all_kits() == len(enabled) and not hooks.hook_count()
        kits.clear_kits()
        with patch.object(ai_config.get_config("kit_slots.scaffold"), "data", kits.OFF):
            assert await kits.load_enabled_kits() == [key for key in enabled if key != "gscore.scaffold"]
            assert kits.get_kit("gscore.scaffold") is scaffold.KIT
            assert not kits.occupants_of("scaffold")
        kits.unload_all_kits()
        if loader:
            config.close()
            # Default configuration includes unsupported kits. The native
            # loader isolates failures and only reports real registrations.
            assert await kits.load_enabled_kits() == enabled
            assert hooks.hook_count() == count
            kits.unload_all_kits()
        return result


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.ai_core.meme.pack_model import AiMemePack, AiPersonaMemeBind
        from gsuid_core.ai_core.planning.models import AIAgentTask
        from gsuid_core.utils.database import base_models

        await base_models.init_database()
        try:
            async with base_models.engine.begin() as connection:
                for table in (AiMemePack, AiPersonaMemeBind, AIAgentTask):
                    await connection.run_sync(table.__table__.create, checkfirst=True)
            return await observe(False)
        finally:
            await base_models.engine.dispose()
    sys.path.insert(0, str(worker))
    import game_profile
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "data"
    assert game_profile.OFFLINE and game_profile.LOCAL_AI_TOOLS
    name = game_profile.PACKAGE
    install(name, "", data, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(root, name)
    try:
        from plugin_bindings import binding_scope

        with management_scope(writable=True):
            async with runtime.orm.startup():
                await runtime.orm.migrate()
            with binding_scope("reader", "test", True, preferences=True):
                result = await observe(True)
            from gsuid_core.ai_core.kits.scaffold import KIT
            from port_errors import Unsupported
    finally:
        await runtime.stop()
    try:
        KIT.register()
    except Unsupported:
        return result
    raise AssertionError("retired kit registered hooks")


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
