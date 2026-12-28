"""Offline AI registry checks for providers, services and skill exports."""

import asyncio
import re
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace


async def disabled_services():
    from gsuid_core.ai_core.gate import AIDisabledError
    from gsuid_core.ai_core.mcp import MCPClient, call_mcp_tool_checked
    from gsuid_core.ai_core.mcp.mcp_tool_caller import call_mcp_tool
    from gsuid_core.ai_core.web_fetch import fetch_webpage_as_markdown
    from gsuid_core.ai_core.web_search.search import web_search, web_search_with_context

    client = MCPClient("offline", url="https://example.invalid/mcp")
    results = [client._resolve_transport()]
    for attempt in (
        client.call_tool("find"), call_mcp_tool("unconfigured", {}),
        call_mcp_tool_checked("local - find", {}, "local"),
        web_search("fixture"), web_search_with_context("fixture"),
        fetch_webpage_as_markdown("https://example.invalid"),
    ):
        try:
            await attempt
        except AIDisabledError as error:
            results.append([type(error).__name__, str(error)])
        else:
            raise AssertionError("an external provider ran while AI was disabled")
    return results


async def catalog_tools(config_id):
    from gsuid_core.ai_core import agent_node, mcp, register
    from gsuid_core.ai_core.mcp.node_profile import (
        mcp_node_id,
        mcp_registered_tool_name,
    )

    await mcp.register_all_mcp_tools()
    name = mcp_registered_tool_name(config_id, "find")
    node = agent_node.get_node(mcp_node_id(config_id))
    assert node and node.source == "mcp" and node.tool_names == [name]
    tool = register._TOOL_REGISTRY["mcp"][name]
    assert tool.pm == tool.pm_resolver() == 3
    checks = [await tool.check_func(ev) for ev in (None, SimpleNamespace(user_pm=3), SimpleNamespace(user_pm=6))]
    assert [item[0] for item in checks] == [False, True, False]
    assert mcp.mcp_config_manager.update_config(config_id, {"tool_permissions": {"find": 2}})[0]
    assert tool.pm_resolver() == 2
    assert not (await tool.check_func(SimpleNamespace(user_pm=3)))[0]
    assert await mcp.unregister_mcp_server(config_id) == 1
    assert name not in register._TOOL_REGISTRY["mcp"] and not agent_node.get_node(node.node_id)
    return [node.display_name, tool.name, tool.description, checks]


def profile_checks(key):
    from gsuid_core.ai_core.capability_agents.persistence import (
        delete_mcp_overlay,
        load_mcp_overlay,
        save_mcp_overlay,
    )
    from gsuid_core.ai_core.mcp.node_profile import mcp_desc_origin, mcp_node_id
    from gsuid_core.ai_core.mcp.profile_generator import (
        _parse_payload,
        get_profile_status,
        schedule_profile_generation,
    )

    node = mcp_node_id(key)
    assert get_profile_status(key) == "none" and not schedule_profile_generation(key, force=True)
    assert mcp_desc_origin(node) == "auto"
    overlay = {"when_to_use": "查找本地图书", "display_name": "图书馆"}
    path = save_mcp_overlay(node, overlay)
    assert path.is_file() and load_mcp_overlay(node) == overlay and mcp_desc_origin(node) == "user"
    assert save_mcp_overlay(node, {}) == path and not path.exists()
    assert not delete_mcp_overlay(node)
    save_mcp_overlay(node, overlay)
    assert delete_mcp_overlay(node) and mcp_desc_origin(node) == "auto"
    assert _parse_payload("invalid") is None
    payload = _parse_payload('{"description":"查找，图书。","keywords":["mcp","图书","图书","工具"]}')
    assert payload and payload.keywords == ["图书"]
    return [mcp_desc_origin(node), payload.description, payload.keywords]


async def service_checks(sdk_tools):
    from gsuid_core.ai_core import mcp
    from gsuid_core.ai_core.mcp.config_manager import MCPConfigManager

    assert mcp.get_mcp_server() is None
    state = mcp.get_mcp_server_status()
    assert state["ai_enabled"] is False and state["running"] is False
    result = {"state": state, "gates": await disabled_services()}
    catalog = mcp.mcp_config_manager
    key = "local-books"
    result["missing"] = await mcp.register_single_mcp_server(key)
    assert not catalog.get_config(key)
    config = mcp.MCPConfig.from_dict({
        "name": "Books",
        "transport": "streamable_http",
        "url": "https://catalog.invalid/mcp",
        "tools": [{
            "name": "find", "parameters": {"title": {"type": "string", "required": True}},
            "description": "Find the title", "exposure": "public",
        }],
        "enabled": False, "register_as_ai_tools": True,
        "tool_permissions": {"find": 3},
    })
    assert catalog.create_config(key, config) == (True, "ok")
    result["profile"] = profile_checks(key)
    result["duplicate"] = catalog.create_config(key, config)
    assert result["duplicate"][0] is False
    result["disabled"] = await mcp.register_single_mcp_server(key)
    assert catalog.get_enabled_configs() == []
    assert catalog.update_config(key, {"enabled": True}) == (True, "ok")
    catalog.reload()
    reopened = MCPConfigManager()
    assert isinstance(catalog, mcp.MCPConfigManager) and reopened.name_in_use("Books")
    assert reopened.get_config(key).to_dict() == catalog.get_config(key).to_dict()
    assert reopened.get_tool_definition(key, "find") == reopened.get_config(key).tools[0]
    assert reopened.get_tool_by_mcp_tool_id(mcp.format_mcp_tool_id(key, "find"))[1].name == "find"
    result["catalog"] = [catalog.list_configs(), reopened.list_all_tools()]
    if sdk_tools:
        result["registered"] = await catalog_tools(key)
    assert catalog.delete_config(key) == (True, "ok")
    assert not MCPConfigManager().get_config(key)
    result["deleted"] = catalog.delete_config(key)
    return result


def fixture(parent, name, body):
    folder = parent / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: 'Known text'\n---\n{body}\n", encoding="utf8"
    )
    return folder


async def skill_checks(is_loader):
    from gsuid_core.ai_core import buildin_tools as tools
    from gsuid_core.ai_core import skills as api
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.skills import loader
    from gsuid_core.ai_core.skills import operations as ops

    context = SimpleNamespace(deps=ToolContext())
    source = Path.cwd() / "source" / "fixture" / "manual"
    folder = fixture(source, "library", "Find a title.")
    (folder / "scripts").mkdir()
    (folder / "scripts" / "example.py").write_text("raise AssertionError('do not run')\n", encoding="utf8")
    (folder / "references").mkdir()
    (folder / "references" / "names.txt").write_text("Chapter one\nTitles", encoding="utf8")
    fixture(source, "summary", "Original")
    fixture(api.SKILLS_PATH, "summary", "Custom")
    book = loader.load_skill_from_dir(folder)
    assert book and book.name == "library" and book.resources[0].name == "references/names.txt"
    assert loader.parse_skill_markdown((folder / "SKILL.md").read_text(encoding="utf8"))[0]["name"] == book.name
    assert loader.load_skills_from_directories([source])["library"] == book
    same = api.skills
    for _ in range(2):
        result = api.register_plugin_skill_directory(source, "fixture")
        assert result["status"] == 0 and result["count"] == 1
    assert api.skills is same and len(api.plugin_skill_dirs) == 1
    assert api.skills["summary"].content.strip() == "Custom"
    assert api.get_skill_source("summary") == ("data", None)
    assert api.get_skill_source(book.name) == ("plugin", "fixture")
    assert api.is_plugin_skill(book.name) and api.get_skill_markdown_path(book.name) == folder / "SKILL.md"
    seen = [
        api.format_skills_index(api.get_enabled_skills()),
        ops.delete_skill(book.name),
        ops.update_skill_markdown(book.name, "update"),
        await tools.load_skill(context, book.name),
        await tools.list_skills(context),
        await tools.read_skill_resource(context, book.name, "names.txt"),
        await tools.read_skill_resource(context, book.name, "missing"),
        await tools.run_skill_script(context, book.name, "missing"),
    ]
    assert seen[1]["status"] == seen[2]["status"] == 1
    assert "Find a title." in seen[3] and "library" in seen[4] and "Chapter one" in seen[5]
    seen.append(api.set_skill_enabled(book.name, False))
    assert not api.is_skill_enabled(book.name) and book.name in api.load_disabled_skills()
    seen.append(await tools.load_skill(context, book.name))
    seen.append(api.set_skill_enabled(book.name, True))
    assert api.is_skill_enabled(book.name) and not api.load_disabled_skills()
    seen.append(ops.update_skill_markdown("summary", "Edited"))
    assert api.skills["summary"].content == "Edited"
    seen.append(ops.delete_skill("summary"))
    assert api.is_plugin_skill("summary") and api.skills["summary"].content.strip() == "Original"
    seen.append(api.install_skill("https://example.invalid/blocked", skill_name="../invalid"))
    seen.append(await tools.install_skill(context, "https://example.invalid/blocked", skill_name="../invalid"))
    assert seen[-2]["status"] == 1 and seen[-2]["msg"] in seen[-1]
    if is_loader:
        from port_errors import Unsupported

        try:
            await tools.install_skill(context, "https://example.invalid/blocked")
        except Unsupported:
            pass
        else:
            raise AssertionError("network installation requires a grant")

        for action in (
            lambda: api.register_plugin_skill_directory(source, "another"),
            lambda: api.register_plugin_skill_directory(Path.cwd(), "fixture"),
            lambda: api.install_skill("https://example.invalid/blocked"),
            lambda: api.set_skill_enabled(book.name, False, state_path=source / "denied.json"),
            lambda: loader.load_skill_from_dir(source.parent.parent),
        ):
            try:
                action()
            except Unsupported:
                continue
            raise AssertionError("unscoped skills operation")
        assert api.is_skill_enabled(book.name)
        try:
            await tools.run_skill_script(context, book.name, "example.py")
        except Unsupported:
            pass
        else:
            raise AssertionError("plugin script execution was not denied")
    return seen


def guide_exports():
    """Exercise dynamic name resolution for examples absent from the pinned declarations."""
    from gsuid_core.ai_core import buildin_tools

    missing = []
    for name in ("list_agents_tool", "create_persistent_agent_tool", "send_agent_task_tool", "stop_agent_tool"):
        try:
            getattr(buildin_tools, name)
        except AttributeError:
            missing.append(name)
    assert len(missing) == 4
    return missing


def provider_checks(name):
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.configs import provider_config_manager as providers
    from gsuid_core.ai_core.configs import request_headers as headers
    from gsuid_core.ai_core.mcp.transport import DEFAULT_MCP_PATH, normalize_mcp_path
    from gsuid_core.ai_core.rag.embedding.openai import OpenAIEmbeddingProvider

    assert providers.PROVIDER_CONFIG_SEPARATOR == models.PROVIDER_CONFIG_SEPARATOR == "++"
    config = providers.get_provider_config("vertex", name)
    assert config.set_config("session_id_header", "x-session-id")
    assert headers.read_session_id_header(name, "vertex") == "x-session-id"
    assert headers.read_session_id_header("../other", "vertex") == ""
    assert headers.is_valid_header_name("Authorization")
    assert not headers.is_valid_session_header_name("Authorization")
    assert headers.validate_session_id_header("X-Synthetic") is None
    assert headers.validate_session_id_header("X-Bad\nHeader")
    assert headers.is_valid_session_header_name("X-Synthetic")
    assert re.fullmatch(r"ses_[0-9a-f]{32}", headers.new_session_affinity_id())
    assert headers.format_session_header_value(" local ") == "local"
    merged = headers.merge_extra_headers({"User-Agent": "old"}, None, {"USER-agent": " local ", "X-Test": "one"})
    normalized = headers.normalize_google_genai_headers(merged)
    assert normalized == {"user-agent": "local", "X-Test": "one"}
    assert config.set_config("auth_mode", "service_account")
    vertex = models.get_vertex_config_by_name(name)
    assert isinstance(vertex, models.VertexConfig) and vertex.auth_mode == "service_account"
    assert not vertex.api_key and not vertex.service_account_json
    assert not models.normalize_vertex_base_url(models.VERTEX_OFFICIAL_BASE_URL + "/v1beta1/")
    assert normalize_mcp_path(" api/local/ ") == "/api/local"
    assert normalize_mcp_path("") == DEFAULT_MCP_PATH
    provider = OpenAIEmbeddingProvider("https://example.invalid/Local/?q=1", "", "Fixture", dimension=64)
    assert provider.model_identifier == "openai:https://example.invalid/local:fixture"
    return dict(
        vertex=asdict(vertex), headers=normalized, client=headers.CLIENT_USER_AGENT,
        choices=providers.SESSION_ID_HEADER_OPTIONS, path=DEFAULT_MCP_PATH, identity=provider.model_identifier,
        endpoint=provider.base_url, model=provider.model_name,
        url=models.normalize_vertex_base_url("https://example.invalid/Vertex/V1alpha/"),
    )


def turn_filters():
    from gsuid_core.ai_core.agent_run.support import is_unbacked_fake_done
    from gsuid_core.ai_core.control import lines, policy_ring
    from gsuid_core.ai_core.memory import privacy

    text = "[群:room] 甲(用户ID:uid_1)：收到"
    assert privacy.has_standard_speaker_header([text])
    assert privacy.is_human_dialogue_line(text)
    assert privacy.is_assistant_dialogue_line("[群:room] assistant: user: nested")
    assert not privacy.is_human_dialogue_line("user: nested", allow_legacy_role=False)
    assert not privacy.group_watermark_ok("", 1, 2)
    state = SimpleNamespace(tool_names=["local"], effectual_mutate=False, pending_async_delivery=False)
    claims = [is_unbacked_fake_done(state, sentence) for sentence in (
        "好的，已经帮你取消提醒", "已经帮你取消提醒了吗？", "他说已经帮你取消提醒",
    )]
    state.effectual_mutate = True
    claims.append(is_unbacked_fake_done(state, "已经帮你取消提醒"))
    assert claims == [True, False, False, False]
    ids = ["img_abcdef", "img_123456"]
    hint = lines.format_rm_resource_hint("image", ids + ids)
    assert lines.extract_rm_image_ids_from_hint(hint) == tuple(ids)
    assert not lines.extract_rm_image_ids_from_hint(ids[0])
    correction = policy_ring.delivery_image_unsent_directive(ids, already_sent_text=True)
    return dict(
        hint=hint, pending=lines.delivery_image_unsent_observation(ids, already_sent_text=False),
        correction=asdict(correction), claims=claims, cleaned=policy_ring.sanitize_outbound_locally("  正文  "),
    )


async def gate_checks():
    from gsuid_core.ai_core import gate
    from gsuid_core.ai_core.command_aside import capture, runner
    from gsuid_core.ai_core.rag.embedding.factory import get_embedding_provider
    from gsuid_core.ai_core.rag.embedding.openai import OpenAIEmbeddingProvider

    assert not gate.is_ai_enabled()
    assert gate.is_module_loaded(gate.__name__) and not gate.is_module_loaded("not_a_loaded_fixture")
    denied = []
    provider = OpenAIEmbeddingProvider("https://example.invalid", "", "fixture", dimension=64)
    for operation in (lambda: gate.require_ai_enabled("embedding"), get_embedding_provider,
                      lambda: provider.embed_sync([]), lambda: provider.embed_single_sync(""),
                      lambda: provider.embed_image_sync([])):
        try:
            operation()
        except gate.AIDisabledError as exc:
            denied.append([exc.capability, str(exc)])
        else:
            raise AssertionError("disabled AI gate allowed embedding initialization")
    for operation, value in ((provider.embed, []), (provider.embed_single, ""), (provider.embed_image, [])):
        try:
            await operation(value)
        except gate.AIDisabledError as exc:
            denied.append([exc.capability, str(exc)])
        else:
            raise AssertionError("disabled AI gate allowed asynchronous embedding")
    assert all(row == denied[0] for row in denied) and denied[0][0] == "embedding"

    async def report():
        await asyncio.sleep(0)
        return capture.current_command_key()

    async def failed():
        assert capture.current_command_key() == "inner"
        raise ValueError("fixture")

    trigger = SimpleNamespace(func=report, sv=SimpleNamespace(self_plugin_name="fixture"))
    key = capture.trigger_command_key(trigger)
    assert key == runner.trigger_command_key(trigger) and key.startswith("fixture:")
    assert not capture.current_command_key()
    token = capture.bind_command_key("outer")
    try:
        values = await asyncio.gather(*(capture.run_with_command_key(report(), k) for k in ("a", "b")))
        assert values == ["a", "b"]
        try:
            await capture.run_with_command_key(failed(), "inner")
        except ValueError:
            assert capture.current_command_key() == "outer"
        else:
            raise AssertionError("command failure swallowed")
    finally:
        capture.reset_command_key(token)
    assert not capture.current_command_key()
    return dict(denied=denied, command=key.partition("#")[0], keys=values, filters=turn_filters())
