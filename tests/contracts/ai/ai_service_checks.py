"""Exercise local MCP schemas and the first operation of gated provider calls."""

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
    from gsuid_core.ai_core.mcp.node_profile import mcp_node_id, mcp_registered_tool_name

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
        delete_mcp_overlay, load_mcp_overlay, save_mcp_overlay,
    )
    from gsuid_core.ai_core.mcp.node_profile import mcp_desc_origin, mcp_node_id
    from gsuid_core.ai_core.mcp.profile_generator import (
        _parse_payload, get_profile_status, schedule_profile_generation,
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
