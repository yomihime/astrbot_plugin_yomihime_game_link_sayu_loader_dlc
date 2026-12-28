"""Compare plugin AI declarations, local trigger replay and helpers without a model."""

import asyncio
import json
import random
import sys
from contextlib import nullcontext
from dataclasses import asdict, fields
from pathlib import Path

from build_local import worker_archive
from contracts.ai.ai_agent_checks import agent_checks
from contracts.ai.ai_extension_checks import embedding_scores, extension_checks
from contracts.ai.ai_local_checks import local_profiles, local_scope, mcp_declarations
from contracts.ai.ai_media_contract import multimodal_formats
from contracts.ai.ai_message_checks import (
    control_directives,
    display_times,
    local_content,
    message_checks,
    protocol_content,
)
from contracts.ai.ai_registry_checks import (
    gate_checks,
    guide_exports,
    provider_checks,
    service_checks,
    skill_checks,
)
from contracts.ai.ai_tool_checks import tool_checks, verify_tool_shutdown
from contracts.ai.sdk_ai_contract import local_declarations
from contracts.support.native_contract import offline
from contracts.support.worker_cases import compare_archive, denied, denied_call, refused

ROOT = Path(__file__).resolve().parents[3]


def model_settings():
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.configs import provider_config_manager as providers
    from gsuid_core.ai_core.configs import task_kinds as tasks
    from gsuid_core.ai_core.configs.ai_config import ai_config

    name = "fixture"
    kind = tasks.AITaskKind(name, "fixture", "local", "plugin", "low")
    tasks.register_ai_task_kind(kind)
    assert tasks.get_ai_task_kind(name) is kind
    fast = tasks.AITaskKind(name, "new", "local", "plugin", "high", fast=True)
    assert tasks.register_ai_task_kind(fast) is fast and tasks.is_fast_task_kind(name)
    assert [k for k in tasks.list_ai_task_kinds() if k.id == name] == [fast]
    configs = {}
    for provider in ("openai", "anthropic", "gemini", "vertex"):
        key = models.format_provider_config_name(provider, name)
        assert models.parse_provider_config_name(key) == (provider, name)
        assert providers.is_provider_type(provider)
        config = providers.get_provider_config(provider, name)
        assert config.set_config("model_name", "local-example")
        limits = config.get_config("max_concurrency")
        assert limits.max_value == 32 and 32 in limits.options
        assert config.set_config("max_concurrency", 32)
        assert models.get_max_concurrency_for_config(key) == 32
        forwarding = config.get_config("forward_end_user_id")
        assert forwarding.data == "off" and config.get_config("end_user_id_salt").secret
        assert models.provider_config_exists(key)
        assert models.get_model_config_by_full_name(key) is config
        configs[provider] = [providers.list_available_provider_configs(provider),
                             models.get_max_concurrency_for_config(key), limits.options, forwarding.options]
    assert not models.provider_config_exists("openai++../fixture")
    try:
        models.parse_provider_config_name("unknown++demo")
    except ValueError as error:
        rejected = str(error)
    else:
        raise AssertionError("unknown provider accepted")
    assert ai_config.set_config("high_level_provider_config_name", "openai++fixture")
    assert ai_config.set_config("low_level_provider_config_name", "gemini++fixture")
    assert models.save_task_model_overrides({
        "capability_agent": models.TaskModelOverride("anthropic++fixture", "gemini++fixture"),
        "capability_agent:nested": models.TaskModelOverride("openai++missing", ""),
        name: models.TaskModelOverride("@low", "ignored"),
    })
    nested = tasks.capability_agent_task_kind("nested")
    routes = [asdict(models.resolve_task_route("high", task)) for task in (None, name, nested)]
    assert routes[-1]["inherited_from"] == tasks.parent_task_kind(nested) == "capability_agent"
    assert models.get_provider_for_task("high", name) == "gemini"
    assert models.get_2nd_config_name_for_task("low", nested) == "gemini++fixture"
    config = models.get_model_config_for_task("low", nested)
    digest = models.get_model_fingerprint_for_task("low", nested)
    assert config.set_config("model_name", "second-example")
    assert digest != models.get_model_fingerprint_for_task("low", nested)
    pos = models.TaskGraphPos(3, 5)
    node = models.TaskGraphHubNode("head", "fixture", "gemini++fixture", "high", pos)
    graph = models.TaskModelGraph((node,), {"chat": "head"}, ("scope",), {name: pos})
    assert models.save_task_model_graph(graph)
    saved = models.get_task_model_graph()
    assert saved.nodes[0].primary == "openai++fixture"
    models.sync_saved_graph_slot("high", "gemini++fixture")
    changed = models.get_task_model_graph()
    assert not changed.nodes[0].secondary
    assert models.save_task_model_graph(None) and models.get_task_model_graph() is None
    normalized = [models.normalize_gemini_base_url(url) for url in (
        models.GEMINI_OFFICIAL_BASE_URL + "/v1beta/models/",
        "  https://example.invalid/Path/V1alpha/Models/ ",
        "https://example.invalid/proxy/v1/", "https://example.invalid/v1beta/keep/",
    )]
    assert normalized == ["", "https://example.invalid/Path", "https://example.invalid/proxy",
                          "https://example.invalid/v1beta/keep"]
    return dict(
        name=models.normalize_provider_config_name("fixture"), rejected=rejected,
        vertex=provider_checks(name),
        kinds=[k.id for k in tasks.list_ai_task_kinds()], providers=configs,
        routes=routes, refs=models.list_active_provider_config_refs("gemini++fixture"),
        graph=asdict(saved), changed=asdict(changed),
        levels=[models.to_thinking_level(s) for s in ("enable", "disable", "auto", "adaptive", "low", "max")],
        methods=[models.to_request_method(s) for s in ("chat_completions", "responses", "invalid")],
        base=normalized,
    )


async def provider_routing(sdk_tools):
    """Use real private configs and the request gates, without a model client."""
    from gsuid_core.ai_core.configs import provider_config_manager as providers
    from gsuid_core.ai_core.configs.provider_router import (
        ProviderRouter,
        looks_like_provider_failure,
        priority_for_create_by,
    )
    from gsuid_core.ai_core.quota_guard import QuotaBreaker, classify_provider_error

    primary, secondary = "anthropic++fixture", "gemini++fixture"
    config = providers.get_provider_config("anthropic", "fixture")
    assert config.set_config("max_concurrency", 2)
    router = ProviderRouter()
    task = "capability_agent"
    assert router.pick_route("high", task_kind=task) == primary
    router.mark_failure(primary)
    assert not router.is_available(primary)
    assert router.pick_route("high", task_kind=task) == secondary
    router.mark_success(primary)
    async with router.request_slot(primary, priority="background") as provider:
        assert provider == primary
        assert not router.has_capacity(primary, "background") and router.has_capacity(primary)
        async with router.slot("high", task_kind=task) as chosen:
            assert chosen == primary and not router.has_capacity(primary)
            waiter = asyncio.create_task(router.acquire_request_slot(primary))
            await asyncio.sleep(0)
            assert not waiter.done()
            waiter.cancel()
            try:
                await waiter
            except asyncio.CancelledError:
                pass
            # Native provider timeout admits the request. This is separate
            # from the host's hard deadline for the enclosing command.
            assert await router.acquire_request_slot(primary, timeout=0)
            await router.release_request_slot(primary)
        assert router.has_capacity(primary)
    assert router.has_capacity(primary, "background")
    legacy = await router.acquire("high", task_kind=task)
    assert legacy == primary
    router.release(legacy)
    assert config.set_config("max_concurrency", 32)
    signals = [looks_like_provider_failure(text) for text in ("503", "配额", "plain")]
    lanes = [priority_for_create_by(src, is_subagent=sub) for src in ("Chat", "TurnRouter") for sub in (False, True)]
    breaker = QuotaBreaker()
    breaker.configure(break_seconds=30.0, notify_seconds=30.0)
    breaker.note_hit(primary, "rate_limit")
    assert not breaker.is_open(primary)
    breaker.note_hit(primary, "quota")
    assert breaker.is_open(primary) and 0 < breaker.remaining_break_seconds(primary) <= 30
    notifications = [breaker.should_notify(key) for key in (primary, primary, secondary)]
    breaker.reset(primary)
    assert not breaker.is_open(primary) and breaker.should_notify(primary)
    breaker.clear()
    errors = []
    if sdk_tools:
        from pydantic_ai.exceptions import ModelHTTPError

        errors = [classify_provider_error(ModelHTTPError(429, "local", body={"code": code}))
                  for code in (2056, 2062, 2064, 12056)]
        assert errors == ["quota", "rate_limit", "overloaded", "other"]
        assert classify_provider_error(RuntimeError("2056")) == "other"
    return [signals, lanes, notifications, errors]


async def observe(kind, archive, sdk_tools=False):
    sys.addaudithook(offline)
    if kind == "native":
        sys.path.insert(0, str(Path.cwd()))
    else:
        sys.path.insert(0, str(archive))
        from plugin_runtime import PluginRuntime
        from sayu_compat import install

        data = Path.cwd() / "data"
        install("fixture", "", data)
        runtime = PluginRuntime(data)
        runtime.install(Path.cwd(), "fixture")
        from service_settings import management_scope
    from gsuid_core.ai_core import register, resource
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.models import ImageEntity, KnowledgePoint, ToolContext
    from gsuid_core.ai_core.rag import query_knowledge
    from gsuid_core.ai_core.rag.knowledge import sync_knowledge
    from gsuid_core.data_store import AI_CORE_PATH
    from gsuid_core.utils.api.mys.tools import md5, random_hex, random_text

    flag = ai_config.get_config("enable")
    assert flag.data is False
    with management_scope(writable=True) if kind == "loader" else nullcontext():
        settings = model_settings()
        settings["routing"] = await provider_routing(sdk_tools)
        times = display_times()
    calls = []

    async def original(ctx: ToolContext, key: str):
        calls.append(key)
        return ctx.extra[key]

    direct = register.ai_tools(original)
    configured = register.ai_tools(
        category="common", context_tags=["fixture"], capability_domain="local"
    )(original)
    assert direct is original and configured is original
    entity = KnowledgePoint(
        id="fixture", plugin="fixture", title="Example", content="test", tags=[]
    )
    item = ImageEntity(
        id="picture",
        plugin="fixture",
        path="fixture.png",
        tags=[],
        content="test",
        source="fixture",
        _hash=None,
    )
    registry = [
        register.ai_entity(entity),
        register.ai_image(item),
        register.ai_alias("one", "alias"),
        register.ai_alias("two", ["alias"], scope="fixture"),
    ]
    answer = await configured(ToolContext(extra={"key": "read"}), "key")
    paths = {
        name: [value.relative_to(AI_CORE_PATH).as_posix(), value.is_dir()]
        for name, value in vars(resource).items()
        if isinstance(value, Path) and name != "AI_CORE_PATH"
    }
    memory_db = Path(resource.MEM_DB_URL)
    assert len(paths) == 17 and paths["VERTEX_CONFIGS_PATH"][1] and all(item[1] for item in paths.values())
    assert memory_db.parent == resource.MEM_PATH and not memory_db.exists()
    random.seed(29)
    helpers = [random_hex(n) for n in (0, 1, 6, 8)]
    helpers += [random_text(n) for n in (0, 8, 36)]
    try:
        random_text(37)
    except ValueError as exc:
        helpers.append(type(exc).__name__)
    helpers.append(md5("空目录"))
    observation = {
        "local": await local_declarations(),
        "profiles": local_profiles(),
        "content": local_content(),
        "control": control_directives(),
        "multimodal": multimodal_formats(),
        "protocol": protocol_content(),
        "scope": local_scope(),
        "model_settings": settings,
        "display": times,
        "embedding": embedding_scores(),
        "resource_directories": paths,
        "relative_paths": [
            resource.relative_session_log_path(resource.AI_SESSION_LOGS_PATH / "fixture" / "session.json"),
            resource.relative_session_log_path("nested/owner/example.json"),
        ],
        "memory_db": memory_db.relative_to(AI_CORE_PATH).as_posix(),
        "mys_helpers": helpers,
        "flag": [flag.title, flag.desc, flag.data],
        "context_fields": [f.name for f in fields(ToolContext)],
        "registry_calls": registry,
        "entity": entity,
        "image": item,
        "calls": calls,
        "result": answer,
        "entity_count": len(register._ENTITIES),
        "image_count": len(register._IMAGE_ENTITIES),
        "tools": sorted(register.get_all_tools()),
        "scoped_aliases": register.get_aliases_for_scope("fixture"),
        "sync": await sync_knowledge(),
        "query": await query_knowledge("example", limit=2, plugin_filter=["fixture"]),
    }
    with management_scope(writable=True) if kind == "loader" else nullcontext():
        observation["mcp"] = mcp_declarations()
    observation["tools_local"] = await tool_checks(sdk_tools)
    observation["turns"] = await message_checks(sdk_tools)
    observation["gate"] = await gate_checks()
    with management_scope(writable=True) if kind == "loader" else nullcontext():
        observation["extensions"] = await extension_checks(sdk_tools)
        observation["agents"] = await agent_checks(runtime if kind == "loader" else None, sdk_tools)
        observation["services"] = await service_checks(sdk_tools)
        observation["skills"] = await skill_checks(kind == "loader")
        observation["absent_examples"] = guide_exports()
    from gsuid_core.ai_core import multimodal
    from gsuid_core.ai_core.multimodal import gemini_files, openai_files

    observation["media_exports"] = [
        sorted(module.__all__) for module in (multimodal, gemini_files, openai_files)
    ]
    if kind == "loader":
        from importlib import import_module

        from gsuid_core.ai_core import agent_node as nodes
        from gsuid_core.ai_core import capability_agents as agents
        from gsuid_core.ai_core import mcp, time_display
        from gsuid_core.ai_core import trigger_bridge as bridge
        from gsuid_core.ai_core.configs import models, task_kinds
        from gsuid_core.ai_core.mcp.mcp_tools_config import mcp_tools_config
        from gsuid_core.ai_core.rag.embedding.local import (
            LocalEmbeddingProvider,
            resolve_fastembed_model_spec,
        )

        for attempt in (
            lambda: LocalEmbeddingProvider("minishlab/blink-multilingual-64M-int8", "."),
            lambda: resolve_fastembed_model_spec("unlisted-model"),
        ):
            denied_call(attempt)

        denied_call(lambda: models.save_task_model_overrides({}))
        for register_node in (nodes.register_agent_node, agents.register_capability_agent):
            for invalid in ({"source": "builtin"}, {"plugin": "foreign"}, {"source": "mcp"}):
                with refused():
                    register_node(nodes.AgentNode("other", "Foreign", "", **invalid))
        assert not nodes.list_nodes()
        denied_call(lambda: mcp_tools_config.set_config("websearch_mcp_tool_id", "other - tool"))
        assert mcp.get_mcp_tool_id_optional("websearch_mcp_tool_id") == "local - find_book"
        assert mcp.get_mcp_server() is None and not mcp.get_mcp_server_status()["running"]
        assert isinstance(mcp.mcp_config_manager, mcp.MCPConfigManager)
        catalogue = mcp.mcp_config_manager

        from gsuid_core.ai_core.capability_agents.persistence import (
            delete_mcp_overlay,
            save_mcp_overlay,
        )

        denied_call(lambda: save_mcp_overlay("mcp_books", {"display_name": "fixture"}))
        denied_call(lambda: delete_mcp_overlay("mcp_books"))
        denied_call(lambda: catalogue.create_config("foreign", mcp.MCPConfig("denied")))
        with management_scope(writable=True):
            for key in ("../escape", "nested/name", "path:stream"):
                with refused():
                    save_mcp_overlay(key, {})
                with refused():
                    catalogue.create_config(key, mcp.MCPConfig("denied"))
        await denied(lambda: mcp.MCPClient(name="fixture").list_tools())
        for key in ("upload_media_for_task", "extract_frames_ffmpeg", "transcribe_audio",
                    "video_bytes_to_openai_content", "image_bytes_to_provider_part"):
            assert key in multimodal.__all__ and callable(getattr(multimodal, key))
        denied_call(lambda: multimodal.decode_local_or_inline_image_bytes(Path.cwd().parent / "outside.png"))
        for resolve in (nodes.get_tool_scope, nodes.persona_capability_spec):
            denied_call(resolve, "host")
        nodes.register_agent_node(nodes.AgentNode("retire", "Fixture", "private"))
        scope = nodes.ToolScope.from_spec(["fixture"])
        entered, resume = asyncio.Event(), asyncio.Event()

        async def suspended(proxy, ev):
            bridge.ai_return("before stop")
            entered.set()
            await resume.wait()

        pending = asyncio.create_task(bridge.run_trigger_via_mockbot(None, None, suspended))
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            await verify_tool_shutdown(runtime, sdk_tools)
        finally:
            resume.set()
        with refused():
            await pending
        assert not nodes.registry._NODES
        for action in (
            task_kinds.list_ai_task_kinds, models.get_task_model_graph, nodes.list_nodes, catalogue.list_configs,
            agents.export_all_profiles_as_dto, time_display.display_tz,
            lambda: agents.register_capability_agent(nodes.AgentNode("old", "Old", "")),
            lambda: mcp.build_mcp_arguments("websearch_mcp_tool_id", {}),
            lambda: mcp_tools_config.get_config("websearch_mcp_tool_id"),
            lambda: multimodal.decode_local_or_inline_image_bytes(b"old"),
            lambda: multimodal.video_delivery_mode(supports_video=True, supports_image=True, provider="openai"),
            lambda: nodes.register_tool_pack("old", []), lambda: bridge.ai_return("old"),
            lambda: scope.tool_enabled("old"),
        ):
            denied_call(action)
        next_data = Path.cwd() / "next-data"
        install("fixture", "", next_data)
        fresh = import_module("gsuid_core.ai_core.agent_node")
        assert not fresh.list_nodes() and "reports" not in fresh.list_static_packs()
        fresh_mcp = import_module("gsuid_core.ai_core.mcp")
        assert fresh_mcp.get_mcp_tool_id_optional("websearch_mcp_tool_id") == ""
        assert "MCP_HTTP_TRANSPORTS" not in vars(mcp)
        denied_call(lambda: getattr(mcp, "MCP_HTTP_TRANSPORTS"))
        next_resources = import_module("gsuid_core.ai_core.resource")
        assert next_resources is not resource
        for name in paths:
            first = getattr(resource, name)
            second = getattr(next_resources, name)
            assert first.is_relative_to(data) and second.is_relative_to(next_data)
            assert first.relative_to(data) == second.relative_to(next_data)
    return observation


def build_default():
    lock = json.loads((ROOT / "profiles/lock.json").read_bytes())
    return worker_archive(lock["waves"])


def run_case(parser):
    compare_archive(parser, observe, build=build_default)
