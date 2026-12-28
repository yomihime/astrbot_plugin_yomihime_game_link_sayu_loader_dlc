"""Compare task graphs against the pinned native API using private provider templates."""

from dataclasses import replace
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


async def observe(owner):
    from gsuid_core.ai_core import resource, session_logger
    from gsuid_core.ai_core.agent_node import AgentNode, register_agent_node, unregister_agent_node
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.configs.provider_config_manager import provider_manager
    from gsuid_core.webconsole import ai_task_models_api as api
    from gsuid_core.webconsole.provider_config_api import set_task_config

    for key in ("AI_SESSION_LOGS_PATH", "AI_SUBAGENT_LOGS_PATH", "AI_SESSION_IMAGES_PATH"):
        assert getattr(session_logger, key) == getattr(resource, key)

    for name in ("Primary", "Backup", "Fast", "New"):
        provider_manager("openai").get_config(name)
    for level, name in (("high", "Primary"), ("low", "Backup")):
        assert ai_config.set_config(f"{level}_level_provider_config_name", "openai++" + name)

    snap = await api.set_ai_task_model("subagent", api.TaskOverrideBody(primary="Primary"))
    graph = snap["data"]["graph"]
    assert graph["edges"]["subagent"] != "slot_high"
    assert models.save_task_model_overrides({
        "image_understand": models.TaskModelOverride("openai++Fast", ""),
        "uninstalled": models.TaskModelOverride("@low", ""),
    })
    child = "capability_agent:helper"
    register_agent_node(AgentNode(node_id="helper", display_name="Helper", prompt="test", when_to_use="test",
                                  source="plugin", plugin=owner))
    try:
        body = api.TaskGraphBody(
            nodes=[
                api.TaskGraphNodeIn(id="a", primary="Primary", role="high"),
                api.TaskGraphNodeIn(id="b", primary="Backup", role="low"),
                api.TaskGraphNodeIn(id="c", primary="Fast", pos={"x": 10, "y": -5}),
            ],
            edges={"chat": "a", "turn_router": "b", "subagent": "b", "eval_judge": "a",
                   "autonomy": "a", "scheduled_task": "c", child: "b"},
            split_subagents=[child],
            task_positions={"subagent": {"x": 20, "y": 30}},
        )
        saved = await api.save_ai_task_model_graph(body)
        assert saved["status"] == 0
        overrides = models.get_task_model_overrides()
        assert overrides["subagent"].primary == overrides[child].primary == "@low"
        assert overrides["eval_judge"].primary == "@high" and "autonomy" not in overrides
        assert overrides["scheduled_task"].primary == "openai++Fast"
        assert overrides["image_understand"].primary == "openai++Fast"
        assert "uninstalled" in saved["data"]["orphans"]
        assert (await set_task_config("low", {"config_name": "New"}))["status"] == 0
        assert models.resolve_task_route("high", "subagent").primary == "openai++New"
        assert models.resolve_task_route("high", "scheduled_task").primary == "openai++Fast"
        stored = models.get_task_model_graph()
        assert next(n for n in stored.nodes if n.id == "b").primary == "openai++New"
        edges = dict(stored.edges)
        del edges["scheduled_task"]
        assert models.save_task_model_graph(replace(stored, edges=edges))
        read = (await api.get_ai_task_models())["data"]
        assert read["graph"]["edges"]["scheduled_task"] == "c"
        errors = [
            await api.set_ai_task_model("image_understand", api.TaskOverrideBody(primary="Fast")),
            await api.save_ai_task_model_graph(api.TaskGraphBody(nodes=body.nodes * 2)),
            await api.set_ai_task_model("chat", api.TaskOverrideBody(primary="Missing")),
        ]
        assert all(item["status"] == 1 for item in errors)
        assert (await api.get_ai_task_models())["data"] == read
        updated = await api.set_ai_task_model(child, api.TaskOverrideBody(primary="Fast"))
        assert updated["data"]["graph"]["edges"][child] == "c"
        assert models.get_task_model_overrides()[child].primary == "openai++Fast"
        cleared = await api.clear_ai_task_model("subagent")
        assert "subagent" not in models.get_task_model_overrides()
        reset = await api.clear_all_ai_task_models()
        assert models.get_task_model_graph() is None and not models.get_task_model_overrides()
        return dict(initial=graph, saved=saved["data"], read=read, errors=errors,
                    cleared=cleared["data"]["graph"], reset=reset["data"]["graph"])
    finally:
        unregister_agent_node("helper")


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        return await observe("LocalTools")

    sys.path.insert(0, str(worker))
    import game_profile
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    assert game_profile.OFFLINE and game_profile.PACKAGE == "LocalTools"
    data = root / "data"
    sayu_compat.install(game_profile.PACKAGE, "", data, source_root=root, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(root, game_profile.PACKAGE)
    try:
        from gsuid_core.webconsole.app_app import app

        routes = list(app.routes)
        with management_scope(writable=True):
            result = await observe(game_profile.PACKAGE)
        from gsuid_core.webconsole import ai_task_models_api as api, provider_config_api as slots

        assert app.routes == routes
        with management_scope():
            before = await api.get_ai_task_models()
            forged = {"user": {"role": "admin"}}
            for fn, args in (
                (api.set_ai_task_model, ("subagent", api.TaskOverrideBody(primary="@low"))),
                (api.save_ai_task_model_graph, (api.TaskGraphBody(nodes=[]),)),
                (api.clear_ai_task_model, ("subagent",)),
                (api.clear_all_ai_task_models, ()),
                (slots.set_task_config, ("low", {"config_name": "Fast"})),
                (slots.get_task_config, ("low",)),
                (slots.get_config_detail, ("openai", "Primary")),
                (slots.create_or_update_config, ("openai", "Primary", {"config": {"model_name": "other"}})),
                (slots.delete_config, ("openai", "Primary")),
                (slots.probe_vertex_models, (slots.VertexProbeRequest(api_key="local"),)),
            ):
                with TestCase().assertRaises(Unsupported):
                    await fn(*args, forged)
            assert await api.get_ai_task_models() == before
    finally:
        await runtime.stop()
    with TestCase().assertRaises(Unsupported):
        await api.get_ai_task_models()
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
